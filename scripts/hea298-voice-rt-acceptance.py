#!/usr/bin/env python3
"""HEA-298 acceptance: three live voice round trips plus the hearth.db row and audio checks.

One exit code covers everything: 0 only if each round trip passes, each lane stored
exactly one user + assistant pair since the run started, the stored assistant reply
matches the reply the round trip observed, and no audio remains under inbound-tmp.

Usage:
  python3 scripts/hea298-voice-rt-acceptance.py \\
    --lane two_plus_two=BOT0,DATA_DIR0 --lane silence=BOT1,DATA_DIR1 --lane noise=BOT2,DATA_DIR2

Runs scripts/telegram_roundtrip.py for each case sequentially. Use --skip-run with
--report-dir to grade reports that were already produced (for example by rtpool);
then pass --since with the time the round trips started.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASES = ("two_plus_two", "silence", "noise")
CHECKER = ROOT / "scripts" / "hea298-voice-rt-rows.py"
RUNNER = ROOT / "scripts" / "telegram_roundtrip.py"


def parse_lane(value: str) -> tuple[str, str, Path]:
    case, sep, rest = value.partition("=")
    bot, sep2, data_dir = rest.partition(",")
    if not sep or not sep2 or case not in CASES or not bot or not data_dir:
        raise argparse.ArgumentTypeError("expected CASE=BOT,DATA_DIR")
    return case, bot.lstrip("@"), Path(data_dir).expanduser()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lane", type=parse_lane, action="append", required=True, metavar="CASE=BOT,DATA_DIR")
    parser.add_argument("--report-dir", type=Path, default=None)
    parser.add_argument("--skip-run", action="store_true", help="grade existing reports in --report-dir")
    parser.add_argument("--since", default=None, help="ISO start time (required with --skip-run)")
    parser.add_argument("--target", default="nb")
    args = parser.parse_args()
    lanes = {case: (bot, data_dir) for case, bot, data_dir in args.lane}
    if sorted(lanes) != sorted(CASES):
        parser.error("give one --lane for each of two_plus_two, silence and noise")
    report_dir = (args.report_dir or Path.home() / ".hearth" / "hea298-reports").expanduser()
    report_dir.mkdir(parents=True, exist_ok=True)

    if args.skip_run:
        if not args.since:
            parser.error("--skip-run requires --since")
        since = args.since
    else:
        since = datetime.now(timezone.utc).isoformat()

    failed = False
    reports: dict[str, Path] = {}
    for case in CASES:
        bot, _ = lanes[case]
        suite = "voice-" + case.replace("_", "-")
        report = report_dir / f"{suite}.json"
        reports[case] = report
        if args.skip_run:
            continue
        report.unlink(missing_ok=True)
        proc = subprocess.run(
            [sys.executable, str(RUNNER), "run", "--cases", suite, "--bot", bot,
             "--target", args.target, "--report", str(report), "--repeats", "1"],
            cwd=ROOT,
        )
        print(f"ROUNDTRIP {case}: exit {proc.returncode}")
        if proc.returncode != 0:
            failed = True

    cmd = [sys.executable, str(CHECKER), "--since", since]
    for case in CASES:
        _, data_dir = lanes[case]
        cmd += ["--check", f"{case}={data_dir / 'nb' / 'hearth.db'}:{data_dir}"]
        cmd += ["--report-check", f"{case}={reports[case]}"]
    check = subprocess.run(cmd, cwd=ROOT)
    if check.returncode != 0:
        failed = True
    print("HEA-298 ACCEPTANCE:", "FAIL" if failed else "PASS")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
