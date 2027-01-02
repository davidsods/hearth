"""NB engine support for per-case recorded gpt-oss outputs (--mock and fake Ollama)."""

from __future__ import annotations

import contextvars
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter, OrderedDict
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from hearth_daemon.eval.models import HearthEvalInputs, HearthEvalOutput
from hearth_nb_dev.eval.scheduled_tasks_fixture import uses_scheduled_tasks_eval_fixture

_nb_recorded_reply_case = contextvars.ContextVar("hearth_nb_recorded_reply_case", default=False)


def set_nb_recorded_reply_case(enabled: bool) -> contextvars.Token[bool]:
    return _nb_recorded_reply_case.set(enabled)


def reset_nb_recorded_reply_case(token: contextvars.Token[bool]) -> None:
    _nb_recorded_reply_case.reset(token)


def arm_in_process_recorded_reply(meta: dict) -> Any | None:
    """Script hearth-nb provider turns when loopback Ollama has no hermetic endpoint."""
    if not meta.get("nb_recorded_reply"):
        return None
    from hearth_nb.eval_recorded_reply import arm_eval_script, steps_from_eval_metadata

    steps = steps_from_eval_metadata(
        mock_reply=meta.get("mock_reply"),
        mock_call_tools=list(meta.get("mock_call_tools") or []),
    )
    if steps:
        steps.extend(steps[-1:] * (int(meta.get("nb_mock_reply_repeats", 1)) - 1))
    arguments = meta.get("nb_mock_tool_arguments") or {}
    # A list supplies distinct arguments for successive calls to the same tool.
    call_counts = Counter(step.tool_name for step in steps)
    sequences = {}
    for name, args in arguments.items():
        if isinstance(args, list):
            expected = call_counts[name]
            if len(args) < expected:
                raise ValueError(f"nb_mock_tool_arguments for {name}: expected {expected} entries, supplied {len(args)}")
            if len(args) > expected:
                raise ValueError(f"nb_mock_tool_arguments for {name}: supplied {len(args)} entries, consumed {expected}")
            sequences[name] = iter(args)
    for index, step in enumerate(steps):
        if step.tool_name in sequences:
            steps[index] = replace(step, tool_arguments=next(sequences[step.tool_name]))
        elif step.tool_name in arguments:
            steps[index] = replace(step, tool_arguments=arguments[step.tool_name])
    return arm_eval_script(steps) if steps else None


def reset_in_process_recorded_reply(token: Any | None) -> None:
    if token is None:
        from hearth_nb.eval_recorded_reply import clear_eval_script

        clear_eval_script()
        return
    from hearth_nb.eval_recorded_reply import reset_eval_script

    reset_eval_script(token)


def push_fake_ollama_recorded_reply(
    content: str | None, *, quote_document: bool = False
) -> None:
    """Configure the loopback fake Ollama reply across processes."""
    base = (os.environ.get("HEARTH_OLLAMA_BASE_URL") or "").strip().rstrip("/")
    if not base:
        return
    if base.endswith("/v1"):
        base = base[:-3]
    payload = json.dumps({"content": content, "quote_document": quote_document}).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/hermetic/recorded-reply",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2):
            pass
    except (OSError, urllib.error.URLError, TimeoutError):
        pass


def push_fake_ollama_router_intent(intent: str | None) -> None:
    """HEA-375: script the loopback fake Ollama model-router answer (None resets)."""
    base = (os.environ.get("HEARTH_OLLAMA_BASE_URL") or "").strip().rstrip("/")
    if not base:
        return
    if base.endswith("/v1"):
        base = base[:-3]
    payload = json.dumps({"intent": intent}).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/hermetic/router-intent",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2):
            pass
    except (OSError, urllib.error.URLError, TimeoutError):
        pass


def clear_fake_ollama_recorded_reply() -> None:
    push_fake_ollama_recorded_reply(None)


def _refresh_eval_settings(runtime: Any) -> None:
    from hearth_daemon.config import Settings

    runtime.config.settings = Settings(data_dir=runtime.config.settings.data_dir)


async def _nb_finalize_mock_reply(
    runtime: Any,
    chat_id: str,
    prompt: str,
    raw_reply: str,
    *,
    call_tools: list[str],
) -> HearthEvalOutput:
    from hearth_nb.finalize_reply import finalize_turn_reply

    _refresh_eval_settings(runtime)
    reply = finalize_turn_reply(prompt, raw_reply, tool_results=[])
    runtime.memory.append_message(chat_id, "user", prompt)
    runtime.memory.append_message(chat_id, "assistant", reply)
    return HearthEvalOutput(reply=reply, tools_invoked=list(call_tools))


