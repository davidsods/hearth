"""Live Telegram round-trip harness (HEA-94).

A dedicated Telegram *user* (Telethon, MIT) sends scripted messages to the Hearth
bot, waits for each reply, and grades it against a YAML case: regex, max latency,
and the tool recorded in the local HEA-77 trace. Designed so a future Mac eval
queue (HEA-84) can run one job by invoking this CLI.

Exit codes (stdout always includes ``REPORT: <path>`` when a report path is known):

* ``0`` every case met ``--min-pass-rate`` (default 0.95)
* ``1`` one or more cases missed the pass rate (report still written)
* ``2`` usage error (bad arguments or case file)
* ``3`` no saved user session — instructions on stderr, no interactive prompt
* ``4`` Telethon missing, or the client could not connect

The one-time ``login`` command is the only path that talks to Telethon's
interactive prompts. ``run`` never asks for a phone, a code, or a token, and
never prints a session, api_hash, or bot token.

This module does not run the eval baseline writer.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Sequence

from hearth_nb_dev.roundtrip_tool_names import known_roundtrip_tool_names
from hearth_nb_dev.test_bot_allowlist import assert_allowed_roundtrip_bot, assert_allowed_test_bot_id  # every hearth-nb test bot; hearth_daemon is frozen at three
from hearth_daemon.roundtrip_daemon import (
    ALLOWED_TEST_BOT_USERNAME,
    TARGET_OLD,
    default_traces_db_for_target,
    normalize_bot_username,
    normalize_target,
    prepare_roundtrip_target,
)
from hearth_daemon.secret_redaction import redact_secrets

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_NO_SESSION = 3
EXIT_TRANSPORT = 4
NEEDS_WHISPER = "needs_whisper"

KEYCHAIN_SERVICE = "hearth.telegram-roundtrip"
JOB_TYPE = "telegram-roundtrip"
REPORT_SCHEMA = 2

_BOT_TOKEN = re.compile(r"\b\d{8,}:[A-Za-z0-9_-]{20,}\b")
_CASE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Subset of the words the approval gate reads as "no" (hearth_nb.approvals.NO_PATTERNS).
_DENY_WORD = re.compile(r"^(n|no|nope|cancel|deny|stop)[.!]?$", re.I)
# Whole replies that only a deny branch writes (hearth_nb.approvals.handle_user_reply,
# approval_outcome_reply, action_verify.msg_send_denied). A "no" that wrongly runs the
# tool writes no turn trace and clears the row, so the reply is the evidence.
_DENY_REPLY = (
    r"OK, I didn't (?:send it|set that reminder|do that) since you said no\."
    r"|Cancelled\. I did (?:\*\*)?not(?:\*\*)? run: .+"
    r"|You denied approval for {action} — nothing was sent\."
)
_DOCUMENT_REPLY_GRADERS = ("save_preference", "non_document_math")

# Spans Hearth records for a tool that ran in code, not only as an OTel tool span.
_TOOL_SPAN_NAMES: dict[str, frozenset[str]] = {
    "search_web": frozenset({"hearth.web_presearch"}),
    "research_web_page": frozenset({"hearth.url_prefetch", "hearth.url_fetch"}),
}

SETUP_INSTRUCTIONS = """
No Telegram test-user session on this Mac.

One-time setup (a person does this on the Mac; this script cannot log in for you):

1. Create a dedicated Telegram user for round trips. Do not use the Hearth bot account.

2. Open https://my.telegram.org, create an application, and keep api_id and api_hash
   on this Mac only. Store them in the login keychain (the angle-bracket values are
   placeholders, not secrets to copy):

     security add-generic-password -U -A -s hearth.telegram-roundtrip -a api_id -w '<api_id>'
     security add-generic-password -U -A -s hearth.telegram-roundtrip -a api_hash -w '<api_hash>'

   Or write ~/.hearth/telegram-roundtrip-api.json with mode 0600, outside the repo,
   containing api_id and api_hash. That file is gitignored if it is ever created
   inside a checkout; do not put it in the repo anyway.

3. Log in once. Telethon asks for the phone number and the login code in this terminal:

     python scripts/telegram_roundtrip.py login

   The session is saved to ~/.hearth/telegram-roundtrip.session (mode 0600) and, when
   the macOS keychain tool is available, to service hearth.telegram-roundtrip account
   session. The session value is not printed.

4. Tell the harness the Hearth bot's @username (never the bot token). Set
   HEARTH_ROUNDTRIP_BOT in the Mac shell profile, or pass --bot on the command.

5. From the hearth checkout, with the optional extra installed
   (pip install 'hearth-daemon[roundtrip]'):

     make roundtrip CASES=smoke

That runs evals/roundtrip/smoke.yaml (at least 10 cases, 5 repeats each) against the
live bot and writes ~/.hearth/roundtrip-report.json. Stdout has a pass-rate table and
a REPORT: line. Exit 0 means every case met the 95% pass rate.

