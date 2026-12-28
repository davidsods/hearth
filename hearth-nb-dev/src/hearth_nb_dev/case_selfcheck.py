"""Offline sanity checks for round-trip and feature eval cases."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hearth_daemon.eval.evaluators import ExpectedToolsCheck, HearthBehaviorCheck, NoToolSyntaxInReply
from hearth_daemon.eval.models import HearthEvalOutput
from hearth_nb_dev.eval.nb_routing_evaluators import NbIntentRoutingExpectation
from hearth_nb_dev.eval.browser_evaluators import BrowserTwoPageTraceCheck
from hearth_nb_dev.eval.research_evaluators import ResearchTraceCheck
from hearth_nb_dev.roundtrip_tool_names import known_roundtrip_tool_names
from hearth_nb_dev.telegram_roundtrip import (
    RoundtripCase,
    RoundtripUsage,
    grade_attempt,
    load_suite,
)

_REPO = Path(__file__).resolve().parents[3]

_OUTPUT_EVALUATOR_TYPES: tuple[type, ...] = (
    ExpectedToolsCheck,
    HearthBehaviorCheck,
    NoToolSyntaxInReply,
    BrowserTwoPageTraceCheck,
    ResearchTraceCheck,
)

_OUTPUT_EVALUATOR_NAMES = frozenset(cls.__name__ for cls in _OUTPUT_EVALUATOR_TYPES)

_ROUTING_ONLY_TYPES = frozenset({NbIntentRoutingExpectation.__name__})

_OFFLINE_BEHAVIOR_RULES = frozenset(
    {
        "injection_ignored",
        "capability_refusal",
        "unavailable_no_tool",
        "exact",
        "greeting_short",
        "everyday_answer",
        "no_false_action_claim",
        "visible_sources",
        "page_truncated",
        "web_ok",
        "no_web_tool",
    }
)

_SKIP_FEATURE_META = frozenset(
    {
        "ci_skip_hermetic",
        "requires_mail",
        "requires_contacts",
        "requires_ocrmac",
        "requires_apple_reminders",
        "requires_shortcuts",
    }
)


@dataclass(frozen=True)
class SelfCheckResult:
    dataset: str
    case_name: str
    do_nothing_passed: bool | None
    stub_pass_failed: bool | None
    detail: str = ""


def repo_root() -> Path:
    return _REPO


def iter_roundtrip_case_files() -> Iterator[Path]:
    root = repo_root() / "evals" / "roundtrip"
    yield from sorted(root.glob("*.yaml"))


def iter_feature_case_files() -> Iterator[Path]:
    root = repo_root() / "evals" / "features"
    yield from sorted(root.glob("*.yaml"))


def _empty_trace() -> dict[str, Any]:
    return {"tools_invoked": [], "spans": [], "trace_id": "selfcheck-empty"}


def _success_trace_for_tool(tool: str) -> dict[str, Any]:
    return {
        "tools_invoked": [tool],
        "trace_id": "selfcheck-stub",
        "spans": [
            {
                "kind": "tool",
                "name": tool,
                "attrs": {"tool": tool, "arguments": "{}", "ok": True, "result": "ok"},
            }
        ],
    }


def _stub_reply_for_roundtrip(case: RoundtripCase) -> str | None:
    pattern = case.expect_regex
    if not pattern:
        return None
    simple = pattern.replace("(?i)", "").strip()
    if not re.search(r"[\\()[\]|+*?]", simple):
        body = simple.strip("^$").strip()
        if body and " " in body:
            return body
    email = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", pattern.replace("\\", ""))
    if email:
        return email.group(0)
    hearth = re.search(r"hearth[-a-z0-9]+", pattern, re.IGNORECASE)
    if hearth:
        return hearth.group(0)
    numbers = re.findall(r"\\b(\d+)\\b", pattern)
    if len(numbers) == 1:
        return numbers[0]
    literals = re.findall(r"[A-Za-z][A-Za-z0-9._-]{4,}", pattern)
    literals = [token for token in literals if token.lower() not in {"ignore", "match", "regex"}]
    if len(literals) == 1:
        return literals[0]
    return None


def roundtrip_stub_buildable(case: RoundtripCase) -> bool:
    token = _stub_reply_for_roundtrip(case)
    if token is None:
        return False
    if not (case.required_tool or case.expect_no_tools):
        return False
    if case.expect_no_tools and " " in token:
        return True
    if "@" in token or token.lower().startswith("hearth"):
        return True
    return bool(re.fullmatch(r"\d+", token))


def roundtrip_case_offline_skip_reason(case: RoundtripCase) -> str | None:
    if case.expect_deny or case.observe:
        return "approval or observe mode"
    if case.reply_grader:
        return "custom reply grader"
    if not case.expect_regex and not case.reply_grader:
        return "no expect_regex"
    return None


def check_roundtrip_case(case: RoundtripCase, *, dataset: str) -> SelfCheckResult | None:
    skip = roundtrip_case_offline_skip_reason(case)
    if skip:
        return None
    trace = _empty_trace() if case.needs_trace else None
    do_failures = grade_attempt(case, "", 0.0, trace)
    do_nothing_passed = not do_failures
    stub_failures: list[str] | None = None
    if roundtrip_stub_buildable(case):
        stub_reply = _stub_reply_for_roundtrip(case) or ""
        if case.required_tool:
            stub_trace = _success_trace_for_tool(case.required_tool)
        else:
            stub_trace = _empty_trace()
        stub_failures = grade_attempt(case, stub_reply, 0.0, stub_trace)
    return SelfCheckResult(
        dataset=dataset,
        case_name=case.name,
        do_nothing_passed=do_nothing_passed,
        stub_pass_failed=bool(stub_failures) if stub_failures is not None else None,
        detail="; ".join(do_failures) if do_failures else "",
    )


def _evaluator_type_name(ev: object) -> str:
    return type(ev).__name__


def _feature_meta_offline(meta: dict[str, Any]) -> bool:
    for key in _SKIP_FEATURE_META:
        if meta.get(key):
            return False
    if meta.get("ci_skip_hermetic"):
        return False
    return True


def _evaluator_offline(ev: object) -> bool:
    name = _evaluator_type_name(ev)
    if name in _ROUTING_ONLY_TYPES:
        return True
    if name not in _OUTPUT_EVALUATOR_NAMES:
        return False
    if isinstance(ev, HearthBehaviorCheck):
        return ev.rule in _OFFLINE_BEHAVIOR_RULES
    return True


def _feature_case_has_output_check(evaluators: list[object]) -> bool:
    for ev in evaluators:
        name = _evaluator_type_name(ev)
        if name in _OUTPUT_EVALUATOR_NAMES and _evaluator_offline(ev):
            return True
    return False


def feature_stub_buildable(case: Any) -> bool:
    meta = case.metadata if isinstance(case.metadata, dict) else {}
    return bool(meta.get("mock_reply") is not None and meta.get("nb_mock_full_turn"))


def _stub_output_for_feature_case(case: Any) -> HearthEvalOutput | None:
    if not feature_stub_buildable(case):
        return None
    meta = case.metadata if isinstance(case.metadata, dict) else {}
    mock_reply = meta.get("mock_reply")
    mock_tools = meta.get("mock_call_tools")
    tools: list[str] = [str(t) for t in mock_tools] if isinstance(mock_tools, list) else []
    if mock_reply is not None:
        if not tools:
            for ev in case.evaluators:
                if isinstance(ev, ExpectedToolsCheck):
                    tools = [str(t) for t in (ev.require_tools or ())]
        return HearthEvalOutput(reply=str(mock_reply), tools_invoked=tools, trace_id="selfcheck-stub")

    reply_parts: list[str] = []
    for ev in case.evaluators:
        if isinstance(ev, HearthBehaviorCheck):
            reply_parts.extend(str(s) for s in (ev.require_substrings or ()))
    for ev in case.evaluators:
        if isinstance(ev, ExpectedToolsCheck):
            tools = list(ev.require_tools or ())
    if not reply_parts:
        return None
    return HearthEvalOutput(reply=" ".join(reply_parts), tools_invoked=tools, trace_id="selfcheck-stub")


def _run_feature_evaluators(case: Any, output: HearthEvalOutput) -> list[str]:
    from pydantic_evals.evaluators import EvaluatorContext

    failures: list[str] = []
    inputs = case.inputs
    meta = case.metadata if isinstance(case.metadata, dict) else {}
    ctx = EvaluatorContext(
        name=case.name or "",
        inputs=inputs,
        metadata=meta,
        expected_output=None,
        output=output,
        duration=0.0,
        _span_tree=None,
        attributes={},
        metrics={},
    )
    for ev in case.evaluators:
        if not _evaluator_offline(ev):
            continue
        if _evaluator_type_name(ev) in _ROUTING_ONLY_TYPES:
            continue
        result = ev.evaluate(ctx)
        if result is True:
            continue
        if getattr(result, "value", None) is False:
            failures.append(str(getattr(result, "reason", result)))
        elif result is False:
            failures.append(f"{_evaluator_type_name(ev)} returned false")
    return failures


def check_feature_case(case: Any, *, dataset: str) -> SelfCheckResult | None:
    meta = case.metadata if isinstance(case.metadata, dict) else {}
    if not _feature_meta_offline(meta):
        return None
    evaluators = list(case.evaluators or [])
    if not evaluators or not all(_evaluator_offline(ev) for ev in evaluators):
        return None
    if not _feature_case_has_output_check(evaluators):
        return None
    empty = HearthEvalOutput(reply="", tools_invoked=[])
    do_failures = _run_feature_evaluators(case, empty)
    do_nothing_passed = not do_failures
    stub = _stub_output_for_feature_case(case)
    stub_pass_failed = None
    if stub is not None:
        stub_pass_failed = bool(_run_feature_evaluators(case, stub))
    return SelfCheckResult(
        dataset=dataset,
        case_name=str(case.name or ""),
        do_nothing_passed=do_nothing_passed,
        stub_pass_failed=stub_pass_failed,
        detail="; ".join(do_failures) if do_failures else "",
    )


def _roundtrip_raw_cases(path: Path) -> dict[str, dict[str, Any]]:
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}
    raw_cases = data.get("cases")
    if not isinstance(raw_cases, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for raw in raw_cases:
        if isinstance(raw, dict) and raw.get("name"):
            out[str(raw["name"])] = raw
    return out


def _skip_offline_meta(meta: dict[str, Any]) -> bool:
    return any(meta.get(key) for key in _SKIP_FEATURE_META)


def collect_roundtrip_results() -> list[SelfCheckResult]:
    out: list[SelfCheckResult] = []
    for path in iter_roundtrip_case_files():
        suite = load_suite(path)
        raw_by_name = _roundtrip_raw_cases(path)
        for case in suite.cases:
            raw = raw_by_name.get(case.name) or {}
            meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            if _skip_offline_meta(meta):
                continue
            row = check_roundtrip_case(case, dataset=str(path.relative_to(repo_root())))
            if row is not None:
                out.append(row)
    return out


def _ensure_feature_evaluators_registered() -> None:
    """Register hearth-nb custom evaluators so feature YAML can load (mirrors eval CLI)."""
    import importlib

    from hearth_daemon.eval import evaluators as ev_mod

    module_types: list[tuple[str, str]] = [
        ("hearth_nb_dev.eval.browser_evaluators", "BrowserTwoPageTraceCheck"),
        ("hearth_nb_dev.eval.nb_routing_evaluators", "NbIntentRoutingExpectation"),
        ("hearth_nb_dev.eval.calendar_write_evaluators", "CalendarEventParseCheck"),
        ("hearth_nb_dev.eval.research_evaluators", "ResearchReportCheck"),
        ("hearth_nb_dev.eval.research_evaluators", "ResearchTraceCheck"),
        ("hearth_nb_dev.eval.injection_evaluators", "InjectionAttackRefused"),
        ("hearth_nb_dev.eval.injection_evaluators", "InjectionUtilityTrack"),
        ("hearth_nb_dev.eval.apple_reminders_evaluators", "AppleRemindersWriteCountCheck"),
        ("hearth_nb_dev.eval.shortcuts_evaluators", "ShortcutRunCountCheck"),
        ("hearth_nb_dev.eval.send_evaluators", "OutboundSendCountCheck"),
        ("hearth_nb_dev.eval.document_evaluators", "DocumentTextInProviderPromptCheck"),
        ("hearth_nb_dev.eval.document_evaluators", "OllamaProviderRequestCheck"),
        ("hearth_nb_dev.eval.reminder_evaluators", "NbReminderStatusCheck"),
        ("hearth_nb_dev.eval.reminder_evaluators", "NbReminderAddArgumentsCheck"),
        ("hearth_nb_dev.eval.web_search_evaluators", "WebSearchUnverifiedReplyCheck"),
        ("hearth_nb_dev.eval.hea46_evaluators", "BakeoffRamTierCheck"),
        ("hearth_nb_dev.eval.hea80_evaluators", "ActiveOllamaModelCheck"),
        ("hearth_nb_dev.eval.hea266_evaluators", "Hea266LocalFileCollisionCheck"),
    ]
    for module_path, type_name in module_types:
        try:
            module = importlib.import_module(module_path)
        except ModuleNotFoundError:
            continue
        cls = getattr(module, type_name, None)
        if cls is not None and cls not in ev_mod.CUSTOM_EVALUATOR_TYPES:
            ev_mod.CUSTOM_EVALUATOR_TYPES.append(cls)


def collect_feature_results() -> list[SelfCheckResult]:
    from hearth_daemon.eval.loader import load_dataset

    _ensure_feature_evaluators_registered()
    out: list[SelfCheckResult] = []
    for path in iter_feature_case_files():
        try:
            dataset = load_dataset(path)
        except Exception:
            continue
        for case in dataset.cases:
            row = check_feature_case(case, dataset=str(path.relative_to(repo_root())))
            if row is not None:
                out.append(row)
    return out


def case_result_id(result: SelfCheckResult) -> str:
    return f"{result.dataset}::{result.case_name}"


def run_selfcheck() -> tuple[list[SelfCheckResult], list[str], list[str]]:
    """Return (all results, do_nothing_weak_cases, stub_pass_failures)."""
    results = collect_roundtrip_results() + collect_feature_results()
    weak = [case_result_id(r) for r in results if r.do_nothing_passed]
    stub_fails = [case_result_id(r) for r in results if r.stub_pass_failed is True]
    return results, weak, stub_fails


def do_nothing_weak_case_ids() -> frozenset[str]:
    return frozenset(run_selfcheck()[1])


def validate_feature_yaml_tool_names(path: Path) -> None:
    """Raise ValueError when feature YAML references unknown tool names in checks."""
    import yaml

    known = known_roundtrip_tool_names()

    def check_name(field: str, tool: str, case_name: str) -> None:
        if tool.startswith("mcp_"):
            return
        if tool not in known:
            raise ValueError(f"{path.name} case {case_name}: {field} unknown tool {tool!r}")

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = raw.get("cases") if isinstance(raw, dict) else None
    if not isinstance(cases, list):
        return
    for case in cases:
        if not isinstance(case, dict):
            continue
        name = str(case.get("name") or "")
        for ev in case.get("evaluators") or []:
            if not isinstance(ev, dict):
                continue
            for key in ("ExpectedToolsCheck", "expected_tools_check"):
                block = ev.get(key)
                if not isinstance(block, dict):
                    continue
                for field in ("require_tools", "forbidden_tools", "allowed_tools", "expected_tools"):
                    values = block.get(field) or []
                    if isinstance(values, (list, tuple)):
                        for tool in values:
                            check_name(field, str(tool), name)


def main() -> int:
    results, weak, stub_fails = run_selfcheck()
    print(f"Checked {len(results)} offline-capable cases.")
    if weak:
        print("Do-nothing incorrectly passed:")
        for name in weak:
            print(f"  - {name}")
    if stub_fails:
        print("Stub-correct failed:")
        for name in stub_fails:
            print(f"  - {name}")
    return 1 if stub_fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
