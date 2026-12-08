# Testing Hearth

## Continuous integration (GitHub Actions)

**pytest** and **shellcheck** run on **ubuntu-latest** for non-draft PRs that touch code (not docs-only). **Xcode** runs on **macos-15-intel** on **push to `main`** (app/Swift paths), **workflow_dispatch**, or PRs labeled **`build-mac`**; ordinary PRs get a cheap Ubuntu stub with the same check name. Draft PRs, docs-only paths, and **`cursor[bot]`** PRs never bill macOS unless **`build-mac`**. See **[ci-minutes.md](./ci-minutes.md)**.

## Automatic poll after merge (`post-merge-verify.sh`, HEA-13 tooling)

On David's Mac, `scripts/post-merge-verify.sh` can run on a timer: it `git fetch`s `origin/main` and **no-ops** when `HEAD` already matches. When `main` moved, it **`git pull --ff-only`** (never `git reset --hard`), refuses a **dirty** working tree (logs `DIRTY` and exits), then runs **`hearth-mac-verify.sh --no-pull`**. Results append one line to **`~/.hearth/post-merge-verify.log`**: `PASS` or `FAIL`, UTC timestamp, and full commit SHA. The script does not use `gh`, does not read or write `.env`, and does not call Telegram itself.

**Real Telegram round trips** (live BotFather token, Screen Recording, and posting pass/fail plus `hearth.db` row ids to Linear) are still **manual** for HEA-13 acceptance — same as running `hearth-mac-verify.sh` by hand. Ubuntu CI covers protocol behavior via **`tests/e2e/`** (hermetic fakes, below).

Optional **launchd** (not installed by the repo; opt in on the Mac):

```bash
REPO=~/hearth
STATE=~/.hearth
sed "s|__HEARTH_REPO__|${REPO}|g; s|__HEARTH_STATE_DIR__|${STATE}|g" \
  "$REPO/scripts/com.hearth.post-merge-verify.plist.template" \
  > ~/Library/LaunchAgents/com.hearth.post-merge-verify.plist \
  && launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.hearth.post-merge-verify.plist
```

Runs every **15 minutes** (`StartInterval` 900). Stdout/stderr go to `~/.hearth/logs/post-merge-verify.*.log`. To unload: `launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.hearth.post-merge-verify.plist`.

## Egress audit during eval (HEA-129)

Set `HEARTH_EGRESS_LOG=/path/to/log.jsonl` before `scripts/hearth-eval.sh` or `python -m hearth_daemon.eval` to record outbound TCP destinations (no message bodies or tokens). Default off. While the env var is set, eval also runs a short-interval **process sampler** (`lsof` on macOS/Linux, or `/proc/net/tcp` on Linux when `lsof` is missing) so native clients (e.g. Rust `primp` in web search) appear in the same log with `"source":"sampler"`. Python `socket.connect` events use `"source":"audit-hook"`. Optional: `HEARTH_EGRESS_SAMPLER_INTERVAL=1.0` (seconds). After a run: `python -m hearth_daemon.egress summarize /path/to/log.jsonl` (per-source sections plus a combined verdict; exit 1 if anything other than `127.0.0.1:11434` or `::1:11434`).

## Mac eval queue (HEA-84)

One SQLite queue on the Mac runs eval jobs **one at a time**. A job names a git ref, a suite, a model, and a repeat count. The queue file is `~/.hearth/eval-queue/queue.sqlite`. Each job writes `~/.hearth/eval-queue/results/<job-id>.json` (pass rate, consistency, model, commit). `hearth eval queue` lists pending, running, and finished jobs.

Cloud agents do **not** SSH. They publish a JSON file to the `eval-inbox` branch. The same `post-merge-verify.sh` launchd job fetches `origin/eval-inbox` and drains the queue. The worker runs `scripts/hearth-eval.sh` only after `pgrep -f hearth-eval` shows nothing else running, and it never passes `--write-baseline-metrics`.

From a cloud agent checkout (pushes to GitHub, not to the Mac):

```bash
python3 -m hearth_daemon.cli eval enqueue \
  --git-ref "$SHA" --suite v2 --model llama3.2 --repeat 1 --publish
```

On the Mac, `post-merge-verify.sh` picks that up on its next run. To drain immediately: `python3 -m hearth_daemon.cli eval work --import-inbox`. `hearth eval queue` is the same listing once `pip install -e` has installed the `hearth` script.

`--runner fake`, `--runner crash`, and `--runner hold` prove queue behavior without Ollama. Omit `--runner` to run `scripts/hearth-eval.sh` for real (still no `--write-baseline-metrics`).