Do not commit the session, the api file, or a bot token. Do not paste them into
Linear, CI logs, or a pull request.
""".strip()


class RoundtripUsage(Exception):
    """Bad arguments or an unreadable case file. Maps to exit 2."""


class SessionNotAuthorized(Exception):
    """A saved session exists but Telegram does not consider it logged in."""


class TelethonMissing(Exception):
    """The optional Telethon extra is not installed."""


class ReplyTimeout(Exception):
    def __init__(
        self, timeout_s: float, *, last_bot_message_id: int | None = None
    ) -> None:
        self.timeout_s = timeout_s
        self.last_bot_message_id = last_bot_message_id
        super().__init__(f"no reply within {timeout_s:g}s")


@dataclass(frozen=True)
class Credentials:
    api_id: int
    api_hash: str
    session: str | None = None

    def secrets(self) -> list[str]:
        values = [self.api_hash]
        if self.session:
            values.append(self.session)
        return [v for v in values if v and len(v) >= 4]


@dataclass(frozen=True)
class RoundtripCase:
    name: str
    message: str
    expect_regex: str | None
    max_latency_s: float
    required_tool: str | None = None
    expect_no_tools: bool = False
    require_trace: bool = False
    document_path: Path | None = None
    voice_path: Path | None = None
    caption: str | None = None
    timeout_s: float | None = None
    # Observed mode: watch every bot message for the turn, including ones the bot later deletes
    # (a progress status line), and reply ``SEEN n=<kept> status=<deleted> :: <texts>``.
    observe: bool = False
    settle_s: float = 8.0
    # Approval-deny case: the gated action that ``message`` (a "no") must refuse,
    # after ``setup_message`` has made the bot ask for approval.
    expect_deny: str | None = None
    setup_message: str | None = None
    reply_grader: str | None = None
    # The case explicitly expects an outbound send (its trace row is redacted, #281).
    expect_send: bool = False
    earlier_document_case: RoundtripCase | None = None
    # HEA-275: substring the model recorded on the turn's HEA-77 trace must contain
    # (case-insensitive), e.g. `nanbeige` for the HEA-46 default model.
    expect_trace_model: str | None = None

    @property
    def needs_trace(self) -> bool:
        if self.expect_deny:  # a deny runs no turn, so there is no trace row
            return False
        return bool(
            self.require_trace or self.required_tool or self.expect_no_tools
            or self.reply_grader == "save_preference"
            or self.expect_trace_model
        )

    @property
    def trace_message(self) -> str:
        """User text stored in HEA-77 traces for this turn."""
        if self.caption and self.caption.strip():
            return self.caption.strip()
        return self.message.strip()

    @property
    def reply_timeout_s(self) -> float:
        return float(self.timeout_s if self.timeout_s is not None else self.max_latency_s)

    @property
    def sends_document(self) -> bool:
        return self.document_path is not None

    @property
    def sends_voice(self) -> bool:
        return self.voice_path is not None


@dataclass(frozen=True)
class RoundtripSuite:
    name: str
    path: Path
    cases: list[RoundtripCase]
    bot: str | None = None
    repeats: int | None = None

    @property
    def sends_voice(self) -> bool:
        return any(case.sends_voice for case in self.cases)


@dataclass(frozen=True)
class InboundReply:
    text: str
    latency_s: float
    sent_at: float


@dataclass
class AttemptResult:
    repeat: int
    ok: bool
    latency_s: float | None
    failures: list[str]
    trace_id: str | None
    reply_excerpt: str
    model: str | None = None
    first_token_s: float | None = None
    model_time_s: float | None = None
    overhead_s: float | None = None
    last_bot_message_id: int | None = None


@dataclass
class CaseResult:
    name: str
    repeats: int
    attempts: list[AttemptResult] = field(default_factory=list)
    required_tool: str | None = None
    max_latency_s: float = 0.0

    @property
    def passes(self) -> int:
        return sum(1 for attempt in self.attempts if attempt.ok)

    @property
    def pass_rate(self) -> float:
        if self.repeats <= 0:
            return 0.0
        return self.passes / self.repeats

    @property
    def flaky(self) -> bool:
        return len({attempt.ok for attempt in self.attempts}) > 1

    def meets(self, min_rate: float) -> bool:
        return self.pass_rate + 1e-12 >= min_rate


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_state_dir() -> Path:
    return Path.home() / ".hearth"


def default_report_path() -> Path:
    return default_state_dir() / "roundtrip-report.json"


def default_traces_db(*, target: str | None = None) -> Path:
    env = os.environ.get("HEARTH_DATA_DIR", "").strip()
    if env:
        return Path(env).expanduser() / "traces.db"
    if target:
        return default_traces_db_for_target(target)
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Hearth/data/traces.db"
    return default_state_dir() / "traces.db"


def _inside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(repo_root().resolve())
    except ValueError:
        return False
    return True


def public_text(text: str, secrets: Sequence[str] = ()) -> str:
    """One plain line safe to print: no traceback, no session, no bot token."""
    cleaned = text or ""
    for secret in secrets:
        if secret and len(secret) >= 4 and secret in cleaned:
            cleaned = cleaned.replace(secret, "<REDACTED>")
    cleaned = redact_secrets(cleaned)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return "something went wrong"
    if any(line.startswith("Traceback") for line in lines):
        for line in reversed(lines):
            if line.startswith(("Traceback", "File ", "^", "During handling")):
                continue
            return line[:240]
    return lines[0][:240]


def _scrub_obj(value: Any, secrets: Sequence[str]) -> Any:
    if isinstance(value, str):
        out = value
        for secret in secrets:
            if secret and len(secret) >= 4 and secret in out:
                out = out.replace(secret, "<REDACTED>")
        return redact_secrets(out)
    if isinstance(value, list):
        return [_scrub_obj(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: _scrub_obj(item, secrets) for key, item in value.items()}
    return value


def _write_private(path: Path, data: bytes) -> None:
    if _inside_repo(path):
        raise RoundtripUsage(f"Refusing to write {path} inside the repo.")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _read_private(path: Path) -> str | None:
    if not path.is_file():
        return None
    if _inside_repo(path):
        raise RoundtripUsage(f"Refusing to read {path} inside the repo.")
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise RoundtripUsage(
            f"{path} is readable by other users (mode {mode:o}). "
            f"Run chmod 600 on that file, then try again. The file contents were not printed."
        )
    return path.read_text(encoding="utf-8")


def _looks_like_bot_token(value: str) -> bool:
    return bool(_BOT_TOKEN.search(value or ""))


# --------------------------------------------------------------------------- cases


def resolve_cases_path(token: str) -> Path:
    raw = (token or "").strip()
    if not raw:
        raise RoundtripUsage("Pass --cases smoke or a path to a YAML file.")
    direct = Path(raw)
    if direct.is_file():
        return direct
    named = repo_root() / "evals" / "roundtrip" / f"{raw}.yaml"
    if named.is_file():
        return named
    raise RoundtripUsage(
        f"No round-trip cases for {raw!r}. Looked for a file and for {named}."
    )


def load_suite(path: Path) -> RoundtripSuite:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML ships with the daemon
        raise RoundtripUsage("PyYAML is required to load round-trip cases.") from exc
    if not path.is_file():
        raise RoundtripUsage(f"Case file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RoundtripUsage(f"Could not read {path.name}: {public_text(str(exc))}") from exc
    if not isinstance(data, dict):
        raise RoundtripUsage(f"{path.name} must be a mapping with a cases list.")
    raw_cases = data.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise RoundtripUsage(f"{path.name} needs a non-empty cases list.")
    cases: dict[str, RoundtripCase] = {}
    for index, raw in enumerate(raw_cases, start=1):
        case = _parse_case(raw, index=index, earlier_cases=cases)
        cases[case.name] = case
    bot = data.get("bot")
    if bot is not None and not isinstance(bot, str):
        raise RoundtripUsage(f"{path.name} bot must be a string @username when set.")
    suite_repeats: int | None = None
    if "repeats" in data and data["repeats"] is not None:
        try:
            suite_repeats = int(data["repeats"])
        except (TypeError, ValueError) as exc:
            raise RoundtripUsage(f"{path.name} repeats must be an integer.") from exc
        if suite_repeats < 1:
            raise RoundtripUsage(f"{path.name} repeats must be at least 1.")
    return RoundtripSuite(
        name=str(data.get("name") or path.stem),
        path=path,
        cases=list(cases.values()),
        bot=bot.strip() if isinstance(bot, str) and bot.strip() else None,
        repeats=suite_repeats,
    )


def _parse_case(
    raw: Any, *, index: int, earlier_cases: dict[str, RoundtripCase]
) -> RoundtripCase:
    if not isinstance(raw, dict):
        raise RoundtripUsage(f"Case {index} must be a mapping.")
    name = str(raw.get("name") or "").strip()
    if not _CASE_NAME.match(name):
        raise RoundtripUsage(f"Case {index} needs a short name (letters, numbers, ., _, -).")
    if name in earlier_cases:
        raise RoundtripUsage(f"Duplicate case name {name!r}.")
    reply_grader = raw.get("reply_grader")
    if reply_grader is not None and reply_grader not in _DOCUMENT_REPLY_GRADERS:
        raise RoundtripUsage(f"Case {name} has an unknown reply_grader.")
    earlier_document_case = None
    earlier_name = raw.get("earlier_document_case")
    if reply_grader == "non_document_math":
        if isinstance(earlier_name, str):
            earlier_document_case = earlier_cases.get(earlier_name)
        if earlier_document_case is None or not earlier_document_case.sends_document:
            raise RoundtripUsage(f"Case {name} must reference an earlier case that sends a document.")
    elif earlier_name is not None:
        raise RoundtripUsage(f"Case {name} earlier_document_case requires non_document_math grading.")
    document_raw = raw.get("document")
    document_path: Path | None = None
    if document_raw is not None:
        if not isinstance(document_raw, str) or not document_raw.strip():
            raise RoundtripUsage(f"Case {name} document must be a path string.")
        document_path = Path(document_raw.strip())
        if not document_path.is_absolute():
            document_path = repo_root() / document_path
    voice_raw = raw.get("voice")
    voice_path: Path | None = None
    if voice_raw is not None:
        if not isinstance(voice_raw, str) or not voice_raw.strip():
            raise RoundtripUsage(f"Case {name} voice must be a path string.")
        voice_path = Path(voice_raw.strip())
        if not voice_path.is_absolute():
            voice_path = repo_root() / voice_path
    if document_path is not None and voice_path is not None:
        raise RoundtripUsage(f"Case {name} cannot send both a document and a voice note.")
    caption_raw = raw.get("caption")
    caption: str | None = None
    if caption_raw is not None:
        if not isinstance(caption_raw, str):
            raise RoundtripUsage(f"Case {name} caption must be a string.")
        caption = caption_raw.strip() or None
    message = raw.get("message")
    if document_path is None and voice_path is None:
        if not isinstance(message, str) or not message.strip():
            raise RoundtripUsage(f"Case {name} needs a message, document, or voice fixture.")
        message = message.strip()
    elif voice_path is not None:
        if not voice_path.is_file():
            raise RoundtripUsage(
                f"Case {name} voice fixture not found: {voice_path} "
                "(paths are relative to the repo root)."
            )
        message = str(message or "").strip()
        if caption:
            raise RoundtripUsage(f"Case {name} cannot use caption with a voice fixture.")
    else:
        if not document_path.is_file():
            raise RoundtripUsage(
                f"Case {name} document not found: {document_path} (paths are relative to the repo root)."
            )
        message = str(message or "").strip()
        if not message and not caption:
            raise RoundtripUsage(
                f"Case {name} needs a caption (and optional message) when sending a document."
            )
    timeout_s: float | None = None
    if raw.get("timeout_s") is not None:
        try:
            timeout_s = float(raw.get("timeout_s"))
        except (TypeError, ValueError) as exc:
            raise RoundtripUsage(f"Case {name} timeout_s must be numeric.") from exc
        if timeout_s <= 0:
            raise RoundtripUsage(f"Case {name} timeout_s must be positive.")
    pattern = raw.get("expect_regex")
    if pattern is not None or reply_grader is None:
        if not isinstance(pattern, str) or not pattern:
            raise RoundtripUsage(f"Case {name} needs expect_regex.")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise RoundtripUsage(f"Case {name} has an invalid expect_regex: {exc}") from exc
    try:
        latency = float(raw.get("max_latency_s"))
    except (TypeError, ValueError) as exc:
        raise RoundtripUsage(f"Case {name} needs numeric max_latency_s.") from exc
    if latency <= 0:
        raise RoundtripUsage(f"Case {name} max_latency_s must be positive.")
    tool = raw.get("required_tool")
    if tool is not None:
        if not isinstance(tool, str) or not tool.strip():
            raise RoundtripUsage(f"Case {name} required_tool must be a tool name.")
        tool = tool.strip()
        if tool not in known_roundtrip_tool_names():
            raise RoundtripUsage(
                f"Case {name} required_tool {tool!r} is not a known tool name."
            )
    expect_no_tools = bool(raw.get("expect_no_tools") or False)
    if tool and expect_no_tools:
        raise RoundtripUsage(f"Case {name} cannot both require a tool and expect no tools.")
    require_trace = bool(raw.get("require_trace") or False)
    expect_send = raw.get("expect_send", False)
    if not isinstance(expect_send, bool):
        raise RoundtripUsage(f"Case {name} expect_send must be a boolean.")
    expect_trace_model: str | None = None
    if raw.get("expect_trace_model") is not None:
        value = raw.get("expect_trace_model")
        if not isinstance(value, str) or not value.strip():
            raise RoundtripUsage(f"Case {name} expect_trace_model must be a non-empty string.")
        expect_trace_model = value.strip()
    expect_deny = str(raw.get("expect_deny") or "").strip() or None
    if expect_deny is not None and expect_deny not in known_roundtrip_tool_names():
        raise RoundtripUsage(
            f"Case {name} expect_deny {expect_deny!r} is not a known tool name."
        )
    setup_message = str(raw.get("setup_message") or "").strip() or None
    if expect_deny or setup_message:
        if not (expect_deny and setup_message):
            raise RoundtripUsage(f"Case {name} needs both expect_deny and setup_message.")
        if (
            tool
            or expect_no_tools
            or require_trace
            or expect_trace_model
            or document_path is not None
            or voice_path is not None
        ):
            raise RoundtripUsage(
                f"Case {name} expect_deny cannot be combined with trace checks, "
                "a document, or a voice fixture."
            )
        if caption or not _DENY_WORD.match(message):
            raise RoundtripUsage(f"Case {name} expect_deny needs a message such as 'no'.")
    observe = bool(raw.get("observe") or False)
    try:
        settle_s = float(raw.get("settle_s", 8.0))
    except (TypeError, ValueError) as exc:
        raise RoundtripUsage(f"Case {name} settle_s must be numeric.") from exc
    if settle_s < 0:
        raise RoundtripUsage(f"Case {name} settle_s must not be negative.")
    return RoundtripCase(
        observe=observe,
        settle_s=settle_s,
        name=name,
        message=message,
        expect_regex=pattern,
        max_latency_s=latency,
        required_tool=tool,
        expect_no_tools=expect_no_tools,
        require_trace=require_trace,
        expect_deny=expect_deny,
        setup_message=setup_message,
        document_path=document_path,
        voice_path=voice_path,
        caption=caption,
        timeout_s=timeout_s,
        reply_grader=reply_grader,
        expect_send=expect_send,
        earlier_document_case=earlier_document_case,
        expect_trace_model=expect_trace_model,
    )


# --------------------------------------------------------------------------- grading


def _span_names_tool(span: dict[str, Any], tool: str) -> bool:
    attrs = span.get("attrs") or {}
    attr_tool = str(attrs.get("tool") or "")
    name = str(span.get("name") or "")
    if attr_tool == tool or name == tool:
        return True
    if name == f"execute_tool {tool}" or name.endswith(f" {tool}"):
        return True
    return name in _TOOL_SPAN_NAMES.get(tool, frozenset())


def _span_failure(span: dict[str, Any]) -> str | None:
    attrs = span.get("attrs") or {}
    result = str(attrs.get("result") or "")
    error = str(span.get("error") or "")
    status = str(span.get("status") or "")
    ok_flag = attrs.get("ok")
    if status == "error" or error:
        return public_text(error or "tool span status is error")
    if ok_flag is False or ok_flag == 0:
        if "TOOL_ERROR" in result:
            return public_text(result)
        return "trace marked the call ok=false"
    if "TOOL_ERROR" in result:
        return public_text(result)
    return None


def tool_problem(trace: dict[str, Any], tool: str) -> str | None:
    """None when ``tool`` ran and the trace does not record a failure.

    A broken tool (error span, ok=false, or TOOL_ERROR result) returns a single
    plain sentence and never a traceback.
    """
    invoked = [str(name) for name in (trace.get("tools_invoked") or [])]
    spans = [span for span in (trace.get("spans") or []) if isinstance(span, dict)]
    related = [span for span in spans if _span_names_tool(span, tool)]
    ran = tool in invoked or bool(related)
    if not ran:
        trace_id = str(trace.get("trace_id") or "")
        suffix = f" (trace {trace_id[:12]})" if trace_id else ""
        return f"required tool '{tool}' was not called{suffix}"
    for span in related:
        reason = _span_failure(span)
        if reason:
            return f"required tool '{tool}' failed: {reason}"
    return None


def unexpected_tools(trace: dict[str, Any]) -> str | None:
    invoked = [str(name) for name in (trace.get("tools_invoked") or []) if name]
    span_tools: list[str] = []
    for span in trace.get("spans") or []:
        if not isinstance(span, dict) or span.get("kind") != "tool":
            continue
        attrs = span.get("attrs") or {}
        name = str(attrs.get("tool") or span.get("name") or "").strip()
        if name:
            span_tools.append(name)
    names = invoked or span_tools
    if not names:
        return None
    shown = ", ".join(names)
    return f"expected no tools, but the trace shows {shown}"


@cache
def _document_roundtrip_graders() -> ModuleType:
    # The checkout CLI runs in the daemon venv, separate from the nb runtime.
    path = repo_root() / "hearth-nb-dev/src/hearth_nb_dev/test_quality/documents_roundtrip.py"
    spec = importlib.util.spec_from_file_location("_document_roundtrip_graders", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise RoundtripUsage("Document reply graders require the Hearth source checkout.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def traced_models(trace: dict[str, Any]) -> list[str]:
    """Model names recorded on a HEA-77 trace: the turn row, then model spans."""
    models: list[str] = []
    turn_model = str(trace.get("model") or "").strip()
    if turn_model:
        models.append(turn_model)
    for span in trace.get("spans") or []:
        if not isinstance(span, dict) or str(span.get("kind") or "") != "model":
            continue
        # Persisted spans keep the summarized model fields under attrs;
        # accept top-level keys too for traces that were flattened.
        attrs = span.get("attrs") if isinstance(span.get("attrs"), dict) else {}
        for key in ("model", "response_model"):
            value = str(attrs.get(key) or span.get(key) or "").strip()
            if value and value not in models:
                models.append(value)
    return models


def trace_model_problem(trace: dict[str, Any], expected: str) -> str | None:
    """None when every model recorded on the trace contains ``expected``."""
    models = traced_models(trace)
    if not models:
        return f"trace records no model, so it cannot show {expected!r}"
    wrong = [m for m in models if expected.casefold() not in m.casefold()]
    if wrong:
        return f"trace model {', '.join(wrong)} does not contain {expected!r}"
    return None


def grade_attempt(
    case: RoundtripCase,
    reply: str,
    latency_s: float,
    trace: dict[str, Any] | None,
    *,
    traces_path: Path | None = None,
    approval_outcome: str | None = None,
    send_happened: bool | None = None,
) -> list[str]:
    """Plain-language failures for one reply. Empty means the attempt passed."""
    failures: list[str] = []
    if trace is not None and trace.get("_unverified_correlation"):
        failures.append("unverified: trace has no exact turn correlation")
        trace = None
    elif case.needs_trace and trace is None:
        where = f" (looked in {traces_path})" if traces_path else ""
        failures.append(f"no HEA-77 trace for this turn{where}. Is HEARTH_TRACING on?")
    elif trace is not None:
        if case.required_tool:
            problem = tool_problem(trace, case.required_tool)
            if problem:
                failures.append(problem)
        if case.expect_no_tools:
            extra = unexpected_tools(trace)
            if extra:
                failures.append(extra)
        if case.expect_trace_model:
            problem = trace_model_problem(trace, case.expect_trace_model)
            if problem:
                failures.append(problem)
    if case.expect_deny:  # fail closed: anything not positively verified fails
        deny_reply = _DENY_REPLY.replace("{action}", re.escape(case.expect_deny))
        if not re.fullmatch(deny_reply, (reply or "").strip(), re.S):
            failures.append(f"reply is not the deny reply for {case.expect_deny}")
        if approval_outcome != "denied":
            failures.append(
                f"approval for {case.expect_deny} is not denied "
                f"(record: {approval_outcome or 'missing'})"
            )
        if send_happened is not False:
            failures.append(
                f"{case.expect_deny} ran after the deny"
                if send_happened
                else "could not check that nothing was sent"
            )
    if case.expect_regex is not None and not re.search(case.expect_regex, reply or ""):
        failures.append(f"reply did not match /{case.expect_regex}/")
    if case.reply_grader == "save_preference" and trace is not None:
        if traces_path is None:
            failures.append("cannot locate preferences.db without the traces database path")
        else:
            graders = _document_roundtrip_graders()
            ok, reason = graders.grade_save_preference_reply(
                reply,
                tools_invoked=trace.get("tools_invoked") or [],
                preferences_db=traces_path.parent / "nb" / "preferences.db",
                save_calls=graders.save_preference_calls_from_trace(trace),
            )
            if not ok:
                failures.append(reason)
    elif case.reply_grader == "non_document_math":
        earlier_case = case.earlier_document_case
        if earlier_case is None or earlier_case.document_path is None:
            failures.append("missing earlier document for math grading")
        else:
            graders = _document_roundtrip_graders()
            ok, reason = graders.grade_non_document_math_reply(
                reply,
                earlier_document_needle=earlier_case.expect_regex or "",
                earlier_document_text=graders.read_document_text(earlier_case.document_path),
            )
            if not ok:
                failures.append(reason)
    if latency_s > case.max_latency_s:
        failures.append(
            f"reply took {latency_s:.1f}s, over the {case.max_latency_s:g}s limit"
        )
    return [public_text(item) for item in failures]


def trace_model_timing(trace: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """Return (total model span seconds, first model span seconds) from a HEA-77 trace."""
    if not trace:
        return None, None
    spans = [span for span in (trace.get("spans") or []) if isinstance(span, dict)]
    model_spans = [span for span in spans if str(span.get("kind") or "") == "model"]
    if not model_spans:
        agent_spans = [
            span
            for span in spans
            if str(span.get("kind") or "") == "agent" or str(span.get("name") or "") == "agent run"
        ]
        if not agent_spans:
            return None, None
        total_ms = sum(float(span.get("duration_ms") or 0) for span in agent_spans)
        first_ms = float(min(agent_spans, key=lambda s: float(s.get("started_at") or 0)).get("duration_ms") or 0)
        return round(total_ms / 1000.0, 3), round(first_ms / 1000.0, 3)
    total_ms = sum(float(span.get("duration_ms") or 0) for span in model_spans)
    first_span = min(model_spans, key=lambda s: float(s.get("started_at") or 0))
    first_ms = float(first_span.get("duration_ms") or 0)
    return round(total_ms / 1000.0, 3), round(first_ms / 1000.0, 3)


def attempt_overhead_s(reply_latency_s: float, model_time_s: float | None) -> float | None:
    if model_time_s is None:
        return round(reply_latency_s, 3)
    return round(max(0.0, reply_latency_s - model_time_s), 3)


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(pct * (len(ordered) - 1)))))
    return round(ordered[index], 3)


def format_pass_rate_table(cases: Sequence[CaseResult], *, min_rate: float) -> str:
    headers = ("case", "passes", "rate", "result", "overhead", "detail")
    rows: list[tuple[str, str, str, str, str]] = []
    for case in cases:
        if case.meets(min_rate):
            result = "FLAKY" if case.flaky else "PASS"
        else:
            result = "FAIL"
        detail = ""
        for attempt in case.attempts:
            if attempt.failures:
                detail = " ".join(attempt.failures[0].split())
                if len(detail) > 120:
                    detail = detail[:117] + "..."
                break
        overhead_values = [a.overhead_s for a in case.attempts if a.overhead_s is not None]
        overhead_cell = f"{_percentile(overhead_values, 0.5):g}s" if overhead_values else ""
        rows.append(
            (
                case.name,
                f"{case.passes}/{case.repeats}",
                f"{case.pass_rate * 100:.0f}%",
                result,
                overhead_cell,
                detail,
            )
        )
    total_pass = sum(case.passes for case in cases)
    total = sum(case.repeats for case in cases)
    overall = (total_pass / total) if total else 0.0
    rows.append(("OVERALL", f"{total_pass}/{total}", f"{overall * 100:.0f}%", "", ""))
    widths = [len(cell) for cell in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def _fmt(row: Sequence[str]) -> str:
        return "  ".join(cell.ljust(widths[index]) for index, cell in enumerate(row)).rstrip()

    lines = [_fmt(headers), _fmt(tuple("-" * width for width in widths))]
    lines.extend(_fmt(row) for row in rows)
    return "\n".join(lines)


def _git_commit() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root()), "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    sha = (proc.stdout or "").strip()
    if proc.returncode == 0 and len(sha) == 40 and all(ch in "0123456789abcdef" for ch in sha):
        return sha
    return None


def build_report(
    *,
    suite: RoundtripSuite,
    case_results: Sequence[CaseResult],
    repeats: int,
    min_rate: float,
    bot: str,
    traces_path: Path | None,
    started_at: datetime,
    exit_code: int,
    target: str | None = None,
    error: str | None = None,
    secrets: Sequence[str] = (),
    warm: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # run_suite keeps its (results, exit_code) contract for rtpool. An empty
    # transport result for a voice suite means preflight stopped before grading.
    if error is None and exit_code == EXIT_TRANSPORT and not case_results and suite.sends_voice:
        error = NEEDS_WHISPER
    finished = datetime.now(timezone.utc)
    duration_s = max(0.0, (finished - started_at.astimezone(timezone.utc)).total_seconds())
    total_pass = sum(case.passes for case in case_results)
    total = sum(case.repeats for case in case_results)
    below = [case.name for case in case_results if not case.meets(min_rate)]
    first_token_values = [
        float(attempt.first_token_s)
        for case in case_results
        for attempt in case.attempts
        if attempt.first_token_s is not None
    ]
    overhead_values = [
        float(attempt.overhead_s)
        for case in case_results
        for attempt in case.attempts
        if attempt.overhead_s is not None
    ]
    model = next(
        (
            attempt.model
            for case in case_results
            for attempt in case.attempts
            if attempt.model
        ),
        None,
    )
    payload: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "job_type": JOB_TYPE,
        "target": target,
        "suite": suite.name,
        "cases_file": str(suite.path),
        "repeats": repeats,
        "min_pass_rate": min_rate,
        "bot": bot,
        "traces_db": str(traces_path) if traces_path else None,
        "git_commit": _git_commit(),
        "model": model,
        "started_at": started_at.astimezone(timezone.utc).isoformat(),
        "finished_at": finished.isoformat(),
        "duration_s": round(duration_s, 3),
        "passed": exit_code == EXIT_OK,
        "exit_code": exit_code,
        "error": error,
        "warm": warm,
        "timing": {
            "first_token_p50_s": _percentile(first_token_values, 0.5),
            "first_token_max_s": round(max(first_token_values), 3) if first_token_values else None,
            "overhead_p50_s": _percentile(overhead_values, 0.5),
            "overhead_max_s": round(max(overhead_values), 3) if overhead_values else None,
        },
        "summary": {
            "cases": len(case_results),
            "repeats": repeats,
            "attempts": total,
            "passed_attempts": total_pass,
            "pass_rate": (total_pass / total) if total else 0.0,
            "cases_below_threshold": below,
            "flaky_cases": [case.name for case in case_results if case.flaky],
        },
        "cases": [
            {
                "name": case.name,
                "passes": case.passes,
                "repeats": case.repeats,
                "pass_rate": case.pass_rate,
                "ok": case.meets(min_rate),
                "flaky": case.flaky,
                "required_tool": case.required_tool,
                "max_latency_s": case.max_latency_s,
                "attempts": [
                    {
                        "repeat": attempt.repeat,
                        "ok": attempt.ok,
                        "latency_s": attempt.latency_s,
                        "failures": list(attempt.failures),
                        "trace_id": attempt.trace_id,
                        "reply_excerpt": attempt.reply_excerpt,
                        "model": attempt.model,
                        "first_token_s": attempt.first_token_s,
                        "model_time_s": attempt.model_time_s,
                        "overhead_s": attempt.overhead_s,
                        "last_bot_message_id": attempt.last_bot_message_id,
                    }
                    for attempt in case.attempts
                ],
            }
            for case in case_results
        ],
        "exit_codes": {
            "0": "every case met min_pass_rate",
            "1": "graded failure",
            "2": "usage error",
            "3": "no Telegram user session",
            "4": "transport error or missing Whisper prerequisites",
        },
    }
    if error == NEEDS_WHISPER:
        payload.update(status="BLOCKED", reason=NEEDS_WHISPER)
    return _scrub_obj(payload, secrets)


def write_report(path: Path, payload: dict[str, Any]) -> None:
    _write_private(path, (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


# --------------------------------------------------------------------------- credentials


class Keychain:
    """macOS login keychain via the ``security`` CLI. Missing tool means unused.

    Passwords are never printed. ``set`` passes the secret as an argv element to
    ``security`` (not through a shell); the mode-0600 file is the copy that does
    not go through argv.
    """

    def __init__(self, runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None) -> None:
        self._runner = runner

    def enabled(self) -> bool:
        if os.environ.get("HEARTH_ROUNDTRIP_DISABLE_KEYCHAIN") == "1":
            return False
        if self._runner is not None:
            return True
        return shutil.which("security") is not None

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
        if not self.enabled():
            return None
        if self._runner is not None:
            return self._runner(args)
        try:
            return subprocess.run(
                ["security", *args],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    def get(self, account: str) -> str | None:
        proc = self._run(
            ["find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"]
        )
        if proc is None or proc.returncode != 0:
            return None
        value = (proc.stdout or "").strip()
        return value or None

    def set(self, account: str, secret: str) -> bool:
        # -A: later non-interactive reads do not pop a keychain dialog.
        proc = self._run(
            [
                "add-generic-password",
                "-U",
                "-A",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                account,
                "-w",
                secret,
            ]
        )
        return proc is not None and proc.returncode == 0


class FileCredentialStore:
    """Session and api_id/api_hash under ~/.hearth (or a test directory), mode 0600."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or default_state_dir()

    @property
    def session_path(self) -> Path:
        return self.root / "telegram-roundtrip.session"

    @property
    def api_path(self) -> Path:
        return self.root / "telegram-roundtrip-api.json"

    def load(self) -> Credentials | None:
        api_id, api_hash = self._read_api()
        session = self._read_session()
        if api_id is None or not api_hash:
            return None
        return Credentials(api_id=api_id, api_hash=api_hash, session=session)

    def save_session(self, session: str) -> None:
        cleaned = _validate_session(session)
        _write_private(self.session_path, (cleaned + "\n").encode("utf-8"))

    def _read_session(self) -> str | None:
        text = _read_private(self.session_path)
        if text is None:
            return None
        cleaned = text.strip()
        if not cleaned:
            return None
        return _validate_session(cleaned)

    def _read_api(self) -> tuple[int | None, str | None]:
        text = _read_private(self.api_path)
        if text is None:
            return None, None
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RoundtripUsage(
                f"{self.api_path} is not valid JSON. Replace it using the setup steps. "
                "The file contents were not printed."
            ) from exc
        if not isinstance(data, dict):
            raise RoundtripUsage(f"{self.api_path} must be a JSON object. Contents were not printed.")
        raw_id = data.get("api_id")
        raw_hash = data.get("api_hash")
        if raw_id is None or raw_hash is None:
            return None, None
        try:
            api_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise RoundtripUsage(
                "api_id in the api file is not an integer. The value was not printed."
            ) from exc
        api_hash = str(raw_hash).strip()
        if not api_hash or _looks_like_bot_token(api_hash):
            raise RoundtripUsage(
                "api_hash is missing or looks like a bot token. Store the api_hash from "
                "my.telegram.org, not the Hearth bot token. The value was not printed."
            )
        return api_id, api_hash


