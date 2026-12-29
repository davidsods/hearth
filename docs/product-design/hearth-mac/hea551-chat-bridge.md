# HEA-551 · Native chat and scoped Mail preview

**Proposal for independent Architecture, privacy and approval review.** Based on
main `66f92dfd`. This change adds synthetic evidence only. It enables no route.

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

## Evidence and acceptance

* `hearth-nb/tests/test_hea551_mac_chat.py` exercises `app.chat` with
  real routing, registry, scope selection and result formatting. Both
  model and JXA execution are synthetic. Changing the subject changes
  the preview. Tests also cover disabled reads, denied Automation,
  disconnect followed by another chat, and attempts to call the absent
  send and draft tools. The scripted provider proves transport of
  evidence within Python. It cannot certify model honesty, the proposed
  mode, peer authentication, real TCC grants or the native bridge.
* `evals/features/hea551-mac-chat.yaml` case
  `scoped-mail-search-and-unsent-preview` uses recorded model steps.
  Run `python -m hearth_nb.eval --dataset evals/features/hea551-mac-chat.yaml --mock --engine nb --repeat 5 --seed 42`
  in the nb eval environment. Run the companion pytest for dynamic evidence.
* After design approval, split the restricted turn mode, private Mail
  input, and authenticated host integration into separate changes.
  After HEA-550 releases its files, wire the normal workspace branch
  while preserving check cards and retry state. In an isolated signed
  test bundle with fake sources, drive the actual composer and verify
  durable display, restart, concurrent chats, cancellations, malformed
  peers, flag-off behavior, missing grants, mid-turn revocation, cloud
  refusal, outbound denial and unchanged pending actions after failed
  delivery. Require independent review and required CI on each exact head.
  No production switch or real mailbox is needed for this experiment.
