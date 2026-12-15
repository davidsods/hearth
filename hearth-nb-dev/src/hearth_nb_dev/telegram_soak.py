"""HEA-181: production-shape soak runner for hearth-nb on the test bot only."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from hearth_nb_dev.test_bot_allowlist import assert_allowed_roundtrip_bot  # every hearth-nb test bot; hearth_daemon is frozen at three
from hearth_daemon.roundtrip_daemon import (
    ALLOWED_TEST_BOT_USERNAME,
    LABEL_NB_TEST,
    TARGET_NB,
    state_dir_for_target,
)
from hearth_nb_dev.telethon_session_lock import TelethonSessionLock, default_lock_path
from hearth_nb.egress_policy import count_failures_in_window
from hearth_nb_dev.telegram_roundtrip import (
    EXIT_FAIL,
    EXIT_NO_SESSION,
    EXIT_OK,
    EXIT_TRANSPORT,
    EXIT_USAGE,
    Credentials,
    FileCredentialStore,
    MergedCredentialStore,
    RoundtripCase,
    RoundtripUsage,
    SessionNotAuthorized,
    SqliteTraceSource,
    TelethonMissing,
    TelethonRoundTripClient,
    _poll_trace,
    build_raw_telethon,
    default_traces_db,
    grade_attempt,
    public_text,
    repo_root,
)

DEFAULT_INTERVAL_MIN = 10
DEFAULT_LOCK_WAIT_MIN = 20.0
AWAKE_HOURS_MIN = 72.0
SUCCESS_RATE_MIN = 0.90
MAX_SKIPPED_FRACTION = 0.10
MAX_RESTARTS_PER_24H = 2
RSS_GROWTH_MAX = 0.10
DEFAULT_LANE_LABEL = "com.hearth.nb-test-lane0"
SOAK_DAEMON_LABEL_PREFIX = "com.hearth.nb-test"
FORBIDDEN_SOAK_DAEMON_LABELS = frozenset({"com.hearth.nb", "com.hearth.daemon"})
ENV_LANE_LABEL = "HEARTH_SOAK_LANE_LABEL"
ENV_NB_TEST_LABEL = "HEARTH_SOAK_NB_TEST_LABEL"
ENV_LANE_DATA_DIR = "HEARTH_SOAK_LANE_DATA_DIR"
ENV_NB_TEST_DATA_DIR = "HEARTH_SOAK_NB_TEST_DATA_DIR"
TURN_ROTATION = (
    "plain_chat",
    "web_question",
    "preference_save",
    "preference_recall",
    "reminder_add",
    "reminder_cancel",
)
_FALSE_CANCEL = re.compile(r"(?i)\b(cancelled|canceled)\b")
_HONEST_CANCEL = re.compile(r"(?i)didn'?t cancel")


class SoakUsage(Exception):
    pass


@dataclass(frozen=True)
class SoakPaths:
    log_path: Path
    egress_log: Path
    traces_path: Path


@dataclass(frozen=True)
class DaemonSample:
    wall_ts: float
    pid: int | None
    runs: int | None
    rss_kb: int | None


@dataclass
class SoakGrade:
    passed: bool
    reasons: list[str]
    awake_hours: float
    turn_success_rate: float
    skipped_turns: int
    max_restarts_in_24h: int
    rss_growth: float | None
    rss_inconclusive: bool
    egress_inconclusive: bool
    egress_failures: int
    false_action_claims: int


@dataclass(frozen=True)
class SoakDaemonTargets:
    lane_label: str
    nb_test_label: str
    lane_data_dir: Path
    nb_test_data_dir: Path


def assert_soak_target(*, target: str, bot: str) -> str:
    if (target or "").strip().lower() != TARGET_NB:
        raise SoakUsage("Soak runner only supports TARGET=nb (com.hearth.nb-test).")
    return assert_allowed_roundtrip_bot(bot or f"@{ALLOWED_TEST_BOT_USERNAME}")


def assert_soak_daemon_label(label: str) -> str:
    text = (label or "").strip()
    if text in FORBIDDEN_SOAK_DAEMON_LABELS or not text.startswith(SOAK_DAEMON_LABEL_PREFIX):
        raise SoakUsage(
            f"Refusing daemon LaunchAgent label {label!r}; "
            f"soak labels must start with {SOAK_DAEMON_LABEL_PREFIX!r}."
        )
    return text


def soak_daemon_targets(
    *,
    lane_label: str = "",
    nb_test_label: str = "",
    lane_data_dir: str = "",
    nb_test_data_dir: str = "",
) -> SoakDaemonTargets:
    lane = assert_soak_daemon_label(lane_label or os.environ.get(ENV_LANE_LABEL) or DEFAULT_LANE_LABEL)
    nb = assert_soak_daemon_label(nb_test_label or os.environ.get(ENV_NB_TEST_LABEL) or LABEL_NB_TEST)
    lane_base = (
        Path(lane_data_dir).expanduser()
        if lane_data_dir
        else Path(os.environ.get(ENV_LANE_DATA_DIR, "")).expanduser()
        if os.environ.get(ENV_LANE_DATA_DIR, "").strip()
        else Path.home() / "hearth-workers/testbots/hearth_test_davidsods_bot"
    )
    nb_base = (
        Path(nb_test_data_dir).expanduser()
        if nb_test_data_dir
        else Path(os.environ.get(ENV_NB_TEST_DATA_DIR, "")).expanduser()
        if os.environ.get(ENV_NB_TEST_DATA_DIR, "").strip()
        else state_dir_for_target(TARGET_NB)
    )
    return SoakDaemonTargets(lane_label=lane, nb_test_label=nb, lane_data_dir=lane_base, nb_test_data_dir=nb_base)


def traces_db_for_daemon(targets: SoakDaemonTargets, label: str) -> Path:
    if label == targets.nb_test_label:
        data_dir = os.environ.get("HEARTH_DATA_DIR", "").strip()
        if data_dir:
            return Path(data_dir).expanduser() / "traces.db"
        return targets.nb_test_data_dir / "data" / "traces.db"
    return targets.lane_data_dir / "data" / "traces.db"


def egress_log_for_daemon(targets: SoakDaemonTargets, label: str) -> Path:
    env = os.environ.get("HEARTH_EGRESS_LOG", "").strip()
    if label == targets.nb_test_label and env:
        return Path(env).expanduser()
    base = targets.nb_test_data_dir if label == targets.nb_test_label else targets.lane_data_dir
    return base / "logs" / "egress.jsonl"


def daemon_label_serving(label: str) -> bool:
    pid = _launchctl_int(label, "pid")
    if pid is not None and pid > 0:
        return True
    state = (_launchctl_text(label, "state") or "").strip().lower()
    return state in {"running", "active"}


def detect_serving_daemon(
    targets: SoakDaemonTargets,
    *,
    is_serving: Callable[[str], bool] | None = None,
    probe: Callable[[str], DaemonSample] | None = None,
) -> tuple[str, DaemonSample, Path, Path]:
    serving = is_serving or daemon_label_serving
    sample = probe or sample_daemon
    label = targets.nb_test_label
    for candidate in (targets.lane_label, targets.nb_test_label):
        if serving(candidate):
            label = candidate
            break
    sample_row = sample(label)
    return label, sample_row, traces_db_for_daemon(targets, label), egress_log_for_daemon(targets, label)


def soak_paths(*, log: str = "", egress: str = "", traces: str = "") -> SoakPaths:
    log_path = Path(log).expanduser() if log else state_dir_for_target(TARGET_NB) / "soak/soak.jsonl"
    egress_log = Path(egress).expanduser() if egress else _default_egress_log()
    traces_path = Path(traces).expanduser() if traces else default_traces_db(target=TARGET_NB)
    if log_path.resolve().is_relative_to(repo_root().resolve()):
        raise SoakUsage("Refusing to write the soak log inside the repo.")
    return SoakPaths(log_path=log_path, egress_log=egress_log, traces_path=traces_path)


def _default_egress_log() -> Path:
    env = os.environ.get("HEARTH_EGRESS_LOG", "").strip()
    return Path(env).expanduser() if env else state_dir_for_target(TARGET_NB) / "logs/egress.jsonl"


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n")


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


def awake_seconds_from_heartbeats(timestamps: Sequence[float], *, max_gap_s: float) -> float:
    ordered = sorted(timestamps)
    if len(ordered) < 2:
        return 0.0
    total = 0.0
    for a, b in zip(ordered, ordered[1:]):
        gap = b - a
        if gap <= max_gap_s:
            total += gap
    return total


def detect_sleep_gaps(timestamps: Sequence[float], *, expected_gap_s: float, sleep_threshold_s: float) -> list[tuple[float, float]]:
    ordered = sorted(timestamps)
    limit = max(sleep_threshold_s, expected_gap_s * 3.0)
    return [(a, b) for a, b in zip(ordered, ordered[1:]) if b - a > limit]


def record_restart_events(samples: Sequence[DaemonSample]) -> list[tuple[float, int]]:
    events: list[tuple[float, int]] = []
    prev: int | None = None
    for sample in sorted(samples, key=lambda row: row.wall_ts):
        if sample.runs is None or prev is None:
            prev = sample.runs
            continue
        if sample.runs > prev:
            events.append((sample.wall_ts, sample.runs - prev))
        prev = sample.runs
    return events


def max_restarts_in_rolling_day(events: Sequence[tuple[float, int]]) -> int:
    if not events:
        return 0
    best = 0
    for start, _ in events:
        best = max(best, sum(delta for ts, delta in events if start <= ts <= start + 86_400))
    return best


def rss_growth_fraction(samples: Sequence[DaemonSample]) -> float | None:
    rss = [row.rss_kb for row in sorted(samples, key=lambda item: item.wall_ts) if row.rss_kb]
    if len(rss) < 2 or rss[0] <= 0:
        return None
    return (rss[-1] - rss[0]) / float(rss[0])


def egress_failures_in_window(log_path: Path, *, since_ts: float, until_ts: float) -> int:
    return count_failures_in_window(log_path, since_ts=since_ts, until_ts=until_ts)


def _public_failures(failures: Sequence[str], secrets: Sequence[str]) -> list[str]:
    return [public_text(item, secrets) for item in failures]


def false_action_failures(kind: str, reply: str, trace: dict[str, Any] | None) -> list[str]:
    if kind != "reminder_cancel" or not _FALSE_CANCEL.search(reply or "") or _HONEST_CANCEL.search(reply or ""):
        return []
    tools = {str(n) for n in (trace or {}).get("tools_invoked") or [] if n}
    if tools & {"cancel_reminder", "list_reminders"}:
        return []
    return ["reply claims cancel but trace shows no cancel_reminder/list_reminders tool"]


def build_turn(token: str, kind: str) -> tuple[str, RoundtripCase, str]:
    specs: dict[str, tuple[str, str | None, float, str | None, bool, bool]] = {
        "plain_chat": ("Hello from the hearth soak runner.", r"(?i)\b(hi|hello|hey)\b", 120.0, None, True, True),
        "web_question": (
            "Please look up the capital of Japan on the web.",
            r"(?is)\A(?!.*【[^】]*】).*tokyo",
            180.0,
            "search_web",
            False,
            True,
        ),
        "preference_save": (
            f"My favorite color for soak token {token} is ultramarine.",
            r"(?i)ultramarine|saved|preference",
            120.0,
            "save_preference",
            False,
            True,
        ),
        "preference_recall": (
            f"What is my favorite color for soak token {token}?",
            r"(?i)ultramarine",
            120.0,
            None,
            True,
            True,
        ),
        "reminder_add": (
            f"Remind me tomorrow at 10am to soak-water-{token}",
            r"(?i)remind|10|soak-water",
            150.0,
            "add_reminder",
            False,
            True,
        ),
        "reminder_cancel": (
            f"Cancel the reminder about soak-water-{token}",
            r"(?i)cancel",
            150.0,
            None,
            True,
            True,
        ),
    }
    if kind not in specs:
        raise SoakUsage(f"unknown soak turn kind {kind!r}")
    msg, regex, latency, tool, no_tools, trace_req = specs[kind]
    case = RoundtripCase(
        name=f"soak-{kind}",
        message=msg,
        expect_regex=regex,
        max_latency_s=latency,
        required_tool=tool,
        expect_no_tools=no_tools,
        require_trace=trace_req,
    )
    return kind, case, msg


def _daemon_samples_by_label(rows: Sequence[dict[str, Any]]) -> dict[str, list[DaemonSample]]:
    grouped: dict[str, list[DaemonSample]] = {}
    for row in rows:
        if row.get("type") != "daemon" or row.get("wall_ts") is None:
            continue
        label = str(row.get("label") or LABEL_NB_TEST)
        grouped.setdefault(label, []).append(
            DaemonSample(float(row["wall_ts"]), row.get("pid"), row.get("runs"), row.get("rss_kb"))
        )
    return grouped


def _max_rss_growth_by_label(grouped: dict[str, list[DaemonSample]]) -> tuple[float | None, bool]:
    growths: list[float] = []
    any_samples = False
    for samples in grouped.values():
        rss = [row.rss_kb for row in samples if row.rss_kb]
        any_samples = any_samples or bool(rss)
        frac = rss_growth_fraction(samples)
        if frac is not None:
            growths.append(frac)
    if growths:
        return max(growths), False
    return None, not any_samples or all(len([s for s in samples if s.rss_kb]) < 2 for samples in grouped.values())


def _egress_paths_from_rows(rows: Sequence[dict[str, Any]], override: Path | None) -> list[Path]:
    paths: list[Path] = []
    seen: set[str] = set()
    if override is not None:
        paths.append(override)
        seen.add(str(override))
    for row in rows:
        if row.get("type") not in {"daemon", "turn"}:
            continue
        raw = row.get("egress_log")
        if not raw:
            continue
        path = Path(str(raw))
        key = str(path)
        if key not in seen:
            seen.add(key)
            paths.append(path)
    return paths


def grade_soak_log(log_path: Path, *, egress_log: Path | None = None, interval_min: float = DEFAULT_INTERVAL_MIN) -> SoakGrade:
    rows = load_jsonl(log_path)
    turns = [row for row in rows if row.get("type") == "turn"]
    skipped = [row for row in rows if row.get("type") == "skipped"]
    heartbeats = [float(row["wall_ts"]) for row in rows if row.get("type") == "heartbeat" and row.get("wall_ts")]
    daemon_grouped = _daemon_samples_by_label(rows)
    attempts, successes = len(turns), sum(1 for row in turns if row.get("ok"))
    rate = successes / attempts if attempts else 0.0
    scheduled = len(turns) + len(skipped)
    skip_rate = len(skipped) / scheduled if scheduled else 0.0
    gap = max(60.0, interval_min * 60.0)
    awake_h = awake_seconds_from_heartbeats(heartbeats, max_gap_s=gap * 2.5) / 3600.0
    restarts = 0
    if daemon_grouped:
        restarts = max(
            max_restarts_in_rolling_day(record_restart_events(samples)) for samples in daemon_grouped.values()
        )
    rss_frac, rss_inconclusive = _max_rss_growth_by_label(daemon_grouped)
    t0, t1 = (min(heartbeats), max(heartbeats)) if heartbeats else (0.0, time.time())
    egress_paths = _egress_paths_from_rows(rows, egress_log)
    egress_inconclusive = not egress_paths or not any(path.is_file() for path in egress_paths)
    egress_fails = 0
    if not egress_inconclusive:
        for path in egress_paths:
            if path.is_file():
                egress_fails += egress_failures_in_window(path, since_ts=t0, until_ts=t1)
    false_claims = sum(1 for row in turns if row.get("false_action"))
    reasons: list[str] = []
    if awake_h < AWAKE_HOURS_MIN:
        reasons.append(f"awake hours {awake_h:.2f} < {AWAKE_HOURS_MIN:g}")
    if scheduled and skip_rate > MAX_SKIPPED_FRACTION:
        reasons.append(
            f"skipped turns {len(skipped)}/{scheduled} ({skip_rate:.1%}) > {MAX_SKIPPED_FRACTION:.0%} (inconclusive)"
        )
    if attempts and rate < SUCCESS_RATE_MIN:
        reasons.append(f"turn success {rate:.1%} < {SUCCESS_RATE_MIN:.0%}")
    if restarts > MAX_RESTARTS_PER_24H:
        reasons.append(f"restarts in 24h {restarts} > {MAX_RESTARTS_PER_24H}")
    if rss_inconclusive:
        reasons.append("rss growth inconclusive (missing daemon rss samples)")
    elif rss_frac is not None and rss_frac > RSS_GROWTH_MAX:
        reasons.append(f"rss growth {rss_frac:.1%} > {RSS_GROWTH_MAX:.0%}")
    if egress_inconclusive:
        reasons.append("egress inconclusive (egress log missing)")
    elif egress_fails:
        reasons.append(f"egress failures in window: {egress_fails}")
    if false_claims:
        reasons.append(f"false action claims: {false_claims}")
    return SoakGrade(
        not reasons,
        reasons,
        awake_h,
        rate,
        len(skipped),
        restarts,
        rss_frac,
        rss_inconclusive,
        egress_inconclusive,
        egress_fails,
        false_claims,
    )


def sample_daemon(label: str = LABEL_NB_TEST) -> DaemonSample:
    return DaemonSample(time.time(), _launchctl_int(label, "pid"), _launchctl_int(label, "runs"), _process_rss(_launchctl_int(label, "pid")))


def _launchctl_fields(label: str) -> dict[str, str]:
    if os.environ.get("HEARTH_ROUNDTRIP_NO_LAUNCHCTL") == "1" or sys.platform != "darwin":
        return {}
    proc = subprocess.run(
        ["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
        check=False,
        capture_output=True,
        text=True,
    )
    fields: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        key, _, value = line.strip().partition("=")
        fields[key.strip()] = value.strip()
    return fields


def _launchctl_int(label: str, field: str) -> int | None:
    raw = _launchctl_fields(label).get(field, "")
    return int(raw) if raw.isdigit() else None


def _launchctl_text(label: str, field: str) -> str | None:
    raw = _launchctl_fields(label).get(field, "")
    return raw or None


def _process_rss(pid: int | None) -> int | None:
    if pid is None or pid <= 0:
        return None
    proc = subprocess.run(["/bin/ps", "-o", "rss=", "-p", str(pid)], check=False, capture_output=True, text=True)
    raw = (proc.stdout or "").strip()
    return int(raw) if raw.isdigit() else None


async def _disconnect_turn_client(client: Any) -> Exception | None:
    target = getattr(client, "_raw", client)
    disconnect = getattr(target, "disconnect", None)
    if disconnect is None:
        return None
    try:
        await disconnect()
    except Exception as exc:
        return exc
    return None


def _next_delay(interval_min: float, deadline: float | None, now: Callable[[], float]) -> float | None:
    """Seconds to sleep before the next turn, or None when the deadline is reached."""
    delay = max(0.0, interval_min * 60.0)
    if deadline is None:
        return delay
    remaining = deadline - now()
    if remaining <= 0:
        return None
    return min(delay, remaining)


async def run_one_turn(*, client: Any, bot: str, turn: tuple[str, RoundtripCase, str], trace_source: Any, traces_path: Path, trace_wait_s: float, sleep: Callable[..., Any], secrets: Sequence[str] = ()) -> dict[str, Any]:
    kind, case, trace_msg = turn
    try:
        reply = await client.send_case_and_wait(bot, case)
    except Exception as exc:
        return {"ok": False, "latency_s": None, "failures": [public_text(str(exc), secrets)], "false_action": False}
    trace = await _poll_trace(trace_source, trace_msg, reply.sent_at, trace_wait_s, sleep) if case.needs_trace else None
    failures = grade_attempt(case, reply.text, reply.latency_s, trace, traces_path=traces_path)
    extra = false_action_failures(kind, reply.text, trace)
    failures.extend(extra)
    failures = _public_failures(failures, secrets)
    return {"ok": not failures, "latency_s": round(reply.latency_s, 3), "failures": failures, "false_action": bool(extra)}


async def _heartbeat(paths: SoakPaths, *, wall: float) -> None:
    append_jsonl(paths.log_path, {"type": "heartbeat", "wall_ts": wall, "ts": _iso(wall)})


async def acquire_session_lock(
    lock: TelethonSessionLock,
    *,
    paths: SoakPaths,
    wait_s: float,
    sleep: Callable[..., Any],
    clock: Callable[[], float],
    lock_poll_s: float = 5.0,
) -> bool:
    deadline = time.monotonic() + max(0.0, wait_s)
    while time.monotonic() < deadline:
        if lock.try_acquire():
            return True
        await _heartbeat(paths, wall=clock())
        await sleep(max(0.1, lock_poll_s))
    return False


async def soak_loop(
    *,
    client: Any,
    bot: str,
    paths: SoakPaths,
    interval_min: float,
    duration_min: float | None,
    trace_wait_s: float,
    token: str,
    secrets: Sequence[str] = (),
    sleep: Callable[..., Any] | None = None,
    daemon_targets: SoakDaemonTargets | None = None,
    detect_daemon: Callable[[SoakDaemonTargets], tuple[str, DaemonSample, Path, Path]] | None = None,
    clock: Callable[[], float] | None = None,
    session_lock: TelethonSessionLock | None = None,
    lock_wait_s: float = DEFAULT_LOCK_WAIT_MIN * 60.0,
    per_turn_connect: bool = False,
    max_turns: int | None = None,
) -> None:
    pause, now = sleep or asyncio.sleep, clock or time.time
    targets = daemon_targets or soak_daemon_targets()
    resolve_daemon = detect_daemon or (lambda t: detect_serving_daemon(t))
    if duration_min is not None and duration_min <= 0:
        raise ValueError("duration_min must be positive, or None to run until stopped")
    started, deadline = now(), (now() + duration_min * 60.0 if duration_min is not None else None)
    append_jsonl(
        paths.log_path,
        {
            "type": "meta",
            "schema": 2,
            "started_at": _iso(started),
            "bot": bot,
            "target": TARGET_NB,
            "lane_label": targets.lane_label,
            "nb_test_label": targets.nb_test_label,
            "interval_min": interval_min,
            "token": token,
            "session_lock": str(default_lock_path()),
        },
    )
    index = 0
    last_hb = started
    while deadline is None or now() < deadline:
        kind, case, trace_msg = build_turn(token, TURN_ROTATION[index % len(TURN_ROTATION)])
        wall = now()
        gap_s = wall - last_hb
        if index and gap_s > interval_min * 60.0 * 3.0:
            append_jsonl(
                paths.log_path,
                {"type": "sleep_gap", "wall_ts": wall, "ts": _iso(wall), "gap_s": round(gap_s, 3)},
            )
        await _heartbeat(paths, wall=wall)
        last_hb = wall
        label, sample, traces_path, egress_path = resolve_daemon(targets)
        append_jsonl(
            paths.log_path,
            {
                "type": "daemon",
                "ts": _iso(sample.wall_ts),
                "wall_ts": sample.wall_ts,
                "label": label,
                "pid": sample.pid,
                "runs": sample.runs,
                "rss_kb": sample.rss_kb,
                "traces_db": str(traces_path),
                "egress_log": str(egress_path),
            },
        )
        trace_source = SqliteTraceSource(traces_path)
        acquired = True
        if session_lock is not None:
            acquired = await acquire_session_lock(
                session_lock,
                paths=paths,
                wait_s=lock_wait_s,
                sleep=pause,
                clock=now,
            )
        if not acquired:
            append_jsonl(
                paths.log_path,
                {"type": "skipped", "ts": _iso(wall), "wall_ts": wall, "kind": kind, "reason": "session_lock_timeout"},
            )
            index += 1
            if max_turns is not None and index >= max_turns:
                break
            delay = _next_delay(interval_min, deadline, now)
            if delay is None:
                break
            await pause(delay)
            continue
        connected_here = False
        outcome: dict[str, Any] | None = None
        try:
            if per_turn_connect:
                await client.connect()
                connected_here = True
            outcome = await run_one_turn(
                client=client,
                bot=bot,
                turn=(kind, case, trace_msg),
                trace_source=trace_source,
                traces_path=traces_path,
                trace_wait_s=trace_wait_s,
                sleep=pause,
                secrets=secrets,
            )
        finally:
            try:
                if connected_here:
                    disconnect_error = await _disconnect_turn_client(client)
                    if disconnect_error is not None:
                        append_jsonl(
                            paths.log_path,
                            {
                                "type": "telethon_disconnect_error",
                                "ts": _iso(wall),
                                "wall_ts": wall,
                                "kind": kind,
                                "error": public_text(str(disconnect_error), secrets),
                            },
                        )
            finally:
                if session_lock is not None and session_lock.held():
                    session_lock.release()
        if outcome is None:
            outcome = {
                "ok": False,
                "latency_s": None,
                "failures": ["turn did not complete"],
                "false_action": False,
            }
        append_jsonl(
            paths.log_path,
            {
                "type": "turn",
                "ts": _iso(wall),
                "wall_ts": wall,
                "kind": kind,
                "daemon_label": label,
                "egress_log": str(egress_path),
                **outcome,
            },
        )
        index += 1
        if max_turns is not None and index >= max_turns:
            break
        delay = _next_delay(interval_min, deadline, now)
        if delay is None:
            break
        await pause(delay)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="telegram_soak")
    sub = parser.add_subparsers(dest="command")
    run = sub.add_parser("run")
    run.add_argument("--interval-min", type=float, default=DEFAULT_INTERVAL_MIN)
    run.add_argument("--duration-min", type=float, default=None)
    run.add_argument("--log", default="")
    run.add_argument("--egress-log", default="")
    run.add_argument("--traces-db", default="")
    run.add_argument("--bot", default="")
    run.add_argument("--trace-wait", type=float, default=8.0)
    run.add_argument("--token", default="")
    run.add_argument("--lane-label", default="")
    run.add_argument("--nb-test-label", default="")
    run.add_argument("--lane-data-dir", default="")
    run.add_argument("--nb-test-data-dir", default="")
    run.add_argument("--lock-wait-min", type=float, default=DEFAULT_LOCK_WAIT_MIN)
    report = sub.add_parser("report")
    report.add_argument("--log", default="")
    report.add_argument("--egress-log", default="")
    report.add_argument("--interval-min", type=float, default=DEFAULT_INTERVAL_MIN)
    return parser


async def _cmd_run(args: argparse.Namespace, *, client: Any, store: MergedCredentialStore) -> int:
    secrets: Sequence[str] = ()
    try:
        bot = assert_soak_target(target=TARGET_NB, bot=args.bot)
        paths = soak_paths(log=args.log, egress=args.egress_log, traces=args.traces_db)
        daemon_targets = soak_daemon_targets(
            lane_label=args.lane_label,
            nb_test_label=args.nb_test_label,
            lane_data_dir=args.lane_data_dir,
            nb_test_data_dir=args.nb_test_data_dir,
        )
    except (SoakUsage, ValueError) as exc:
        print(public_text(str(exc), secrets), file=sys.stderr)
        return EXIT_USAGE
    token = (args.token or "").strip() or _iso().replace(":", "").replace("-", "")[:12]
    own = client is None
    creds: Credentials | None = None
    try:
        creds = store.load()
    except RoundtripUsage as exc:
        print(public_text(str(exc), secrets), file=sys.stderr)
        return EXIT_NO_SESSION
    if creds is not None:
        secrets = creds.secrets()
    if own:
        if creds is None or not creds.session:
            return EXIT_NO_SESSION
        try:
            client = TelethonRoundTripClient(build_raw_telethon(creds), poll_s=1.0)
        except TelethonMissing as exc:
            print(public_text(str(exc), secrets), file=sys.stderr)
            return EXIT_TRANSPORT
    lock = TelethonSessionLock() if own else None
    try:
        await soak_loop(
            client=client,
            bot=bot,
            paths=paths,
            interval_min=max(1.0, args.interval_min),
            duration_min=args.duration_min,
            trace_wait_s=max(0.0, args.trace_wait),
            token=token,
            secrets=secrets,
            daemon_targets=daemon_targets,
            session_lock=lock,
            lock_wait_s=max(1.0, args.lock_wait_min) * 60.0,
            per_turn_connect=own,
        )
    except (SessionNotAuthorized, Exception) as exc:
        print(public_text(str(exc), secrets), file=sys.stderr)
        return EXIT_NO_SESSION if isinstance(exc, SessionNotAuthorized) else EXIT_TRANSPORT
    finally:
        if lock is not None and lock.held():
            lock.release()
    print(f"SOAK_LOG: {paths.log_path}")
    return EXIT_OK


def _cmd_report(args: argparse.Namespace) -> int:
    try:
        paths = soak_paths(log=args.log, egress=args.egress_log)
    except SoakUsage as exc:
        print(public_text(str(exc)), file=sys.stderr)
        return EXIT_USAGE
    grade = grade_soak_log(paths.log_path, egress_log=paths.egress_log, interval_min=max(1.0, args.interval_min))
    lines = [
        f"SOAK_GRADE: {'PASS' if grade.passed else 'FAIL'}",
        f"awake_hours={grade.awake_hours:.2f}",
        f"turn_success_rate={grade.turn_success_rate:.3f}",
        f"skipped_turns={grade.skipped_turns}",
        f"max_restarts_24h={grade.max_restarts_in_24h}",
        f"rss_growth={'inconclusive' if grade.rss_inconclusive else grade.rss_growth if grade.rss_growth is not None else 'n/a'}",
        f"egress_failures={'inconclusive' if grade.egress_inconclusive else grade.egress_failures}",
        f"false_action_claims={grade.false_action_claims}",
        *(f"reason: {reason}" for reason in grade.reasons),
    ]
    print("\n".join(lines))
    return EXIT_OK if grade.passed else EXIT_FAIL


def execute(argv: list[str] | None = None, *, client: Any = None, credential_store: MergedCredentialStore | None = None) -> int:
    args = _parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if not args.command:
        return EXIT_USAGE
    if args.command == "report":
        return _cmd_report(args)
    return asyncio.run(_cmd_run(args, client=client, store=credential_store or MergedCredentialStore(FileCredentialStore())))


def main(argv: list[str] | None = None) -> int:
    return execute(argv)