def _validate_session(session: str) -> str:
    cleaned = (session or "").strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise RoundtripUsage("Telethon did not return a single-line user session. Nothing was saved.")
    if _looks_like_bot_token(cleaned):
        raise RoundtripUsage(
            "That value looks like a bot token, not a Telethon user session. Nothing was saved."
        )
    return cleaned


class MergedCredentialStore:
    """Keychain values win when present; the mode-0600 files fill any gap."""

    def __init__(self, files: FileCredentialStore, keychain: Keychain | None = None) -> None:
        self.files = files
        self.keychain = keychain if keychain is not None else Keychain()

    def load(self) -> Credentials | None:
        file_creds = self.files.load()
        api_id_text = self.keychain.get("api_id")
        api_hash = self.keychain.get("api_hash")
        session = self.keychain.get("session")
        api_id = file_creds.api_id if file_creds else None
        if api_id_text:
            try:
                api_id = int(api_id_text.strip())
            except ValueError as exc:
                raise RoundtripUsage(
                    "Keychain api_id is not an integer. The value was not printed."
                ) from exc
        if not api_hash and file_creds:
            api_hash = file_creds.api_hash
        if not session and file_creds:
            session = file_creds.session
        if api_id is None or not api_hash:
            return None
        if _looks_like_bot_token(api_hash) or (session and _looks_like_bot_token(session)):
            raise RoundtripUsage(
                "A saved value looks like a bot token, not Telethon user credentials. "
                "Nothing was printed."
            )
        return Credentials(api_id=api_id, api_hash=api_hash, session=session or None)

    def save_session(self, session: str) -> bool:
        """Write the session file. Return whether the keychain update also succeeded."""
        self.files.save_session(session)
        cleaned = _validate_session(session)
        return self.keychain.set("session", cleaned)


