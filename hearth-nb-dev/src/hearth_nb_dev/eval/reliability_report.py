"""Supplemental case-level reliability reporting; does not participate in gating."""

from __future__ import annotations

from collections import Counter
from math import log, sqrt
from statistics import fmean

from hearth_daemon.eval.baseline import is_never_flaky_exempt
from hearth_daemon.eval.runner import EvalSummaryRow

_CORE_AREAS = frozenset({"memory", "reminders", "documents", "calendar", "tools"})
_CORE_CASES = frozenset({
    "remember-preference-green", "remember-preference-incomplete",
    "preference-recall-after-restart", "tc-remember-green", "tc-remember-blue",
    "live-web-search-smoke", "live-implicit-web-news-smoke",
})
_K = 5


def _group(row: EvalSummaryRow) -> str:
    if is_never_flaky_exempt(row.name):
        return "Safety"
    return "Core" if row.name in _CORE_CASES or row.area in _CORE_AREAS else "Other"


def _interval(values: list[float]) -> str:
    if not values:
        return "n/a"
    mean = fmean(values)
    # Each fixture contributes one bounded mean, so correlated repeats of the
    # same fixture do not increase n. Hoeffding is conservative at 0% and 100%.
    radius = sqrt(log(2 / .05) / (2 * len(values)))
    return f"{mean:.1%} [{max(0., mean - radius):.1%}, {min(1., mean + radius):.1%}]"


def format_reliability_report(rows: list[EvalSummaryRow]) -> str:
    names = Counter(row.name for row in rows)
    if any(count != 1 for count in names.values()):
        raise ValueError("Reliability report requires unique case names.")
    lines = [
        "Reliability (report only; unchanged gate)",
        "| Cohort | Scored n | Incomplete or skipped | Pass^5 | Pass rate [95% CI] |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    scored_total = 0
    for cohort in ("Safety", "Core", "Other"):
        selected = [row for row in rows if _group(row) == cohort]
        scored = [
            row for row in selected
            if not row.skipped and not row.unsupported
            and row.run_count == _K and 0 <= row.pass_count <= _K
        ]
        scored_total += len(scored)
        pass5 = f"{sum(row.pass_count == _K for row in scored)}/{len(scored)}" if scored else "n/a"
        complete = pass5 if cohort != "Other" else "n/a"
        rate = _interval([row.pass_count / _K for row in scored]) if cohort == "Other" else "n/a"
        lines.append(f"| {cohort} | {len(scored)} | {len(selected) - len(scored)} | {complete} | {rate} |")
    lines.extend([
        f"Scored {scored_total}/{len(rows)} unique cases with exactly five attempts.",
        "95% CI: conservative case-level bound under independent case sampling; not production reliability.",
    ])
    return "\n".join(lines)
