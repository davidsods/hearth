"""Small, on-demand day plans over supplied intervals. No data access or actions."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

Interval = tuple[datetime, datetime]
MAX_TASKS = 12  # At most 4096 subsets in the exact search.


@dataclass(frozen=True)
class Task:
    key: str
    minutes: int | None
    deadline: datetime | None = None


@dataclass(frozen=True)
class Block:
    task: Task
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Unplaced:
    task: Task
    reason: str
    largest_gap: timedelta
    shortfall: timedelta | None


@dataclass(frozen=True)
class Plan:
    blocks: tuple[Block, ...]
    unplaced: tuple[Unplaced, ...]
    slack: timedelta
    partial_coverage: bool


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("timezone required")
    instant = value.astimezone(UTC)
    if instant.astimezone(value.tzinfo) != value:
        raise ValueError("nonexistent local time")
    return instant


def _gaps(start: datetime, stop: datetime, occupied: list[Interval]) -> list[Interval]:
    cursor = start
    free = []
    for left, right in sorted(occupied):
        if right <= left:
            raise ValueError("invalid interval")
        if cursor < min(stop, left):
            free.append((cursor, min(stop, left)))
        cursor = max(cursor, right)
    if cursor < stop:
        free.append((cursor, stop))
    return free


def plan_day(
    window: Interval,
    tasks: tuple[Task, ...],
    *,
    busy: tuple[Interval, ...],
    no_work: tuple[Interval, ...] = (),
    partial_coverage: bool = True,
) -> Plan:
    """Prefer deadlines in order (input order breaks ties), then most tasks.

    Use elapsed minutes and half-open intervals. Shortfalls describe the
    largest contiguous space left before each cutoff in the returned plan.
    """
    start, stop = map(_utc, window)
    zone = window[0].tzinfo
    if start >= stop:
        raise ValueError("invalid window")
    if len(tasks) > MAX_TASKS:
        raise ValueError(f"at most {MAX_TASKS} tasks")
    if len({task.key for task in tasks}) != len(tasks):
        raise ValueError("duplicate task key")
    occupied = [(_utc(a), _utc(b)) for a, b in (*busy, *no_work)]
    free = _gaps(start, stop, occupied)
    deadlines = {i: _utc(t.deadline) for i, t in enumerate(tasks) if t.deadline is not None}
    priority = sorted(deadlines, key=deadlines.__getitem__)
    durations = {}
    for i, task in enumerate(tasks):
        if task.minutes is not None:
            if type(task.minutes) is not int or task.minutes <= 0:
                raise ValueError("expected positive whole minutes")
            durations[i] = timedelta(minutes=task.minutes)

    # For any subset, finishing earlier leaves every later placement possible.
    # Try all orders so a short task can fill a gap before a long deadline task.
    best: dict[int, tuple[datetime, tuple[Block, ...]]] = {0: (start, ())}
    for mask in range(1 << len(tasks)):
        if mask not in best:
            continue
        cursor, blocks = best[mask]
        for i, duration in durations.items():
            target = mask | (1 << i)
            if target == mask:
                continue
            for left, right in free:
                begin = max(cursor, left)
                if min(right, deadlines.get(i, stop)) - begin < duration:
                    continue
                end = begin + duration
                if target not in best or end < best[target][0]:
                    block = Block(tasks[i], begin.astimezone(zone), end.astimezone(zone))
                    best[target] = end, (*blocks, block)
                break

    def rank(mask: int):
        return tuple(bool(mask & (1 << i)) for i in priority), mask.bit_count(), -mask

    chosen = max(best, key=rank)
    blocks = best[chosen][1]
    occupied.extend((_utc(b.start), _utc(b.end)) for b in blocks)
    remaining = _gaps(start, stop, occupied)
    zero = timedelta()
    slack = sum((b - a for a, b in remaining), zero)
    unplaced = []
    for i, task in enumerate(tasks):
        if chosen & (1 << i):
            continue
        limit = deadlines.get(i, stop)
        gap = max((min(b, limit) - a for a, b in remaining if a < limit), default=zero)
        if i not in durations:
            unplaced.append(Unplaced(task, "duration_required", gap, None))
        else:
            reason = "deadline_passed" if limit <= start else "no_contiguous_slot"
            unplaced.append(Unplaced(task, reason, gap, durations[i] - gap))
    return Plan(blocks, tuple(unplaced), slack, partial_coverage)