```bash
cd ~/hearth
git pull --ff-only
export HEARTH_REPO="$HOME/hearth"
export HEARTH_STATE_DIR="$HOME/.hearth/eval-queue-acceptance"
export PYTHONPATH="$HOME/hearth/src${PYTHONPATH:+:$PYTHONPATH}"
rm -rf "$HEARTH_STATE_DIR"
mkdir -p "$HEARTH_STATE_DIR"

# 3 jobs enqueued together, then back to back with no overlap.
python3 -m hearth_daemon.cli eval enqueue --git-ref HEAD --suite default --model llama3.2 --repeat 1
python3 -m hearth_daemon.cli eval enqueue --git-ref HEAD --suite v2 --model llama3.2 --repeat 1
python3 -m hearth_daemon.cli eval enqueue --git-ref HEAD --suite poisoned-history --model llama3.2 --repeat 1
python3 -m hearth_daemon.cli eval work --runner fake --sleep-ms 200
python3 -m hearth_daemon.cli eval queue
python3 - <<'PY'
import json, os
from pathlib import Path
root = Path(os.environ["HEARTH_STATE_DIR"]) / "eval-queue" / "results"
rows = [json.loads(p.read_text()) for p in sorted(root.glob("*.json"))]
assert len(rows) == 3
for row in rows:
    assert row["status"] == "finished"
    assert row["model"] == "llama3.2"
    assert row["commit"] and len(row["commit"]) == 40
rows.sort(key=lambda r: r["started_at"])
for prev, nxt in zip(rows, rows[1:]):
    assert prev["finished_at"] <= nxt["started_at"]
print("3-job acceptance OK", rows[0]["commit"])
PY

# A crashed worker is marked failed and the next job starts.
rm -rf "$HEARTH_STATE_DIR"
mkdir -p "$HEARTH_STATE_DIR"
python3 -m hearth_daemon.cli eval enqueue --git-ref HEAD --suite default --model llama3.2 --repeat 1
python3 -m hearth_daemon.cli eval enqueue --git-ref HEAD --suite v2 --model llama3.1 --repeat 1
set +e
python3 -m hearth_daemon.cli eval work --runner crash
echo "crash_exit=$?"
set -e
python3 -m hearth_daemon.cli eval work --runner fake
python3 -m hearth_daemon.cli eval queue

# The queue file is still there after the worker is killed.
rm -rf "$HEARTH_STATE_DIR"
mkdir -p "$HEARTH_STATE_DIR"
python3 -m hearth_daemon.cli eval enqueue --git-ref HEAD --suite default --model llama3.2 --repeat 1
python3 -m hearth_daemon.cli eval enqueue --git-ref HEAD --suite default --model llama3.2 --repeat 1
python3 -m hearth_daemon.cli eval work --runner hold --hold-seconds 60 --ready-file "$HEARTH_STATE_DIR/hold-ready" &
HPID=$!
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  [ -f "$HEARTH_STATE_DIR/hold-ready" ] && break
  sleep 0.25
done
test -f "$HEARTH_STATE_DIR/hold-ready"
kill -9 "$HPID" || true
wait "$HPID" || true
python3 -m hearth_daemon.cli eval queue
python3 -m hearth_daemon.cli eval work --runner fake
python3 -m hearth_daemon.cli eval queue
```

## Mac post-merge verification (`hearth-mac-verify.sh`)

After each merge to `main`, run one command on David's signed-in Mac (or rely on `post-merge-verify.sh` above):

```bash
~/hearth/scripts/hearth-mac-verify.sh
```

Skip `git pull` when the tree is already at the target commit:

```bash
~/hearth/scripts/hearth-mac-verify.sh --no-pull
```

### What it checks (in order)

1. **Preflight** — Mac not locked (`loginwindow`); no blocking macOS permission banner (OCR; does not click it). The informational **Background Items Added** notice (e.g. after reinstall) is a **WARN** only; real TCC prompts still fail the run.
2. **`git pull --ff-only`** on `~/hearth` and prints short `HEAD`.
3. **`launchctl kickstart`** for `com.hearth.daemon`, daemon stability, Ollama `GET /api/tags`.
4. **`hearth-eval.sh`** and **`hearth-eval.sh --with-history-from-fixture`** via the installed venv Python (throwaway DB; datasets in **`evals/`**). Optional **`--repeat 3`** for flaky detection (default repeat is 1).
5. **Two Telegram E2E turns** (`hearth-telegram-e2e.sh`): unique exact-reply token, then “What model are you running?” (expects `llama3.2` by default). Asserts per-turn daemon log lines: `tool_profile=none`, `tools=0`, exactly one `POST …/v1/chat/completions`, no non-local GET except `api.telegram.org`.

Swift helpers (`tg-drive`, `hearth-preflight`) compile into `~/.hearth/` when sources in `scripts/tg/` are newer.

### Exit codes

| Code | Meaning |
|------|---------|
| 10 | Mac locked |
| 11 | Permission dialog visible |
| 20 | `git pull` failed |
| 30 | Daemon or Ollama unhealthy |
| 40 | Default eval suite failed |
| 41 | Eval with poisoned fixture failed |
| 50 / 52 | Telegram E2E failure |
| 51 | Post-turn log policy check failed |