# --------------------------------------------------------------------------- traces


# HEA-53 stores this placeholder instead of the user line for outbound send turns.
_SEND_PLACEHOLDER = "[send request redacted]"  # mirrors hearth_nb.send.privacy
_TRACE_REDACTION_PLACEHOLDER = re.compile(
    r"<(?:REDACTED(?:_EMAIL|_PHONE)?|CHAT_ID)>|\[REDACTED\]|\[send request redacted\]",
    re.IGNORECASE,
)


def _is_send_placeholder(turn: dict[str, Any]) -> bool:
    return (turn.get("user_message") or "").strip() == _SEND_PLACEHOLDER


def _lookup_redaction(
    message: str, *, nb: bool, secrets: Sequence[str], chat_id: str | None
) -> str:
    """Redact ``message`` the way the trace writer would, without registering secrets.

    Constructing ``hearth_nb.tracing.Redactor`` registers its secrets process-wide,
    which would make later lookups depend on earlier ones (HEA-265).
    """
    if nb:
        from hearth_nb import secret_redaction as patterns
    else:
        from hearth_daemon import secret_redaction as patterns

    text = message if isinstance(message, str) else str(message)
    for secret in sorted({s for s in (str(x).strip() for x in secrets) if len(s) >= 6}, key=len, reverse=True):
        text = text.replace(secret, "<REDACTED>")
    text = patterns.redact_secrets(text)
    digits = "".join(ch for ch in str(chat_id or "") if ch.isdigit())
    if len(digits) >= 5:
        text = text.replace(digits, "<CHAT_ID>")
    return text.strip()


def _pattern_only_redaction(text: str, *, nb: bool) -> str:
    """Pattern redaction only, ignoring process-wide registered exact secrets (HEA-265)."""
    if not nb:
        from hearth_daemon.secret_redaction import redact_secrets

        return redact_secrets(text).strip()
    from hearth_nb import secret_redaction as p

    redacted = text
    for pattern, repl in (
        (p._TELEGRAM_BOT_URL, r"\1bot\2:[REDACTED]"),
        (p._TELEGRAM_BOT_PATH, r"/bot\1:[REDACTED]"),
        (p._BOTFATHER_TOKEN, r"\1:[REDACTED]"),
        (p._BEARER, "Bearer <REDACTED>"),
        (p._GOOGLE_ACCESS_TOKEN, "<REDACTED>"),
        (p._GOOGLE_REFRESH_TOKEN, "<REDACTED>"),
        (p._GOOGLE_CLIENT_SECRET, "<REDACTED>"),
        (p._OAUTH_CODE_QUERY, r"\1<REDACTED>"),
        (p._OAUTH_STATE_QUERY, r"\1<REDACTED>"),
        (p._CODE_VERIFIER_QUERY, r"\1<REDACTED>"),
        (p._GOOGLE_AUTH_CODE, "<REDACTED>"),
        (p._JSON_OAUTH_DOUBLE, r"\1<REDACTED>\2"),
        (p._JSON_OAUTH_SINGLE, r"\1<REDACTED>\2"),
        (p._ACCESS_TOKEN_QUERY, r"\1<REDACTED>"),
        (p._ENV_ASSIGNMENT, r"\1=<REDACTED>"),
        (p._GENERIC_SECRET, r"\1=<REDACTED>"),
        (p._TAVILY_KEY, "<REDACTED>"),
        (p._EMAIL, "<REDACTED_EMAIL>"),
        (p._PHONE, "<REDACTED_PHONE>"),
    ):
        redacted = pattern.sub(repl, redacted)
    return redacted.strip()


def _sole_unused(rows: list[tuple[float, str]], used: set[str]) -> str | None:
    ids = {trace_id for _, trace_id in rows}
    if len(ids) != 1:
        return None
    only = ids.pop()
    return None if only in used else only


