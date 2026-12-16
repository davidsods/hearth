"""HEA-319 (HEA-98.3): the hea98-research-report round-trip suite loads and its case caps
exceed the research budget plus lane overhead."""

from __future__ import annotations

from pathlib import Path

from hearth_nb_dev.telegram_roundtrip import load_suite
from hearth_nb.research_turn import MAX_WALL_SECONDS

REPO = Path(__file__).resolve().parents[2]
SUITE = REPO / "evals" / "roundtrip" / "hea98-research-report.yaml"
LANE_OVERHEAD_S = 120.0  # rtpool suite_job_cap_overhead_s (lane/model load)


def test_hea98_suite_loads_with_research_report_marker() -> None:
    suite = load_suite(SUITE)
    assert suite.name == "hea98-research-report"
    assert len(suite.cases) == 2
    assert suite.cases[0].required_tool == "research_report"


def test_hea98_case_caps_exceed_research_budget_plus_lane_overhead() -> None:
    suite = load_suite(SUITE)
    floor = float(MAX_WALL_SECONDS) + LANE_OVERHEAD_S
    for case in suite.cases:
        assert case.max_latency_s > floor, (case.name, case.max_latency_s, floor)
        assert case.reply_timeout_s > floor, (case.name, case.reply_timeout_s, floor)


def test_hea98_pool_wall_cap_covers_every_case_running_its_full_cap() -> None:
    # rtpool's per-suite wall cap must fit all cases at their case cap, so a job that runs the
    # full research budget on each case still ends with its real verdict.
    suite = load_suite(SUITE)
    pool_wall_cap_s = 1500.0  # rtpool config suite_job_caps_s["hea98-research-report"]
    assert pool_wall_cap_s > sum(c.reply_timeout_s for c in suite.cases) + LANE_OVERHEAD_S