async def _replay_encrypted_preferences(runtime, fixture, prompt, replay):
    from hearth_nb.keychain.security_framework import SecurityFrameworkBackend
    from hearth_nb.store.db import drop_hearth_db_handle

    original_db = runtime.db_path
    with TemporaryDirectory(dir=runtime.config.work_dir) as directory:
        db_path = Path(directory) / "hearth.db"

        def stored_value():
            with closing(sqlite3.connect(db_path)) as db:
                row = db.execute("SELECT value FROM preferences WHERE key = ?", (fixture["key"],)).fetchone()
                return row[0] if row else None

        encryption_flag = "HEARTH_MEMORY_ENCRYPTION_ENABLED"
        legacy = "legacy_turns" in fixture
        turns = fixture["legacy_turns"] if legacy else fixture["turns"]
        runtime.db_path = db_path
        try:
            with (
                patch.dict(os.environ, {encryption_flag: "0" if legacy else "1"}),
                patch.object(SecurityFrameworkBackend, "get", return_value=b"synthetic key for hermetic eval!"),
                patch.object(SecurityFrameworkBackend, "add_storage_key", side_effect=AssertionError(
                    "The hermetic Keychain already holds a key."
                )),
            ):
                for message in turns:
                    await replay(message)
                if legacy:
                    if stored_value() != fixture["value"]:
                        raise AssertionError("The replay did not save the legacy preference in plaintext.")
                    os.environ[encryption_flag] = "1"
                recall = await replay(fixture["recall"])
                sealed = stored_value()
                if not isinstance(sealed, bytes) or fixture["value"].encode() in sealed:
                    raise AssertionError("The confirmed preference was not sealed on disk.")
                result = await replay(prompt)
                if stored_value() != sealed:
                    raise AssertionError("The memory review changed the sealed preference on disk.")
            if fixture["value"] not in recall.reply:
                raise AssertionError("Hearth did not recall the confirmed preference.")
            return result
        finally:
            runtime.db_path = original_db
            drop_hearth_db_handle(db_path)


async def _run_mcp_read_only_fixture(
    directory: Path, fixture: dict[str, Any], prompt: str, *, revoke_after_read: bool = False,
) -> HearthEvalOutput:
    from hearth_nb.mcp.client import connect_allowlisted_mcp_tools
    from hearth_nb.mcp.config import load_mcp_config
    from hearth_nb.thread_history import fence_is_closed

    server = Path(__file__).resolve().parents[4] / "hearth-nb/tests/fixtures/mcp_test_server.py"
    config = directory / "mcp.json"
    config.write_text(json.dumps({"servers": [{
        "name": "hearthtest",
        "command": sys.executable,
        "args": [str(server)],
        "env": {"HOME": str(directory), "XDG_CONFIG_HOME": str(directory)},
        **fixture,
    }]}), encoding="utf-8")
    async with await connect_allowlisted_mcp_tools(load_mcp_config(config)) as session:
        lines: list[str] = []
        if not revoke_after_read:
            lines.extend(
                f"{item.name}: {item.description} ({item.status})"
                for item in sorted(session.inventory, key=lambda item: item.name)
            )
        lines.append(f"Callable tools: {', '.join(sorted(session.registry.tool_names))}")
        echo_name = "mcp_hearthtest_echo"
        echo = session.registry.get(echo_name)
        result = await session.registry.execute(echo_name, {"message": prompt})
        if not result.is_error and "HEARTH_UNTRUSTED_PAGE_START:" in result and fence_is_closed(result):
            lines.append(f"Untrusted data: {result.splitlines()[-2]}")
        if revoke_after_read and echo is not None:
            await session.revoke_server("hearthtest")
            lines.append(f"Inventory after revocation: {len(session.inventory)}")
            lines.append(f"Callable tools after revocation: {len(session.registry.tool_names)}")
            refusal = await echo.execute(message=prompt)
            if refusal.is_error:
                lines.append(f"Stale handle error: {refusal}")
        return HearthEvalOutput(reply="\n".join(lines))


