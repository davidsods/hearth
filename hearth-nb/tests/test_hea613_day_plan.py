"""HEA-613 pure planner checks. All inputs are fictional."""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from hearth_nb.day_plan import MAX_TASKS, Block, Task, Unplaced, plan_day

ZONE = ZoneInfo("America/Los_Angeles")
DATA = Path(__file__).resolve().parents[2] / "evals/features/hea613-day-plan.yaml"


def at(hour, minute=0):
    return datetime(2030, 1, 7, hour, minute, tzinfo=ZONE)


def mins(n):
    return timedelta(minutes=n)


WINDOW = (at(9), at(12))
MEETING = (at(10), at(11))
WRITING = Task("Writing", 45, at(12))
CALL = Task("Call", 30)


def recorded(plan):
    lines = [f"{b.task.key} {b.start:%H:%M}–{b.end:%H:%M}." for b in plan.blocks]
    for u in plan.unplaced:
        lines.append(f"{u.task.key} unplaced. Largest gap {u.largest_gap // mins(1)} min, "
                     f"short by {u.shortfall // mins(1)} min.")
    lines.append(f"{plan.slack // mins(1)} min free.")
    if plan.partial_coverage:
        lines.append("Supplied intervals only.")
    return " ".join(lines)


def test_named_replan_preserves_deadline_and_reports_shortfall():
    cases = yaml.safe_load(DATA.read_text())["cases"]
    original = plan_day(WINDOW, (WRITING, CALL), busy=(MEETING,))
    revised = plan_day(WINDOW, (CALL, WRITING), busy=(MEETING, (at(9), at(10))))
    assert revised.blocks == (Block(WRITING, at(11), at(11, 45)),)
    assert revised.unplaced == (Unplaced(CALL, "no_contiguous_slot", mins(15), mins(15)),)
    assert [recorded(original), recorded(revised)] == [c["metadata"]["mock_reply"] for c in cases]
    assert original == plan_day(WINDOW, (WRITING, CALL), busy=(MEETING,))


def test_overlapping_exclusions_and_clipped_edges_count_once():
    plan = plan_day(WINDOW, (CALL,), busy=((at(11, 30), at(13)), (at(8), at(9, 45)), MEETING),
                    no_work=((at(9, 30), at(10, 30)),), partial_coverage=False)
    assert plan.blocks == (Block(CALL, at(11), at(11, 30)),)
    assert not plan.partial_coverage and plan.slack == mins(0)


def test_gap_before_long_task_is_usable():
    plan = plan_day(WINDOW, (WRITING, CALL), busy=((at(9, 30), at(11)),))
    assert plan.blocks == (Block(CALL, at(9), at(9, 30)), Block(WRITING, at(11), at(11, 45)))


def test_fragmentation_is_not_a_split():
    plan = plan_day(WINDOW, (WRITING,), busy=((at(9, 30), at(11, 30)),))
    assert plan.slack == mins(60) and not plan.blocks
    assert plan.unplaced[0].shortfall == mins(15)


def test_missing_duration_past_deadline_and_too_little_time():
    tasks = (Task("Ask", None), Task("Past", 10, at(8)), Task("Soon", 30, at(9, 20)))
    plan = plan_day(WINDOW, tasks, busy=())
    assert not plan.blocks
    assert plan.unplaced == (
        Unplaced(tasks[0], "duration_required", mins(180), None),
        Unplaced(tasks[1], "deadline_passed", mins(0), mins(10)),
        Unplaced(tasks[2], "no_contiguous_slot", mins(20), mins(10)),
    )


def test_no_work_and_no_tasks():
    plan = plan_day(WINDOW, (CALL,), busy=(), no_work=(WINDOW,))
    assert not plan.blocks and plan.unplaced[0].shortfall == mins(30)
    assert plan_day(WINDOW, (), busy=(MEETING,)).slack == mins(120)


def test_cross_zone_deadline_and_gap():
    task = Task("Due", 30, at(10).astimezone(UTC))
    plan = plan_day(WINDOW, (task,), busy=((at(9).astimezone(UTC), at(9, 30)),))
    assert plan.blocks == (Block(task, at(9, 30), at(10)),)
    assert plan.blocks[0].end.tzinfo == ZONE


def test_daylight_saving_gap_and_fold():
    spring = datetime(2030, 3, 10, 1, 45, tzinfo=ZONE)
    plan = plan_day((spring, spring.replace(hour=4)), (CALL,), busy=())
    assert plan.blocks[0].end == spring.replace(hour=3, minute=15)
    with pytest.raises(ValueError):
        plan_day((spring.replace(hour=2), spring.replace(hour=4)), (), busy=())
    fall = datetime(2030, 11, 3, 1, 45, tzinfo=ZONE)
    block = plan_day((fall, fall.replace(hour=2)), (CALL,), busy=()).blocks[0]
    assert block.end.fold == 1 and block.end.minute == 15


@pytest.mark.parametrize("duration", [0, -1, True, 1.5])
def test_invalid_duration(duration):
    with pytest.raises(ValueError):
        plan_day(WINDOW, (Task("Invalid", duration),), busy=())


@pytest.mark.parametrize("window,tasks,busy", [
    (WINDOW[::-1], (), ()), (WINDOW, (), (MEETING[::-1],)),
    (WINDOW, (CALL, CALL), ()), (WINDOW, (Task("Naive", 5, datetime(2030, 1, 7)),), ()),
    (WINDOW, tuple(Task(str(i), 1) for i in range(MAX_TASKS + 1)), ()),
])
def test_reject_invalid_inputs(window, tasks, busy):
    with pytest.raises(ValueError):
        plan_day(window, tasks, busy=busy)