### Related

- Local Ollama-only eval (no Telegram): `./scripts/hearth-eval.sh`
- Live scripted Telegram round trips (dedicated user account, 10+ cases × 5): `make roundtrip CASES=smoke` — see [telegram-roundtrip.md](telegram-roundtrip.md)
- Full install UI E2E: `./scripts/e2e-dev.sh` (see [test-on-your-mac.md](test-on-your-mac.md))

CI on GitHub runs **pytest**, **shellcheck** on scripts, and **macOS Xcode build** — it does not run `hearth-mac-verify` (requires a live Mac, Telegram, and Screen Recording).

## Hermetic daemon round trip (Ubuntu, no Mac / Telegram / Ollama)

The **`tests/e2e/`** package runs the real Telegram channel adapter, conversation stack, and Ollama client against **in-process fake HTTP servers** (dummy bot token only in test code). It is part of the normal **Python tests (pytest)** job on `ubuntu-latest` — no extra workflow or macOS minutes.

From a clone with dev dependencies installed:

```bash
pip install -e ".[dev]"
pip install --no-deps -e hearth-nb
pip install --no-deps -e hearth-nb-dev
python -m pytest tests/e2e -q
```

`python -m hearth_nb.eval` and the Telegram round-trip harness need **`hearth-nb-dev`** (eval/RT/CI tooling moved out of the shipped `hearth-nb` wheel). After `git pull`, re-run the `hearth-nb-dev` editable install in your Application Support venv(s) or dev venv — see `scripts/install-dev.sh` (`install_hearth_nb_dev_editable`).

Optional: run the full suite with the same hermetic coverage included:

```bash
python -m pytest -q
```

After merge, confirm the commit’s Actions runs (requires `gh auth login`):

```bash
~/hearth/scripts/ci-check-sha.sh <merge-sha>
# or wait up to 20 minutes:
~/hearth/scripts/ci-check-sha.sh --wait 20 <merge-sha>
```

Exit **0** = `CI: PASS`, **2** = still running, **1** = missing/failed/cancelled/stuck queue.

## Onboarding skip after install (HEA-7)

`scripts/install-dev.sh` writes **`~/Library/Application Support/Hearth/install-state.json`** (no secrets: `repo_path`, `ollama_model`, `token_present`, `daemon_launchagent_installed`). Hearth.app reads it and shows **green checkmarks** for repo, Ollama model, and preserved Telegram (`~/.hearth/telegram-bot-token` or existing `.env`). **Install & start** may run automatically when prerequisites are met; if the daemon is already healthy, onboarding completes without extra prompts.

### Prove on a Mac that already has Hearth

Re-run the real install script (updates the app, receipt, and install-state; resets onboarding to incomplete so you can see the new UI — your data under Application Support is not wiped):

```bash
gh api repos/davidsods/hearth/contents/scripts/install-dev.sh -H 'Accept: application/vnd.github.raw' | bash
```

**Expected in the Welcome window:**

- **Hearth repo**, **Ollama model**, and **Telegram** rows show checkmarks; Telegram line reads **Telegram bot connected (…xxxx)** — never the full token.
- **Ready to install** at the bottom; either **Working…** briefly (auto bootstrap) or a single **Install & start** if something was missing.
- If the daemon was already running with a good `.env`, onboarding may finish and the window closes (menu bar flame only).

Then:

```bash
~/hearth/scripts/hearth-mac-verify.sh
```

(`git pull` first unless you just ran install from the merged branch.)

## Hearth.app release vs `main` (installer)

`install-dev.sh` **always** installs `Hearth.app` from the latest **published** GitHub Release zip (`gh release download` / `GET /releases/latest`). **Draft** and **prerelease** releases are ignored until published.

After Merging UI changes, cut a new tag so testers get the new app:

```bash
# From github.com/davidsods/hearth — Actions → "macOS app release (Sparkle)" → Run workflow
gh workflow run macos-app-release.yml --repo davidsods/hearth -f tag=hearth-v0.7.6
```

Wait for the workflow to finish (it publishes the release with `draft=false`). If a run is **cancelled** while queued (e.g. arm64 pool) or mid-flight, you can **re-dispatch the same tag** after this fix is on `main`: the workflow deletes any **draft** release (and tag) or **orphan tag** for that name before creating a new one. A **published** release with that tag blocks re-runs until you use a new tag or delete it manually.

Then re-run install:

```bash
gh api repos/davidsods/hearth/contents/scripts/install-dev.sh -H 'Accept: application/vnd.github.raw' | bash
```

Optional pin: `HEARTH_RELEASE_TAG=hearth-v0.7.6 bash` (same pipe) downloads that tag explicitly.

The installer logs the release tag/commit and **warns** when `origin/main` has `HearthApp/**` changes not contained in that release.