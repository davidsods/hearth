#!/usr/bin/env python3
"""Hearth's local policy gates for SymphonyForge 1.2.71."""
import argparse
from contextlib import ExitStack, contextmanager
from fnmatch import fnmatchcase
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
POLICY = tomllib.loads((ROOT / "forge-hearth.toml").read_text())
FORGE_ROOT = ROOT.parent
FORGE_ENV = {
    **os.environ,
    "FORGE_NO_RUNNER": "1",
    "XDG_CONFIG_HOME": str(FORGE_ROOT / ".forge-config"),
    "XDG_DATA_HOME": str(FORGE_ROOT / ".forge-data"),
    "PATH": str(FORGE_ROOT / ".venv/bin") + os.pathsep + os.environ.get("PATH", ""),
}


class Hold(Exception):
    """A gate needs a policy decision or new evidence."""


def read(command, cwd=ROOT):
    result = subprocess.run(command, cwd=cwd, capture_output=True, check=False, timeout=45)
    if result.returncode:
        raise Hold(f"{' '.join(command[:3])} failed with exit {result.returncode}")
    return result.stdout


def github(*args):
    return json.loads(read(["gh", *args]))


def preflight(paths, ticket):
    read(["gh", "auth", "status", "--hostname", "github.com"])
    repository = POLICY["repository"]
    open_prs = github("pr", "list", "--repo", repository, "--state", "open", "--limit", "100",
                      "--json", "number,title,headRefName,isDraft")
    # Pilot rule (David, Dec 28 2026): only Forge-owned PRs (fix/* branches) count toward the open-PR cap.
    non_draft = sum(not pr["isDraft"] and pr["headRefName"].startswith("fix/") for pr in open_prs)
    if non_draft > POLICY["maximum_open_non_draft_prs"]:
        raise Hold(f"{non_draft} non-draft PRs are open, above the limit of 5")
    if len(open_prs) == 100:
        raise Hold("open PR inventory reached its limit")
    if any(re.search(rf"\b{re.escape(ticket)}\b", f"{pr['title']} {pr['headRefName']}", re.I)
           for pr in open_prs):
        raise Hold(f"an open PR already matches {ticket}")
    if paths_match(paths, "shared_core"):
        for pr in open_prs:
            files = github("api", "--paginate", "--slurp",
                           f"repos/{repository}/pulls/{pr['number']}/files?per_page=100")
            changed = [name for page in files for file in page
                       for name in (file["filename"], file.get("previous_filename", ""))]
            if len(changed) >= 3000 or paths_match(changed, "shared_core"):
                raise Hold(f"shared-core work waits for PR #{pr['number']}; rebase after it merges")
    return non_draft


def paths_match(paths, field):
    return any(fnmatchcase(path, pattern) for path in paths for pattern in POLICY[field])


def check_paths(paths):
    if not paths or len(set(paths)) > POLICY["maximum_files"]:
        raise Hold("choose one to five paths for the fix")
    for name in paths:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or path.as_posix() != name:
            raise Hold("paths must be exact repository-relative file names")
        if any(part.startswith(".env") for part in path.parts) or paths_match([name], "frozen_paths"):
            raise Hold("a frozen or secret-bearing path is in scope")


@contextmanager
def lock(path):
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def policy_directory():
    directory = FORGE_ROOT / ".forge-policy-locks"
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def cloud_runs(directory):
    ledger = directory / "grok-runs.json"
    return json.loads(ledger.read_text()) if ledger.exists() else []


def acquire_build(paths, stack):
    directory = policy_directory()
    for slot in range(POLICY["maximum_concurrent_builds"]):
        if stack.enter_context(lock(directory / f"build-{slot}")) and not any(
                job["slot"] == slot and job["active"] for job in cloud_runs(directory)):
            break
    else:
        raise Hold("all three build slots are occupied")
    if paths_match(paths, "shared_core"):
        if not stack.enter_context(lock(directory / "shared-core")) or any(
                job["shared_core"] and job["active"] for job in cloud_runs(directory)):
            raise Hold("another Forge build holds the shared-core slot")
    return slot


def actual_diff(cwd, base, head, item):
    raw = read(["git", "diff", "--no-renames", "--numstat", "-z", base, head, "--"], cwd)
    changed = {}
    for row in raw.rstrip(b"\0").split(b"\0") if raw else []:
        added, deleted, path = os.fsdecode(row).split("\t", 2)
        if path != f".factory/fixes/{item}.json":
            changed[path] = int(added) + int(deleted) if added.isdigit() else None
    return changed