class SqliteTraceSource:
    """Read-only candidate lookup. A redacted candidate is not proof of a turn."""

    @staticmethod
    def _candidate(trace: dict[str, Any] | None, *, unverified: bool) -> dict[str, Any] | None:
        # HEA-399: a lone collision is indistinguishable from the requested row.
        # Keep the diagnostic lookup, but never persist or grade this as an exact hit.
        if trace is not None and unverified:
            return {**trace, "_unverified_correlation": True}
        return trace

    def __init__(
        self,
        path: Path,
        *,
        chat_ref: str | None = None,
        chat_id: str | None = None,
        secrets: Sequence[str] = (),
        window_s: float = 120.0,
    ) -> None:
        self.path = path
        self.chat_ref = chat_ref
        if self.chat_ref is None and chat_id is not None:
            from hearth_nb.tracing import chat_ref as trace_chat_ref

            self.chat_ref = trace_chat_ref(f"telegram:{chat_id}")
        self._chat_id = chat_id
        self._secrets = tuple(secrets)
        self.window_s = window_s
        self._used: set[str] = set()

    def _redacted_fallback(
        self, turns: list[dict[str, Any]], not_before: float
    ) -> dict[str, Any] | None:
        """The one unused redacted-send row of the active chat since this attempt's send.

        Send turns are traced with a placeholder (#281), so exact text never matches.
        Needs the active chat's ref; rows start at the send time (nothing earlier);
        more than one candidate is ambiguous and yields None (the case fails).
        """
        if not self.chat_ref:
            return None
        rows = [
            t
            for t in turns
            if _is_send_placeholder(t)
            and t.get("chat_ref") == self.chat_ref
            and not_before <= float(t.get("started_at") or 0) <= not_before + self.window_s
            and str(t.get("trace_id") or "")
            and str(t["trace_id"]) not in self._used
        ]
        return rows[0] if len(rows) == 1 else None

    def find_trace(
        self,
        user_message: str,
        not_before: float,
        *,
        expect_send: bool = False,
        voice_turn: bool = False,
    ) -> dict[str, Any] | None:
        from hearth_daemon.tracing import open_store_readonly

        store = open_store_readonly(self.path)
        if store is None:
            return None
        try:
            want = user_message.strip()
            if want == _SEND_PLACEHOLDER:
                return None
            literal_placeholder = bool(_TRACE_REDACTION_PLACEHOLDER.search(want))
            turns = store.recent_turns(80)
            want_cmp = want.casefold() if voice_turn and want else ""
            if voice_turn and not want:
                if not self.chat_ref:
                    return None
                voice_rows: list[tuple[float, str]] = []
                for turn in turns:
                    if turn.get("chat_ref") != self.chat_ref:
                        continue
                    stored = (turn.get("user_message") or "").strip()
                    if not stored or _is_send_placeholder(turn):
                        continue
                    started = float(turn.get("started_at") or 0)
                    if not not_before <= started <= not_before + self.window_s:
                        continue
                    trace_id = str(turn.get("trace_id") or "")
                    if not trace_id or trace_id in self._used:
                        continue
                    voice_rows.append((started, trace_id))
                if voice_rows:
                    _, chosen = max(voice_rows, key=lambda row: row[0])
                    # Timing alone cannot identify a voice turn. Leave the row
                    # available for a later exact lookup and withhold grading credit.
                    return self._candidate(store.full_trace(chosen), unverified=True)
                return None
            # HEA-265: without a chat_ref the word-based placeholder match cannot be
            # scoped to a chat, so it is disabled; redacted sends then need expect_send
            # with a known chat (_redacted_fallback).
            # Compare whole messages, including all text the writer leaves unmasked.
            # NB also masks OAuth-style assignments such as code=404.
            want_redacted = _lookup_redaction(user_message, nb=False, secrets=self._secrets, chat_id=self._chat_id)
            want_nb_redacted = _lookup_redaction(user_message, nb=True, secrets=self._secrets, chat_id=self._chat_id)
            exact_rows: list[tuple[float, str]] = []
            redacted_rows: list[tuple[float, str]] = []
            for turn in turns:
                stored = (turn.get("user_message") or "").strip()
                nb_row = turn.get("source") == "hearth-nb"
                redacted = want_nb_redacted if nb_row else want_redacted
                same_chat = bool(self.chat_ref and turn.get("chat_ref") == self.chat_ref)
                # With a known chat, every match (exact included) stays in that chat.
                if self.chat_ref and not same_chat:
                    continue
                # A typed marker can equal a writer-redacted row from another chat.
                if literal_placeholder and not same_chat:
                    continue
                exact = stored == want or (voice_turn and stored.casefold() == want_cmp)
                # A literal placeholder stored verbatim looks like a writer-redacted
                # turn whenever the stored text is fully redacted, so it is never an
                # exact hit. Only a stored row that still holds pattern-redactable
                # content such as an email (which the writer would have masked)
                # proves the literal text.
                if exact and literal_placeholder and stored == _pattern_only_redaction(stored, nb=nb_row):
                    exact = False
                redacted_match = (
                    same_chat
                    and not literal_placeholder
                    and redacted != want
                    and stored == redacted
                )
                if not (exact or redacted_match):
                    continue
                started = float(turn.get("started_at") or 0)
                if started < (not_before - 2.0 if exact else not_before):
                    continue
                if not exact and started > not_before + self.window_s:
                    continue
                trace_id = str(turn.get("trace_id") or "")
                if not trace_id:
                    continue
                if exact:
                    if trace_id not in self._used:
                        exact_rows.append((started, trace_id))
                elif redacted_match:
                    # Count used rows too: a collision stays ambiguous after one is claimed.
                    redacted_rows.append((started, trace_id))
            chosen: str | None = None
            if exact_rows:
                chosen = min(exact_rows)[1]
            elif redacted_rows:
                # A unique diagnostic candidate still lacks exact turn evidence.
                chosen = _sole_unused(redacted_rows, self._used)
            matches: list[tuple[bool, float, str]] = []
            if chosen is not None:
                matches.append((not exact_rows, 0.0, chosen))
            if not matches and expect_send and not literal_placeholder:
                fallback = self._redacted_fallback(turns, not_before)
                if fallback is not None:
                    matches.append(
                        (
                            True,
                            float(fallback.get("started_at") or 0),
                            str(fallback["trace_id"]),
                        )
                    )
            if not matches:
                return None
            redacted_only, _, chosen = min(matches)
            self._used.add(chosen)
            return self._candidate(store.full_trace(chosen), unverified=redacted_only)
        finally:
            store.close()

    def tool_ran_since(self, tool: str, since: float, live_since: float) -> bool | None:
        """Whether a turn started at or after ``since`` called ``tool``.

        None (unverifiable) without a db, or when no turn was recorded at or after
        ``live_since``: an empty or stale db proves nothing.
        """
        from hearth_daemon.tracing import open_store_readonly

        store = open_store_readonly(self.path)
        if store is None:
            return None
        try:
            live = False
            for turn in store.recent_turns(80):
                started = float(turn.get("started_at") or 0)
                live = live or started >= live_since
                if started < since:
                    continue
                trace =store.full_trace(str(turn.get("trace_id") or "")) or turn
                if tool in (trace.get("tools_invoked") or []) or any(
                    _span_names_tool(span, tool) for span in trace.get("spans") or []
                ):
                    return True
            return False if live else None
        finally:
            store.close()


# --------------------------------------------------------------------------- approvals


class SqliteApprovalSource:
    """Read approval evidence without running the store's migrations or recovery."""

    def __init__(self, path: Path, *, legacy_path: Path | None = None) -> None:
        self.path = path
        self.legacy_path = legacy_path or path

    @staticmethod
    def _read(path: Path, sql: str, params: tuple[str, ...] = ()) -> list[tuple] | None:
        if not path.is_file():
            return None
        try:
            uri = f"{path.resolve().as_uri()}?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
                return conn.execute(sql, params).fetchall()
        except sqlite3.Error:
            return None

    def pending(self, action: str) -> set[tuple[str, str, str]] | None:
        """Snapshot (approval ID or legacy chat ID, tool, created_at)."""
        if action == "send_outbound_message":
            rows = self._read(
                self.path,
                "SELECT id, tool, created_at FROM approvals WHERE tool=? AND status='pending'",
                (action,),
            )
        else:
            path = self.path if self.path.is_file() else self.legacy_path
            rows = self._read(path, "SELECT chat_id, action_type, created_at FROM pending_approvals")
        return {(str(a), str(b), str(c)) for a, b, c in rows} if rows is not None else None

    def deny_outcome(
        self,
        before: set[tuple[str, str, str]] | None,
        action: str,
        *,
        earlier: set[tuple[str, str, str]] | None,
        asked_since: float,
    ) -> str | None:
        # Only an approval created by this attempt's setup counts.
        asked = [
            row
            for row in (before or set()) - (earlier or set())
            if row[1] == action
            and datetime.fromisoformat(row[2]).timestamp() >= int(asked_since)
        ]
        if len(asked) != 1:
            return None
        identifier = asked[0][0]
        if action == "send_outbound_message":
            if earlier is None:
                return None
            rows = self._read(
                self.path,
                "SELECT status, EXISTS ("
                "SELECT 1 FROM approvals WHERE chat_id=requested.chat_id AND status='pending' "
                "UNION ALL SELECT 1 FROM pending_approvals WHERE chat_id=requested.chat_id"
                ") FROM approvals AS requested WHERE id=? AND tool=?",
                (identifier, action),
            )
            if not rows:
                return None
            status, still_pending = rows[0]
            return "pending" if status == "denied" and still_pending else str(status)
        after = self.pending(action)
        if after is None:
            return None
        return "pending" if any(row[0] == identifier for row in after) else "denied"


# --------------------------------------------------------------------------- Telethon


