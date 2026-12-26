#!/usr/bin/env python3
"""Require a ticket-named eval case on feature PRs and run it hermetically in CI (mock or nb+fake Ollama)."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
CASE_PREFIXES = (
    "evals/features/",
    "evals/roundtrip/",
    "hearth-nb/evals/",
)
TICKET_RE = re.compile(r"(?i)\bhea-?(\d+)\b")
TITLE_EXEMPT_PREFIXES = (
    "test(",
    "ci(",
    "docs(",
    "chore(",
    "[codex] suitfix",
    "[codex] suitefix",
    "[claude] suitfix",
    "[claude] suitefix",
    "harness-",
)
EXEMPT_LABELS = frozenset({"no-case", "cutover"})
EVAL_REPEAT = 5
EVAL_SEED = 42
LOG_PREFIX = "FEATURE_TICKET_CASE"


def _norm_ticket(num: str) -> str:
    return f"HEA-{int(num)}"


def parse_ticket(*texts: str | None) -> str | None:
    for text in texts:
        if not text:
            continue
        match = TICKET_RE.search(text)
        if match:
            return _norm_ticket(match.group(1))
    return None


def exempt_reason(title: str, labels: set[str]) -> str | None:
    stripped = (title or "").strip()
    lower = stripped.lower()
    for prefix in TITLE_EXEMPT_PREFIXES:
        if lower.startswith(prefix):
            return f"title prefix {prefix!r}"
    if EXEMPT_LABELS & labels:
        return f"label {sorted(EXEMPT_LABELS & labels)[0]!r}"
    return None


def _git_run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )


def git_ref_exists(ref: str) -> bool:
    return _git_run("cat-file", "-e", f"{ref}^{{commit}}").returncode == 0


def ensure_refs_fetched(base: str, head: str) -> None:
    """Make base/head available for three-dot diffs (shallow Actions checkout)."""
    missing = [ref for ref in (base, head) if ref and not git_ref_exists(ref)]
    if missing:
        _git_run("fetch", "--no-tags", "origin", *missing, "--depth=256")
    for ref in (base, head):
        if ref and not git_ref_exists(ref):
            _git_run("fetch", "--no-tags", "--deepen=256", "origin")


def git_diff_paths(base: str, head: str) -> list[str]:
    proc = _git_run("diff", "--name-only", "--diff-filter=AM", f"{base}...{head}")
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]


def git_diff_paths_two_dot(base: str, head: str) -> list[str]:
    proc = _git_run("diff", "--name-only", "--diff-filter=AM", base, head)
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]


def resolve_pr_diff_paths(base: str, head: str, *, pull_request: bool) -> tuple[list[str], str | None]:
    """Return PR diff paths; fail closed when three-dot is empty but the branch has changes."""
    ensure_refs_fetched(base, head)
    paths = git_diff_paths(base, head)
    if paths or not pull_request:
        return paths, None
    two_dot = git_diff_paths_two_dot(base, head)
    if not two_dot:
        return [], None
    return [], (
        f"{LOG_PREFIX}: FAIL empty three-dot diff against {base} but PR has "
        f"{len(two_dot)} added/changed path(s) on two-dot diff "
        "(shallow checkout or missing merge-base); fetch the base commit in CI"
    )


def is_allowed_case_path(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    if rel.startswith("evals/baselines/"):
        return False
    if rel.startswith(CASE_PREFIXES):
        return rel.endswith((".yaml", ".yml"))
    parts = rel.split("/")
    return (
        len(parts) == 2
        and parts[0] == "evals"
        and parts[1].endswith((".yaml", ".yml"))
    )


def ticket_mentioned(rel: str, body: str, ticket: str) -> bool:
    num = ticket.split("-", 1)[1]
    patterns = (
        re.compile(rf"(?i)\bhea-?{re.escape(num)}\b"),
        re.compile(rf"(?i)\b{re.escape(ticket)}\b"),
    )
    for text in (rel, body):
        if any(p.search(text) for p in patterns):
            return True
    return False


def is_roundtrip_dataset(body: str) -> bool:
    try:
        data = yaml.safe_load(body) or {}
    except yaml.YAMLError:
        return False
    for case in data.get("cases") or []:
        if isinstance(case, dict) and "message" in case and "inputs" not in case:
            return True
    return False


def is_pydantic_eval_dataset(body: str) -> bool:
    try:
        data = yaml.safe_load(body) or {}
    except yaml.YAMLError:
        return False
    cases = data.get("cases")
    return isinstance(cases, list) and bool(cases) and isinstance(cases[0], dict) and "inputs" in cases[0]


def dataset_prefers_nb_engine(rel: str, body: str) -> bool:
    norm = rel.replace("\\", "/")
    if norm.startswith(("evals/features/", "hearth-nb/evals/")):
        return True
    return "HEARTH_NB_" in body or "hearth_nb_" in body.lower()


def eval_run_failed(combined: str, returncode: int) -> bool:
    if returncode != 0:
        return True
    if "\nFAIL\t" in combined or combined.startswith("FAIL\t"):
        return True
    if "NB_ENGINE_GAPS:" in combined and "0 case(s) unsupported" not in combined:
        return True
    match = re.search(r"(\d+)/(\d+) passed", combined)
    if match and match.group(1) != match.group(2):
        return True
    return False


def _pythonpath_env(env: dict[str, str]) -> dict[str, str]:
    roots = (
        str(REPO),
        str(REPO / "hearth-nb" / "src"),
        str(REPO / "src"),
        str(REPO / "hearth-nb-dev" / "src"),
    )
    prev = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([*roots, prev] if prev else list(roots))
    return env


def run_fixture_eval(dataset: Path, *, nb: bool = False) -> tuple[int, str]:
    env = _pythonpath_env(os.environ.copy())
    cmd = [
        sys.executable,
        "-m",
        *(("hearth_nb.eval", "--engine", "nb") if nb else ("hearth_daemon.eval", "--mock")),
        "--dataset",
        str(dataset),
        "--repeat",
        str(EVAL_REPEAT),
        "--seed",
        str(EVAL_SEED),
    ]
    proc = subprocess.run(
        cmd,
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, combined


def run_nb_fake_ollama_eval(dataset: Path) -> tuple[int, str]:
    repo_str = str(REPO)
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    fake = FakeOllamaServer(model_name="llama3.2")
    v1_url, _native = fake.start()
    try:
        env = _pythonpath_env(os.environ.copy())
        # HEA-375: datasets that assert the runtime route need the hybrid model router
        # (scripted per case on the fake Ollama); others keep deterministic routing.
        if "NbRuntimeRouteExpectation" in dataset.read_text(encoding="utf-8"):
            env["HEARTH_INTENT_ROUTER"] = "hybrid"
        else:
            env.setdefault("HEARTH_INTENT_ROUTER", "deterministic")
        env["HEARTH_EVAL_HERMETIC_ONLY"] = "1"
        env["HEARTH_OLLAMA_BASE_URL"] = v1_url
        env["HEARTH_OLLAMA_MODEL"] = "llama3.2"
        env.pop("HEARTH_OLLAMA_NUM_CTX", None)
        fake.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
        cmd = [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--engine",
            "nb",
            "--dataset",
            str(dataset),
            "--repeat",
            str(EVAL_REPEAT),
            "--seed",
            str(EVAL_SEED),
        ]
        proc = subprocess.run(
            cmd,
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
        combined = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, combined
    finally:
        fake.stop()


def run_ticket_datasets(paths: list[Path]) -> int:
    rc = 0
    for path in paths:
        rel = path.relative_to(REPO)
        body = path.read_text(encoding="utf-8")
        onboarding = path.name == "hea512-qwen4-onboarding-wizard-restart.yaml"
        if onboarding and sys.platform != "darwin":
            print(f"{LOG_PREFIX}: {rel} runs in the macOS nb-hermetic job")
            continue
        if is_roundtrip_dataset(body):
            print(f"{LOG_PREFIX}: roundtrip case {rel} (Mac live; CI naming ok)")
            continue
        if not is_pydantic_eval_dataset(body):
            print(f"{LOG_PREFIX}: FAIL {rel} is not a runnable pydantic-eval dataset", file=sys.stderr)
            rc = 1
            continue
        if dataset_prefers_nb_engine(str(rel), body):
            print(f"{LOG_PREFIX}: nb hermetic eval {rel} (--repeat {EVAL_REPEAT} --seed {EVAL_SEED})")
            code, out = run_fixture_eval(path, nb=True) if onboarding else run_nb_fake_ollama_eval(path)
            mode = "nb-hermetic"
        else:
            print(f"{LOG_PREFIX}: mock eval {rel} (--mock --repeat {EVAL_REPEAT} --seed {EVAL_SEED})")
            code, out = run_fixture_eval(path)
            mode = "mock"
        if eval_run_failed(out, code):
            print(f"{LOG_PREFIX}: FAIL {mode} run for {rel}", file=sys.stderr)
            # The per-case results sit above the log noise that fills the tail.
            results = [ln for ln in out.splitlines() if re.match(r"(PASS|FAIL|FLAKY|GAP)\t|\d+/\d+ passed", ln)]
            if results:
                print("\n".join(results), file=sys.stderr)
            print(out[-4000:], file=sys.stderr)
            rc = 1
        else:
            print(f"{LOG_PREFIX}: ok {mode} {rel}")
    return rc


def evaluate(
    *,
    title: str,
    branch: str,
    labels: set[str],
    diff_paths: list[str],
    run_evals: bool = True,
) -> tuple[int, list[str]]:
    messages: list[str] = []
    ticket = parse_ticket(title, branch)
    if not ticket:
        messages.append(f"{LOG_PREFIX}: exempt (no HEA ticket in title or branch)")
        return 0, messages
    reason = exempt_reason(title, labels)
    if reason:
        messages.append(f"{LOG_PREFIX}: exempt ({reason}; ticket {ticket} ignored for case gate)")
        return 0, messages

    case_hits: list[str] = []
    runnable: list[Path] = []
    roundtrip_only: list[str] = []
    for rel in diff_paths:
        if not is_allowed_case_path(rel):
            continue
        full = REPO / rel
        if not full.is_file():
            continue
        try:
            body = full.read_text(encoding="utf-8")
        except OSError:
            continue
        if not ticket_mentioned(rel, body, ticket):
            continue
        case_hits.append(rel)
        if is_roundtrip_dataset(body) and not is_pydantic_eval_dataset(body):
            roundtrip_only.append(rel)
        elif is_pydantic_eval_dataset(body):
            runnable.append(full)
        elif is_roundtrip_dataset(body):
            roundtrip_only.append(rel)

    if not case_hits:
        messages.append(
            f"{LOG_PREFIX}: FAIL need an added/changed case file naming {ticket} under "
            "evals/features/, evals/roundtrip/, hearth-nb/evals/, or evals/<ticket>.yaml"
        )
        return 1, messages

    messages.append(f"{LOG_PREFIX}: ticket {ticket} case file(s): {', '.join(case_hits)}")
    if not runnable and roundtrip_only:
        messages.append(
            f"{LOG_PREFIX}: FAIL {ticket} only has roundtrip YAML ({', '.join(roundtrip_only)}); "
            "add a pydantic-eval dataset (evals/features/heaNNN-slug.yaml) for CI mock/hermetic runs"
        )
        return 1, messages

    if not runnable:
        messages.append(f"{LOG_PREFIX}: FAIL no cases could be read from {', '.join(case_hits)} (is the YAML valid?)")
        return 1, messages

    if not run_evals:
        messages.append(f"{LOG_PREFIX}: ok (eval runs disabled)")
        return 0, messages

    rc = run_ticket_datasets(runnable)
    if rc != 0:
        messages.append(f"{LOG_PREFIX}: FAIL eval did not pass for {ticket}")
    else:
        messages.append(f"{LOG_PREFIX}: ok eval passed for {ticket}")
    return rc, messages


def _label_set(raw: str) -> set[str]:
    return {part.strip().lower() for part in (raw or "").split(",") if part.strip()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=os.environ.get("GITHUB_BASE_SHA", "origin/main"))
    parser.add_argument("--head", default=os.environ.get("GITHUB_HEAD_SHA", "HEAD"))
    parser.add_argument("--title", default=os.environ.get("PR_TITLE", os.environ.get("GITHUB_PR_TITLE", "")))
    parser.add_argument("--branch", default=os.environ.get("PR_HEAD_REF", os.environ.get("GITHUB_HEAD_REF", "")))
    parser.add_argument(
        "--labels",
        default=os.environ.get("PR_LABELS", os.environ.get("GITHUB_PR_LABELS", "")),
    )
    parser.add_argument("--no-run-eval", action="store_true", help="Detect only (tests).")
    args = parser.parse_args(argv)

    if os.environ.get("GITHUB_EVENT_NAME", "pull_request") != "pull_request":
        if not os.environ.get("PR_TITLE") and not os.environ.get("GITHUB_PR_TITLE"):
            print(f"{LOG_PREFIX}: skip (not a pull_request event)")
            return 0

    pull_request = os.environ.get("GITHUB_EVENT_NAME", "pull_request") == "pull_request"
    diff_paths, diff_err = resolve_pr_diff_paths(
        args.base,
        args.head,
        pull_request=pull_request,
    )
    labels = _label_set(args.labels)
    ticket = parse_ticket(args.title, args.branch)
    if diff_err and ticket and not exempt_reason(args.title, labels):
        print(diff_err, file=sys.stderr)
        return 1
    rc, messages = evaluate(
        title=args.title,
        branch=args.branch,
        labels=labels,
        diff_paths=diff_paths,
        run_evals=not args.no_run_eval,
    )
    for line in messages:
        print(line)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
