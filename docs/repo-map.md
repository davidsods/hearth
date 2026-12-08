# Repo map (generated)

Short tree of `src/` Python modules with one-line descriptions from module docstrings.

Regenerate after adding or renaming packages:

```bash
./scripts/repo-map.sh
```

Do not hand-edit this file; update module docstrings and re-run the script.

```text
src/
hearth_daemon/
  channels/
    `hearth_daemon/channels/` — Messaging channel adapters (Telegram, iMessage, WhatsApp) behind one hub.
    `hearth_daemon/channels/base.py` — Shared channel types and adapter protocol.
    `hearth_daemon/channels/hub.py` — Channel hub — start/stop all enabled messaging adapters.
    `hearth_daemon/channels/imessage_adapter.py` — iMessage adapter — macOS-native scaffold with JSONL inbox + AppleScript out.
    `hearth_daemon/channels/imessage_macos.py` — macOS-only iMessage helpers (AppleScript send; inbox file from Hearth.app bridge).
    `hearth_daemon/channels/telegram_adapter.py` — Telegram Bot API adapter (long polling).
    `hearth_daemon/channels/whatsapp_adapter.py` — WhatsApp Business Cloud API adapter (loopback webhook + Graph send).
    `hearth_daemon/channels/whatsapp_client.py` — WhatsApp Business Cloud API client (Graph API).
    `hearth_daemon/channels/whatsapp_webhook.py` — Loopback-only HTTP webhook for WhatsApp Cloud API verification + inbound events.
  documents/
    `hearth_daemon/documents/` — Local document extraction shared by Telegram attachments (HEA-73).
    `hearth_daemon/documents/extract.py` — Extract text from a local PDF, Word, or plain-text file.
    `hearth_daemon/documents/files.py` — Temp download paths and optional keep-copies. Contents are not logged.
    `hearth_daemon/documents/ingest.py` — Download-agnostic ingest: validate, extract, store one copy, delete the temp file.
    `hearth_daemon/documents/limits.py` — Size and type limits for inbound documents (HEA-73).
    `hearth_daemon/documents/prompt.py` — Untrusted document prompt, chunk window, and user-facing part label.
    `hearth_daemon/documents/sanitize.py` — Treat extracted document text as untrusted data, not instructions.
    `hearth_daemon/documents/types.py` — Types for local document ingest. No file bytes and no extracted text in logs.
  eval/
    `hearth_daemon/eval/` — Local agent eval against Ollama (throwaway DB, no Telegram).
    `hearth_daemon/eval/__main__.py` — CLI: Hearth eval v2 via pydantic-evals (`python -m hearth_daemon.eval`).
    `hearth_daemon/eval/bakeoff.py` — Multi-model local bake-off harness (HEA-46).
    `hearth_daemon/eval/baseline.py` — Load baseline.json and compare eval run metrics.
    `hearth_daemon/eval/cases.py` — Legacy EvalCase types (YAML datasets are canonical).
    `hearth_daemon/eval/checks.py` — Deterministic eval pass/fail rules (no LLM judge).
    `hearth_daemon/eval/content_hash.py` — Fingerprint eval dataset + agent prompt + tool catalog for baseline gate.
    `hearth_daemon/eval/document_fixtures.py` — Build tiny local files for hermetic document evals. Not used at runtime.
    `hearth_daemon/eval/evaluators.py` — pydantic-evals evaluators for Hearth assistant behavior.
    `hearth_daemon/eval/fixtures.py` — Thread fixtures for eval (simulates poisoned production history).
    `hearth_daemon/eval/latency.py` — Latency probes reusing eval runner metrics (HEA-74; complements HEA-46 bake-off).
    `hearth_daemon/eval/loader.py` — Load pydantic-evals datasets from repo YAML.
    `hearth_daemon/eval/metrics.py` — Latency percentiles and memory sampling for eval runs.
    `hearth_daemon/eval/models.py` — Typed eval case inputs/outputs for pydantic-evals.
    `hearth_daemon/eval/nb_engine_support.py` — Which shared-eval cases may run on the nb engine (HEA-196).
    `hearth_daemon/eval/ollama_metrics.py` — Ollama-side observability helpers for model bake-offs (no secrets).
    `hearth_daemon/eval/queue.py` — Compatibility shim (HEA-238). Implementation moved to ``hearth_nb_dev.eval.queue``.
    `hearth_daemon/eval/queue_cli.py` — CLI for the serialized eval queue.
    `hearth_daemon/eval/reliability.py` — Repeat-run consistency metrics and regression gate helpers (HEA-66).
    `hearth_daemon/eval/runner.py` — Run eval datasets through ConversationService (+ optional TestModel).
  reminders/
    `hearth_daemon/reminders/` — Proactive reminder scheduling (HEA-49). Store/models live in sibling modules (HEA-48).
    `hearth_daemon/reminders/runtime.py` — Daemon lifecycle hooks for the reminder scheduler.
    `hearth_daemon/reminders/scheduler.py` — APScheduler-backed reminder delivery (in-memory jobs; hearth.db is source of truth).
  skills/
    `hearth_daemon/skills/` — Skills & routines: draft → approve → enable lifecycle.
    `hearth_daemon/skills/enable.py` — Approval executor for enabling a proposed skill (behavior change).
    `hearth_daemon/skills/package.py` — Skill package format: manifest.json + SKILL.md under a user skills directory.
    `hearth_daemon/skills/registry.py` — SQLite-backed skill registry with draft → enabled lifecycle.
    `hearth_daemon/skills/tools.py` — Agent tools for proposing, listing, and invoking skills.
  tools/
    `hearth_daemon/tools/` — M3 core tools: file search, web research, email, calendar, reminders.
    `hearth_daemon/tools/calendar_adapter.py` — Calendar adapter — EventKit-oriented stubs; writes gated when they notify others.
    `hearth_daemon/tools/catalog.py` — Canonical Hearth tool inventory and model visibility (HEA-39).
    `hearth_daemon/tools/email_adapter.py` — Thin Mail / email adapter — read/search stubs; send behind approval on macOS path.
    `hearth_daemon/tools/file_search.py` — Local file search — Spotlight (macOS) with a safe pure-Python fallback for CI.
    `hearth_daemon/tools/platform.py` — Runtime platform helpers (macOS vs CI/Linux development).
    `hearth_daemon/tools/registry.py` — Register M3 core tools on the PydanticAI agent.
    `hearth_daemon/tools/reminders_adapter.py` — Reminders adapter — EventKit-oriented interface; macOS-only for real data.
    `hearth_daemon/tools/research_fetch.py` — Allowed URL research with search fallback on block / 404.
    `hearth_daemon/tools/sanitize.py` — Input sanitization for shell-safe tool backends.
    `hearth_daemon/tools/search_excerpts.py` — Fetch short, query-relevant excerpts for top search results (PIP-54).
    `hearth_daemon/tools/web_research.py` — Sandboxed HTTP fetch for web research — size/URL limits, no code execution.
    `hearth_daemon/tools/web_search.py` — Lightweight web search (HTML scrapers, no API keys) to discover real URLs.
    `hearth_daemon/tools/web_search_retry.py` — Deterministic search retries when the first query yields weak URLs or excerpts.
    `hearth_daemon/tools/web_search_turn.py` — Shared, validated, idempotent web search for one turn (PIP-54 / HEA-65 / HEA-66).
  `hearth_daemon/` — Hearth daemon — local personal AI assistant runtime.
  `hearth_daemon/__main__.py` — CLI entry for the Hearth daemon.
  `hearth_daemon/action_verify.py` — Post-turn check: a reply may confirm an action only when a tool result backs it.
  `hearth_daemon/agent.py` — PydanticAI agent with memory retrieval and approval-gated tools.
  `hearth_daemon/approvals.py` — Confirmation gate for high-impact actions (destructive | outbound | spend).
  `hearth_daemon/capabilities_help.py` — Deterministic capability inventory for help turns (HEA-71).
  `hearth_daemon/ci_check_sha.py` — Compatibility shim (HEA-238). Implementation moved to ``hearth_nb_dev.ci_check_sha``.
  `hearth_daemon/cli.py` — `hearth` command. Eval-queue subcommands stay on the Mac-side SQLite queue.
  `hearth_daemon/config.py` — Configuration for the Hearth daemon (env / .env).
  `hearth_daemon/context_budget.py` — Turn token budget: history trim and fetched-page caps (no message logging).
  `hearth_daemon/crash_reporting.py` — Local, opt-in crash and error reporting (no network uploads).
  `hearth_daemon/diagnostics.py` — Local diagnostics bundle (HEA-77): recent traces, redacted logs, status. Never uploaded.
  `hearth_daemon/doctor.py` — Health checks for the Mac app and local operators (`hearth-daemon --doctor`).
  `hearth_daemon/download_config.py` — Public install download URLs (HEARTH_DOWNLOAD_BASE) — no secrets embedded.
  `hearth_daemon/egress.py` — Dev/eval egress audit via sys.addaudithook plus optional process sampler (HEA-129/161).
  `hearth_daemon/everyday.py` — Deterministic everyday math, units, dates, and time zones (HEA-79).
  `hearth_daemon/install_state.py` — Machine-readable install snapshot written by install-dev.sh (no secrets).
  `hearth_daemon/intent_router.py` — Deterministic per-turn intent classification (HEA-47).
  `hearth_daemon/intent_router_models.py` — Pydantic schema for Ollama JSON intent routing (HEA-47).
  `hearth_daemon/intent_router_ollama.py` — Optional Ollama JSON-schema intent classification (HEA-47).
  `hearth_daemon/launch_agent_sync.py` — Sync user LaunchAgent plist to the stable hearth-daemon-launch wrapper (matches Hearth.app DaemonManager).
  `hearth_daemon/logging_setup.py` — Logging helpers for the Hearth daemon.
  `hearth_daemon/mac_preflight.py` — Mac hardware preflight before large Ollama downloads (no network, no personal data).
  `hearth_daemon/mac_verify_env.py` — Compatibility shim (HEA-238). Implementation moved to ``hearth_nb_dev.mac_verify_env``.
  `hearth_daemon/mac_verify_preflight.py` — Compatibility shim (HEA-238). Implementation moved to ``hearth_nb_dev.mac_verify_preflight``.
  `hearth_daemon/memory.py` — Local SQLite memory: short-term thread context + long-term preference facts.
  `hearth_daemon/model_observability.py` — Safe per-turn model call logging (no message bodies or secrets).
  `hearth_daemon/notebook_store.py` — Notes, people, and past-conversation search inside hearth.db.
  `hearth_daemon/notebook_turn.py` — Deterministic notes, people, and past-conversation turns (HEA-75/76/78).
  `hearth_daemon/ollama_client.py` — Local Ollama health checks via the OpenAI-compatible HTTP API.
  `hearth_daemon/ollama_context.py` — RAM-tier context windows and idempotent Hearth Ollama model variants.
  `hearth_daemon/ollama_keep_alive.py` — Ollama keep_alive parsing (shared by Settings and runtime).
  `hearth_daemon/ollama_runtime.py` — Ollama keep-alive, preload, and request extras (HEA-74).
  `hearth_daemon/place_names.py` — Place-name handling for web search (HEA-82 / HEA-83).
  `hearth_daemon/post_verify_results.py` — Compatibility shim (HEA-238). Implementation moved to ``hearth_nb_dev.post_verify_results``.
  `hearth_daemon/preference_reply.py` — Detect preference-save claims and deterministic remember-turn replies.
  `hearth_daemon/preference_save.py` — Validation helpers for save_preference tool calls.
  `hearth_daemon/release_config.py` — Sparkle feed and GitHub release constants (single source of truth for docs + CI).
  `hearth_daemon/release_install_check.py` — Release vs main staleness for Hearth.app installs (no network).
  `hearth_daemon/reply_sanitize.py` — Strip raw tool-call syntax from model replies before users see them.
  `hearth_daemon/research_url_policy.py` — Allowlist for research_web_page — user URLs and search_web results only.
  `hearth_daemon/roundtrip_daemon.py` — LaunchAgent helpers for Telethon round trips (test daemons only).
  `hearth_daemon/runtime_status.py` — Runtime status file, launchd crash-loop heuristics, and menu-bar aggregation.
  `hearth_daemon/secret_redaction.py` — Redact secrets and credentials from log text (stderr, crash JSON, etc.).
  `hearth_daemon/session.py` — Per-chat turn orchestration: memory, approvals, then agent.
  `hearth_daemon/startup_guard.py` — Crash-loop backoff: pause the daemon instead of rapid KeepAlive restarts.
  `hearth_daemon/status_cli.py` — CLI entry for ``hearth-daemon --status``.
  `hearth_daemon/stub_capability_reply.py` — Deterministic replies when stub Mail/Calendar/Reminders tools are hidden.
  `hearth_daemon/telegram_bot.py` — Telegram channel adapter re-exports (M6 channel hub).
  `hearth_daemon/telegram_roundtrip.py` — Compatibility shim (HEA-238). Implementation moved to ``hearth_nb_dev.telegram_roundtrip``.
  `hearth_daemon/telegram_token_vault.py` — Secure on-disk Telegram bot token vault (0600 file under Application Support).
  `hearth_daemon/thread_history.py` — Thread history sent to the local model: caps and poison filtering.
  `hearth_daemon/thread_summary.py` — Fold older thread turns into one stored summary (HEA-70).
  `hearth_daemon/tool_prepare.py` — Per-turn function tool visibility via pydantic-ai PrepareTools.
  `hearth_daemon/traces_cli.py` — Viewers for local turn traces: ``hearth-daemon traces`` and Telegram ``/traces``.
  `hearth_daemon/tracing.py` — Local-only per-turn tracing (HEA-77).
  `hearth_daemon/turn_policy.py` — Turn-level tool gating for small local models (model always runs).
  `hearth_daemon/web_citations.py` — Visible title + URL sources for web and pasted-URL answers (HEA-72).
  `hearth_daemon/web_content_sanitize.py` — Strip instruction-like lines from fetched page text.
  `hearth_daemon/web_turn_reply.py` — Finalize assistant replies after web research tool errors.
```