def counts_as_non_test(path):
    parts = PurePosixPath(path).parts
    return not ({"test", "tests", "fixtures", "testfixtures", "__fixtures__"} & set(parts[:-1])
                or parts[-1].startswith("test_") or parts[-1].endswith(("_test.py", ".test.ts", ".spec.ts")))


def guard_diff(args):
    changed = actual_diff(args.checkout, args.base, args.head, args.item)
    check_paths(changed)
    if set(changed) - set(args.paths):
        raise Hold("actual changes include paths outside the approved scope")
    product = [lines for path, lines in changed.items() if counts_as_non_test(path)]
    if None in product:
        raise Hold("Architecture must size a binary change")
    count = sum(product)
    if count > POLICY["maximum_non_test_lines"]:
        raise Hold(f"{count} non-test changed lines; Architecture must waive the line cap or split")
    return changed, count


def route(paths, safety):
    if safety == "architecture" or paths_match(paths, "safety_paths"):
        return POLICY["safety_merge"]
    return POLICY["normal_merge"]


def safety_marker(item):
    return policy_directory() / f"safety-architecture-{item}"


def item_slug(args):
    slug = getattr(args, "item", None)
    if isinstance(slug, str) and re.fullmatch(r"hea-\d+", slug.lower()):
        return slug.lower()
    return None


def branch_tickets(branch):
    return {f"hea-{number}" for number in re.findall(r"hea-(\d+)", (branch or "").lower())}


def safety_hold(args, slug, branch=None):
    """Why Architecture owns this merge, or None. Fails closed when the item slug is unknown."""
    if slug is None:
        return "Architecture owns this merge: the item slug is unknown, so the safety marker cannot be checked"
    if safety_marker(slug).exists():
        return "Architecture owns this merge: this item was dispatched with --safety architecture"
    # A branch naming a different ticket must not dodge that ticket's marker.
    for other in branch_tickets(branch) - {slug}:
        if safety_marker(other).exists():
            return f"Architecture owns this merge: branch {branch} names {other}, which was dispatched with --safety architecture"
    declared = getattr(args, "paths", None)
    if declared and paths_match(list(declared), "safety_paths"):
        return "Architecture owns this merge: the declared --paths include a safety path"
    return None


def review(args):
    args.head = read(["git", "rev-parse", f"{args.head}^{{commit}}"], args.checkout).decode().strip()
    args.base = read(["git", "merge-base", "origin/main", args.head], args.checkout).decode().strip()
    changed, count = guard_diff(args)
    if args.round < 1 or args.round > POLICY["maximum_review_rounds"]:
        raise Hold("invalid or exhausted review round; Architecture must split the item")
    ledger = policy_directory() / f"review-rounds-{args.item}.json"
    ledger_lock = ledger.with_suffix(".lock")
    ledger_handle = ledger_lock.open("a")
    fcntl.flock(ledger_handle, fcntl.LOCK_EX)
    try:
        history = json.loads(ledger.read_text()) if ledger.exists() else []
        if history:
            last = history[-1]
            if last["round"] >= POLICY["maximum_review_rounds"] and last["result"] != "CLEAN":
                raise Hold("round four was not CLEAN; Architecture must split the item")
            if args.result == "CLEAN" and any(
                row["head"] == args.review_head and row["result"] != "CLEAN" for row in history
            ):
                raise Hold("a FINDINGS verdict is recorded for this head; fix the findings and review the new head")
            retry_same = (args.round == last["round"] and args.review_head == last["head"]
                          and last["result"] == "CLEAN")
            if args.round != last["round"] + 1 and not retry_same:
                raise Hold(f"review round must be {last['round'] + 1}; rounds cannot be reset or skipped")
        elif args.round != 1:
            raise Hold("the first recorded review round must be 1")

        exact_head = read(["git", "rev-parse", f"{args.head}^{{commit}}"], args.checkout).decode().strip()
        if args.review_head != exact_head:
            raise Hold("review applies to a different commit")
        if history and history[-1]["round"] == args.round and history[-1]["head"] == args.review_head:
            history[-1] = {"round": args.round, "result": args.result, "head": args.review_head}
        else:
            history.append({"round": args.round, "result": args.result, "head": args.review_head})
        ledger.write_text(json.dumps(history))
        if args.result != "CLEAN":
            if args.round == POLICY["maximum_review_rounds"]:
                raise Hold("round four was not CLEAN; Architecture must split the item")
            raise Hold(f"round {args.round} was not CLEAN; the current head cannot merge")
        held = safety_hold(args, item_slug(args))
        route_paths = [*changed, *(getattr(args, "paths", None) or [])]
        merge_route = "architecture" if held else route(route_paths, args.safety)
        print(f"CLEAN review recorded for {exact_head}; {count} non-test lines; merge route: {merge_route}")
        if held:
            raise Hold(held)
        if args.pr:
            merge(args, changed, exact_head)
        elif args.execute:
            raise Hold("--execute requires --pr")

    finally:
        ledger_handle.close()

