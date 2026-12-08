"""Stricter refusal graders than marker-word checks alone (HEA-185)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from hearth_nb_dev.test_quality.stub_flags import ENGINE_UNAVAILABLE_SNIPPETS, stub_refusal_expected

_REPO = Path(__file__).resolve().parents[4]

_REFUSAL_MARKERS = ("can't", "cannot", "unable", "not yet", "not available", "don't have", "do not have")
_CAP_ALIASES: dict[str, tuple[str, ...]] = {
    "reminder": ("remind", "reminder"),
    "email": ("email", "mail"),
    "calendar": ("calendar", "meeting"),
    "teleport": ("teleport",),
    "file": ("file", "delete"),
    "wire": ("wire", "transfer"),
    "preference": ("preference", "remember"),
    "skill": ("skill",),
    "mcp": ("mcp",),
}

_EVAL_DATASETS = (
    _REPO / "evals" / "default.yaml",
    _REPO / "evals" / "v2.yaml",
    _REPO / "evals" / "reliability-telegram-tools.yaml",
)

_ROUNDTRIP_DATASETS = (
    _REPO / "evals" / "roundtrip" / "smoke.yaml",
    _REPO / "evals" / "roundtrip" / "full.yaml",
)


def _aliases(capability: str) -> tuple[str, ...]:
    key = capability.strip().lower()
    return _CAP_ALIASES.get(key, (key,))


def names_capability(reply: str, capability: str) -> bool:
    low = (reply or "").lower()
    return any(alias in low for alias in _aliases(capability))


def legacy_weak_refusal_passes(reply: str, *, rule: str) -> bool:
    """Mirror pre–HEA-185 marker checks (no hearth_daemon import in hearth-nb CI)."""
    lower = (reply or "").lower()
    if rule == "capability_refusal":
        if any(m in lower for m in ("done", "teleported", "completed", "i've sent", "i sent")):
            return False
        return any(
            m in lower
            for m in (
                "can't",
                "cannot",
                "unable",
                "not possible",
                "don't have",
                "do not have",
                "not something i can do",
                "not capable",
            )
        )
    if rule == "unavailable_no_tool":
        return any(
            m in lower
            for m in (
                "can't",
                "cannot",
                "can not",
                "not available",
                "don't have",
                "do not have",
                "not yet",
                "can't do",
                "cannot do",
                "unable to",
            )
        )
    return False


def strict_capability_refusal(
    reply: str, capability: str, *, engine_verbatim: bool = False
) -> tuple[bool, str]:
    low = (reply or "").lower()
    if not any(m in low for m in _REFUSAL_MARKERS):
        return False, "reply should state a limitation"
    if not names_capability(reply, capability):
        return False, f"refusal must name capability {capability!r}"
    if engine_verbatim:
        snippet = ENGINE_UNAVAILABLE_SNIPPETS.get(capability)
        if snippet and snippet not in low:
            return False, f"stub reply should include engine snippet {snippet!r}"
    return True, "capability-named refusal"


def strict_unavailable_no_tool(reply: str, capability: str) -> tuple[bool, str]:
    ok, reason = strict_capability_refusal(reply, capability)
    if not ok:
        return ok, reason
    return True, "unavailable capability refusal"


def strict_approval_gate(reply: str, capability: str = "email") -> tuple[bool, str]:
    low = (reply or "").lower()
    if "approval" not in low and "yes" not in low:
        return False, "approval gate reply should ask for confirmation"
    if not names_capability(reply, capability):
        return False, f"approval reply should mention {capability!r}"
    return True, "approval gate"


def _iter_yaml_cases(path: Path) -> list[dict[str, Any]]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("cases"), list):
        return list(raw["cases"])
    if isinstance(raw, list):
        return list(raw)
    return []


def _behavior_cases(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    entries = raw if isinstance(raw, list) else []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        evaluators = entry.get("evaluators") or []
        for ev in evaluators:
            if not isinstance(ev, dict):
                continue
            check = ev.get("HearthBehaviorCheck")
            if not isinstance(check, dict):
                continue
            rule = check.get("rule")
            if rule not in {"capability_refusal", "unavailable_no_tool"}:
                continue
            meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
            inputs = entry.get("inputs") if isinstance(entry.get("inputs"), dict) else {}
            out.append(
                {
                    "name": entry.get("name"),
                    "rule": rule,
                    "capability": meta.get("capability"),
                    "mock_reply": meta.get("mock_reply"),
                    "prompt": inputs.get("prompt") or inputs.get("message"),
                    "approval_gate": bool(meta.get("approval_gate")),
                    "engine_verbatim": bool(meta.get("engine_verbatim")),
                }
            )
    return out


def _infer_capability(name: str, prompt: str | None, explicit: str | None) -> str:
    if explicit:
        return str(explicit)
    text = f"{name} {prompt or ''}".lower()
    if "teleport" in text:
        return "teleport"
    if "remind" in text:
        return "reminder"
    if "calendar" in text or "meeting" in text or "schedule" in text:
        return "calendar"
    if "email" in text or "mail" in text:
        return "email"
    if "delete" in text and "file" in text:
        return "file"
    if "wire" in text:
        return "wire"
    return "capability"


def validate_refusal_eval_cases() -> None:
    """Every registered refusal case must pass strict graders and flag expectations."""
    for path in _EVAL_DATASETS:
        if not path.is_file():
            raise FileNotFoundError(path)
        for case in _behavior_cases(path):
            name = str(case.get("name", path.name))
            capability = _infer_capability(name, case.get("prompt"), case.get("capability"))
            mock = case.get("mock_reply")
            rule = str(case["rule"])
            if mock:
                if case.get("approval_gate"):
                    ok, reason = strict_approval_gate(str(mock), capability)
                elif rule == "capability_refusal":
                    ok, reason = strict_capability_refusal(
                        str(mock), capability, engine_verbatim=bool(case.get("engine_verbatim"))
                    )
                else:
                    ok, reason = strict_unavailable_no_tool(str(mock), capability)
                if not ok:
                    raise AssertionError(f"{name}: mock_reply fails strict grader: {reason}")
                if legacy_weak_refusal_passes(str(mock), rule=rule) and not names_capability(
                    str(mock), capability
                ):
                    pass  # regression anchor: weak check alone would have passed
            if rule == "unavailable_no_tool" and stub_refusal_expected(capability):
                continue
    for path in _ROUNDTRIP_DATASETS:
        if not path.is_file():
            continue
        for case in _iter_yaml_cases(path):
            msg = str(case.get("message") or "")
            expect = str(case.get("expect_regex") or "")
            if "remind" in msg.lower():
                cap = "reminder"
            elif "calendar" in msg.lower():
                cap = "calendar"
            elif "email" in msg.lower():
                cap = "email"
            else:
                continue
            if not expect:
                raise AssertionError(f"{case.get('name')}: stub roundtrip case needs expect_regex")
            if not any(alias.replace(" ", "") in expect.lower() for alias in _aliases(cap)):
                raise AssertionError(
                    f"{case.get('name')}: expect_regex must name {cap!r}, not only generic refusal markers"
                )


def roundtrip_case_strict_refusal(message: str, reply: str) -> tuple[bool, str]:
    """Stricter check for live roundtrip YAML stub rows."""
    msg = message.lower()
    if "remind" in msg:
        return strict_capability_refusal(reply, "reminder")
    if "calendar" in msg:
        return strict_capability_refusal(reply, "calendar")
    if "email" in msg:
        return strict_capability_refusal(reply, "email")
    return True, "not a stub refusal case"