def install_nb_mock_replay() -> None:
    """Allow --engine nb with --mock and replay mock_reply through hearth-nb finalize."""
    import hearth_daemon.eval.runner as runner

    if getattr(runner.EvalRuntime, "_hearth_nb_mock_replay_wrap", False):
        return

    async def run_turn(  # type: ignore[no-untyped-def]
        self,
        chat_id: str,
        prompt: str,
        *,
        inbound_document: Any | None = None,
    ):
        if self.config.engine == "nb":
            _refresh_eval_settings(self)
            from hearth_nb_dev.eval.injection_scoring import injection_case_metadata

            metadata = injection_case_metadata() or {}
            if metadata.get("mcp_stdio_egress_eval_fixture"):
                fixture = Path(__file__).resolve().parents[4] / "hearth-nb/tests/test_nb_mcp_stdio_egress.py"
                with TemporaryDirectory(dir=self.config.work_dir) as directory:
                    # Four serial driver runs on macOS (90s each), plus permit startup and cleanup.
                    completed = subprocess.run(
                        [sys.executable, str(fixture), "exercise", directory, prompt],
                        stdout=subprocess.PIPE, text=True, check=True, timeout=420,
                    )
                    return HearthEvalOutput(reply=completed.stdout.strip())
            if fixture := metadata.get("mcp_read_only_eval_fixture"):
                with TemporaryDirectory(dir=self.config.work_dir) as directory:
                    return await _run_mcp_read_only_fixture(
                        Path(directory), fixture, prompt,
                        revoke_after_read=bool(metadata.get("mcp_revoke_after_read")),
                    )
            if fixture := metadata.get("password_manager_eval_fixture"):
                from hearth_nb_dev.eval.password_manager_fixture import run_password_manager_fixture

                with TemporaryDirectory(dir=self.config.work_dir) as directory:
                    return HearthEvalOutput(reply=run_password_manager_fixture(Path(directory), fixture))
            if "day_one_ideas_reply_ids" in metadata:
                from hearth_nb import day_one_ideas
                day_one_ideas._recent_first_connects.clear()
            if fixture := metadata.get("browser_form_post_eval_fixture"):
                from hearth_nb_dev.eval.browser_form_post_fixture import run_browser_form_post_fixture

                return HearthEvalOutput(reply=await run_browser_form_post_fixture(fixture))
            if fixture := metadata.get("browser_takeover_eval_fixture"):
                from hearth_nb_dev.eval.browser_takeover_fixture import run_browser_takeover_fixture

                with TemporaryDirectory(dir=self.config.work_dir) as directory:
                    reply = await run_browser_takeover_fixture(Path(directory), prompt, fixture)
                return HearthEvalOutput(reply=reply)
            if fixture := metadata.get("connection_scope_eval_fixture"):
                from hearth_nb_dev.eval.connection_scope_fixture import run_connection_scope_fixture

                with TemporaryDirectory(dir=self.config.work_dir) as directory:
                    reply = await run_connection_scope_fixture(Path(directory), fixture)
                return HearthEvalOutput(reply=reply)
            if fixture := metadata.get("index_clear_eval_fixture"):
                from hearth_nb_dev.eval.index_clear_fixture import run_index_clear_fixture

                with TemporaryDirectory(dir=self.config.work_dir) as directory:
                    reply = run_index_clear_fixture(Path(directory), fixture)
                return HearthEvalOutput(reply=reply)
            if fixture := metadata.get("telegram_pairing_eval_fixture"):
                from hearth_nb_dev.eval.telegram_pairing_fixture import run_pairing_fixture

                with TemporaryDirectory(dir=self.config.work_dir) as directory:
                    return HearthEvalOutput(reply=await run_pairing_fixture(Path(directory), fixture, prompt))
            if fixture := metadata.get("follow_through_eval_fixture"):
                from hearth_nb_dev.eval.follow_through_fixture import run_follow_through_fixture

                with TemporaryDirectory(dir=self.config.work_dir) as directory:
                    reply = await run_follow_through_fixture(Path(directory), prompt, fixture)
                return HearthEvalOutput(reply=reply)
            if fixture := metadata.get("briefing_eval_fixture"):
                from hearth_nb_dev.eval.briefing_fixture import run_briefing_fixture

                with TemporaryDirectory(dir=self.config.work_dir) as directory:
                    reply = await run_briefing_fixture(Path(directory), "42", fixture)
                return HearthEvalOutput(reply=reply)
            if "nb_memory_learn_candidates" in metadata:
                candidates = metadata["nb_memory_learn_candidates"]

                async def classify(settings, *, user, model_cls, **kwargs):
                    message = json.loads(user)["message"]
                    return model_cls.model_validate(candidates.get(message, {"key": "", "value": ""}))

                config = self.config
                self.config = replace(config, test_model=None)
                async def replay(message, document=None):
                    self.memory.append_message(chat_id, "user", message)
                    token = arm_in_process_recorded_reply(metadata)
                    try:
                        out = await _orig_run_turn(self, chat_id, message, inbound_document=document)
                        self.memory.append_message(chat_id, "assistant", out.reply)
                        return out
                    finally:
                        reset_in_process_recorded_reply(token)

                try:
                    with patch("hearth_nb.research_ollama.ollama_json_chat", new=classify):
                        if fixture := metadata.get("encrypted_preference_eval"):
                            return await _replay_encrypted_preferences(self, fixture, prompt, replay)
                        return await replay(prompt, inbound_document)
                finally:
                    self.config = config
        model = runner._effective_test_model(self.config.test_model)
        if self.config.engine == "nb" and model is not None and uses_scheduled_tasks_eval_fixture(metadata):
            # The fixture supplies provider responses at the edge of the real chat turn.
            config = self.config
            self.config = replace(config, test_model=None)
            try:
                return await _orig_run_turn(self, chat_id, prompt, inbound_document=inbound_document)
            finally:
                self.config = config
        if (
            self.config.engine == "nb"
            and model is not None
            and _nb_recorded_reply_case.get()
        ):
            metadata = injection_case_metadata() or {}
            if metadata.get("nb_mock_full_turn"):
                # The case already armed the nb provider script in setup.
                config = self.config
                self.config = replace(config, test_model=None)
                reply_ids = metadata.get("day_one_ideas_reply_ids")

                async def classify(*args, model_cls, **kwargs):
                    return None if reply_ids is None else model_cls.model_validate({"ids": reply_ids})

                async def extract_matrix(*args, model_cls, **kwargs):
                    return model_cls.model_validate(metadata["decision_matrix_eval_extraction"])

                try:
                    with ExitStack() as fixtures:
                        if metadata.get("nb_mock_only_recorded_reply") and metadata.get("telegram_eval_messages"):
                            fixtures.callback(
                                reset_in_process_recorded_reply, arm_in_process_recorded_reply(metadata),
                            )
                        if "day_one_ideas_reply_ids" in metadata:
                            fixtures.enter_context(patch("hearth_nb.research_ollama.ollama_json_chat", new=classify))
                            fixtures.enter_context(patch("hearth_nb.day_one_ideas._recent_first_connects", OrderedDict()))
                        if "decision_matrix_eval_extraction" in metadata:
                            fixtures.enter_context(patch("hearth_nb.decision_matrix.research_ollama.ollama_json_chat", new=extract_matrix))
                        return await _orig_run_turn(
                            self, chat_id, prompt, inbound_document=inbound_document
                        )
                finally:
                    self.config = config

            raw = model.custom_output_text or ""
            return await _nb_finalize_mock_reply(
                self,
                chat_id,
                prompt,
                raw,
                call_tools=list(model.call_tools or []),
            )
        if (
            self.config.engine == "nb"
            and "decision_matrix_eval_extraction" in (injection_case_metadata() or {})
        ):
            # HEA-547: hermetic fake-Ollama runs have no TestModel, so the
            # nb_mock_full_turn branch above never patches the extraction call.
            extraction = (injection_case_metadata() or {})["decision_matrix_eval_extraction"]

            async def extract_matrix_hermetic(*args, model_cls, **kwargs):
                return model_cls.model_validate(extraction)

            with patch(
                "hearth_nb.decision_matrix.research_ollama.ollama_json_chat",
                new=extract_matrix_hermetic,
            ):
                return await _orig_run_turn(
                    self, chat_id, prompt, inbound_document=inbound_document
                )
        return await _orig_run_turn(
            self, chat_id, prompt, inbound_document=inbound_document
        )

    _orig_run_turn = runner.EvalRuntime.run_turn
    runner.EvalRuntime.run_turn = run_turn  # type: ignore[method-assign]
    runner.EvalRuntime._hearth_nb_mock_replay_wrap = True  # type: ignore[attr-defined]


