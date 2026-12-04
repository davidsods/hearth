# Build vs buy (install runtime)

| Need | Choice | Why |
|------|--------|-----|
| Relocatable Python inside `Hearth.app` | **[python-build-standalone](https://github.com/astral-sh/python-build-standalone)** install-only tarballs | Prebuilt, redistributable, no Xcode/Python install on the tester Mac; same family of artifacts as `uv python install`. |
| Daemon + deps offline in the bundle | **`pip wheel` + `pip download --platform`** wheelhouse | Standard packaging; venv created on first launch from bundled wheels (no editable git checkout). |
| App zip hosting URL | **`HEARTH_DOWNLOAD_BASE`** env / build default | Single switch for public beta host without embedding tokens (HEA-32). |
| Developer editable install | **Existing `git clone` + `pip install -e`** (`HEARTH_INSTALL_MODE=developer`) | Opt-in; not the default stranger path. |
| City abbreviations in web search ("weather in SF") | **Small stdlib alias table** (`place_names.py`), no new dependency | Litecoder (MIT) ships no gazetteer data in its sdist (needs a Who's On First download + heavy deps); geonamescache (MIT) is a ~35 MB wheel without "SF"/"DC"-style aliases. Neither fits an offline bundled daemon (HEA-82). |

We do not embed GitHub tokens, private repo URLs with credentials, or a custom CPython build pipeline.

## Mac eval queue (HEA-84)

| Need | Choice | Why |
|------|--------|-----|
| One-at-a-time eval jobs that survive a worker restart | **stdlib `sqlite3` job table** drained by the existing `post-merge-verify.sh` launchd poll | See the comparison below. No new dependency, no second daemon. |

Compared before writing the queue (permissive licenses only):

| Library | License | Why it was not used |
|---------|---------|---------------------|
| [huey](https://github.com/coleifer/huey) `SqliteHuey` | MIT | Closest fit, and the issue allows it. Huey's own consumer is a long-running worker with delay/crontab scheduling. HEA-84 says not to add a scheduler; the Mac already wakes on `post-merge-verify.sh`. Huey also **drops** a task that is in flight when the consumer crashes or gets `SIGTERM`, instead of recording it as failed, and it has no pending/running/finished ledger for `hearth eval queue`. |
| [persist-queue](https://github.com/peter-wangxu/persist-queue) | BSD-3-Clause | Durable SQLite FIFO only. No job status, result file, or crash-to-failed row. |
| [RQ](https://python-rq.org/) | BSD | Needs Redis or Valkey, which the Mac does not run. |
| Celery | BSD | Needs a broker. Same operational cost as RQ. |
| dramatiq | LGPL | Copyleft. Out of scope for this dependency search. |
| APScheduler (already vendored) | MIT | It is a scheduler. The issue says not to write one. |

A plain SQLite table is the other option the issue names. The launchd poll is the only wake-up. Restart survival, "mark the crashed job failed", and `hearth eval queue` are rows in that table.

## Live Telegram round trips (HEA-94)

| Need | Choice | Why |
|------|--------|-----|
| MTProto **user** client (a bot cannot read another bot's replies) | **[Telethon](https://pypi.org/project/Telethon/) 1.46.0 (MIT)** | Issue reuse target. Pure Python. Session string can live in the keychain or a mode-0600 file outside the repo. Optional extra; not in the app bundle. **pyaes** MIT, **rsa** Apache-2.0. **cryptg** is left out. |
| Pyrogram, Hydrogram | rejected | LGPL-3.0 user clients. |
| [tgtest](https://pypi.org/project/tgtest/) (MIT) | rejected as the runner | YAML + Telethon E2E, but the runner is pytest, it does not read HEA-77 `traces.db`, and it does not emit the pass-rate JSON / exit codes a queue job needs. |
| [teletest-api](https://github.com/dexoon/teletest-api) (Apache-2.0) | rejected | Extra HTTP service; session string is an environment variable, which is easy to leak into logs. |
| telegram-bot-tester (MIT) | rejected | Needs a Redis server beside the Mac daemon. |
| PR / Linear result posting | **stdlib + `gh pr comment` + Linear GraphQL** | No small MIT/Apache tool posts the same pass-rate JSON to both GitHub and Linear with dry-run and secret redaction; tgtest is pytest-only. |

## In-chat echo vs outbound send (HEA-117)

| Need | Choice | Why |
|------|--------|-----|
| Tell outbound-send stub checks apart from “reply with / say X in this chat” harness text | **Prefix rules in `turn_policy.py`** | No MIT/Apache/BSD library classifies short user imperatives as in-chat echo vs third-party send. template-studio (MIT) is for chat templates; probelock (Apache-2.0) scores tool choice, not user phrasing. |

## Stub capability replies (HEA-114)

| Need | Choice | Why |
|------|--------|-----|
| One sentence when Reminders, Mail, Calendar, or outbound messaging is not real | **Fixed string constants** in `action_verify.py` | The eval requires the words "not available yet" and that nothing was done. The sentence must not be model text. |

Compared before writing the sentence (permissive licenses only):

| Library | License | Why it was not used |
|---------|---------|---------------------|
| [template-studio](https://github.com/ranjankumar-gh/template-studio) | MIT | Renders chat-template tokens for a tokenizer. It does not choose a user-facing capability sentence. |
| [probelock](https://github.com/kelkalot/probelock) | Apache-2.0 | Scores whether a model picks a tool. It does not rewrite a reply. |
| [aaf-gate](https://github.com/buberlo/aaf-gate) | Apache-2.0 | Gates tool calls (allow, deny, audit). It does not emit this sentence. |
| Cruxial, agent-claimcheck, dispatch-fidelity, traceground | MIT / Apache-2.0 | Already rejected for HEA-68. They judge claims or quotes; they do not supply Hearth's unavailable sentence. |

## Web and document Q&A (HEA-72)

| Need | Choice | Why |
|------|--------|-----|
| Web search | **ddgs 9.16.1** (MIT) | Issue reuse target. HTML scrapers stay as the fallback when a caller injects an httpx client (hermetic tests) or when ddgs returns nothing. SearXNG is AGPL and is not used. |
| Article text | **trafilatura 2.4.0** (Apache-2.0) | Only extractor. readability-lxml and newspaper would be a second extractor. The stdlib tag stripper runs only when trafilatura returns nothing. |
| Dates in extracted pages | **dateparser 1.5.1** (BSD-3-Clause), bumped from 1.2.2 | trafilatura's htmldate 1.11 requires dateparser ≥1.4.3. Reminder parsing uses the same `dateparser.parse` API. |
| Citations and injection | none | ragcite, piragi, awresearch, and rag-citation cite ids or pull embedding models. unplug-ai redacts incompletely and wraps text in a random id. Hearth appends title + URL in code and drops injection lines. |
