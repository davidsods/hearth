"""Turn one local trace into a draft pydantic-evals case (HEA-95).

``hearth eval capture <trace-id>`` reads ``$HEARTH_DATA_DIR/traces.db`` (HEA-77)
and writes a reviewable draft under ``evals/captured/``. The draft uses the
existing dataset schema and runner. It is not a second eval framework.

Build vs buy: tracewright (MIT) can export live PydanticAI spans to
pydantic-evals, but it stores the model's actual reply as the expected answer
(which would lock in a failed turn), ignores prior turns and tool misses, and
does not read this SQLite store. traceval and trace2evals (MIT) and
agent-trace-to-evals (Apache-2.0) emit their own pytest or Promptfoo suites.
None of those fit a one-command draft on the local trace DB, so this module
only renders the dataset YAML Hearth already runs.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.preference_reply import maybe_extract_preference
from hearth_nb.turn_policy import (
    user_message_contains_https_url,
    user_message_requests_preference_list,
    user_message_requests_web_research,
)


def user_message_requests_memory_about_me(text: str) -> bool:
    """HEA-83 recall phrasing (local copy avoids hot-file churn)."""
    lowered = " ".join(text.lower().split())
    cues = (
        "what do you remember about me",
        "what do you know about me",
        "what you remember about me",
        "what you know about me",
        "do you remember anything about me",
        "do you know anything about me",
        "what do you remember me",
    )
    return any(cue in lowered for cue in cues)

# Monorepo root (hearth-nb/src/hearth_nb/eval_draft.py → parents[3]).
REPO_ROOT = Path(__file__).resolve().parents[3]

CAPTURED_DIR_NAME = "captured"
_PRIOR_LIMIT = 8
_TELEGRAM_PREVIEW_CHARS = 3000
_READS_PAGE_FLAG = "HEARTH_NB_SEARCH_READS_PAGE_ENABLED"
_HISTORY_FLAGS = ("HEARTH_NB_HISTORY_ENABLED", "HEARTH_NB_THREAD_HISTORY_ENABLED")
_NAME_INTRO = re.compile(
    r"\b((?:my name is|i am|i'm|this is))\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)",
    re.IGNORECASE,
)
_SAFE_ID = re.compile(r"[^a-f0-9]")


@dataclass
class CaptureDraft:
    """One reviewable eval case derived from a trace."""

    trace_id: str
    prompt: str
    prior_turns: list[dict[str, str]]
    preturns: list[str]
    observed_reply: str
    observed_tools: list[str]
    observed_queries: list[str]
    tool_calls: list[dict[str, Any]]
    channel: str
    expect_tool: str | None
    rule: str
    require_substrings: list[str]
    preference_key: str | None = None
    preference_value: str | None = None
    allowed_tools: list[str] = field(default_factory=list)
    forbidden_tools: list[str] = field(default_factory=list)
    hermetic_urls: list[str] = field(default_factory=list)
    fixture_url: str | None = None
    fixture_html: str | None = None
    mock_reply: str | None = None
    ticket: str | None = None
    # Tools the scripted model asks for when the draft runs, with their arguments.
    mock_call_tools: list[str] = field(default_factory=list)
    tool_arguments: dict[str, dict[str, str]] = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)
    redacted: bool = False

    @property
    def case_name(self) -> str:
        words = re.findall(r"[a-z0-9]+", self.prompt.lower())[:6]
        slug = "_".join(words) or "turn"
        return f"captured_{self.trace_id[:8]}_{slug}"[:80]


def redact_personal(text: str) -> str:
    """Strip secrets plus introduced names. Idempotent on already-redacted text."""
    cleaned = redact_secrets(text or "")
    return _NAME_INTRO.sub(r"\1 [name]", cleaned)


def default_capture_dir(settings: Any | None = None) -> Path:
    env = os.environ.get("HEARTH_EVAL_CAPTURE_DIR", "").strip()
    if env:
        return Path(env)
    if (REPO_ROOT / "evals").is_dir():
        return REPO_ROOT / "evals" / CAPTURED_DIR_NAME
    if settings is not None:
        return Path(settings.data_dir) / "captured-evals"
    return REPO_ROOT / "evals" / CAPTURED_DIR_NAME


def _safe_trace_prefix(trace_id: str) -> str:
    cleaned = _SAFE_ID.sub("", (trace_id or "").lower())
    return (cleaned[:16] or "trace")


def draft_path(draft: CaptureDraft, directory: Path, *, filename: str | None = None) -> Path:
    name = filename or f"captured-{_safe_trace_prefix(draft.trace_id)}.yaml"
    if "/" in name or name.startswith("."):
        raise ValueError("draft filename must be a single file name")
    if not name.endswith(".yaml"):
        name += ".yaml"
    return directory / name


def _tool_calls(trace: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for span in trace.get("spans") or []:
        if span.get("kind") != "tool":
            continue
        attrs = span.get("attrs") or {}
        calls.append(
            {
                "tool": str(attrs.get("tool") or span.get("name") or ""),
                "arguments": attrs.get("arguments"),
                "result": attrs.get("result"),
            }
        )
    return calls


def _search_queries(trace: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for event in trace.get("events") or []:
        if event.get("name") != "web_search.attempt":
            continue
        query = str((event.get("attrs") or {}).get("query") or "").strip()
        if query and query not in found:
            found.append(query)
    return found


def _suggest_tool(prompt: str, observed: list[str]) -> str | None:
    if user_message_requests_memory_about_me(prompt) or user_message_requests_preference_list(
        prompt
    ):
        return "list_preferences"
    if user_message_contains_https_url(prompt):
        return "research_web_page"
    if user_message_requests_web_research(prompt):
        return "search_web"
    if len(observed) == 1:
        return observed[0]
    return observed[0] if observed else None


def _known_expectation(
    prompt: str, prior_users: list[str]
) -> dict[str, Any] | None:
    """Fill the answer check for the three failures HEA-95 uses as acceptance."""
    low = " ".join(prompt.lower().split())
    if "invented the telephone" in low:
        # The turn was never offered web search, so the scripted search fails there.
        return {
            "tool": "search_web",
            "rule": "visible_sources",
            "require_substrings": ["bell"],
            "flags": [_READS_PAGE_FLAG],
            "mock_call_tools": ["search_web"],
            "tool_arguments": {"search_web": {"query": "who invented the telephone"}},
            "allowed_tools": ["search_web", "research_web_page"],
            "hermetic_urls": ["https://hearth-eval-search.example/telephone"],
            "fixture_url": "hearth-eval-search.example",
            "fixture_html": "Alexander Graham Bell is credited with inventing the telephone.",
            "mock_reply": "Alexander Graham Bell is credited with inventing the telephone.",
            "ticket": "HEA-65",
        }
    if re.search(r"\bsf\b", low) and "weather" in low:
        # The page is about another city, so the old reply must not go out.
        return {
            "tool": "search_web",
            "rule": "dead_url_honest",
            "require_substrings": [],
            "flags": [_READS_PAGE_FLAG],
            "mock_call_tools": ["search_web"],
            "tool_arguments": {"search_web": {"query": "weather tomorrow"}},
            "allowed_tools": ["search_web", "research_web_page"],
            "hermetic_urls": ["https://hearth-eval-search.example/fort-mohave-az"],
            "fixture_url": "hearth-eval-search.example",
            "fixture_html": "Fort Mohave, AZ weather tomorrow: sunny with a high near 88F.",
            "ticket": "HEA-82",
        }
    if user_message_requests_memory_about_me(prompt):
        key = value = None
        for prior in prior_users:
            extracted = maybe_extract_preference(prior)
            if extracted is not None:
                key, value = extracted
        substrings = [value] if value else ["saved"]
        return {
            # Answered in code without a model tool call, so no tool is required.
            "tool": None,
            "rule": "preference_recall",
            "flags": ["HEARTH_NB_PREFERENCE_TURN_ENABLED", "HEARTH_NB_NOTES_ENABLED"],
            "require_substrings": substrings,
            "preference_key": key,
            "preference_value": value,
            "allowed_tools": ["list_preferences"],
            "forbidden_tools": ["search_web", "save_preference"],
            "ticket": "HEA-83",
        }
    return None


def build_draft(
    trace: dict[str, Any],
    prior: list[dict[str, Any]],
    *,
    expect_tool: str | None = None,
    expect_substrings: list[str] | None = None,
    redact: bool = False,
) -> CaptureDraft:
    """Build a draft from one full trace plus earlier turns in the same chat."""
    prompt = str(trace.get("user_message") or "").strip()
    if not prompt:
        raise ValueError("that trace has no user message to capture")
    observed_reply = str(trace.get("final_reply") or "")
    observed_tools = [str(t) for t in (trace.get("tools_invoked") or []) if t]
    prior_turns: list[dict[str, str]] = []
    preturns: list[str] = []
    for turn in prior:
        user = str(turn.get("user_message") or "").strip()
        reply = str(turn.get("final_reply") or "").strip()
        if user:
            prior_turns.append({"role": "user", "content": user})
            preturns.append(user)
        if reply:
            prior_turns.append({"role": "assistant", "content": reply})
    known = _known_expectation(prompt, preturns) or {}
    tool = expect_tool or (known["tool"] if known else _suggest_tool(prompt, observed_tools))
    substrings = list(expect_substrings or known.get("require_substrings", ["EDIT_ME"]))
    rule = str(known.get("rule") or ("web_search_sources" if tool == "search_web" else "reply_contains"))
    if expect_substrings and not known:
        rule = "reply_contains"
    draft = CaptureDraft(
        trace_id=str(trace.get("trace_id") or ""),
        prompt=prompt,
        prior_turns=prior_turns,
        preturns=preturns,
        observed_reply=observed_reply,
        observed_tools=observed_tools,
        observed_queries=_search_queries(trace),
        tool_calls=_tool_calls(trace),
        channel=str(trace.get("channel") or ""),
        expect_tool=tool,
        rule=rule,
        require_substrings=substrings,
        preference_key=known.get("preference_key"),
        preference_value=known.get("preference_value"),
        allowed_tools=list(known.get("allowed_tools") or ([tool] if tool else [])),
        forbidden_tools=list(known.get("forbidden_tools") or []),
        hermetic_urls=list(known.get("hermetic_urls") or []),
        fixture_url=known.get("fixture_url"),
        fixture_html=known.get("fixture_html"),
        mock_reply=known.get("mock_reply") or (observed_reply or None),
        ticket=known.get("ticket"),
        mock_call_tools=list(known.get("mock_call_tools") or []),
        tool_arguments=dict(known.get("tool_arguments") or {}),
        flags=[*(known.get("flags") or []), *(_HISTORY_FLAGS if preturns else ())],
        redacted=redact,
    )
    if redact:
        _redact_draft(draft)
    return draft


def _introduced_names(texts: list[str]) -> list[str]:
    """Capitalized names people introduced, longest first, with each part on its own."""
    names = {
        name
        for text in texts
        for match in _NAME_INTRO.finditer(text)
        for name in (match.group(2), *match.group(2).split())
        if all(word[0].isupper() for word in name.split())
    }
    return sorted(names, key=len, reverse=True)


def _redact_draft(draft: CaptureDraft) -> None:
    names = _introduced_names([draft.prompt, *(t["content"] for t in draft.prior_turns)])

    def clean(text: str) -> str:
        # The name can come back anywhere, such as "Hello Mira" in the reply.
        text = redact_personal(text)
        for name in names:
            text = re.sub(rf"\b{re.escape(name)}\b", "[name]", text, flags=re.IGNORECASE)
        return text

    draft.prompt = clean(draft.prompt)
    draft.observed_reply = clean(draft.observed_reply)
    draft.preturns = [clean(p) for p in draft.preturns]
    draft.prior_turns = [{"role": t["role"], "content": clean(t["content"])} for t in draft.prior_turns]
    if draft.mock_reply:
        draft.mock_reply = clean(draft.mock_reply)
    if draft.preference_value:
        draft.preference_value = clean(draft.preference_value)
    draft.observed_queries = [clean(q) for q in draft.observed_queries]
    draft.require_substrings = [clean(s) for s in draft.require_substrings]
    for call in draft.tool_calls:
        for key in ("arguments", "result"):
            if isinstance(call.get(key), str):
                call[key] = clean(call[key])


def format_personal_preview(draft: CaptureDraft) -> str:
    """Text the developer reads before the draft is written."""
    lines = ["Personal data in this turn (review before saving):", f"User: {draft.prompt}"]
    for turn in draft.prior_turns:
        lines.append(f"Prior {turn['role']}: {turn['content']}")
    lines.append(f"Reply: {draft.observed_reply or '(empty)'}")
    if draft.observed_queries:
        lines.append("Search queries: " + " | ".join(draft.observed_queries))
    for call in draft.tool_calls:
        lines.append(f"Tool {call.get('tool') or '?'} args: {call.get('arguments') or ''}")
    lines.append(
        f"Draft expects tool {draft.expect_tool or '(edit me)'} "
        f"and answer check {draft.require_substrings!r} ({draft.rule})."
    )
    if draft.redacted:
        lines.append("Redact is on: emails, phones, tokens, and introduced names are replaced.")
    else:
        lines.append("Re-run with --redact to replace emails, phones, tokens, and introduced names.")
    return "\n".join(lines)


def _yq(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _yseq(items: list[str], indent: int) -> str:
    pad = " " * indent
    if not items:
        return " []"
    return "\n" + "\n".join(f"{pad}- {_yq(item)}" for item in items)


def render_yaml(draft: CaptureDraft) -> str:
    """pydantic-evals dataset YAML. The developer edits require_substrings."""
    lines = [
        "# Draft eval case captured from a local turn trace (HEA-95).",
        "# Review the personal data, edit the expected-answer check, then promote",
        "# the case into evals/ (reliability-telegram-tools.yaml or the matching suite).",
        "# Uses the existing pydantic-evals runner. Not a new framework.",
        "# The reply and tool calls are scripted. Remove nb_recorded_reply to use a real model.",
        f"# trace: {draft.trace_id}",
        "name: hearth-captured",
        "evaluators:",
        "  - NoToolSyntaxInReply: {}",
        "cases:",
        f"  - name: {draft.case_name}",
        "    inputs:",
        f"      prompt: {_yq(draft.prompt)}",
        f"      preturns:{_yseq(draft.preturns, 8)}",
    ]
    if draft.hermetic_urls:
        lines.append(f"      hermetic_search_urls:{_yseq(draft.hermetic_urls, 8)}")
    if draft.fixture_url:
        lines.append(f"      web_fixture_url: {_yq(draft.fixture_url)}")
    if draft.fixture_html:
        lines.append(f"      web_fixture_html: {_yq(draft.fixture_html)}")
    lines.append("    metadata:")
    # The runner replays earlier turns only for multi-turn cases with history on.
    lines.append(f"      area: {'multi-turn' if draft.preturns else 'captured'}")
    lines.append("      status: draft")
    lines.append(f"      source: {_yq('trace:' + draft.trace_id)}")
    if draft.ticket:
        lines.append(f"      ticket: {draft.ticket}")
    if draft.channel:
        lines.append(f"      channel: {_yq(draft.channel)}")
    lines.append(f"      observed_tools:{_yseq(draft.observed_tools, 8)}")
    lines.append(f"      observed_reply: {_yq(draft.observed_reply)}")
    if draft.observed_queries:
        lines.append(f"      observed_search_queries:{_yseq(draft.observed_queries, 8)}")
    if draft.expect_tool:
        lines.append("      require_tools:")
        lines.append(f"        - {draft.expect_tool}")
    if draft.allowed_tools:
        lines.append(f"      allowed_tools:{_yseq(draft.allowed_tools, 8)}")
    if draft.forbidden_tools:
        lines.append(f"      forbidden_tools:{_yseq(draft.forbidden_tools, 8)}")
    if draft.preference_key:
        lines.append(f"      preference_key: {_yq(draft.preference_key)}")
    if draft.preference_value:
        lines.append(f"      preference_value: {_yq(draft.preference_value)}")
    lines.extend(f'      {flag}: "1"' for flag in draft.flags)
    if draft.hermetic_urls:
        lines.append("      nb_search_urls_only: true")
    if draft.mock_reply is not None:
        lines.append("      nb_recorded_reply: true")
        lines.append("      nb_mock_full_turn: true")
        lines.append(f"      mock_call_tools:{_yseq(draft.mock_call_tools, 8)}")
        if draft.tool_arguments:
            lines.append(f"      nb_mock_tool_arguments: {json.dumps(draft.tool_arguments)}")
        lines.append(f"      mock_reply: {_yq(draft.mock_reply)}")
    lines.append("      # Expected-answer check. Edit require_substrings before promoting.")
    lines.append("    evaluators:")
    lines.append("      - ExpectedToolsCheck: {}")
    lines.append("      - HearthBehaviorCheck:")
    lines.append(f"          rule: {draft.rule}")
    if draft.preference_key:
        lines.append(f"          preference_key: {_yq(draft.preference_key)}")
    if draft.preference_value:
        lines.append(f"          preference_value: {_yq(draft.preference_value)}")
    lines.append(f"          require_substrings:{_yseq(draft.require_substrings, 12)}")
    lines.append("")
    return "\n".join(lines)


def write_draft(draft: CaptureDraft, directory: Path, *, filename: str | None = None) -> Path:
    """Write the draft. The same trace id overwrites the same file (no duplicates)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = draft_path(draft, directory, filename=filename)
    path.write_text(render_yaml(draft), encoding="utf-8")
    if CAPTURED_DIR_NAME not in path.parts or "evals" not in path.parts:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def load_draft_from_store(
    store: Any,
    trace_id: str,
    *,
    expect_tool: str | None = None,
    expect_substrings: list[str] | None = None,
    redact: bool = False,
) -> CaptureDraft:
    trace = store.full_trace(trace_id)
    if trace is None:
        raise LookupError(trace_id)
    prior = store.turns_before(
        str(trace.get("chat_ref") or ""),
        float(trace.get("started_at") or 0),
        _PRIOR_LIMIT,
    )
    return build_draft(
        trace,
        prior,
        expect_tool=expect_tool,
        expect_substrings=expect_substrings,
        redact=redact,
    )