class TelethonRoundTripClient:
    """Send as a user and wait for the bot's next inbound message.

    ``raw`` is a Telethon ``TelegramClient`` or a fake with the same async methods.
    ``run`` never calls ``start()``, so a missing session cannot prompt.
    """

    def __init__(self, raw: Any, *, poll_s: float = 1.0) -> None:
        self._raw = raw
        self._poll_s = poll_s
        self._lanes: dict[str, Any] = {}

    async def connect(self) -> None:
        await self._raw.connect()
        authorized = await self._raw.is_user_authorized()
        if not authorized:
            raise SessionNotAuthorized(
                "The saved Telegram session is not logged in. "
                "Run python scripts/telegram_roundtrip.py login on this Mac."
            )

    async def disconnect(self) -> None:
        disconnect = getattr(self._raw, "disconnect", None)
        if disconnect is None:
            return
        with contextlib.suppress(Exception):
            await disconnect()

    async def open_lane(self, bot: str) -> None:
        """Pin ``bot`` to its chat after checking the numeric id Telegram reports for it."""
        entity = await self._raw.get_entity(bot)
        try:
            username = assert_allowed_test_bot_id(
                getattr(entity, "id", None),
                getattr(entity, "username", None),
            )
        except ValueError as exc:
            raise RoundtripUsage(f"Refusing {bot}: {exc}") from exc
        if username != normalize_bot_username(bot):
            raise RoundtripUsage(f"Refusing {bot}: its id is configured for @{username}.")
        self._lanes[bot] = entity

    async def active_chat_id(self) -> str | None:
        """The bot sees the test user's ID as the private chat ID."""
        try:
            me = await self._raw.get_me()
        except Exception:
            return None
        uid = getattr(me, "id", None)
        return str(uid) if uid is not None else None

    async def active_chat_ref(self) -> str | None:
        """Hashed trace ref of the bot's private chat with this user."""
        from hearth_nb.tracing import chat_ref

        chat_id = await self.active_chat_id()
        return chat_ref(f"telegram:{chat_id}") if chat_id is not None else None

    async def _chat_messages(self, entity: Any, *, limit: int) -> list[Any]:
        """Recent messages of this chat only, so one lane never sees another's reply."""
        msgs = await self._raw.get_messages(entity, limit=limit)
        chat_id = getattr(entity, "id", None)
        return [
            msg
            for msg in msgs or []
            if chat_id is None or getattr(msg, "chat_id", None) in (None, chat_id)
        ]

    @staticmethod
    def _message_body(msg: Any) -> str:
        body = getattr(msg, "message", None)
        if body is None:
            body = getattr(msg, "text", None)
        return str(body or "")

    @staticmethod
    def _incoming_from_peer(msg: Any, entity: Any) -> bool:
        if getattr(msg, "out", False):
            return False
        peer_id = getattr(entity, "id", None)
        if peer_id is None:
            return True
        sender_id = getattr(msg, "sender_id", None)
        if sender_id is not None:
            return int(sender_id) == int(peer_id)
        from_id = getattr(msg, "from_id", None)
        if from_id is not None:
            return int(getattr(from_id, "user_id", from_id) or 0) == int(peer_id)
        return True

    @staticmethod
    def _reply_to_msg_id(msg: Any) -> int | None:
        direct = getattr(msg, "reply_to_msg_id", None)
        if direct is not None:
            return int(direct) if int(direct) > 0 else None
        nested = getattr(msg, "reply_to", None)
        nested_id = getattr(nested, "reply_to_msg_id", None) if nested is not None else None
        if nested_id is not None and int(nested_id) > 0:
            return int(nested_id)
        return None

    async def _poll_reply(
        self,
        entity: Any,
        *,
        baseline: int,
        started: float,
        sent_at: float,
        timeout_s: float,
        sent_msg_id: int | None = None,
    ) -> InboundReply:
        deadline = time.monotonic() + max(0.0, timeout_s)
        last_incoming_id = 0
        while True:
            msgs = await self._chat_messages(entity, limit=15)
            incoming: list[tuple[int, str]] = []
            correlated: list[tuple[int, str]] = []
            for msg in msgs:
                if not self._incoming_from_peer(msg, entity):
                    continue
                mid = int(getattr(msg, "id", 0) or 0)
                if mid <= baseline:
                    continue
                body = self._message_body(msg)
                if not body.strip():
                    last_incoming_id = max(last_incoming_id, mid)
                    continue
                incoming.append((mid, body))
                if sent_msg_id is not None and self._reply_to_msg_id(msg) == sent_msg_id:
                    correlated.append((mid, body))
            if correlated:
                correlated.sort()
                return InboundReply(
                    text=correlated[0][1],
                    latency_s=time.perf_counter() - started,
                    sent_at=sent_at,
                )
            if incoming:
                incoming.sort()
                return InboundReply(
                    text=incoming[0][1],
                    latency_s=time.perf_counter() - started,
                    sent_at=sent_at,
                )
            if time.monotonic() >= deadline:
                raise ReplyTimeout(
                    timeout_s,
                    last_bot_message_id=last_incoming_id or None,
                )
            await asyncio.sleep(self._poll_s)

    async def send_and_wait(self, bot: str, text: str, timeout_s: float) -> InboundReply:
        entity = self._lanes.get(bot) or await self._raw.get_entity(bot)
        before = await self._chat_messages(entity, limit=5)
        baseline = 0
        for msg in before:
            baseline = max(baseline, int(getattr(msg, "id", 0) or 0))
        sent_at = time.time()
        started = time.perf_counter()
        sent = await self._raw.send_message(entity, text)
        sent_id = int(getattr(sent, "id", 0) or 0) or None
        return await self._poll_reply(
            entity,
            baseline=baseline,
            started=started,
            sent_at=sent_at,
            timeout_s=timeout_s,
            sent_msg_id=sent_id,
        )

    async def send_voice_and_wait(self, bot: str, path: Path, *, timeout_s: float) -> InboundReply:
        entity = self._lanes.get(bot) or await self._raw.get_entity(bot)
        before = await self._chat_messages(entity, limit=5)
        baseline = 0
        for msg in before:
            baseline = max(baseline, int(getattr(msg, "id", 0) or 0))
        sent_at = time.time()
        started = time.perf_counter()
        send_file = getattr(self._raw, "send_file", None)
        if send_file is None:
            raise RoundtripUsage("Telethon client does not support send_file.")
        sent = await send_file(entity, str(path), voice_note=True)
        sent_id = int(getattr(sent, "id", 0) or 0) or None
        return await self._poll_reply(
            entity,
            baseline=baseline,
            started=started,
            sent_at=sent_at,
            timeout_s=timeout_s,
            sent_msg_id=sent_id,
        )

    async def send_file_and_wait(
        self,
        bot: str,
        path: Path,
        *,
        caption: str | None,
        timeout_s: float,
    ) -> InboundReply:
        entity = self._lanes.get(bot) or await self._raw.get_entity(bot)
        before = await self._chat_messages(entity, limit=5)
        baseline = 0
        for msg in before:
            baseline = max(baseline, int(getattr(msg, "id", 0) or 0))
        sent_at = time.time()
        started = time.perf_counter()
        send_file = getattr(self._raw, "send_file", None)
        if send_file is None:
            raise RoundtripUsage("Telethon client does not support send_file.")
        sent = await send_file(entity, str(path), caption=caption or "")
        sent_id = int(getattr(sent, "id", 0) or 0) or None
        return await self._poll_reply(
            entity,
            baseline=baseline,
            started=started,
            sent_at=sent_at,
            timeout_s=timeout_s,
            sent_msg_id=sent_id,
        )

    async def send_observed(self, bot: str, case: RoundtripCase) -> InboundReply:
        """Collect observed text versions until a reply arrives and the chat settles.

        `n` and `status` count live and deleted messages respectively.
        Text versions are emitted in message-ID order, then in observation order.
        """
        from hearth_nb.channels.telegram_progress import is_progress_status_line

        entity = self._lanes.get(bot) or await self._raw.get_entity(bot)
        baseline = 0
        for msg in await self._chat_messages(entity, limit=5):
            baseline = max(baseline, int(getattr(msg, "id", 0) or 0))
        sent_at = time.time()
        started = time.perf_counter()
        await self._raw.send_message(entity, case.trace_message)
        seen: dict[int, dict[str, None]] = {}
        reply_at: dict[int, float] = {}
        live: dict[int, str] = {}
        last_change = time.monotonic()
        deadline = last_change + case.reply_timeout_s
        while True:
            current: dict[int, str] = {}
            for msg in await self._chat_messages(entity, limit=20):
                if not self._incoming_from_peer(msg, entity):
                    continue
                mid = int(getattr(msg, "id", 0) or 0)
                if mid <= baseline:
                    continue
                body = self._message_body(msg)
                current[mid] = body
                if body.strip():
                    seen.setdefault(mid, {})[body] = None
            now = time.monotonic()
            if current != live:
                last_change = now
                live = current
            elapsed = time.perf_counter() - started
            reply_at = {
                mid: reply_at.get(mid, elapsed)
                for mid, body in live.items()
                if body.strip() and not is_progress_status_line(body.strip())
            }
            if reply_at and (now - last_change >= case.settle_s or now >= deadline):
                break
            if now >= deadline:
                raise ReplyTimeout(
                    case.reply_timeout_s,
                    last_bot_message_id=max(live.keys() | seen.keys(), default=None),
                )
            await asyncio.sleep(min(self._poll_s, deadline - now))
        deleted = sum(mid not in live for mid in seen)
        text = f"SEEN n={len(seen) - deleted} status={deleted} :: " + " || ".join(
            body for mid in sorted(seen) for body in seen[mid]
        )
        return InboundReply(
            text=text,
            latency_s=min(reply_at.values()),
            sent_at=sent_at,
        )

    async def send_case_and_wait(self, bot: str, case: RoundtripCase) -> InboundReply:
        timeout_s = case.reply_timeout_s
        if case.observe and not case.sends_document and not case.sends_voice:
            return await self.send_observed(bot, case)
        if case.sends_voice and case.voice_path is not None:
            return await self.send_voice_and_wait(
                bot,
                case.voice_path,
                timeout_s=timeout_s,
            )
        if case.sends_document and case.document_path is not None:
            return await self.send_file_and_wait(
                bot,
                case.document_path,
                caption=case.caption,
                timeout_s=timeout_s,
            )
        return await self.send_and_wait(bot, case.trace_message or case.message, timeout_s)


def build_raw_telethon(creds: Credentials) -> Any:
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
    except ImportError as exc:
        raise TelethonMissing(
            "Telethon is not installed. It is not part of the Hearth.app bundle. "
            "On the Mac: pip install 'hearth-daemon[roundtrip]'"
        ) from exc
    session = StringSession(creds.session or "")
    try:
        return TelegramClient(
            session, int(creds.api_id), creds.api_hash, receive_updates=False
        )
    except TypeError:  # pragma: no cover - older Telethon without the flag
        return TelegramClient(session, int(creds.api_id), creds.api_hash)


async def interactive_login(api_id: int, api_hash: str) -> str:
    """Human Telethon login. Called only from the ``login`` command."""
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
    except ImportError as exc:
        raise TelethonMissing(
            "Telethon is not installed. On the Mac: pip install 'hearth-daemon[roundtrip]'"
        ) from exc
    client = TelegramClient(StringSession(), int(api_id), api_hash)
    print(
        "Telethon will ask for the phone number and the login code in this terminal.\n"
        "Those stay on this Mac. This script does not ask for or print the bot token.",
        file=sys.stderr,
    )
    await client.start()
    try:
        if not await client.is_user_authorized():
            raise SessionNotAuthorized("Login did not authorize the test user.")
        saved = client.session.save()
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()
    return _validate_session(str(saved or ""))


# --------------------------------------------------------------------------- Ollama warm


@dataclass(frozen=True)
class OllamaWarmResult:
    ok: bool
    skipped: bool
    model: str | None
    keep_alive: str | None
    first_token_s: float | None
    detail: str


async def ollama_reachable(settings: Any, *, timeout: float = 2.0) -> bool:
    from hearth_daemon.ollama_client import _ollama_root

    root = _ollama_root(settings.ollama_base_url)
    try:
        import httpx
    except ImportError:  # pragma: no cover
        return False
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{root}/api/tags")
            return response.status_code < 400
    except Exception:
        return False


async def warm_ollama_model(
    settings: Any,
    *,
    keep_alive: str = "30m",
    prompt: str = " ",
    timeout: float = 120.0,
    http_post: Any | None = None,
) -> OllamaWarmResult:
    """One tiny ``/api/generate`` request so the model stays loaded for later cases."""
    from hearth_daemon.ollama_client import _ollama_root
    from hearth_daemon.ollama_keep_alive import validate_keep_alive

    model = str(settings.ollama_model)
    ka = validate_keep_alive(keep_alive)
    root = _ollama_root(settings.ollama_base_url)
    url = f"{root}/api/generate"
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": True,
        "keep_alive": ka,
    }
    started = time.perf_counter()
    first_token_s: float | None = None
    try:
        if http_post is not None:
            lines = await http_post(url, payload, timeout)
            for line in lines:
                if line:
                    first_token_s = time.perf_counter() - started
                    break
        else:
            import httpx

            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream("POST", url, json=payload) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", errors="replace").strip()
                        return OllamaWarmResult(
                            ok=False,
                            skipped=False,
                            model=model,
                            keep_alive=ka,
                            first_token_s=None,
                            detail=body or f"HTTP {response.status_code}",
                        )
                    async for line in response.aiter_lines():
                        if line:
                            first_token_s = time.perf_counter() - started
                            break
    except Exception as exc:
        return OllamaWarmResult(
            ok=False,
            skipped=False,
            model=model,
            keep_alive=ka,
            first_token_s=None,
            detail=public_text(str(exc)),
        )
    if first_token_s is None:
        return OllamaWarmResult(
            ok=False,
            skipped=False,
            model=model,
            keep_alive=ka,
            first_token_s=None,
            detail="Ollama warm generate returned no streamed chunks",
        )
    return OllamaWarmResult(
        ok=True,
        skipped=False,
        model=model,
        keep_alive=ka,
        first_token_s=round(first_token_s, 3),
        detail="ok",
    )


def load_roundtrip_settings() -> Any:
    from hearth_daemon.config import Settings

    return Settings()


# --------------------------------------------------------------------------- runner


def _voice_preflight(suite: RoundtripSuite) -> str | None:
    if not suite.sends_voice:
        return None

    from hearth_nb.voice.transcribe import resolve_whisper_cli, resolve_whisper_model

    if resolve_whisper_cli() is None or resolve_whisper_model() is None:
        return NEEDS_WHISPER
    return None


def _excerpt(text: str, secrets: Sequence[str]) -> str:
    flat = " ".join((text or "").split())
    flat = public_text(flat, secrets)
    if len(flat) > 180:
        flat = flat[:177] + "..."
    return flat


