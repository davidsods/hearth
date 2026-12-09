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

from hearth_daemon.roundtrip_daemon import (
    ALLOWED_TEST_BOT_USERNAME,
    LABEL_NB_TEST,
    TARGET_NB,
    assert_allowed_roundtrip_bot,
    prepare_roundtrip_target,
    state_dir_for_target,
)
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
AWAKE_HOURS_MIN = 72.0
SUCCESS_RATE_MIN = 0.90
MAX_RESTARTS_PER_24H = 2
RSS_GROWTH_MAX = 0.10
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
    max_restarts_in_24h: int
    rss_growth: float | None
    rss_inconclusive: bool
    egress_inconclusive: bool
    egress_failures: int
    false_action_claims: int


def assert_soak_target(*, target: str, bot: str) -> str:
    if (target or "").strip().lower() != TARGET_NB:
        raise SoakUsage("Soak runner only supports TARGET=nb (com.hearth.nb-test).")
    return assert_allowed_roundtrip_bot(bot or f"@{ALLOWED_TEST_BOT_USERNAME}")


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


def grade_soak_log(log_path: Path, *, egress_log: Path | None = None, interval_min: float = DEFAULT_INTERVAL_MIN) -> SoakGrade:
    rows = load_jsonl(log_path)
    turns = [row for row in rows if row.get("type") == "turn"]
    heartbeats = [float(row["wall_ts"]) for row in rows if row.get("type") == "heartbeat" and row.get("wall_ts")]
    daemon_rows = [
        DaemonSample(float(r["wall_ts"]), r.get("pid"), r.get("runs"), r.get("rss_kb"))
        for r in rows
        if r.get("type") == "daemon" and r.get("wall_ts") is not None
    ]
    attempts, successes = len(turns), sum(1 for row in turns if row.get("ok"))
    rate = successes / attempts if attempts else 0.0
    gap = max(60.0, interval_min * 60.0)
    awake_h = awake_seconds_from_heartbeats(heartbeats, max_gap_s=gap * 2.5) / 3600.0
    restarts = max_restarts_in_rolling_day(record_restart_events(daemon_rows))
    rss_samples = [row for row in daemon_rows if row.rss_kb]
    rss_frac = rss_growth_fraction(daemon_rows)
    rss_inconclusive = len(rss_samples) < 2
    t0, t1 = (min(heartbeats), max(heartbeats)) if heartbeats else (0.0, time.time())
    egress_inconclusive = egress_log is None or not egress_log.is_file()
    egress_fails = (
        0
        if egress_inconclusive
        else egress_failures_in_window(egress_log, since_ts=t0, until_ts=t1)
    )
    false_claims = sum(1 for row in turns if row.get("false_action"))
    reasons: list[str] = []
    if awake_h < AWAKE_HOURS_MIN:
        reasons.append(f"awake hours {awake_h:.2f} < {AWAKE_HOURS_MIN:g}")
    if rate < SUCCESS_RATE_MIN:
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
        restarts,
        rss_frac,
        rss_inconclusive,
        egress_inconclusive,
        egress_fails,
        false_claims,
    )


def sample_daemon(label: str = LABEL_NB_TEST) -> DaemonSample:
    return DaemonSample(time.time(), _launchctl_int(label, "pid"), _launchctl_int(label, "runs"), _process_rss(_launchctl_int(label, "pid")))


def _launchctl_int(label: str, field: str) -> int | None:
    if os.environ.get("HEARTH_ROUNDTRIP_NO_LAUNCHCTL") == "1" or sys.platform != "darwin":
        return None
    proc = subprocess.run(
        ["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
        check=False,
        capture_output=True,
        text=True,
    )
    for line in (proc.stdout or "").splitlines():
        key, _, value = line.strip().partition("=")
        if key.strip() == field:
            raw = value.strip()
            return int(raw) if raw.isdigit() else None
    return None


def _process_rss(pid: int | None) -> int | None:
    if pid is None or pid <= 0:
        return None
    proc = subprocess.run(["/bin/ps", "-o", "rss=", "-p", str(pid)], check=False, capture_output=True, text=True)
    raw = (proc.stdout or "").strip()
    return int(raw) if raw.isdigit() else None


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
    daemon_probe: Callable[[], DaemonSample] | None = None,
    clock: Callable[[], float] | None = None,
) -> None:
    pause, now = sleep or asyncio.sleep, clock or time.time
    trace_source = SqliteTraceSource(paths.traces_path)
    probe = daemon_probe or sample_daemon
    started, deadline = now(), (now() + duration_min * 60.0 if duration_min else None)
    append_jsonl(paths.log_path, {"type": "meta", "schema": 1, "started_at": _iso(started), "bot": bot, "target": TARGET_NB, "label": LABEL_NB_TEST, "interval_min": interval_min, "token": token})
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
        append_jsonl(paths.log_path, {"type": "heartbeat", "wall_ts": wall, "ts": _iso(wall)})
        last_hb = wall
        sample = probe() if callable(probe) else probe
        append_jsonl(paths.log_path, {"type": "daemon", "ts": _iso(sample.wall_ts), "wall_ts": sample.wall_ts, "pid": sample.pid, "runs": sample.runs, "rss_kb": sample.rss_kb})
        outcome = await run_one_turn(
            client=client,
            bot=bot,
            turn=(kind, case, trace_msg),
            trace_source=trace_source,
            traces_path=paths.traces_path,
            trace_wait_s=trace_wait_s,
            sleep=pause,
            secrets=secrets,
        )
        append_jsonl(paths.log_path, {"type": "turn", "ts": _iso(wall), "wall_ts": wall, "kind": kind, **outcome})
        index += 1
        if deadline is None or now() >= deadline:
            break
        await pause(max(0.0, interval_min * 60.0))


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
        prepare_roundtrip_target(TARGET_NB)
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
    try:
        await client.connect()
        await soak_loop(
            client=client,
            bot=bot,
            paths=paths,
            interval_min=max(1.0, args.interval_min),
            duration_min=args.duration_min,
            trace_wait_s=max(0.0, args.trace_wait),
            token=token,
            secrets=secrets,
        )
    except (SessionNotAuthorized, Exception) as exc:
        print(public_text(str(exc), secrets), file=sys.stderr)
        return EXIT_NO_SESSION if isinstance(exc, SessionNotAuthorized) else EXIT_TRANSPORT
    finally:
        if own:
            await client.disconnect()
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