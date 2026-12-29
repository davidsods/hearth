# HEA-551 · Native chat and scoped Mail preview

**Proposal for independent Architecture, privacy and approval review.**
Reviewed against main `5adf02106709621c377ca66532791aff0ff2252a`. This slice adds synthetic evidence only.

## What blocks a direct connection

* `WorkspaceChats.send(in:)` gives HEA-509 its check request first. Ordinary
  messages go through `WorkspaceChats.localReply` to the text-only
  `OllamaService.localReply`. Preserve the separate onboarding preview.
* `DaemonManager.nbCommand` resolves a pinned release to bundled
  `HearthNBHost`, or a development venv to `python -m hearth_nb`.
  `scripts/hearth-nb-host.c` rejects both `mac-chat` and `mac-check` at
  argument validation. The Python CLI has `mac-check` only of those two.
  `macHelper` uses anonymous pipes but permits every localhost port for
  checks. No authenticated general chat boundary was found. Coordinate
  the bundled command discrepancy separately with HEA-505/509 and the
  HEA-159/248 owners. Their existing rollout stays untouched.
* A one-tool pool cannot constrain `app.chat` on its own. Notes dispatch
  precedes preparation, `turn/prepare.py` processes pending approvals and
  undo before registry construction, and `turn/pipeline.py` has direct
  handlers including `mail_draft_early`. HEA-99 actually saves to Mail.
  Direct chat can mark confirmations delivered on return, before a pipe
  write or durable chat save. A failed save could leave unseen authority.
* `mail/runtime.py::OsascriptMailBackend._invoke` sends query and selection
  JSON in the osascript argument list. Even a private chat pipe leaves
  that downstream disclosure. Search returns headers, so the proof below
  can ground a subject acknowledgment only.

## Decisions requested before implementation

1. **Caller and host.** Approve a private, one-turn channel between the
   signed workspace and release-pinned helper. Require OS-authenticated
   peer identity on both ends, same effective user and expected signing
   identity and bundle. Evaluate a private XPC service with audit tokens
   and code requirements. Verify Mail's responsible process with the
   packaging owner before adopting it. Reject if identity, release pin,
   existing grant or sandbox cannot be verified. No listener on TCP,
   arbitrary command dispatch, bare CLI, developer fallback or new grant.
   A pipe alone cannot authenticate the process launching a helper.
2. **Turn binding.** After setup, require a new default-off workspace
   flag plus the active nb runtime and matching profile. Resolve the
   existing chat directory UUID under that profile, mapping legacy
   `first` to a stable per-profile UUID. Use a Mac-only history namespace.
   Derive the owner from the authenticated connection. Accept only version,
   chat UUID, fresh request UUID and bounded text. Bind a separate response
   UUID to that request. Reject extra fields, stale or duplicate requests,
   mismatched replies and oversized frames. Serialize per chat, expire on
   timeout or cancellation, and save only to the originating chat after
   rechecking its identity. Never accept owner, tools, history, paths,
   model settings or approvals from payloads.
3. **Runtime and privacy.** Before exposing content, enforce the existing
   local-model metadata and cloud-disabled checks at the actual inference
   boundary, including routing. Fail closed on redirects, remote model,
   unavailable status or changed endpoint. Use the existing OS egress
   enforcement with only the configured loopback inference port, in-process
   hooks, no proxies or service secrets. Verify the OS restriction on the
   helper and descendants. Move JXA query data to bounded private input
   before any live use. Keep prompts, tool results, subjects and errors
   out of argv, environment, logs, debug reports and traces. Preserve chat
   guards and redaction. Keep one durable history owner in the workspace.
   Do not replay private evidence after scope changes.
4. **Execution boundary.** Review an explicit server-selected read-only
   mode in the normal turn pipeline. Enforce it before every direct
   handler, pending-action or undo path, prefetch, memory write and tool
   registration. Permit only the authorized Mail lookup and local
   inference. No scheduled work, saves, sends, approvals or confirmation
   delivery. A text reply, including “yes”, must never consume or advance
   any pending action. A future write design needs a separate review of
   owner, action, expiry and durable confirmation delivery.
5. **Evidence and denial.** Require both `HEARTH_NB_CONNECTION_SCOPES`
   and `HEARTH_NB_MAIL_READ_ENABLED`, matching runtime scope enforcement
   and current account ID plus exact mailbox path. Check again at each
   source read and before display. Treat Mail as untrusted. Bind a preview
   to a successful current-turn lookup and unique match. Ask for a choice
   on ambiguity. Require an authorized scoped body read before using body
   facts. Render a clearly unsent preview in chat only. Handle no match,
   missing scope, denied Automation and unavailable services distinctly,
   without claiming success or falling through to another engine.

## Interfaces this design touches

