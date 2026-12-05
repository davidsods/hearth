"""Post Telegram round-trip JSON reports to GitHub PRs and Linear issues."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from hearth_daemon.secret_redaction import redact_secrets

_LINEAR_KEY_NUMBER = re.compile(r"^([A-Za-z]+)-(\d+)$")


def _load_report(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"Could not read report: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Report is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit("Report must be a JSON object.")
    return data


def _scrub(text: str) -> str:
    return redact_secrets(text)


def format_summary(report: dict[str, Any]) -> str:
    summary = report.get("summary") or {}
    timing = report.get("timing") or {}
    lines = [
        "## Telegram round-trip verification",
        "",
        f"- **Suite:** `{report.get('suite', '?')}`",
        f"- **Target:** `{report.get('target', 'old')}`",
        f"- **Pass rate:** {float(summary.get('pass_rate') or 0) * 100:.1f}% "
        f"({summary.get('passed_attempts', '?')}/{summary.get('attempts', '?')} attempts)",
        f"- **Duration:** {report.get('duration_s', '?')}s",
        f"- **Repeats:** {report.get('repeats', '?')}",
        f"- **Result:** {'PASS' if report.get('passed') else 'FAIL'} (exit {report.get('exit_code')})",
    ]
    if timing.get("first_token_p50_s") is not None:
        lines.append(
            f"- **First-token p50 / max:** {timing.get('first_token_p50_s')}s / "
            f"{timing.get('first_token_max_s')}s"
        )
    if timing.get("overhead_p50_s") is not None:
        lines.append(
            f"- **Overhead p50 / max:** {timing.get('overhead_p50_s')}s / {timing.get('overhead_max_s')}s"
        )
    below = summary.get("cases_below_threshold") or []
    if below:
        lines.append(f"- **Below threshold:** {', '.join(str(name) for name in below)}")
    trace_ids: list[str] = []
    for case in report.get("cases") or []:
        if not isinstance(case, dict):
            continue
        for attempt in case.get("attempts") or []:
            if not isinstance(attempt, dict):
                continue
            tid = attempt.get("trace_id")
            if isinstance(tid, str) and tid and tid not in trace_ids:
                trace_ids.append(tid)
    if trace_ids:
        shown = ", ".join(f"`{tid[:12]}`" for tid in trace_ids[:8])
        suffix = "…" if len(trace_ids) > 8 else ""
        lines.append(f"- **Trace ids:** {shown}{suffix}")
    warm = report.get("warm")
    if isinstance(warm, dict) and warm.get("first_token_s") is not None:
        lines.append(f"- **Warm first-token:** {warm.get('first_token_s')}s")
    err = report.get("error")
    if err:
        lines.append(f"- **Error:** {_scrub(str(err)[:240])}")
    return "\n".join(lines)


def post_github_pr(pr: str, body: str, *, dry_run: bool) -> None:
    cmd = ["gh", "pr", "comment", str(pr), "--body", body]
    if dry_run:
        print("[dry-run] would run:", " ".join(cmd[:4]), "<body>")
        print(body)
        return
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = _scrub((proc.stderr or proc.stdout or "").strip())
        raise SystemExit(f"gh pr comment failed: {detail or proc.returncode}")


def _linear_graphql(api_key: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(
        "https://api.linear.app/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = _scrub(exc.read().decode("utf-8", errors="replace")[:500])
        raise SystemExit(f"Linear GraphQL failed: HTTP {exc.code} {detail}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Linear GraphQL failed: {exc}") from exc
    data = json.loads(raw)
    if data.get("errors"):
        raise SystemExit(f"Linear GraphQL error: {_scrub(json.dumps(data['errors'])[:500])}")
    return data


def _linear_issue_uuid(api_key: str, issue_ref: str) -> str:
    ref = issue_ref.strip()
    match = _LINEAR_KEY_NUMBER.match(ref)
    if not match:
        raise SystemExit("Linear issue id must look like HEA-94 (team key and number).")
    team_key, number_text = match.group(1).upper(), int(match.group(2))
    query = """
    query IssueUuid($filter: IssueFilter) {
      issues(filter: $filter, first: 1) {
        nodes { id }
      }
    }
    """
    variables = {
        "filter": {
            "team": {"key": {"eq": team_key}},
            "number": {"eq": number_text},
        }
    }
    data = _linear_graphql(api_key, query, variables)
    nodes = (((data.get("data") or {}).get("issues") or {}).get("nodes")) or []
    if not nodes:
        raise SystemExit(f"Linear issue not found for {team_key}-{number_text}")
    issue_id = nodes[0].get("id")
    if not isinstance(issue_id, str) or not issue_id:
        raise SystemExit("Linear issue lookup returned no id")
    return issue_id


def post_linear_comment(issue_ref: str, body: str, *, dry_run: bool) -> None:
    api_key = os.environ.get("LINEAR_API_KEY", "").strip()
    if not api_key:
        print("LINEAR_API_KEY not set; skipping Linear comment.", file=sys.stderr)
        return
    if dry_run:
        print(f"[dry-run] would post Linear comment on {issue_ref.strip().upper()}")
        print(body)
        return
    issue_id = _linear_issue_uuid(api_key, issue_ref)
    query = """
    mutation CommentCreate($input: CommentCreateInput!) {
      commentCreate(input: $input) { success }
    }
    """
    payload = {
        "query": query,
        "variables": {"input": {"issueId": issue_id, "body": body}},
    }
    _linear_graphql(api_key, query, payload["variables"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Post a round-trip report summary to GitHub and/or Linear.")
    parser.add_argument("--report", required=True, help="Path to roundtrip-report.json")
    parser.add_argument("--pr", help="Pull request number for gh pr comment")
    parser.add_argument("--linear-issue", help="Linear issue id, e.g. HEA-94")
    parser.add_argument("--dry-run", action="store_true", help="Print the summary without posting")
    args = parser.parse_args(argv)
    if not args.pr and not args.linear_issue:
        print("Pass --pr and/or --linear-issue.", file=sys.stderr)
        return 2
    report = _load_report(Path(args.report).expanduser())
    body = format_summary(report)
    if args.pr:
        post_github_pr(args.pr, body, dry_run=args.dry_run)
    if args.linear_issue:
        post_linear_comment(args.linear_issue, body, dry_run=args.dry_run)
    if not args.dry_run:
        print("Posted round-trip summary.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())