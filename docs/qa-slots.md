# Manual local QA slots (HEA-520)

**Proposed, inactive.** Dot, Pip and Duet must first agree on the directory,
the protocol, coverage of other users of the model and a safe time window.
An owner must separately verify real hardware capacity before shared use.
This patch creates no shared directory, starts no jobs and changes no callers.

Use one stable local directory on the same Mac under the same OS account.
The proposed location is ~/hearth-workers/locks/qa-model-v1, expanded to
the same absolute path by every participant. It must already exist. Do not
use separate test homes, worktree-specific paths or network storage for
shared coordination. Use only a temporary directory for offline tests.

## Protocol

1. For one short, authorized synthetic check, enter
   `hearth_nb_dev.qa_slots.reserve_qa_slot(directory)` in the worker that
   will hold the slot. Pass an absolute pathlib.Path explicitly.
2. The helper tries qa-1.lock, qa-2.lock and qa-3.lock once in order using
   nonblocking exclusive flock. On NoSlotAvailable, defer the check. On
   any other error, stop and resolve it with the owners. Never proceed
   unreserved or start a background retry.
3. Keep the context open until the check finishes. One holder may have
   at most one request in flight. Do not fork, pass descriptors to other
   processes, fan out work or leave requests running after release.
4. Context exit closes the descriptor even on exception. Process exit
   releases the lock when the last descriptor closes. There is no lease
   expiry or eviction. The three empty files persist. Never delete, rename
   or replace them or their directory, even if a worker seems stuck.

The limit covers cooperative holds only. It cannot detect other clients,
guarantee model availability or stop work still running on a backend after
a disconnect. Confirm a safe window again after interrupted work. Existing
worker and Telegram locks remain independent. A slot grants no permission
to use a model, bot, account or data.

## Offline proof

With the developer package installed, run
`python -m pytest -q tests/test_qa_slots.py`. Three spawned processes hold
distinct slots. The parent tests immediate refusal and reuses the released
slot while two holders remain. Both ordinary return and exit without Python
cleanup are covered. Other tests check exceptions and invalid paths.
