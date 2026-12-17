#!/usr/bin/env python3
"""Check a lane's stored voice turn and inbound audio cleanup (HEA-298)."""

import argparse
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

CASES = ("two_plus_two", "silence", "noise")
AUDIO_EXTENSIONS = {".ogg", ".wav", ".oga", ".mp3", ".m4a"}
MATH_TRANSCRIPT = re.compile(r"\b(?:two\s+plus\s+two|2\s+plus\s+2|2\s*\+\s*2)\b", re.I)
MATH_ANSWER = re.compile(r"\b(?:four|4)\b", re.I)
# Exact product reply, kept here so the checker needs only the standard library.
NO_SPEECH_REPLY = (
    "I could not make out any speech in that voice note. "
    "Try again closer to the mic or type your message."
)


def _parse_since(value: str):
    from datetime import datetime

    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed


def _row_time(record: dict):
    from datetime import datetime, timezone

    raw = record.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # Stored as local wall-clock time.
        parsed = parsed.astimezone()
    return parsed.astimezone(timezone.utc)


def check_turn(
    db: Path,
    case: str,
    chat_id: int | None,
    since: str | None = None,
    reply: str | None = None,
) -> None:
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        if chat_id is None:
            sessions = conn.execute(
                "SELECT DISTINCT session_key FROM messages "
                "WHERE session_key GLOB 'hearth-nb:*' LIMIT 2"
            ).fetchall()
            if not sessions:
                raise ValueError("no Hearth chat has stored messages")
            if len(sessions) > 1:
                raise ValueError("multiple Hearth chats have stored messages; specify --chat-id")
            session_key = sessions[0][0]
        else:
            session_key = f"hearth-nb:{chat_id}"
        rows = conn.execute(
            "SELECT record FROM messages WHERE session_key = ? ORDER BY position",
            (session_key,),
        ).fetchall()

    records = [json.loads(row[0]) for row in rows]
    if since is not None:
        from datetime import timezone

        cutoff = _parse_since(since)
        if cutoff.tzinfo is None:
            cutoff = cutoff.astimezone()
        cutoff = cutoff.astimezone(timezone.utc)
        recent = []
        for record in records:
            when = _row_time(record) if isinstance(record, dict) else None
            if when is None:
                raise ValueError("stored row has no readable timestamp")
            if when >= cutoff:
                recent.append(record)
        records = recent
    if len(records) != 2:
        raise ValueError(
            f"expected exactly 2 stored rows (1 user + 1 assistant) for this round trip, found {len(records)}"
        )
    user, assistant = records
    for record, role in ((user, "user"), (assistant, "assistant")):
        if not isinstance(record, dict) or record.get("role") != role:
            raise ValueError("expected the final two messages to be user followed by assistant")
        if not isinstance(record.get("content"), str):
            raise ValueError(f"expected text content in the {role} row")
    if case == "two_plus_two":
        if not MATH_TRANSCRIPT.search(user["content"]):
            raise ValueError("user transcript does not mention two plus two")
        if not assistant["content"].strip():
            raise ValueError("assistant reply is empty")
        elif not MATH_ANSWER.search(assistant["content"]):
            raise ValueError("assistant reply does not contain the answer four")
    else:
        if assistant["content"] != NO_SPEECH_REPLY:
            raise ValueError("assistant reply does not match the no-speech reply")
        # No-speech turns store an empty user row (the transcript is dropped).
        if user["content"].strip():
            raise ValueError("no-speech user row is not empty")
    if reply is not None:
        stored = _normalize(assistant["content"])
        observed = _normalize(reply)
        # The report truncates long replies to 177 chars plus "...".
        matches = (
            stored.startswith(observed[:-3]) if observed.endswith("...") and len(observed) >= 180 else stored == observed
        )
        if not matches:
            raise ValueError("stored assistant row differs from the reply the round trip observed")


def _normalize(text: str) -> str:
    return " ".join((text or "").split())


def reply_from_report(report: Path, case: str) -> str:
    """Observed reply for `case` from a round-trip report; the report must be for that case and passed."""
    data = json.loads(report.expanduser().read_text())
    suite = str(data.get("suite") or "")
    want = f"voice-{case.replace('_', '-')}"
    names = [str(c.get("name") or "") for c in data.get("cases", []) if isinstance(c, dict)]
    if suite != want and not any(n.replace("_", "-") == want for n in names):
        raise ValueError(f"report {report.name} is for suite {suite or '?'}, not {want}")
    if data.get("passed") is not True:
        raise ValueError(f"report {report.name}: round trip did not pass")
    attempts = [
        attempt
        for case_result in data.get("cases", [])
        if isinstance(case_result, dict)
        for attempt in case_result.get("attempts", [])
        if isinstance(attempt, dict)
    ]
    if not attempts or attempts[-1].get("ok") is not True:
        raise ValueError(f"report {report.name}: last attempt did not pass")
    excerpt = attempts[-1].get("reply_excerpt")
    if not excerpt:
        raise ValueError(f"report {report.name}: no reply_excerpt")
    return str(excerpt)