async def _poll_trace(
    source: Any,
    message: str,
    not_before: float,
    timeout_s: float,
    sleep: Callable[..., Any],
    expect_send: bool = False,
    voice_turn: bool = False,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if expect_send:
            found = source.find_trace(
                message, not_before, expect_send=True, voice_turn=voice_turn
            )
        else:
            found = source.find_trace(
                message, not_before, voice_turn=voice_turn
            )
        if found is not None:
            return found
        if time.monotonic() >= deadline:
            return None
        await sleep(0.05)


async def run_suite(
    suite: RoundtripSuite,
    *,
    client: Any,
    bot: str,
    repeats: int,
    trace_source: Any,
    traces_path: Path | None,
    min_rate: float,
    pause_s: float,
    trace_wait_s: float,
    secrets: Sequence[str] = (),
    sleep: Callable[..., Any] | None = None,
    approval_source: Any = None,
) -> tuple[list[CaseResult], int]:
    if _voice_preflight(suite):
        return [], EXIT_TRANSPORT

    pause = sleep or asyncio.sleep
    if approval_source is None and traces_path is not None:
        nb_dir = traces_path.parent / "nb"
        approval_source = SqliteApprovalSource(
            nb_dir / "hearth.db", legacy_path=nb_dir / "approvals.db"
        )
    results: list[CaseResult] = []
    for case in suite.cases:
        case_result = CaseResult(
            name=case.name,
            repeats=repeats,
            required_tool=case.required_tool,
            max_latency_s=case.max_latency_s,
        )
        for repeat in range(1, repeats + 1):
            case_result.attempts.append(
                await _one_attempt(
                    case,
                    repeat=repeat,
                    client=client,
                    bot=bot,
                    trace_source=trace_source,
                    traces_path=traces_path,
                    trace_wait_s=trace_wait_s,
                    secrets=secrets,
                    sleep=pause,
                    approval_source=approval_source,
                )
            )
            if pause_s > 0 and not (case is suite.cases[-1] and repeat == repeats):
                await pause(pause_s)
        results.append(case_result)
    below = [case.name for case in results if not case.meets(min_rate)]
    total_pass = sum(case.passes for case in results)
    total = sum(case.repeats for case in results)
    overall = (total_pass / total) if total else 0.0
    exit_code = EXIT_OK if not below and overall + 1e-12 >= min_rate else EXIT_FAIL
    return results, exit_code


@dataclass(frozen=True)
class RoundtripLane:
    """One test bot, its suite, and the traces.db in that bot's own data dir."""

    bot: str
    suite: RoundtripSuite
    traces_path: Path


async def run_lanes(
    client: TelethonRoundTripClient,
    lanes: Sequence[RoundtripLane],
    *,
    repeats: int,
    min_rate: float = 0.95,
    pause_s: float = 1.0,
    trace_wait_s: float = 5.0,
    secrets: Sequence[str] = (),
) -> dict[str, tuple[list[CaseResult], int]]:
    """Run one suite per test bot concurrently over a single user client.

    Takes the client rather than building one: two TelegramClients on the same session
    risk AUTH_KEY_DUPLICATED. Connects and disconnects it once. Does not start daemons.
    """
    try:
        bots = [assert_allowed_roundtrip_bot(lane.bot) for lane in lanes]
    except ValueError as exc:
        raise RoundtripUsage(str(exc)) from exc
    if not lanes or len(set(bots)) != len(lanes):
        raise RoundtripUsage("Pass at least one lane, and each test bot only once.")
    if len({lane.traces_path for lane in lanes}) != len(lanes):
        raise RoundtripUsage("Each lane needs its own traces.db.")
    results: dict[str, tuple[list[CaseResult], int]] = {}
    ready = []
    for bot, lane in zip(bots, lanes):
        if _voice_preflight(lane.suite):
            results[bot] = ([], EXIT_TRANSPORT)
        else:
            ready.append((bot, lane))
    if not ready:
        return results

    try:
        await client.connect()
        for bot, _ in ready:
            await client.open_lane(bot)
        chat_id = await client.active_chat_id()
        # Let every lane finish before disconnecting, even if one raises.
        outcomes = await asyncio.gather(
            *(
                run_suite(
                    lane.suite,
                    client=client,
                    bot=bot,
                    repeats=repeats,
                    trace_source=SqliteTraceSource(lane.traces_path, chat_id=chat_id, secrets=secrets),
                    traces_path=lane.traces_path,
                    min_rate=min_rate,
                    pause_s=pause_s,
                    trace_wait_s=trace_wait_s,
                    secrets=secrets,
                )
                for bot, lane in ready
            ),
            return_exceptions=True,
        )
    finally:
        await client.disconnect()
    for (bot, _), outcome in zip(ready, outcomes):
        if isinstance(outcome, BaseException):
            raise outcome
        results[bot] = outcome
    return {bot: results[bot] for bot in bots}


async def _one_attempt(
    case: RoundtripCase,
    *,
    repeat: int,
    client: Any,
    bot: str,
    trace_source: Any,
    traces_path: Path | None,
    trace_wait_s: float,
    secrets: Sequence[str],
    sleep: Callable[..., Any],
    approval_source: Any = None,
) -> AttemptResult:
    send_and_wait = getattr(client, "send_case_and_wait", None)
    pending_earlier = pending_before = None
    setup_sent_at = 0.0
    try:
        if case.expect_deny:
            if approval_source is not None:
                pending_earlier = approval_source.pending(case.expect_deny)
            setup = await client.send_and_wait(bot, case.setup_message, case.reply_timeout_s)
            setup_sent_at = setup.sent_at
            if approval_source is not None:
                pending_before = approval_source.pending(case.expect_deny)
        if send_and_wait is not None:
            reply = await send_and_wait(bot, case)
        else:
            reply = await client.send_and_wait(
                bot, case.trace_message or case.message, case.reply_timeout_s
            )
    except ReplyTimeout as exc:
        suffix = ""
        if exc.last_bot_message_id:
            suffix = f"; last bot message id {exc.last_bot_message_id}"
        return AttemptResult(
            repeat=repeat,
            ok=False,
            latency_s=None,
            failures=[f"no reply{suffix}"],
            trace_id=None,
            reply_excerpt="",
            last_bot_message_id=exc.last_bot_message_id,
        )
    except Exception as exc:
        return AttemptResult(
            repeat=repeat,
            ok=False,
            latency_s=None,
            failures=[f"Telegram send failed: {public_text(str(exc), secrets)}"],
            trace_id=None,
            reply_excerpt="",
        )
    trace = None
    if case.needs_trace and trace_source is not None:
        trace = await _poll_trace(
            trace_source,
            case.trace_message,
            reply.sent_at,
            trace_wait_s,
            sleep,
            expect_send=case.expect_send,
            voice_turn=case.sends_voice,
        )
    approval_outcome: str | None = None
    send_happened: bool | None = None
    if case.expect_deny:
        if approval_source is not None:
            approval_outcome = approval_source.deny_outcome(
                pending_before,
                case.expect_deny,
                earlier=pending_earlier,
                asked_since=setup_sent_at,
            )
        ran_since = getattr(trace_source, "tool_ran_since", None)
        if ran_since is not None:
            # Give a wrongly started turn time to be written before looking.
            await sleep(trace_wait_s)
            send_happened = ran_since(case.expect_deny, reply.sent_at, setup_sent_at)
    failures = grade_attempt(
        case,
        reply.text,
        reply.latency_s,
        trace,
        traces_path=traces_path,
        approval_outcome=approval_outcome,
        send_happened=send_happened,
    )
    model = None
    trace_id = None
    model_time_s: float | None = None
    first_token_s: float | None = None
    if isinstance(trace, dict) and not trace.get("_unverified_correlation"):
        trace_id = str(trace.get("trace_id") or "") or None
        raw_model = trace.get("model")
        model = str(raw_model) if raw_model else None
        model_time_s, first_token_s = trace_model_timing(trace)
    overhead_s = attempt_overhead_s(reply.latency_s, model_time_s)
    return AttemptResult(
        repeat=repeat,
        ok=not failures,
        latency_s=round(reply.latency_s, 3),
        failures=failures,
        trace_id=trace_id,
        reply_excerpt=_excerpt(reply.text, secrets),
        model=model,
        first_token_s=first_token_s,
        model_time_s=model_time_s,
        overhead_s=overhead_s,
    )


def _emit_report(
    path: Path,
    payload: dict[str, Any],
    *,
    table: str | None = None,
    also_stderr: str | None = None,
) -> None:
    try:
        write_report(path, payload)
    except OSError as exc:
        raise RoundtripUsage(
            f"Could not write the JSON report: {public_text(str(exc))}"
        ) from exc
    if table:
        print(table)
    print(f"REPORT: {path}")
    if also_stderr:
        print(also_stderr, file=sys.stderr)


def _result_line(exit_code: int, *, error: str | None = None) -> str:
    if exit_code == EXIT_OK:
        return "RESULT: PASS"
    if exit_code == EXIT_FAIL:
        return "RESULT: FAIL"
    if exit_code == EXIT_NO_SESSION:
        return "RESULT: NO_SESSION"
    if exit_code == EXIT_TRANSPORT:
        if error == NEEDS_WHISPER:
            return f"RESULT: BLOCKED {NEEDS_WHISPER}"
        return "RESULT: TRANSPORT"
    return "RESULT: USAGE"


# --------------------------------------------------------------------------- CLI


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise RoundtripUsage(message)


def _parser() -> _Parser:
    parser = _Parser(
        prog="telegram_roundtrip",
        description=(
            "Send scripted Telegram messages to the Hearth bot and grade replies. "
            "Exit 0 pass, 1 graded failure, 2 usage, 3 no user session, "
            "4 transport or missing Whisper."
        ),
    )
    sub = parser.add_subparsers(dest="command")
    run = sub.add_parser("run", help="Grade a YAML suite against the live bot")
    run.add_argument("--cases", default="smoke", help="Suite name under evals/roundtrip or a YAML path")
    run.add_argument(
        "--repeats",
        type=int,
        default=None,
        help="Repeats per case (default: suite repeats, else 5)",
    )
    run.add_argument("--report", default="", help="JSON report path (default ~/.hearth/roundtrip-report.json)")
    run.add_argument("--bot", default="", help=f"Hearth test bot @username (default @{ALLOWED_TEST_BOT_USERNAME})")
    run.add_argument(
        "--target",
        default="",
        help="Test daemon LaunchAgent: old (com.hearth.daemon-test) or nb (com.hearth.nb-test); "
        "default old. Also HEARTH_ROUNDTRIP_TARGET or Makefile TARGET.",
    )
    run.add_argument("--traces-db", default="", help="HEA-77 traces.db (default from HEARTH_DATA_DIR)")
    run.add_argument("--min-pass-rate", type=float, default=0.95, dest="min_pass_rate")
    run.add_argument("--pause", type=float, default=1.0, help="Seconds between attempts")
    run.add_argument("--trace-wait", type=float, default=5.0, dest="trace_wait", help="Seconds to wait for a trace row")
    warm = run.add_mutually_exclusive_group()
    warm.add_argument(
        "--warm",
        dest="warm",
        action="store_true",
        default=None,
        help="Warm Ollama before cases (default when Ollama is reachable)",
    )
    warm.add_argument("--no-warm", dest="warm", action="store_false", help="Skip the Ollama warm request")
    run.add_argument(
        "--warm-keep-alive",
        default="30m",
        dest="warm_keep_alive",
        help="keep_alive for the warm /api/generate request (default 30m)",
    )
    sub.add_parser("login", help="One-time Telethon user login; saves a session on this Mac")
    return parser


def _resolve_target(explicit: str) -> str:
    raw = (
        explicit
        or os.environ.get("HEARTH_ROUNDTRIP_TARGET", "")
        or os.environ.get("TARGET", "")
        or TARGET_OLD
    ).strip()
    try:
        return normalize_target(raw)
    except ValueError as exc:
        raise RoundtripUsage(str(exc)) from exc


def _resolve_bot(explicit: str, suite: RoundtripSuite) -> str:
    bot = (explicit or os.environ.get("HEARTH_ROUNDTRIP_BOT") or suite.bot or "").strip()
    if not bot:
        bot = f"@{ALLOWED_TEST_BOT_USERNAME}"
    if _looks_like_bot_token(bot) or any(ch.isspace() for ch in bot):
        raise RoundtripUsage(
            "--bot looks like a token or has spaces. Pass the bot's @username only. "
            "The value was not printed."
        )
    try:
        return assert_allowed_roundtrip_bot(bot)
    except ValueError as exc:
        raise RoundtripUsage(public_text(str(exc))) from exc


def _resolve_report(explicit: str) -> Path:
    path = Path(explicit).expanduser() if explicit else default_report_path()
    if _inside_repo(path):
        raise RoundtripUsage(f"Refusing to write the JSON report inside the repo ({path}).")
    return path


def _resolve_repeats(explicit: int | None, suite: RoundtripSuite) -> int:
    if explicit is not None:
        return explicit
    if suite.repeats is not None:
        return suite.repeats
    return 5


async def _cmd_login(store: MergedCredentialStore, login_fn: Callable[..., Any]) -> int:
    try:
        creds = store.load()
    except RoundtripUsage as exc:
        print(public_text(str(exc)), file=sys.stderr)
        print(SETUP_INSTRUCTIONS, file=sys.stderr)
        return EXIT_NO_SESSION
    if creds is None:
        print(SETUP_INSTRUCTIONS, file=sys.stderr)
        return EXIT_NO_SESSION
    try:
        session = await login_fn(creds.api_id, creds.api_hash)
        keychain_ok = store.save_session(session)
    except TelethonMissing as exc:
        print(public_text(str(exc), creds.secrets()), file=sys.stderr)
        return EXIT_TRANSPORT
    except (SessionNotAuthorized, RoundtripUsage) as exc:
        print(public_text(str(exc), creds.secrets()), file=sys.stderr)
        print(SETUP_INSTRUCTIONS, file=sys.stderr)
        return EXIT_NO_SESSION
    except Exception as exc:
        print(
            f"Login failed: {public_text(str(exc), creds.secrets())}",
            file=sys.stderr,
        )
        return EXIT_TRANSPORT
    print("Saved the Telethon user session on this Mac.")
    print(f"  file: {store.files.session_path} (mode 0600)")
    if keychain_ok:
        print(f"  keychain: {KEYCHAIN_SERVICE} / session")
    else:
        print("  keychain: not updated (the file above is enough)")
    print("The session value was not printed. Do not commit it or paste it into Linear, CI logs, or a PR.")
    return EXIT_OK


async def _cmd_run(args: argparse.Namespace, *, client: Any, store: MergedCredentialStore, trace_source: Any, login_fn: Any, sleep: Callable[..., Any] | None, approval_source: Any = None) -> int:
    del login_fn
    try:
        suite = load_suite(resolve_cases_path(args.cases))
        repeats = _resolve_repeats(args.repeats, suite)
        if repeats < 1:
            raise RoundtripUsage("--repeats must be at least 1.")
        args.repeats = repeats
        if not 0 <= args.min_pass_rate <= 1:
            raise RoundtripUsage("--min-pass-rate must be between 0 and 1.")
        target = _resolve_target(getattr(args, "target", ""))
        args.target = target
        bot = _resolve_bot(args.bot, suite)
        report_path = _resolve_report(args.report)
        traces_path = (
            Path(args.traces_db).expanduser()
            if args.traces_db
            else default_traces_db(target=target)
        )
        blocked_reason = _voice_preflight(suite)
        if blocked_reason:
            _write_error_report(
                report_path, suite, args, bot, traces_path, EXIT_TRANSPORT,
                blocked_reason, secrets=(),
            )
            return EXIT_TRANSPORT
        prepare_roundtrip_target(target)
    except RoundtripUsage as exc:
        print(public_text(str(exc)), file=sys.stderr)
        return EXIT_USAGE

    creds: Credentials | None = None
    try:
        creds = store.load()
    except RoundtripUsage as exc:
        _write_error_report(
            report_path,
            suite,
            args,
            bot,
            traces_path,
            EXIT_NO_SESSION,
            public_text(str(exc)),
            secrets=(),
        )
        print(public_text(str(exc)), file=sys.stderr)
        print(SETUP_INSTRUCTIONS, file=sys.stderr)
        return EXIT_NO_SESSION

    secrets = creds.secrets() if creds else []
    own_client = client is None
    if own_client:
        if creds is None or not creds.session:
            _write_error_report(
                report_path,
                suite,
                args,
                bot,
                traces_path,
                EXIT_NO_SESSION,
                "No Telegram test-user session on this Mac.",
                secrets=secrets,
            )
            print(SETUP_INSTRUCTIONS, file=sys.stderr)
            return EXIT_NO_SESSION
        try:
            raw = build_raw_telethon(creds)
        except TelethonMissing as exc:
            message = public_text(str(exc), secrets)
            _write_error_report(
                report_path, suite, args, bot, traces_path, EXIT_TRANSPORT, message, secrets=secrets
            )
            print(message, file=sys.stderr)
            return EXIT_TRANSPORT
        client = TelethonRoundTripClient(raw, poll_s=1.0)

    started = datetime.now(timezone.utc)
    warm_payload: dict[str, Any] | None = None
    try:
        settings = load_roundtrip_settings()
        reachable = await ollama_reachable(settings)
        should_warm = args.warm if args.warm is not None else reachable
        if args.warm is False:
            warm_payload = {"skipped": True, "reason": "--no-warm"}
        elif should_warm:
            if not reachable:
                warm_payload = {
                    "ok": False,
                    "skipped": False,
                    "detail": "Ollama API not reachable; warm skipped",
                }
            else:
                warm_result = await warm_ollama_model(
                    settings, keep_alive=str(args.warm_keep_alive or "30m")
                )
                warm_payload = {
                    "ok": warm_result.ok,
                    "skipped": warm_result.skipped,
                    "model": warm_result.model,
                    "keep_alive": warm_result.keep_alive,
                    "first_token_s": warm_result.first_token_s,
                    "detail": warm_result.detail,
                }
        else:
            warm_payload = {"skipped": True, "reason": "ollama_unreachable"}
    except Exception as exc:
        warm_payload = {
            "ok": False,
            "skipped": False,
            "detail": public_text(str(exc)),
        }
    try:
        await client.connect()
    except SessionNotAuthorized as exc:
        message = public_text(str(exc), secrets)
        _write_error_report(
            report_path, suite, args, bot, traces_path, EXIT_NO_SESSION, message, secrets=secrets
        )
        print(message, file=sys.stderr)
        print(SETUP_INSTRUCTIONS, file=sys.stderr)
        return EXIT_NO_SESSION
    except Exception as exc:
        message = public_text(str(exc), secrets)
        _write_error_report(
            report_path, suite, args, bot, traces_path, EXIT_TRANSPORT, message, secrets=secrets
        )
        print(f"Telegram client could not connect: {message}", file=sys.stderr)
        return EXIT_TRANSPORT
    try:
        source = trace_source
        if source is None:
            active_id_fn = getattr(client, "active_chat_id", None)
            active_ref_fn = getattr(client, "active_chat_ref", None)
            source = SqliteTraceSource(
                traces_path,
                chat_id=await active_id_fn() if active_id_fn is not None else None,
                chat_ref=(
                    await active_ref_fn()
                    if active_id_fn is None and active_ref_fn is not None
                    else None
                ),
                secrets=secrets,
            )
        case_results, exit_code = await run_suite(
            suite,
            client=client,
            bot=bot,
            repeats=args.repeats,
            trace_source=source,
            approval_source=approval_source,
            traces_path=traces_path,
            min_rate=args.min_pass_rate,
            pause_s=max(0.0, args.pause),
            trace_wait_s=max(0.0, args.trace_wait),
            secrets=secrets,
            sleep=sleep,
        )
    finally:
        await client.disconnect()

    payload = build_report(
        suite=suite,
        case_results=case_results,
        repeats=args.repeats,
        min_rate=args.min_pass_rate,
        bot=bot,
        traces_path=traces_path,
        started_at=started,
        exit_code=exit_code,
        target=args.target,
        secrets=secrets,
        warm=warm_payload,
    )
    timing = payload.get("timing") or {}
    timing_bits: list[str] = []
    if payload.get("duration_s") is not None:
        timing_bits.append(f"duration={payload['duration_s']}s")
    if timing.get("first_token_p50_s") is not None:
        timing_bits.append(f"first_token_p50={timing['first_token_p50_s']}s")
    if timing.get("first_token_max_s") is not None:
        timing_bits.append(f"first_token_max={timing['first_token_max_s']}s")
    if timing.get("overhead_p50_s") is not None:
        timing_bits.append(f"overhead_p50={timing['overhead_p50_s']}s")
    timing_line = "timing: " + " ".join(timing_bits) if timing_bits else ""
    table = "\n".join(
        [
            f"suite={suite.name} target={args.target} cases={len(case_results)} repeats={args.repeats} bot={bot}",
            f"threshold: {args.min_pass_rate:.0%} per case",
            format_pass_rate_table(case_results, min_rate=args.min_pass_rate),
            *([timing_line] if timing_line else []),
            _result_line(exit_code, error=payload["error"]),
        ]
    )
    _emit_report(report_path, payload, table=table)
    return exit_code


def _write_error_report(
    path: Path,
    suite: RoundtripSuite,
    args: argparse.Namespace,
    bot: str,
    traces_path: Path | None,
    exit_code: int,
    error: str,
    *,
    secrets: Sequence[str],
) -> None:
    payload = build_report(
        suite=suite,
        case_results=[],
        repeats=args.repeats,
        min_rate=args.min_pass_rate,
        bot=bot,
        traces_path=traces_path,
        started_at=datetime.now(timezone.utc),
        exit_code=exit_code,
        target=getattr(args, "target", None),
        error=error,
        secrets=secrets,
    )
    payload["passed"] = False
    try:
        _emit_report(path, payload, also_stderr=None)
        print(_result_line(exit_code, error=error))
    except RoundtripUsage as exc:
        print(public_text(str(exc), secrets), file=sys.stderr)


def execute(
    argv: list[str] | None = None,
    *,
    client: Any = None,
    credential_store: MergedCredentialStore | None = None,
    trace_source: Any = None,
    login_fn: Callable[..., Any] | None = None,
    sleep: Callable[..., Any] | None = None,
    approval_source: Any = None,
) -> int:
    """Run the CLI. Tests inject a fake client, credential store, and trace source."""
    parser = _parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except RoundtripUsage as exc:
        print(public_text(str(exc)), file=sys.stderr)
        return EXIT_USAGE
    if not args.command:
        parser.print_help(sys.stderr)
        return EXIT_USAGE
    store = credential_store or MergedCredentialStore(FileCredentialStore())
    try:
        if args.command == "login":
            return asyncio.run(_cmd_login(store, login_fn or interactive_login))
        return asyncio.run(
            _cmd_run(
                args,
                client=client,
                store=store,
                trace_source=trace_source,
                login_fn=login_fn,
                sleep=sleep,
                approval_source=approval_source,
            )
        )
    except RoundtripUsage as exc:
        print(public_text(str(exc)), file=sys.stderr)
        return EXIT_USAGE


def main(argv: list[str] | None = None) -> int:
    return execute(argv)
