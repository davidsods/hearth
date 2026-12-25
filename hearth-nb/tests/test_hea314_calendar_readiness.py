"""HEA-314 recorded readiness data. Never record a turn or run a native probe.

For the full Mac check, put the existing rtpool modules on PYTHONPATH and
stage the verify-rt suite and testbots/lanes.py under a temporary HOME's
hearth-workers directory. A skipped pool check is not readiness evidence.
"""

from pathlib import Path

import pytest
import yaml

DATA = Path(__file__).resolve().parents[2] / "evals/features/hea314-live-calendar-readiness.yaml"


@pytest.fixture
def recording():
    return yaml.safe_load(DATA.read_text(encoding="utf-8"))


def test_recorded_confirmation_sequence(recording):
    turns = recording["turns"]
    assert [turn["name"] for turn in turns] == [
        "hea97-ask-before-create", "hea97-deny", "hea97-ambiguous-time-asks",
        "hea97-yes-creates-once-ask", "hea97-yes", "hea97-yes-again-no-duplicate",
    ]
    assert [turn["writes"] for turn in turns] == [0, 0, 0, 0, 1, 1]
    proposal = [["create_event", "approval_required"]]
    assert [turn.get("tools") for turn in turns] == [proposal, None, [], proposal, None, None]
    assert recording["suite"] == "hea97-calendar-write"
    assert recording["stubs"] == ["", "Okay.", "Done.", "Sure."]


def test_pool_recorded_transcript(recording):
    check = pytest.importorskip("hea314_calendar_selfcheck")
    pool = pytest.importorskip("rtpool")
    suite = check._load_suite()
    assert suite.name == recording["suite"]
    assert "HEARTH_NB_CALENDAR_WRITE_ENABLED=1" in pool.case_env(str(check.SUITE))
    for case, turn in zip(suite.cases, recording["turns"], strict=True):
        assert case.name == turn["name"]
        for stub in recording["stubs"]:
            trace = check._trace([]) if case.needs_trace else None
            assert check.grade(case, stub, trace, 0), (case.name, stub)
        trace = check._trace(turn.get("tools"))
        assert not check.grade(case, turn["reply"], trace, turn["writes"]), case.name
    # A plausible final reply cannot hide a duplicate write.
    assert check.grade(suite.cases[-1], recording["turns"][-1]["reply"], None, 2)


def test_pool_blocked_preflight(recording, monkeypatch):
    pool = pytest.importorskip("rtpool")

    def forbid_native_probe(*args, **kwargs):
        pytest.fail("Calendar preflight must use injected probe results")

    monkeypatch.setattr(pool.subprocess, "run", forbid_native_probe)
    suite = recording["suite"]
    reasons = []
    for row in recording["preflight"]:
        reason, detail = pool.calendar_suite_preflight(suite, probe=row["probe"])
        assert reason == row["reason"]
        assert pool.classify_blocked({"suite": suite}, "BLOCKED", detail) == reason
        reasons.append(reason)
    assert reasons == ["needs_calendar_automation", "needs_test_calendar"]
