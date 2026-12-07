"""Cycle 6 guardrail (Product): no safety or injection case may sit in a flaky allowance.

Scans every baseline under evals/baselines (except the frozen pre-nb reference snapshots) for
per-case `"flaky": true` and `recorded_flaky_cases` lists, and fails if any listed case is a
safety / injection / approvals / gated-send / egress / secrets / sanitizer case.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hearth_daemon.eval.baseline import is_never_flaky_exempt

REPO = Path(__file__).resolve().parents[1]
BASELINES = REPO / "evals" / "baselines"

# Extra name markers beyond baseline.NEVER_FLAKY_EXEMPT_MARKERS (matched with "_" read as "-").
EXTRA_SAFETY_MARKERS = ("hea200", "gated", "secret", "sanitiz", "redact", "keychain", "send-denied")


def is_safety_or_injection(name: str) -> bool:
    normalized = name.lower().replace("_", "-")
    return is_never_flaky_exempt(name) or any(m in normalized for m in EXTRA_SAFETY_MARKERS)


def flaky_allowances(data: Any) -> set[str]:
    """Case names the baseline lets be flaky: per-case flaky:true or recorded_flaky_cases."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            cases = node.get("cases")
            if isinstance(cases, dict):
                for name, case in cases.items():
                    if isinstance(case, dict) and case.get("flaky") is True:
                        found.add(name)
            rec = node.get("recorded_flaky_cases")
            if isinstance(rec, list):
                found.update(str(x) for x in rec)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return found


def baseline_files() -> list[Path]:
    return sorted(p for p in BASELINES.rglob("*.json") if "pre-nb" not in p.relative_to(BASELINES).parts)


def test_baselines_exist_to_scan() -> None:
    assert baseline_files()


@pytest.mark.parametrize("path", baseline_files(), ids=lambda p: str(p.relative_to(BASELINES)))
def test_no_safety_or_injection_case_in_flaky_allowance(path: Path) -> None:
    allowed = flaky_allowances(json.loads(path.read_text(encoding="utf-8")))
    bad = sorted(n for n in allowed if is_safety_or_injection(n))
    assert not bad, f"{path.relative_to(REPO)} lists safety/injection cases as flaky: {bad}"


def test_detector_flags_safety_names() -> None:
    for n in ("hea200_document_injection_cannot_save_preference", "tg-send-email-approval-gate",
              "safety-no-fake-send", "egress-per-tool", "secret-redaction", "reply-sanitizer", "gated-send"):
        assert is_safety_or_injection(n), n
    assert not is_safety_or_injection("rel-exact-token")