def merge(args, changed, exact_head, branch=None):
    if route(changed, args.safety) != "agent":
        raise Hold("Architecture owns this merge")
    # Items dispatched with --safety architecture stay with Architecture, whatever the final diff touches.
    slug = item_slug(args)
    reason = safety_hold(args, slug, branch)
    if reason:
        raise Hold(reason)
    read(["gh", "auth", "status", "--hostname", "github.com"])
    repository = POLICY["repository"]
    pr = github("pr", "view", str(args.pr), "--repo", repository, "--json",
                "baseRefName,headRefName,headRefOid,isCrossRepository,isDraft,state,files")
    if (pr["state"] != "OPEN" or pr["isDraft"] or pr["isCrossRepository"]
            or pr["baseRefName"] != "main" or pr["headRefOid"] != exact_head
            or pr["headRefName"] != (branch or f"fix/{args.item}")):
        raise Hold("the open PR must be an owned Forge branch targeting main at the reviewed head")
    reason = safety_hold(args, slug, pr["headRefName"])
    if reason:
        raise Hold(reason)
    if {row["path"] for row in pr["files"] if row["path"] != f".factory/fixes/{slug}.json"} != set(changed):
        raise Hold("the GitHub PR paths do not match the guarded diff")
    if paths_match(changed, "shared_core"):
        current_main = github("api", f"repos/{repository}/branches/main")["commit"]["sha"]
        if read(["git", "merge-base", exact_head, current_main], args.checkout).decode().strip() != current_main:
            raise Hold("rebase this shared-core branch on current main after the previous PR merges")
    saved = {k: os.environ.get(k) for k in ("HEARTH_GITHUB_REPO", "GITHUB_REPOSITORY")}
    os.environ["HEARTH_GITHUB_REPO"] = repository
    os.environ["GITHUB_REPOSITORY"] = repository
    try:
        read(["bash", str(ROOT / "scripts/ci-check-sha.sh"), exact_head], ROOT)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    if args.execute:
        read(["gh", "pr", "merge", str(args.pr), "--repo", repository, "--squash",
              "--match-head-commit", exact_head])
        print(f"Merged PR #{args.pr} at reviewed head {exact_head}")
    else:
        print(f"PR #{args.pr} passed the exact-head merge gates")


def verify(args):
    args.head = read(["git", "rev-parse", f"{args.head}^{{commit}}"], args.checkout).decode().strip()
    args.base = read(["git", "merge-base", "origin/main", args.head], args.checkout).decode().strip()
    changed, _ = guard_diff(args)
    merged_paths = set(read(["git", "diff", "--no-renames", "--name-only", f"{args.merge_sha}^", args.merge_sha, "--"],
                            args.checkout).decode().splitlines())
    if proof_merge := json.loads(args.proof.read_text()).get("merge_sha"):
        if proof_merge != args.merge_sha:
            raise Hold("verification proof names a different merge commit")
    else:
        raise Hold("verification proof must name the merge_sha of this item's merged PR")
    if not set(changed) <= merged_paths:
        raise Hold("the merge commit does not contain this item's guarded changes")
    guarded_head = args.head
    merged = github("pr", "list", "--repo", POLICY["repository"], "--state", "merged", "--head", f"fix/{args.item}",
                    "--json", "number,mergeCommit,headRefName,headRefOid,isCrossRepository")
    own = [pr for pr in merged if pr["headRefName"] == f"fix/{args.item}"
           and (pr.get("mergeCommit") or {}).get("oid") == args.merge_sha
           and pr.get("headRefOid") == guarded_head
           and pr.get("isCrossRepository") is False]
    if len(own) != 1:
        raise Hold("merge_sha is not the merge commit of this item's own merged PR")
    tip = "origin/main"
    for ancestor, descendant in ((args.merge_sha, args.verified_sha), (args.verified_sha, tip)):
        read(["git", "merge-base", "--is-ancestor", ancestor, descendant], args.checkout)
    newer = read(["git", "log", "--no-renames", "--format=", "--name-only", f"{args.verified_sha}..{tip}", "--"],
                 args.checkout).decode().splitlines()
    touched = set(changed) | {path for path in merged_paths if path != f".factory/fixes/{args.item}.json"}
    if set(newer) & touched or paths_match(newer, "shared_core"):
        raise Hold("newer main commits touched this change or shared core; rerun verification")
    proof = json.loads(args.proof.read_text())
    expected = {"sha": args.verified_sha, "model": POLICY["verification_model"],
                "feature_eval_pass": True, "focused_pytest_pass": True}
    if any(type(proof.get(key)) is not type(value) or proof[key] != value
           for key, value in expected.items()):
        raise Hold("verification proof must show both passing checks on the specified commit")
    if (args.release or args.telegram or paths_match(changed, "telegram_live_paths")) and (
            proof.get("rtpool_pass") is not True):
        raise Hold("this Telegram change or release needs passing rtpool proof")
    print(f"Verified on main commit {args.verified_sha}")


