"""Hermetic tests for HEA-181 nb-test Telegram soak runner."""

from __future__ import annotations

import asyncio
import io
import json
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for extra in (REPO / "hearth-nb" / "src", REPO / "hearth-nb-dev" / "src"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from hearth_nb.egress_policy import count_failures_in_window, summarize
from hearth_nb_dev.telegram_roundtrip import InboundReply, RoundtripCase, Credentials
from hearth_nb_dev.telethon_session_lock import TelethonSessionLock
from hearth_nb_dev.telegram_soak import (
    AWAKE_HOURS_MIN,
    DEFAULT_LANE_LABEL,
    DaemonSample,
    SoakDaemonTargets,
    SoakPaths,
    SoakUsage,
    TURN_ROTATION,
    assert_soak_daemon_label,
    assert_soak_target,
    awake_seconds_from_heartbeats,
    build_turn,
    detect_serving_daemon,
    detect_sleep_gaps,
    egress_failures_in_window,
    execute,
    false_action_failures,
    grade_soak_log,
    max_restarts_in_rolling_day,
    record_restart_events,
    rss_growth_fraction,
    soak_daemon_targets,
    soak_loop,
)
from hearth_nb_dev import telegram_soak as soak_mod

_TELEGRAM_IP = "149.154.166.110"
_TS0 = "2026-12-05T12:00:00Z"
_TS1 = "2026-12-05T12:00:01Z"
_TS2 = "2026-12-05T12:00:02Z"


def _epoch(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


class FakeClient:
    def __init__(
        self,
        *,
        connect_error: Exception | None = None,
        send_error: Exception | None = None,
    ) -> None:
        self.connect_error = connect_error
        self.send_error = send_error
        self.calls = 0

    async def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error

    async def disconnect(self) -> None:
        return None

    async def send_case_and_wait(self, bot: str, case: RoundtripCase) -> InboundReply:
        del bot, case
        self.calls += 1
        if self.send_error is not None:
            raise self.send_error
        return InboundReply(text="Hello!", latency_s=1.0, sent_at=time.time())


class FakeClock:
    def __init__(self, start: float = 1.7e9) -> None:
        self.value = start

    def now(self) -> float:
        self.value += 0.5
        return self.value


class _CredsWithSecret:
    def load(self) -> Credentials:
        return Credentials(api_id=1, api_hash="super-secret-api-hash-value", session="x" * 40)

    def secrets(self) -> list[str]:
        return ["super-secret-api-hash-value"]


def test_guard_and_rotation() -> None:
    assert assert_soak_target(target="nb", bot="@hearth_test_davidsods_bot").startswith("@")
    with pytest.raises(SoakUsage):
        assert_soak_target(target="old", bot="@hearth_test_davidsods_bot")
    with pytest.raises(SoakUsage):
        assert_soak_daemon_label("com.hearth.nb")
    with pytest.raises(SoakUsage):
        soak_daemon_targets(nb_test_label="com.hearth.daemon")
    kind, case, _msg = build_turn("tok", "web_question")
    assert kind == "web_question" and case.required_tool == "search_web"
    assert [build_turn("t", k)[0] for k in TURN_ROTATION] == list(TURN_ROTATION)


def test_awake_hours_grading_thresholds(tmp_path: Path) -> None:
    base = 1.7e9
    interval = 600.0
    long_beats = [base + interval * i for i in range(int(AWAKE_HOURS_MIN * 6) + 2)]
    short_beats = [base + interval * i for i in range(10)]
    assert awake_seconds_from_heartbeats(long_beats, max_gap_s=1800) / 3600.0 >= AWAKE_HOURS_MIN
    egress = tmp_path / "egress-empty.jsonl"
    egress.write_text("", encoding="utf-8")
    pass_log = _write_log(tmp_path, "pass-awake", beats=long_beats, success=1.0)
    fail_log = _write_log(tmp_path, "fail-awake", beats=short_beats, success=1.0)
    assert grade_soak_log(pass_log, egress_log=egress).passed
    assert not grade_soak_log(fail_log, egress_log=egress).passed
    assert detect_sleep_gaps(long_beats + [long_beats[-1] + 7200], expected_gap_s=600, sleep_threshold_s=2000)


def test_restart_and_rss_grading(tmp_path: Path) -> None:
    events = record_restart_events([DaemonSample(i, 10, i + 1, 1000) for i in range(4)])
    assert max_restarts_in_rolling_day(events) == 3
    log = _write_log(tmp_path, "restart", success=1.0, awake_h=80, restart_events=3)
    grade = grade_soak_log(log)
    assert not grade.passed and any("restarts" in r for r in grade.reasons)
    assert not grade_soak_log(_write_log(tmp_path, "rate", success=0.89, awake_h=80)).passed
    log3 = _write_log(tmp_path, "rss", success=1.0, awake_h=80, rss_end=111_000)
    assert rss_growth_fraction([DaemonSample(1, 1, 1, 100_000), DaemonSample(2, 1, 1, 111_000)]) == 0.11
    assert not grade_soak_log(log3).passed


def test_rss_inconclusive_when_no_daemon_samples(tmp_path: Path) -> None:
    log = _write_log(tmp_path, "no-rss", success=1.0, awake_h=80, include_daemon=False)
    grade = grade_soak_log(log)
    assert grade.rss_inconclusive
    assert not grade.passed
    assert any("inconclusive" in reason for reason in grade.reasons)


def test_egress_blocked_and_telegram_sampler_not_failures(tmp_path: Path) -> None:
    egress = tmp_path / "egress-clean.jsonl"
    egress.write_text(
        "\n".join(
            json.dumps(row)
            for row in (
                {
                    "kind": "egress_blocked",
                    "ts": _TS0,
                    "host": "evil.example",
                    "port": 443,
                    "layer": "os",
                    "source": "os-egress",
                },
                {
                    "kind": "channel",
                    "phase": "start",
                    "channel": "telegram",
                    "tool_call_id": "tg-1",
                    "pid": 42,
                    "ts": _TS0,
                    "egress_hosts": ["api.telegram.org"],
                    "egress_resolved_ips": [_TELEGRAM_IP],
                },
                {
                    "ts": _TS1,
                    "host": _TELEGRAM_IP,
                    "port": 443,
                    "pid": 42,
                    "source": "sampler",
                    "resolved": _TELEGRAM_IP,
                },
                {
                    "kind": "channel",
                    "phase": "end",
                    "channel": "telegram",
                    "tool_call_id": "tg-1",
                    "pid": 42,
                    "ts": _TS2,
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(egress) == 0
    window = (_epoch("2026-12-05T11:59:00Z"), _epoch("2026-12-05T12:05:00Z"))
    assert count_failures_in_window(egress, since_ts=window[0], until_ts=window[1]) == 0
    center = _epoch(_TS1)
    soak_log = _write_log(
        tmp_path,
        "egress-pass",
        success=1.0,
        awake_h=AWAKE_HOURS_MIN,
        beats=[center - 3600 + i * 600 for i in range(int(AWAKE_HOURS_MIN * 6) + 2)],
    )
    assert grade_soak_log(soak_log, egress_log=egress).passed


def test_egress_fail_with_caller_set(tmp_path: Path) -> None:
    egress = tmp_path / "egress-fail.jsonl"
    egress.write_text(
        json.dumps(
            {
                "ts": _TS1,
                "host": "evil.example",
                "port": 443,
                "pid": 42,
                "caller": "hearth_nb.modules.telegram",
                "source": "audit-hook",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert summarize(egress) == 1
    window = (_epoch("2026-12-05T11:59:00Z"), _epoch("2026-12-05T12:05:00Z"))
    assert egress_failures_in_window(egress, since_ts=window[0], until_ts=window[1]) == 1


@pytest.mark.asyncio
async def test_soak_loop_redacts_turn_failures_in_jsonl_and_report(tmp_path: Path) -> None:
    secret = "super-secret-api-hash-value"
    paths = SoakPaths(tmp_path / "soak.jsonl", tmp_path / "egress.jsonl", tmp_path / "traces.db")
    paths.egress_log.write_text("", encoding="utf-8")
    client = FakeClient(send_error=RuntimeError(f"telegram broke: {secret}"))

    async def fast_sleep(_s: float) -> None:
        return None

    def _detect(_targets: SoakDaemonTargets) -> tuple[str, DaemonSample, Path, Path]:
        return "com.hearth.nb-test", DaemonSample(time.time(), 9, 1, 50_000), paths.traces_path, paths.egress_log

    await soak_loop(
        client=client,
        bot="@hearth_test_davidsods_bot",
        paths=paths,
        interval_min=10,
        duration_min=0.01,
        trace_wait_s=0.0,
        token="tok",
        secrets=[secret],
        sleep=fast_sleep,
        detect_daemon=_detect,
    )
    log_text = paths.log_path.read_text(encoding="utf-8")
    assert secret not in log_text
    turn_rows = [
        json.loads(line) for line in log_text.splitlines() if json.loads(line).get("type") == "turn"
    ]
    assert turn_rows and not turn_rows[0]["ok"]
    assert "<REDACTED>" in turn_rows[0]["failures"][0]

    out = io.StringIO()
    with redirect_stdout(out):
        code = execute(["report", "--log", str(paths.log_path), "--egress-log", str(paths.egress_log)])
    report = out.getvalue()
    assert code == 1
    assert secret not in report


def test_grade_fails_when_egress_log_missing(tmp_path: Path) -> None:
    log = _write_log(tmp_path, "no-egress", success=1.0, awake_h=AWAKE_HOURS_MIN)
    missing = tmp_path / "missing-egress.jsonl"
    grade = grade_soak_log(log, egress_log=missing)
    assert grade.egress_inconclusive
    assert not grade.passed
    assert any("egress inconclusive" in reason for reason in grade.reasons)

    out = io.StringIO()
    with redirect_stdout(out):
        execute(["report", "--log", str(log), "--egress-log", str(missing)])
    assert "egress_failures=inconclusive" in out.getvalue()


def test_false_action_integrated_grading(tmp_path: Path) -> None:
    trace = {"tools_invoked": ["add_reminder"]}
    assert false_action_failures("reminder_cancel", "Reminder cancelled.", trace)
    log = _write_log(tmp_path, "false-action", success=1.0, awake_h=80, false_actions=1)
    grade = grade_soak_log(log)
    assert not grade.passed
    assert grade.false_action_claims == 1


def test_cmd_run_redacts_secrets_in_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "super-secret-api-hash-value"
    log_path = tmp_path / "soak.jsonl"

    class FailingClient(FakeClient):
        async def connect(self) -> None:
            raise RuntimeError(f"boom token={secret}")

    monkeypatch.setattr(soak_mod, "build_raw_telethon", lambda _creds: object())
    monkeypatch.setattr(soak_mod, "TelethonRoundTripClient", lambda *_a, **_k: FailingClient())

    buf = io.StringIO()
    with redirect_stderr(buf):
        code = soak_mod.execute(
            ["run", "--duration-min", "0.01", "--log", str(log_path)],
            credential_store=_CredsWithSecret(),  # type: ignore[arg-type]
        )
    err = buf.getvalue()
    assert code == soak_mod.EXIT_TRANSPORT
    assert secret not in err
    assert "<REDACTED>" in err


@pytest.mark.asyncio
async def test_soak_loop_writes_turns(tmp_path: Path) -> None:
    paths = SoakPaths(tmp_path / "soak.jsonl", tmp_path / "egress.jsonl", tmp_path / "traces.db")
    clock = FakeClock()

    async def fast_sleep(_s: float) -> None:
        return None

    def _detect(_targets: SoakDaemonTargets) -> tuple[str, DaemonSample, Path, Path]:
        return "com.hearth.nb-test", DaemonSample(clock.now(), 9, 1, 50_000), paths.traces_path, paths.egress_log

    await soak_loop(
        client=FakeClient(),
        bot="@hearth_test_davidsods_bot",
        paths=paths,
        interval_min=10,
        duration_min=0.01,
        trace_wait_s=0.0,
        token="tok",
        sleep=fast_sleep,
        detect_daemon=_detect,
        clock=clock.now,
    )
    rows = [json.loads(line) for line in paths.log_path.read_text(encoding="utf-8").splitlines()]
    assert [r for r in rows if r.get("type") == "turn"][0]["kind"] == TURN_ROTATION[0]


def _soak_detect(paths: SoakPaths, clock: FakeClock):
    def _detect(_targets: SoakDaemonTargets) -> tuple[str, DaemonSample, Path, Path]:
        return "com.hearth.nb-test", DaemonSample(clock.now(), 9, 1, 50_000), paths.traces_path, paths.egress_log

    return _detect


@pytest.mark.asyncio
async def test_soak_loop_without_duration_keeps_looping(tmp_path: Path) -> None:
    paths = SoakPaths(tmp_path / "soak.jsonl", tmp_path / "egress.jsonl", tmp_path / "traces.db")
    paths.egress_log.write_text("", encoding="utf-8")
    clock = FakeClock()
    client = FakeClient()

    sleeps: list[float] = []

    async def fast_sleep(s: float) -> None:
        sleeps.append(s)

    await soak_loop(
        client=client,
        bot="@hearth_test_davidsods_bot",
        paths=paths,
        interval_min=10,
        duration_min=None,
        trace_wait_s=0.0,
        token="tok",
        sleep=fast_sleep,
        detect_daemon=_soak_detect(paths, clock),
        clock=clock.now,
        max_turns=2,
    )
    rows = [json.loads(line) for line in paths.log_path.read_text(encoding="utf-8").splitlines()]
    turns = [row for row in rows if row.get("type") == "turn"]
    assert len(turns) == 2
    assert client.calls == 2
    assert 600.0 in sleeps  # interval between turns (10 min)


@pytest.mark.asyncio
async def test_soak_loop_sleep_clamped_to_deadline(tmp_path: Path) -> None:
    paths = SoakPaths(tmp_path / "soak.jsonl", tmp_path / "egress.jsonl", tmp_path / "traces.db")
    paths.egress_log.write_text("", encoding="utf-8")

    class SimClock:
        def __init__(self) -> None:
            self.value = 1.7e9

        def now(self) -> float:
            return self.value

    sim = SimClock()
    start = sim.value
    sleeps: list[float] = []

    async def sim_sleep(s: float) -> None:
        sleeps.append(s)
        sim.value += s

    # Deadline (5 min) falls inside the 10 min interval.
    await soak_loop(
        client=FakeClient(),
        bot="@hearth_test_davidsods_bot",
        paths=paths,
        interval_min=10,
        duration_min=5,
        trace_wait_s=0.0,
        token="tok",
        sleep=sim_sleep,
        detect_daemon=_soak_detect(paths, sim),
        clock=sim.now,
    )
    deadline = 5 * 60.0
    assert sleeps and max(sleeps) <= deadline
    assert sim.value - start <= deadline + 1.0
    rows = [json.loads(line) for line in paths.log_path.read_text(encoding="utf-8").splitlines()]
    assert len([r for r in rows if r.get("type") == "turn"]) == 1


def test_next_delay_clamps_and_stops() -> None:
    from hearth_nb_dev.telegram_soak import _next_delay

    assert _next_delay(10, None, lambda: 0.0) == 600.0
    assert _next_delay(10, 100.0, lambda: 40.0) == 60.0
    assert _next_delay(10, 1000.0, lambda: 40.0) == 600.0
    assert _next_delay(10, 100.0, lambda: 100.0) is None


@pytest.mark.asyncio
async def test_soak_loop_duration_stops_at_deadline(tmp_path: Path) -> None:
    paths = SoakPaths(tmp_path / "soak.jsonl", tmp_path / "egress.jsonl", tmp_path / "traces.db")
    paths.egress_log.write_text("", encoding="utf-8")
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
        detect_daemon=_soak_detect(paths, clock),
        clock=clock.now,
    )
    rows = [json.loads(line) for line in paths.log_path.read_text(encoding="utf-8").splitlines()]
    assert len([row for row in rows if row.get("type") == "turn"]) == 1


def test_report_command_negative_control(tmp_path: Path) -> None:
    log = _write_log(tmp_path, "report-fail", success=0.89, awake_h=80)
    assert execute(["report", "--log", str(log)]) == 1


@pytest.mark.asyncio
async def test_rtpool_concurrency_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hearth_daemon.roundtrip_daemon as rt

    def _no_prepare(_target: str) -> None:
        raise AssertionError("prepare_roundtrip_target must not run during soak")

    monkeypatch.setattr(rt, "prepare_roundtrip_target", _no_prepare)
    async def _noop(**_kwargs: object) -> None:
        return None

    monkeypatch.setattr(soak_mod, "soak_loop", _noop)
    assert (
        await soak_mod._cmd_run(
            soak_mod._parser().parse_args(["run", "--duration-min", "0.01"]),
            client=FakeClient(),
            store=_CredsWithSecret(),  # type: ignore[arg-type]
        )
        == soak_mod.EXIT_OK
    )
    lock_path = tmp_path / "session.lock"
    first, second = TelethonSessionLock(lock_path), TelethonSessionLock(lock_path)
    assert first.try_acquire() and not second.try_acquire()
    first.release()
    assert second.try_acquire()
    second.release()
    targets = soak_daemon_targets()
    label, _sample, traces, _egress = detect_serving_daemon(
        targets,
        is_serving=lambda lbl: lbl == DEFAULT_LANE_LABEL or lbl == targets.nb_test_label,
        probe=lambda _lbl: DaemonSample(1.0, 1, 1, 1),
    )
    assert label == DEFAULT_LANE_LABEL and "hearth-workers" in str(traces)
    switch_log = _write_log(
        tmp_path,
        "label-switch",
        success=1.0,
        awake_h=80,
        daemon_rows=[("com.hearth.nb-test", 1, 11, 100_000), (DEFAULT_LANE_LABEL, 2, 21, 101_000), (DEFAULT_LANE_LABEL, 3, 21, 102_000)],
    )
    assert grade_soak_log(switch_log).max_restarts_in_24h == 0
    skip_log = _write_log(tmp_path, "many-skips", success=1.0, awake_h=AWAKE_HOURS_MIN, skipped=15, turns=85)
    skip_grade = grade_soak_log(skip_log)
    assert not skip_grade.passed and skip_grade.skipped_turns == 15
    holder = TelethonSessionLock(lock_path)
    assert holder.try_acquire()
    paths = SoakPaths(tmp_path / "soak.jsonl", tmp_path / "egress.jsonl", tmp_path / "traces.db")
    paths.egress_log.write_text("", encoding="utf-8")
    clock = FakeClock()

    async def fast_sleep(_s: float) -> None:
        return None

    def _detect(_targets: SoakDaemonTargets) -> tuple[str, DaemonSample, Path, Path]:
        return "com.hearth.nb-test", DaemonSample(clock.now(), 1, 1, 100), paths.traces_path, paths.egress_log

    await soak_loop(
        client=FakeClient(),
        bot="@hearth_test_davidsods_bot",
        paths=paths,
        interval_min=10,
        duration_min=0.01,
        trace_wait_s=0.0,
        token="tok",
        sleep=fast_sleep,
        detect_daemon=_detect,
        clock=clock.now,
        session_lock=TelethonSessionLock(lock_path),
        lock_wait_s=0.05,
        per_turn_connect=False,
    )
    holder.release()
    rows = [json.loads(line) for line in paths.log_path.read_text(encoding="utf-8").splitlines()]
    assert any(row.get("type") == "heartbeat" for row in rows)
    assert any(row.get("type") == "skipped" for row in rows)


@pytest.mark.asyncio
async def test_disconnect_error_still_releases_session_lock(tmp_path: Path) -> None:
    class DisconnectFailClient(FakeClient):
        async def disconnect(self) -> None:
            raise RuntimeError("disconnect blew up")

    lock_path = tmp_path / "session.lock"
    lock = TelethonSessionLock(lock_path)
    paths = SoakPaths(tmp_path / "soak.jsonl", tmp_path / "egress.jsonl", tmp_path / "traces.db")
    paths.egress_log.write_text("", encoding="utf-8")

    def _detect(_targets: SoakDaemonTargets) -> tuple[str, DaemonSample, Path, Path]:
        return "com.hearth.nb-test", DaemonSample(time.time(), 1, 1, 100), paths.traces_path, paths.egress_log

    await soak_loop(
        client=DisconnectFailClient(),
        bot="@hearth_test_davidsods_bot",
        paths=paths,
        interval_min=10,
        duration_min=0.01,
        trace_wait_s=0.0,
        token="tok",
        sleep=lambda _s: asyncio.sleep(0),
        detect_daemon=_detect,
        session_lock=lock,
        lock_wait_s=1.0,
        per_turn_connect=True,
    )
    waiter = TelethonSessionLock(lock_path)
    assert waiter.try_acquire()
    waiter.release()
    rows = [json.loads(line) for line in paths.log_path.read_text(encoding="utf-8").splitlines()]
    assert any(row.get("type") == "telethon_disconnect_error" for row in rows)


def test_session_lock_file_mode(tmp_path: Path) -> None:
    lock_path = tmp_path / "nested" / "telethon-session.lock"
    lock = TelethonSessionLock(lock_path)
    assert lock.try_acquire()
    assert oct(lock_path.stat().st_mode & 0o777) == oct(0o600)
    assert oct(lock_path.parent.stat().st_mode & 0o777) == oct(0o700)
    lock.release()


def _write_log(
    tmp_path: Path,
    name: str,
    *,
    success: float,
    awake_h: float = 80.0,
    beats: list[float] | None = None,
    restart_events: int = 0,
    rss_end: int = 105_000,
    include_daemon: bool = True,
    false_actions: int = 0,
    egress_log: Path | None = None,
    skipped: int = 0,
    turns: int | None = None,
    daemon_rows: list[tuple[str, float, int, int]] | None = None,
) -> Path:
    base = 1.7e9
    interval = 600.0
    heartbeats = beats or [base + interval * i for i in range(int(awake_h * 6) + 2)]
    turns_n = turns if turns is not None else 100
    ok_n = int(round(turns_n * success))
    rows: list[dict[str, object]] = [{"type": "meta"}]
    rows += [{"type": "heartbeat", "wall_ts": ts} for ts in heartbeats]
    for index in range(turns_n):
        rows.append(
            {
                "type": "turn",
                "wall_ts": base + index,
                "ok": index < ok_n,
                "false_action": index < false_actions,
            }
        )
    for index in range(skipped):
        rows.append({"type": "skipped", "wall_ts": base + turns_n + index, "kind": "plain_chat"})
    if daemon_rows is not None:
        for label, wall_ts, pid, rss_kb in daemon_rows:
            rows.append(
                {
                    "type": "daemon",
                    "wall_ts": wall_ts,
                    "label": label,
                    "pid": pid,
                    "runs": 1,
                    "rss_kb": rss_kb,
                }
            )
    elif include_daemon:
        runs = 1
        label = "com.hearth.nb-test"
        rows.append(
            {"type": "daemon", "wall_ts": base, "label": label, "pid": 11, "runs": runs, "rss_kb": 100_000}
        )
        for i in range(restart_events):
            runs += 1
            rows.append(
                {
                    "type": "daemon",
                    "wall_ts": base + 3600 * (i + 1),
                    "label": label,
                    "pid": 12 + i,
                    "runs": runs,
                    "rss_kb": rss_end,
                }
            )
        if restart_events == 0:
            rows.append(
                {
                    "type": "daemon",
                    "wall_ts": base + 1000,
                    "label": label,
                    "pid": 11,
                    "runs": 1,
                    "rss_kb": rss_end,
                }
            )
    path = tmp_path / f"{name}.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path

@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, 0.0, -5])
async def test_soak_loop_rejects_non_positive_duration(tmp_path: Path, bad: float) -> None:
    paths = SoakPaths(tmp_path / "soak.jsonl", tmp_path / "egress.jsonl", tmp_path / "traces.db")
    client = FakeClient()

    async def fast_sleep(_s: float) -> None:
        return None

    with pytest.raises(ValueError):
        await soak_loop(
            client=client,
            bot="@hearth_test_davidsods_bot",
            paths=paths,
            interval_min=10,
            duration_min=bad,
            trace_wait_s=0.0,
            token="tok",
            secrets=[],
            sleep=fast_sleep,
        )
    assert client.calls == 0