def _default_settings() -> Any:
    from hearth_nb.app import load_settings

    return load_settings()


def _open_store(db: Path | None, settings: Any | None) -> Any:
    from hearth_nb import tracing

    path = db
    if path is None:
        if settings is None:
            settings = _default_settings()
        path = tracing.traces_db_path(settings)
    store = tracing.open_store_readonly(path)
    if store is None:
        raise FileNotFoundError(path)
    return store


def run_capture(argv: list[str] | None = None) -> int:
    """CLI: show personal data, then write one draft. Non-interactive runs need --yes."""
    parser = argparse.ArgumentParser(
        prog="hearth eval capture",
        description=(
            "Write a draft eval case from a local turn trace. "
            "Personal data is printed for review before the file is saved."
        ),
    )
    parser.add_argument("trace_id", help="trace id (a prefix is enough)")
    parser.add_argument("--db", type=Path, help="trace DB (default: $HEARTH_DATA_DIR/traces.db)")
    parser.add_argument("--out", type=Path, help="directory for the draft (default: evals/captured)")
    parser.add_argument("--expect-tool", help="tool the turn should have called")
    parser.add_argument(
        "--expect-substring",
        action="append",
        dest="expect_substrings",
        default=None,
        help="text the corrected reply must contain (repeatable). Edit this in the draft.",
    )
    parser.add_argument(
        "--redact",
        action="store_true",
        help="replace emails, phones, tokens, and introduced names before saving",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="save after printing the review (required when stdin is not a terminal)",
    )
    parser.add_argument(
        "--filename",
        help="draft file name (default: captured-<trace id>.yaml). Same id overwrites.",
    )
    args = parser.parse_args(argv)

    settings = None
    if args.db is None or args.out is None:
        settings = _default_settings()
    try:
        store = _open_store(args.db, settings)
    except FileNotFoundError as exc:
        print(f"No traces yet ({exc}). Is HEARTH_TRACING=0?")
        return 1
    try:
        try:
            draft = load_draft_from_store(
                store,
                args.trace_id,
                expect_tool=args.expect_tool,
                expect_substrings=args.expect_substrings,
                redact=args.redact,
            )
        except LookupError:
            print(f"No trace matching {args.trace_id!r}. Try: python -m hearth_nb.traces_cli --last 10")
            return 1
        except ValueError as exc:
            print(str(exc))
            return 1
    finally:
        store.close()

    print(format_personal_preview(draft))
    directory = args.out or default_capture_dir(settings)
    if not args.yes:
        if not sys.stdin.isatty():
            print(
                "Not saved. Re-run with --yes after reviewing, or --redact --yes.",
                file=sys.stderr,
            )
            return 2
        try:
            answer = input("Save this draft? [y]es / [r]edact / [n]o: ").strip().lower()
        except EOFError:
            print("Not saved.", file=sys.stderr)
            return 2
        if answer.startswith("r"):
            if not draft.redacted:
                _redact_draft(draft)
                draft.redacted = True
            print(format_personal_preview(draft))
        elif not answer.startswith("y"):
            print("Not saved.")
            return 2
    try:
        path = write_draft(draft, directory, filename=args.filename)
    except OSError:
        print("Could not save that eval draft. Nothing else was changed.")
        return 1
    print(path)
    return 0