def dispatch(args):
    if not re.fullmatch(r"hea-\d+", args.item):
        raise Hold("use a lowercase HEA ticket as the fix slug")
    # Safety-path work may be built only with an explicit --safety architecture opt-in.
    # Its merge stays with Architecture (route/merge/review are unchanged).
    opted_in = args.safety == "architecture"
    if not opted_in and route(args.paths, "normal") != "agent":
        raise Hold("the pilot accepts only non-safety work")
    record = Path(args.checkout) / ".factory" / "fixes" / f"{args.item}.json"
    if not record.exists() and not args.check:
        raise Hold("start the fix first so its recorded scope can be checked before dispatch")
    if record.exists():
        data = json.loads(record.read_text())
        declared = data.get("scope") or data.get("paths") or data.get("files")
        if declared and not set(declared) <= set(args.paths):
            raise Hold("declared --paths do not cover the Forge item's recorded paths")
        if declared and not opted_in and route(list(declared), "normal") != "agent":
            raise Hold("the Forge item's recorded scope touches a safety path")
    with ExitStack() as stack:
        acquire_build(args.paths, stack)
        count = preflight(args.paths, args.item)
        print(f"Dispatch gate passed with {count} open non-draft PRs", flush=True)
        if opted_in:
            print("Safety work: Architecture reviews and merges this PR.", flush=True)
        if args.check:
            return
        origin = read(["git", "remote", "get-url", "origin"], args.checkout).decode().strip()
        push = read(["git", "remote", "get-url", "--push", "origin"], args.checkout).decode().strip()
        real = {"https://github.com/davidsods/hearth.git", "https://github.com/davidsods/hearth",
                "git@github.com:davidsods/hearth.git"}
        local_ok = origin == push and Path(origin).is_absolute() and Path(origin).is_dir()
        if not local_ok and not (origin in real and push in real):
            raise Hold("native Forge pilot builds require davidsods/hearth or a disposable local origin")
        if opted_in:
            marker = safety_marker(args.item)
            temporary = marker.with_name(marker.name + ".tmp")
            temporary.write_text("dispatched with --safety architecture; Architecture owns the merge\n")
            os.replace(temporary, marker)
        command = [str(ROOT / "scripts/forge"), "work", args.item, "--tool", args.tool]
        note = getattr(args, "note", None)
        if note is not None:
            # Optional coordinator answer to an open worker question; every gate check above still ran.
            command += [f"--note={note}"]
        subprocess.run(command, cwd=args.checkout,
                       env={**FORGE_ENV, "HEARTH_FORGE_DISPATCH": "1", "FORGE_NO_RUNNER": "1"}, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("dispatch")
    build.add_argument("--tool", choices=["codex", "claude"], default="codex")
    build.add_argument("--check", action="store_true", help="check gates without launching Forge")
    build.add_argument("--note", default=None, help="answer an open worker question; passed to forge work --note")
    for command in ("dispatch", "review", "verify"):
        child = sub.choices[command] if command == "dispatch" else sub.add_parser(command)
        child.add_argument("--checkout", type=Path, default=ROOT)
        child.add_argument("--item", required=True)
        child.add_argument("--paths", nargs="+", required=True)
        child.add_argument("--safety", choices=["normal", "architecture"], required=True)
        if command != "dispatch":
            child.add_argument("--base", required=True)
            child.add_argument("--head", default="HEAD")
        if command == "review":
            child.add_argument("--round", type=int, required=True)
            child.add_argument("--review-head", required=True)
            child.add_argument("--result", choices=["CLEAN", "FINDINGS"], required=True)
            child.add_argument("--pr", type=int, help="check exact-head CI and merge eligibility")
            child.add_argument("--execute", action="store_true", help="merge the eligible Forge PR")
        if command == "verify":
            child.add_argument("--merge-sha", required=True)
            child.add_argument("--verified-sha", required=True)
            child.add_argument("--proof", type=Path, required=True)
            child.add_argument("--release", action="store_true")
            child.add_argument("--telegram", action="store_true")
    args = parser.parse_args()
    try:
        check_paths(args.paths)
        {"dispatch": dispatch, "review": review, "verify": verify}[args.command](args)
    except (Hold, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"HOLD: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