def parse_report_check(value: str) -> tuple[str, Path]:
    case, separator, path = value.partition("=")
    if not separator or case not in CASES or not path:
        raise argparse.ArgumentTypeError("expected CASE=REPORT")
    return case, Path(path)


def parse_check(value: str) -> tuple[str, Path, Path | None]:
    case, separator, paths = value.partition("=")
    db, data_separator, data_dir = paths.partition(":")
    if not separator or case not in CASES or not db or (data_separator and not data_dir):
        raise argparse.ArgumentTypeError("expected CASE=DB[:DATA_DIR] for a voice case")
    return case, Path(db), Path(data_dir) if data_dir else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="path to the lane's hearth.db")
    parser.add_argument("--case", choices=CASES)
    parser.add_argument("--chat-id", type=int, help="Telegram chat ID (applies to every check)")
    parser.add_argument("--data-dir", type=Path, help="lane data directory holding inbound-tmp")
    parser.add_argument("--check", type=parse_check, action="append", metavar="CASE=DB[:DATA_DIR]")
    parser.add_argument(
        "--since", help="ISO time; fail if the stored pair was written before it (guards against stale rows)"
    )
    parser.add_argument(
        "--reply",
        help="Reply the round trip observed (report reply_excerpt); stored assistant row must match it",
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="Round-trip JSON report for this case; uses its attempt reply_excerpt as --reply",
    )
    parser.add_argument(
        "--report-check",
        type=parse_report_check,
        action="append",
        metavar="CASE=REPORT",
        help="Combined mode: round-trip report for one case (give one per case)",
    )
    args = parser.parse_args()
    if args.check:
        if args.db is not None or args.case is not None or args.data_dir is not None:
            parser.error("use --check separately from --db, --case and --data-dir")
        if sorted(case for case, _, _ in args.check) != sorted(CASES):
            parser.error("combined mode requires one --check for each of the three cases")
        checks = args.check
    else:
        if args.db is None or args.case is None:
            parser.error("use --db and --case, or repeat --check for all three cases")
        checks = [(args.case, args.db, args.data_dir)]

    if args.check:
        resolved = [str(db.expanduser().resolve()) for _, db, _ in checks]
        if len(set(resolved)) != len(resolved):
            parser.error("combined mode needs a different lane database for each case")
        if args.since is None:
            parser.error("combined mode requires --since (start of the round trips) so stale rows cannot pass")
    reply = args.reply
    replies: dict[str, str] = {}
    if args.report is not None:
        if args.check:
            parser.error("use --report-check in combined mode")
        try:
            reply = reply_from_report(args.report, args.case)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    if args.check:
        reports = dict(args.report_check or [])
        if sorted(reports) != sorted(CASES):
            parser.error("combined mode requires one --report-check CASE=REPORT for each of the three cases")
        for case, report in reports.items():
            try:
                replies[case] = reply_from_report(report, case)
            except (OSError, ValueError) as exc:
                print(f"FAIL {case} ({report}): {exc}")
                return 1
    elif args.report_check:
        parser.error("--report-check is only for combined mode")

    failed = False
    for case, db, data_dir in checks:
        label = f"{case} ({db})"
        try:
            db = db.expanduser().resolve()
            if data_dir is None:
                data_dir = db.parent.parent if db.parent.name == "nb" else db.parent
            check_turn(db, case, args.chat_id, args.since, replies.get(case) if args.check else reply)
            inbound = data_dir.expanduser() / "inbound-tmp"
            audio_count = sum(
                path.suffix.lower() in AUDIO_EXTENSIONS and path.is_file()
                for path in inbound.rglob("*")
            )
            if audio_count:
                raise ValueError(f"{audio_count} audio file(s) remain under {inbound}")
        except (OSError, sqlite3.Error, ValueError) as exc:
            print(f"FAIL {label}: {exc}")
            failed = True
        else:
            print(f"PASS {label}: stored user/assistant pair and no leftover inbound audio")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
