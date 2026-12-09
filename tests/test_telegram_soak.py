"""Hermetic tests for HEA-181 nb-test Telegram soak runner."""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for extra in (REPO / "hearth-nb" / "src", REPO / "hearth-nb-dev" / "src"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from hearth_nb_dev.telegram_roundtrip import InboundReply, RoundtripCase
from hearth_nb_dev.telegram_soak import (
    DaemonSample,
    SoakPaths,
    SoakUsage,
    TURN_ROTATION,
    assert_soak_target,
    awake_seconds_from_heartbeats,
    build_turn,
    detect_sleep_gaps,
    egress_failures_in_window,
    execute,
    false_action_failures,
    grade_soak_log,
    max_restarts_in_rolling_day,
    record_restart_events,
    rss_growth_fraction,
    soak_loop,
)


class FakeClient:
    def __init__(self) -> None:
        self.calls = 0

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def send_case_and_wait(self, bot: str, case: RoundtripCase) -> InboundReply:
        del bot, case
        self.calls += 1
        return InboundReply(text="Hello!", latency_s=1.0, sent_at=time.time())


class FakeClock:
    def __init__(self, start: float = 1.7e9) -> None:
        self.value = start

    def now(self) -> float:
        self.value += 0.5
        return self.value


def test_guard_and_rotation() -> None:
    assert assert_soak_target(target="nb", bot="@hearth_test_davidsods_bot").startswith("@")
    with pytest.raises(SoakUsage):
        assert_soak_target(target="old", bot="@hearth_test_davidsods_bot")
    kind, case, _msg = build_turn("tok", "web_question")
    assert kind == "web_question" and case.required_tool == "search_web"
    assert [build_turn("t", k)[0] for k in TURN_ROTATION] == list(TURN_ROTATION)


def test_awake_and_sleep() -> None:
    base = 1.7e9
    beats = [base + 600 * i for i in range(10)]
    assert awake_seconds_from_heartbeats(beats, max_gap_s=1800) == pytest.approx(5400)
    assert detect_sleep_gaps(beats + [beats[-1] + 7200], expected_gap_s=600, sleep_threshold_s=2000)


def test_restart_and_rss_grading(tmp_path: Path) -> None:
    events = record_restart_events([DaemonSample(i, 10, i + 1, 1000) for i in range(4)])
    assert max_restarts_in_rolling_day(events) == 3
    log = _write_log(tmp_path, success=1.0, awake_h=80, restart_events=3)
    grade = grade_soak_log(log)
    assert not grade.passed and any("restarts" in r for r in grade.reasons)
    log2 = _write_log(tmp_path, name="b", success=0.89, awake_h=80)
    assert not grade_soak_log(log2).passed
    log3 = _write_log(tmp_path, name="c", success=0.95, awake_h=80, rss_end=111_000)
    assert rss_growth_fraction([DaemonSample(1, 1, 1, 100_000), DaemonSample(2, 1, 1, 111_000)]) == 0.11
    assert not grade_soak_log(log3).passed


def test_egress_exemption(tmp_path: Path) -> None:
    egress = tmp_path / "egress.jsonl"
    egress.write_text(
        "\n".join(
            json.dumps(row)
            for row in (
                {"kind": "channel", "channel": "telegram", "pid": 42, "ts": "2026-12-05T12:00:00Z"},
                {"ts": "2026-12-05T12:00:01Z", "host": "149.154.166.110", "port": 443, "caller": "telegram"},
                {"ts": "2026-12-05T12:00:02Z", "host": "evil.example", "port": 443},
            )
        )
        + "\n",
        encoding="utf-8",
    )

    def _ts(text: str) -> float:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()

    assert egress_failures_in_window(egress, since_ts=_ts("2026-12-05T11:59:00Z"), until_ts=_ts("2026-12-05T12:05:00Z")) == 1


def test_false_action_and_report(tmp_path: Path) -> None:
    trace = {"tools_invoked": ["add_reminder"]}
    assert false_action_failures("reminder_cancel", "Reminder cancelled.", trace)
    log = _write_log(tmp_path, success=0.89, awake_h=80)
    assert execute(["report", "--log", str(log)]) == 1


@pytest.mark.asyncio
async def test_soak_loop_writes_turns(tmp_path: Path) -> None:
    paths = SoakPaths(tmp_path / "soak.jsonl", tmp_path / "egress.jsonl", tmp_path / "traces.db")
    clock = FakeClock()

    async def fast_sleep(_s: float) -> None:
        return None

    await soak_loop(
        client=FakeClient(),
        bot="@hearth_test_davidsods_bot",
        paths=paths,
        interval_min=10,
        duration_min=0.01,
        trace_wait_s=0.0,
        token="tok",
        sleep=fast_sleep,
        daemon_probe=lambda: DaemonSample(clock.now(), 9, 1, 50_000),
        clock=clock.now,
    )
    rows = [json.loads(line) for line in paths.log_path.read_text(encoding="utf-8").splitlines()]
    assert [r for r in rows if r.get("type") == "turn"][0]["kind"] == TURN_ROTATION[0]


def _write_log(tmp_path: Path, *, name: str = "soak", success: float, awake_h: float, restart_events: int = 0, rss_end: int = 105_000) -> Path:
    base = 1.7e9
    interval = 600.0
    beats = [base + interval * i for i in range(int(awake_h * 6) + 2)]
    turns_n, ok_n = 100, int(round(100 * success))
    rows: list[dict[str, object]] = [{"type": "meta"}]
    rows += [{"type": "heartbeat", "wall_ts": ts} for ts in beats]
    rows += [{"type": "turn", "wall_ts": base + i, "ok": i < ok_n, "false_action": False} for i in range(turns_n)]
    runs = 1
    rows.append({"type": "daemon", "wall_ts": base, "pid": 11, "runs": runs, "rss_kb": 100_000})
    for i in range(restart_events):
        runs += 1
        rows.append({"type": "daemon", "wall_ts": base + 3600 * (i + 1), "pid": 12 + i, "runs": runs, "rss_kb": rss_end})
    if restart_events == 0:
        rows.append({"type": "daemon", "wall_ts": base + 1000, "pid": 11, "runs": 1, "rss_kb": rss_end})
    path = tmp_path / f"{name}.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path