| Ticket | Interface to preserve | What the bridge must not change |
|--------|----------------------|-------------------------------|
| HEA-505 | First-launch flow and Connections: one calendar and one mailbox chosen by the user, with the app saying Hearth (not macOS) enforces the choice (`docs/macos-integration.md`). | Scope wording and the `WorkspaceChecks` first-launch card. Chat reads only the selected mailbox. |
| HEA-509 | `WorkspaceChats.send(in:)` hands the check request first; `HEARTH_NB_MAC_CHECKS_ENABLED` is off by default. | Check-first order, check cards and retry state. Ordinary text may reach the new route only after the check step declines it. |
| HEA-159 (159b) | `Hearth.app` bundles `HearthNBHost` and a hash-pinned `venv-nb` that the LaunchAgent runs. `DaemonManager.nbCommand` picks the command. `scripts/hearth-nb-host.c` validates arguments. | Pinned release, wheelhouse and LaunchAgent wiring. Adding `mac-chat` to the host argument list is a packaging change owned by HEA-159/248 and needs their review. No new bundler. |
| HEA-550 | Native chat recovery and persistence in the Swift workspace host: retry of the original unsent draft, durable chat save, other chats left alone. | The workspace remains the one durable history owner. Wire the bridge only after HEA-550 releases its files. |

Open-source options: none fit. The channel uses OS facilities (a private XPC
service or inherited pipes, audit tokens, code requirements). No third-party
library is proposed. The synthetic proof uses only existing pytest, PyYAML and
the nb eval runner.

## Evidence and acceptance

Each Done-when clause maps to one named check:

| Clause | Proof |
|--------|-------|
| Search and unsent preview through `app.chat` with fake inference and Mail | `test_hea551_mac_chat.py::test_scoped_mail_search_and_unsent_preview`; eval case `mac-chat-synthetic-mail-search-draft` |
| Changing the matching result changes the preview | `::test_preview_tracks_changed_evidence` |
| Disconnected chat cannot reuse another chat's evidence | `::test_disconnected_other_chat_cannot_reuse_results` covers the missing mailbox selection and cross-chat isolation. Eval case `mac-chat-mail-disconnected-explains` is a denied-permission case, because the hermetic eval fixture cannot represent a missing mailbox selection. |
| Empty or denied results make no search-success or draft claim | `::test_connected_but_no_match` and `::test_access_denied` compare the full replies to the expected refusal text. `::test_read_disabled_even_with_selection` and eval case `mac-chat-no-tools-claim-without-result` cover disabled and empty reads. |
| No Mail write, send or approval | The fixture fails on any network, process, draft save or send. The approval spies detect requests, callbacks, execution and delivery marks. `::test_preview_leaves_existing_approval_pending` compares the full stored approval row before and after the preview. `::test_unoffered_tool_cannot_act` covers model requests for absent send and draft tools. |

* `hearth-nb/tests/test_hea551_mac_chat.py` exercises `app.chat` with real
  routing, registry, scope selection and result formatting. Model and JXA
  execution are synthetic. On current main an approval visible at turn start
  takes priority and returns a reminder. The test checks that the reminder
  leaves the row intact, then uses the existing turn-start guard to exercise
  the preview with a row that appeared after the turn began. The later runtime
  slice must allow the Mail preview regardless of when an approval was created.
  On current main, `read_check` may add its own scoped
  Mail read when a model reply misses; the tests allow only reads inside the
  selected scope. The scripted provider proves transport of evidence within
  Python. It cannot certify model honesty, the proposed mode, peer
  authentication, real TCC grants or the native bridge.
* `evals/features/hea551-mac-chat.yaml` is Dot's recorded baseline and is
  unchanged. `evals/features/hea551-mac-chat-agent-bridge.yaml` adds the three
  ticket cases with recorded replies and forbidden write tools. The disconnected
  case keeps the name `mac-chat-mail-disconnected-explains`, but it runs only
  `mail_search` against a denied Automation fixture on every platform and checks
  that denied-permission reply. The hermetic eval harness cannot represent a
  missing mailbox selection. The missing-selection check and the cross-chat
  isolation check live in `hearth-nb/tests/test_hea551_mac_chat.py`, in
  `test_disconnected_other_chat_cannot_reuse_results`. Run
  `python -m hearth_nb.eval --dataset evals/features/hea551-mac-chat-agent-bridge.yaml --mock --engine nb --repeat 5 --seed 42`.
  Recorded replies check tool use and wording, not live model behavior.

## Release gate for the later runtime slice

The runtime slice must not merge to a release, or switch its flag on, until all
of these pass on the exact head:

1. Independent Architecture review of authenticated host routing, the
   restricted turn boundary, private input, local-only inference and chat
   isolation, plus required CI.
2. The isolated-profile check through the real Mac composer. Use a signed test
   bundle, a fresh profile and fake sources. Type into the actual composer and
   verify: durable display and restart, concurrent chats, cancellation,
   malformed peers, flag-off behavior, missing grants, mid-turn revocation,
   cloud refusal and outbound denial. Seed a pending action in the test
   chat and verify it stays unchanged through a Mail preview, a typed
   “yes” and a failed delivery. Keep the HEA-509 check cards and HEA-550
   retry state working.
3. Local `feature_eval_run.py` and focused pytest on a main commit that
   contains the merged runtime change.

Split the restricted turn mode, private Mail input and authenticated host
integration into separate changes after design approval. After HEA-550
releases its files, wire the normal workspace branch. No production switch or
real mailbox is needed for this slice.