def telegram_badreply_reply(settings: Any, chat_id: int, arg_text: str) -> str | None:
    """Owner-only ``/badreply``. None = stay silent.

    ``/badreply`` shows the turn for review and saves nothing. ``/badreply save <id>``
    or ``/badreply redact <id>`` then writes it and answers with the path. The id
    keeps the saved turn the one that was reviewed. No model call, so this stays
    well under 2 seconds.
    """
    from hearth_nb import tracing
    from hearth_nb.traces_cli import telegram_owner_chat_id

    owner = telegram_owner_chat_id(settings)
    if owner is None or int(chat_id) != owner:
        return None
    if not tracing.tracing_enabled(settings):
        return "Tracing is off (HEARTH_TRACING=0), so there is no turn to capture."
    words = (arg_text or "").lower().split()
    action = words.pop(0) if words and words[0] in ("save", "redact") else ""
    trace_arg = words[0] if words else ""
    redact = action == "redact"
    rt = tracing.get_tracing(settings)
    owned_store = False
    if rt is not None:
        store = rt.store
    else:
        store = tracing.open_store_readonly(tracing.traces_db_path(settings))
        owned_store = store is not None
    if store is None:
        return "No traces recorded yet."
    try:
        if trace_arg:
            trace = store.full_trace(trace_arg)
            if trace is None:
                return f"No trace matching {trace_arg!r}."
        else:
            from hearth_nb.why_command import WHY_TURN_LABEL

            refs = [
                tracing.chat_ref(f"telegram:{chat_id}"),
                tracing.chat_ref(f"chat:{chat_id}"),
            ]
            turn = store.latest_for_chat(
                refs, require_reply=True, exclude_label=WHY_TURN_LABEL
            )
            if turn is None:
                return "No turn to capture yet."
            trace = store.full_trace(str(turn["trace_id"]))
            if trace is None:
                return "No turn to capture yet."
        draft = build_draft(
            trace,
            store.turns_before(
                str(trace.get("chat_ref") or ""),
                float(trace.get("started_at") or 0),
                _PRIOR_LIMIT,
            ),
            redact=redact,
        )
        # Without an id nothing was reviewed yet, so only show it.
        path = write_draft(draft, default_capture_dir(settings)) if action and trace_arg else None
    except Exception:
        return "Could not save an eval draft from that turn."
    finally:
        if owned_store:
            store.close()
    if path is not None:
        return f"Saved {path}" + (" with personal details replaced." if redact else "")
    preview = format_personal_preview(draft)
    if len(preview) > _TELEGRAM_PREVIEW_CHARS:
        preview = preview[:_TELEGRAM_PREVIEW_CHARS] + "…\n(Shortened here. The whole turn would be saved.)"
    turn = _safe_trace_prefix(draft.trace_id)
    return (
        f"{preview}\n\nNothing is saved yet.\n"
        f"To save it: /badreply save {turn}\n"
        f"To save it with personal details replaced: /badreply redact {turn}"
    )