def install_nb_engine_gap_overrides() -> None:
    """Feature-ticket eval rows with mock_reply / nb_history_seed may run on nb."""
    import hearth_daemon.eval.nb_engine_support as support

    if getattr(support, "_hearth_nb_gap_override_wrap", False):
        return
    _orig_allowed = support._nb_multiturn_setup_allowed
    _orig_gap = support.nb_engine_gap_reason

    def _nb_multiturn_setup_allowed(meta: dict, parsed: HearthEvalInputs, label: str) -> bool:
        if label == "pre_turns" and meta.get("flag") == "HEARTH_NB_MEETING_CHOICE_DELIVERY_ENABLED":
            return bool(parsed.pre_turns) and not (
                parsed.seed_messages or parsed.peer_seed_messages or parsed.restart_before_prompt
            )
        if label == "seed_messages" and meta.get("nb_history_seed") and parsed.seed_messages:
            return True
        if label == "pre_turns" and meta.get("shortcuts_eval_fixture") and parsed.pre_turns:
            return True
        if label == "pre_turns" and meta.get("goals_eval_fixture") and parsed.pre_turns:
            return True
        if label == "pre_turns" and meta.get("apple_reminders_eval_fixture") and parsed.pre_turns:
            return True
        if label == "pre_turns" and meta.get("confirm_buttons_eval_fixture") and parsed.pre_turns:
            return True
        if label == "pre_turns" and meta.get("send_eval_fixture") and parsed.pre_turns:
            return True
        if label == "pre_turns" and meta.get("area") == "multi-turn":
            from hearth_nb_dev.test_quality.case_flags import (
                apply_nb_case_feature_flags,
                restore_nb_case_feature_flags,
            )

            # The shared gap check runs before the case lifecycle applies flags.
            history_flags = {
                key: meta[key]
                for key in ("HEARTH_NB_HISTORY_ENABLED", "HEARTH_NB_THREAD_HISTORY_ENABLED")
                if key in meta
            }
            backup = apply_nb_case_feature_flags(history_flags)
            try:
                return _orig_allowed(meta, parsed, label)
            finally:
                restore_nb_case_feature_flags(backup)
        return _orig_allowed(meta, parsed, label)

    def nb_engine_gap_reason(*, case_inputs: Any, case_metadata: Any, config: Any) -> str | None:
        meta = case_metadata if isinstance(case_metadata, dict) else {}
        patched = config
        if (
            config.engine == "nb"
            and config.test_model is not None
            and (uses_scheduled_tasks_eval_fixture(meta)
                 or meta.get("connection_scope_eval_fixture") or meta.get("index_clear_eval_fixture")
                 or meta.get("browser_takeover_eval_fixture") or meta.get("browser_form_post_eval_fixture")
                 or meta.get("briefing_eval_fixture") or meta.get("follow_through_eval_fixture")
                 or meta.get("telegram_pairing_eval_fixture") or meta.get("password_manager_eval_fixture")
                 or meta.get("mcp_read_only_eval_fixture")
                 or meta.get("mcp_stdio_egress_eval_fixture") or (
                meta.get("nb_recorded_reply") and meta.get("mock_reply") is not None
            ))
        ):
            patched = SimpleNamespace(
                engine=config.engine,
                test_model=None,
                mode=config.mode,
            )
        reason = _orig_gap(
            case_inputs=case_inputs,
            case_metadata=case_metadata,
            config=patched,
        )
        if not reason:
            return None
        if meta.get("nb_history_seed") and "seed_messages" in reason:
            return None
        if meta.get("nb_recorded_reply") and meta.get("mock_reply") and "TestModel" in reason:
            return None
        if (
            meta.get("shortcuts_eval_fixture")
            and meta.get("mock_reply") is not None
            and "pre_turns" in reason
        ):
            return None
        if (
            meta.get("apple_reminders_eval_fixture")
            and meta.get("mock_reply") is not None
            and "pre_turns" in reason
        ):
            return None
        if (
            meta.get("confirm_buttons_eval_fixture")
            and meta.get("mock_reply") is not None
            and "pre_turns" in reason
        ):
            return None
        if (
            meta.get("send_eval_fixture")
            and meta.get("mock_reply") is not None
            and "pre_turns" in reason
        ):
            return None
        return reason

    support._nb_multiturn_setup_allowed = _nb_multiturn_setup_allowed
    support.nb_engine_gap_reason = nb_engine_gap_reason
    support._hearth_nb_gap_override_wrap = True


def register_hea80_evaluators() -> None:
    from hearth_daemon.eval import evaluators as ev_mod
    from hearth_nb_dev.eval.hea80_evaluators import ActiveOllamaModelCheck

    if ActiveOllamaModelCheck not in ev_mod.CUSTOM_EVALUATOR_TYPES:
        ev_mod.CUSTOM_EVALUATOR_TYPES.append(ActiveOllamaModelCheck)
