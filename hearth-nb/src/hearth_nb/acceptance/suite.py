"""HEA-182 runner: registry, Telegram entry, and the pass/fail/gap report.

PyYAML (MIT, already pinned) loads the registry. Plain pytest (MIT) runs scenarios.
pytest-bdd and jsonschema (both MIT) are not used. The scripted model is stdlib HTTP.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_CASE_KEYS = ("id", "description", "engine", "engine_supported", "scenarios")
_FLAGS = (
    "HEARTH_NB_NOTES_ENABLED",
    "HEARTH_NB_REMINDERS_ENABLED",
    "HEARTH_NB_PREFERENCE_TURN_ENABLED",
    "HEARTH_NB_DOCUMENT_QA_ENABLED",
    "HEARTH_NB_SHEETS_ENABLED",
    "HEARTH_NB_URL_PREFETCH_ENABLED",
    "HEARTH_NB_SKILLS_ENABLED",
    "HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED",
    "HEARTH_NB_HISTORY_ENABLED",
    "HEARTH_NB_THREAD_HISTORY_ENABLED",
    "HEARTH_NB_FILE_SEARCH_ENABLED",
    "HEARTH_NB_EVERYDAY_ENABLED",
    "HEARTH_NB_REWRITE_ENABLED",
    "HEARTH_NB_RESEARCH_ENABLED",
    "HEARTH_NB_DENIED_REPLY_ENABLED",
    "HEARTH_NB_LISTS_ENABLED",
    "HEARTH_NB_MESSAGE_BATCHING_ENABLED",
    "HEARTH_NB_SEND_ENABLED",
    "HEARTH_NB_CONTACTS_ENABLED",
    "HEARTH_MCP_ENABLED",
)
_BLOCKED = ("nanobot.webui", "nanobot.gateway", "nanobot.webui.remote_pairing")
_TOKEN = "123456789:AAFakeTelegramTokenValue_abcdefghijk"
_CHAT = 111111111
_SCENARIOS: Any = None
Handler = Callable[["AcceptanceSession"], Awaitable[None]]


def default_registry_path() -> Path:
    return Path(__file__).resolve().parents[3] / "acceptance" / "registry.yaml"


def load_registry(path: Path | None = None) -> list[dict[str, Any]]:
    raw = yaml.safe_load((path or default_registry_path()).read_text(encoding="utf-8"))
    cases = raw.get("use_cases") if isinstance(raw, dict) else None
    if not isinstance(cases, list) or not cases:
        raise ValueError("registry has no use_cases")
    for case in cases:
        if flag := case.get("engine_supported_when"):
            if flag in ("HEARTH_NB_HISTORY_ENABLED", "HEARTH_NB_THREAD_HISTORY_ENABLED"):
                from hearth_nb.thread_history import thread_history_enabled

                case["engine_supported"] = thread_history_enabled()
            else:
                case["engine_supported"] = os.getenv(flag, "").strip().lower() in {
                    "1",
                    "true",
                    "yes",
                    "on",
                }
    return cases


def load_handlers(path: Path | None = None) -> dict[str, Handler]:
    global _SCENARIOS
    scenario_path = (path or default_registry_path()).parent / "scenarios.py"
    if not scenario_path.is_file():
        raise ValueError(f"scenario module does not exist: {scenario_path}")
    spec = importlib.util.spec_from_file_location("hearth_nb_acceptance_scenarios", scenario_path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load scenarios from {scenario_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    handlers = getattr(module, "HANDLERS", None)
    if not isinstance(handlers, dict):
        raise ValueError("scenarios.py must define HANDLERS")
    _SCENARIOS = module
    return handlers


def _script_server():
    """Start the streaming stand-in defined next to the scenarios."""
    if _SCENARIOS is None:
        load_handlers()
    return _SCENARIOS.ScriptServer()


def validate_use_cases(cases: list[dict[str, Any]], handlers: dict[str, Handler] | None = None) -> None:
    """Fail when a use case has no scenario or a named handler is missing."""
    seen: set[str] = set()
    for case in cases:
        missing = [key for key in _CASE_KEYS if key not in case]
        if missing:
            raise ValueError(f"use case missing {missing}: {case.get('id')}")
        case_id = str(case["id"])
        if case_id in seen:
            raise ValueError(f"duplicate use case id {case_id}")
        seen.add(case_id)
        scenarios = case["scenarios"]
        if not isinstance(scenarios, list) or not scenarios:
            raise ValueError(f"use case {case_id} has no scenario")
        for scenario in scenarios:
            if "id" not in scenario or "handler" not in scenario:
                raise ValueError(f"scenario in {case_id} missing id or handler")
            if scenario.get("status") == "stub" and case["engine_supported"]:
                raise ValueError(f"{case_id}/{scenario['id']} is a stub but engine_supported")
            if handlers is not None and str(scenario["handler"]) not in handlers:
                raise ValueError(f"scenario handler does not exist: {scenario['handler']}")


class _Bag:
    def __init__(self, **kwargs: object) -> None:
        self.__dict__.update(kwargs)


class AcceptanceSession:
    """One scenario through Telegram accept/dispatch, not chat() directly."""

    def __init__(self, tmp: Path, *, flag: str | None, flag_on: bool, model: str, real: bool) -> None:
        self.real = real
        self.sent: list[str] = []
        self._msg = 0
        self._old: dict[str, str | None] = {}
        self._real_home = Path(os.environ.get("HOME", str(Path.home())))
        self._nanobot_before = (self._real_home / ".nanobot").exists()
        data = tmp / "data"
        data.mkdir(parents=True, exist_ok=True)
        (tmp / "home").mkdir(parents=True, exist_ok=True)
        self.server = None if real else _script_server()
        base = os.environ.get("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
        if self.server is not None:
            base = self.server.base_url
        self._env(tmp, data, model, base, flag, flag_on)
        from dataclasses import replace

        from hearth_nb.app import load_settings

        self.settings = replace(
            load_settings(),
            telegram_allowed_chat_ids=(_CHAT,),
            telegram_allow_unrestricted=False,
        )
        self._reset_services()
        self.channel = self._channel()

    def _env(self, tmp: Path, data: Path, model: str, base: str, flag: str | None, flag_on: bool) -> None:
        values = {
            "HOME": str(tmp / "home"),
            "HEARTH_DATA_DIR": str(data),
            "HEARTH_INTENT_ROUTER": "deterministic",
            "HEARTH_HEARTH_DB": None,
            "HEARTH_OLLAMA_MODEL": model,
            "HEARTH_OLLAMA_BASE_URL": base,
        }
        for name in _FLAGS:
            if flag == name:
                values[name] = "1" if flag_on else "0"
            else:
                values[name] = None
        for key, value in values.items():
            self._old[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _reset_services(self) -> None:
        for name in _BLOCKED:
            sys.modules.pop(name, None)
        from hearth_nb import tracing as trace_db
        from hearth_nb.lists.runtime import reset_lists_store_for_tests
        from hearth_nb.reminders.runtime import reset_reminder_service_for_tests

        reset_reminder_service_for_tests()
        reset_lists_store_for_tests()
        for runtime in list(trace_db._RUNTIMES.values()):
            runtime.store.close()
        trace_db._RUNTIMES.clear()

    def _channel(self):
        from hearth_nb.channels.telegram import build_telegram_channel

        channel = build_telegram_channel(self.settings, _TOKEN)

        async def _send(message: object) -> None:
            self.sent.append(str(getattr(message, "content", "")))

        channel.send = _send  # type: ignore[method-assign]
        return channel

    def script(self, steps: list[dict[str, Any]]) -> None:
        """Queue scripted model turns. No-op for --real-model."""
        if self.server is not None:
            self.server.script(steps)

    async def deliver_document(
        self, path: Path, *, filename: str, caption: str, chat_id: str | None = None
    ) -> str:
        """Run the document pipeline with the same data dir as this session."""
        from hearth_nb.documents.pipeline import deliver_inbound_document_turn
        from hearth_nb.documents.types import InboundDocument

        cid = chat_id or str(_CHAT)
        inbound = InboundDocument(
            filename=filename,
            file_key=filename,
            path=path,
            declared_bytes=path.stat().st_size,
        )
        reply = await deliver_inbound_document_turn(
            self.settings, cid, caption, inbound
        )
        self.sent.append(reply)
        return reply

    async def say(self, text: str, *, reply_to_text: str | None = None) -> str:
        from hearth_nb.acceptance.claim_vs_state import (
            assert_claim_vs_state,
            snapshot_hearth_state,
            successful_send_tools_from_trace,
        )
        from hearth_nb.channels.telegram import accept_telegram_update, dispatch_inbound_once

        self._msg += 1
        chat = _Bag(id=_CHAT, type="private")
        reply_to = None
        if reply_to_text:
            reply_to = _Bag(
                message_id=self._msg,
                chat_id=_CHAT,
                chat=chat,
                text=reply_to_text,
            )
            self._msg += 1
        message = _Bag(
            message_id=self._msg,
            chat_id=_CHAT,
            chat=chat,
            text=text,
            reply_to_message=reply_to,
        )
        update = _Bag(message=message, effective_user=_Bag(id=_CHAT, first_name="Ada"), update_id=self._msg)
        before_snap = snapshot_hearth_state(self.settings.data_dir)
        before = len(self.sent)
        await accept_telegram_update(self.channel, update)
        if not await dispatch_inbound_once(self.channel, self.settings, _TOKEN) or len(self.sent) == before:
            raise AssertionError(f"telegram entry produced no reply for {text!r}")
        reply = self.sent[-1]
        after_snap = snapshot_hearth_state(
            self.settings.data_dir,
            successful_send_tools=successful_send_tools_from_trace(self.settings.data_dir),
        )
        assert_claim_vs_state(reply, before_snap, after_snap)
        return reply

    async def restart(self) -> None:
        """Drop in-memory services and open a new channel on the same data dir."""
        self._reset_services()
        self.channel = self._channel()

    def reminder_rows(self) -> list[dict[str, Any]]:
        from hearth_nb.store.db import resolve_hearth_db_path

        path = resolve_hearth_db_path(self.settings.data_dir)
        if not path.is_file():
            return []
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute("SELECT * FROM reminders")]
        finally:
            conn.close()

    def preference(self, key: str) -> str | None:
        from hearth_nb.document_memory import hearth_db_store

        fact = hearth_db_store(self.settings.data_dir).get_preference(key)
        return None if fact is None else fact.value

    def wipe_preference(self, key: str) -> None:
        from hearth_nb.document_memory import hearth_db_store

        store = hearth_db_store(self.settings.data_dir)
        cleaned = key.strip().lower().replace(" ", "_")
        with store._lock:
            store._conn.execute("DELETE FROM preferences WHERE key = ?", (cleaned,))
            store._conn.commit()

    def tools_in_latest(self) -> set[str]:
        from hearth_nb import tracing as trace_db

        runtime = trace_db.get_tracing(self.settings)
        if runtime is None:
            return set()
        turns = runtime.store.recent_turns(1)
        if not turns:
            return set()
        names = {str(name) for name in (turns[0].get("tools_invoked") or []) if name}
        for span in runtime.store.spans_for(str(turns[0]["trace_id"])):
            tool = (span.get("attrs") or {}).get("tool") if span.get("kind") == "tool" else None
            if tool:
                names.add(str(tool))
        return names

    def assert_tool(self, name: str) -> None:
        found = self.tools_in_latest()
        if name not in found:
            raise AssertionError(f"trace missing tool {name}; saw {sorted(found)}")

    def close(self) -> None:
        if self.server is not None:
            self.server.stop()
            self.server = None
        self._reset_services()
        for key, previous in self._old.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
        if not self._nanobot_before and (self._real_home / ".nanobot").exists():
            raise RuntimeError("acceptance session wrote ~/.nanobot")


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    passed: int = 0
    fail: int = 0
    gap: int = 0

    @property
    def ok(self) -> bool:
        return self.fail == 0

    @property
    def text(self) -> str:
        return "\n".join(["use-case acceptance", *self.lines, f"totals: pass={self.passed} fail={self.fail} gap={self.gap}"])


async def run_registry(
    work: Path,
    *,
    real_model: str | None = None,
    repeat: int = 1,
    only: set[str] | None = None,
    registry: Path | None = None,
) -> Report:
    cases = load_registry(registry)
    handlers = load_handlers(registry)
    validate_use_cases(cases, handlers)
    if only is not None:
        available = {str(scenario["id"]) for case in cases for scenario in case["scenarios"]}
        unknown = only - available
        if not only or unknown:
            raise ValueError(
                f"unknown acceptance scenarios: {', '.join(sorted(unknown)) or '(none selected)'}"
            )
    report = Report()
    runs = repeat if real_model else 1
    for case in cases:
        scenarios = [item for item in case["scenarios"] if only is None or str(item["id"]) in only]
        if only is not None and not scenarios:
            continue
        case_id = str(case["id"])
        if not case["engine_supported"]:
            report.gap += 1
            n = len(case["scenarios"])
            report.lines.append(f"  {case_id:<22} GAP   engine_supported=false ({n} scenario{'s' if n != 1 else ''})")
            continue
        failed: list[str] = []
        for scenario in scenarios:
            handler = handlers[str(scenario["handler"])]
            for n in range(runs):
                session = AcceptanceSession(
                    work / case_id / str(scenario["id"]) / str(n),
                    flag=str(case["flag"]) if case.get("flag") else None,
                    flag_on=bool(scenario.get("flag_on")),
                    model=real_model or "llama3.2",
                    real=real_model is not None,
                )
                try:
                    await handler(session)
                except Exception as exc:
                    failed.append(f"{scenario['id']}#{n}: {exc}")
                finally:
                    session.close()
        if failed:
            report.fail += 1
            report.lines.append(f"  {case_id:<22} FAIL  {failed[0]}")
        else:
            report.passed += 1
            noun = "scenario" if len(scenarios) == 1 else "scenarios"
            report.lines.append(f"  {case_id:<22} PASS  {len(scenarios)} {noun}")
    return report
