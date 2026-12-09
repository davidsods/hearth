"""Execute bound organize plans with durable journaling (HEA-91 slice B)."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

from hearth_nb.file_organize_errors import FileOrganizeValidationError
from hearth_nb.file_organize_config import organize_files_enabled
from hearth_nb.file_organize_journal import (
    OrganizeClaim,
    abandon_empty_claim,
    begin_claim,
    bound_plan_hash,
    finish_claim,
    journal_inverse_before_mutation,
    load_inverse,
    rollback_last_journal_step,
)
from hearth_nb.file_organize_paths import (
    FileIdentity,
    PinnedRoots,
    ResolvedFile,
    assert_root_fd_matches,
    close_pinned_roots,
    create_destination_parents,
    default_organize_root_paths,
    identities_match,
    move_to_trash_resolved,
    pin_organize_roots,
    remove_created_parents,
    rename_resolved,
    resolve_existing_file,
    restore_from_trash_resolved,
    set_organize_roots_for_tests,
)
from hearth_nb.file_organize_plan import format_bound_plan_summary

_TEST_TRASH: Path | None = None
_EXEC_TIMEOUT_SECONDS = 60.0


def set_trash_dir_for_tests(path: Path | None) -> None:
    global _TEST_TRASH
    _TEST_TRASH = path


def reset_file_organize_test_hooks() -> None:
    set_organize_roots_for_tests(None)
    set_trash_dir_for_tests(None)
    from hearth_nb.file_organize_journal import reset_file_organize_journal_for_tests

    reset_file_organize_journal_for_tests()


def file_organize_undo_enabled() -> bool:
    from hearth_nb.file_organize_config import file_organize_undo_enabled as _undo

    return _undo()


def _identity_from_dict(data: dict[str, Any]) -> FileIdentity:
    return FileIdentity(
        int(data["dev"]),
        int(data["ino"]),
        int(data["size"]),
        int(data["mtime_ns"]),
        int(data.get("nlink", 1)),
    )


def _default_trash_root() -> Path:
    if _TEST_TRASH is not None:
        return _TEST_TRASH
    if sys.platform == "darwin":
        return Path.home() / ".Trash"
    return Path.home() / ".local" / "share" / "Trash" / "files"


def _trash_pin() -> PinnedRoots:
    return pin_organize_roots([_default_trash_root()])


def _assert_bound_step_roots(pinned: PinnedRoots, steps: list[dict[str, Any]]) -> None:
    for raw in steps:
        idx = int(raw["root_index"])
        want_dev = int(raw["root_dev"])
        want_ino = int(raw["root_ino"])
        ident = pinned.root_identities[idx]
        if ident.dev != want_dev or ident.ino != want_ino:
            raise FileOrganizeValidationError(
                "The approved folders changed. Please preview again."
            )
        assert_root_fd_matches(pinned, idx)
        if raw.get("root_path") != str(pinned.paths[idx]):
            raise FileOrganizeValidationError(
                "The approved folders changed. Please preview again."
            )


def _record_chat_undo(
    *,
    approval_id: str,
    chat_id: str,
    inverse_steps: list[dict[str, Any]],
    summary: str,
) -> None:
    from hearth_nb.action_journal import upsert_file_organize_undo

    upsert_file_organize_undo(
        approval_id=approval_id,
        chat_id=chat_id,
        inverse_steps=inverse_steps,
        forward_summary=summary,
    )


def execute_bound_plan(
    steps: list[dict[str, Any]],
    *,
    approval_id: str,
    chat_id: str = "",
    pinned: PinnedRoots | None = None,
) -> str:
    if not organize_files_enabled():
        return "File organize is disabled (HEARTH_NB_ORGANIZE_FILES_ENABLED=false)."
    aid = str(approval_id or "").strip()
    if not aid:
        return (
            "TOOL_ERROR: File organize runs only after explicit user approval. "
            "Do not claim files were changed."
        )
    plan_hash = bound_plan_hash(steps)
    state, prior_msg, resumed = begin_claim(aid, plan_hash=plan_hash)
    if state == OrganizeClaim.DUPLICATE and prior_msg:
        return prior_msg
    if state == OrganizeClaim.PLAN_MISMATCH:
        return "That confirmation does not match the pending organize plan."
    if state == OrganizeClaim.IN_FLIGHT and not resumed:
        return "That organize plan is already running."

    settle_claim = True
    own_pin = pinned is None
    inverse = list(resumed or load_inverse(aid))
    trash_pin: PinnedRoots | None = None
    created: list = []
    root_index = 0
    msg = "I couldn't finish organizing those files."
    try:
        try:
            pinned = pinned or pin_organize_roots(default_organize_root_paths())
            _assert_bound_step_roots(pinned, steps)
            if inverse:
                # The last inverse may have been written just before an interruption.
                last = inverse[-1]
                if last["op"] == "restore":
                    trash_pin = _trash_pin()
                    location, index, parts = trash_pin, 0, last["trash_parts"]
                else:
                    location, index, parts = pinned, last["root_index"], last["src_parts"]
                try:
                    actual = resolve_existing_file(location, location.paths[index].joinpath(*parts))
                    completed = identities_match(_identity_from_dict(last["src_identity"]), actual.identity)
                except (FileOrganizeValidationError, FileNotFoundError):
                    completed = False
                if not completed:
                    remove_created_parents(pinned, index, last.get("created", []))
                    inverse = rollback_last_journal_step(aid)

            deadline = time.monotonic() + _EXEC_TIMEOUT_SECONDS
            for idx in range(len(inverse), len(steps)):
                if time.monotonic() > deadline:
                    raise FileOrganizeValidationError(
                        "Organize ran out of time before finishing. "
                        "Say undo to revert completed steps."
                    )
                raw = steps[idx]
                root_index = int(raw["root_index"])
                src = ResolvedFile(
                    root_index, tuple(raw["src_parts"]), _identity_from_dict(raw["src_identity"])
                )
                identity = raw["src_identity"]
                if raw["op"] == "trash":
                    trash_pin = trash_pin or _trash_pin()
                    inv = {
                        "op": "restore",
                        "file_root_index": root_index,
                        "trash_parts": [raw["trash_name"]],
                        "dst_parts": list(src.rel_parts),
                        "src_identity": identity,
                        "root_dev": raw["root_dev"],
                        "root_ino": raw["root_ino"],
                    }
                else:
                    dst_parts = tuple(raw["dst_parts"])
                    create_destination_parents(pinned, root_index, dst_parts, created)
                    inv = {
                        "op": "move", "root_index": root_index,
                        "src_parts": list(dst_parts), "dst_parts": list(src.rel_parts),
                        "src_identity": identity, "created": created,
                    }
                inv["root_path"] = raw["root_path"]
                inv["root_dev"] = raw["root_dev"]
                inv["root_ino"] = raw["root_ino"]
                inverse = journal_inverse_before_mutation(
                    aid, inverse_step=inv, partial_label=f"step {idx + 1}/{len(steps)}"
                )
                applied = False
                try:
                    if raw["op"] == "trash":
                        move_to_trash_resolved(
                            pinned,
                            trash_pin,
                            src,
                            expected=src.identity,
                            trash_name=raw["trash_name"],
                        )
                    else:
                        rename_resolved(pinned, src, dst_parts, expected=src.identity)
                    applied = True
                except BaseException:
                    if not applied:
                        inverse = rollback_last_journal_step(aid)
                    raise
                created = []
            moved = len(inverse)
            msg = f"moved {moved} of {len(steps)}"
        except (FileOrganizeValidationError, OSError) as exc:
            if created:
                remove_created_parents(pinned, root_index, created)
            msg = exc.user_message if isinstance(exc, FileOrganizeValidationError) else (
                "I couldn't finish organizing those files."
            )
            if inverse:
                msg += f" Stopped after {len(inverse)} step(s); say undo to revert."
        if inverse:
            _record_chat_undo(
                approval_id=aid,
                chat_id=chat_id or "hearth-nb",
                inverse_steps=inverse,
                summary=format_bound_plan_summary(steps[:len(inverse)]),
            )
        return msg
    except BaseException:
        if pinned is not None and created:
            remove_created_parents(pinned, root_index, created)
        if inverse and not msg.endswith("say undo to revert."):
            if not msg:
                msg = "I couldn't finish organizing those files."
            msg += f" Stopped after {len(inverse)} step(s); say undo to revert."
            _record_chat_undo(
                approval_id=aid,
                chat_id=chat_id or "hearth-nb",
                inverse_steps=inverse,
                summary=format_bound_plan_summary(steps[: len(inverse)]),
            )
        raise
    finally:
        if settle_claim:
            if inverse:
                finish_claim(aid, plan_hash=plan_hash, outcome=msg, inverse_steps=inverse)
            else:
                abandon_empty_claim(aid)
        if trash_pin is not None:
            close_pinned_roots(trash_pin)
        if own_pin and pinned is not None:
            close_pinned_roots(pinned)


def apply_organize_undo_steps(steps: list[dict[str, Any]]) -> None:
    pinned = pin_organize_roots(default_organize_root_paths())
    trash_pin: PinnedRoots | None = None
    try:
        for raw in reversed(steps):
            op = str(raw.get("op") or "")
            root = raw.get("file_root_index") if op == "restore" else raw["root_index"]
            got = pinned.root_identities[root]
            want_dev = int(raw.get("root_dev", got.dev))
            want_ino = int(raw.get("root_ino", got.ino))
            if got.dev != want_dev or got.ino != want_ino:
                raise FileOrganizeValidationError("The approved folders changed.")
            assert_root_fd_matches(pinned, root)
            if raw.get("root_path", str(pinned.paths[root])) != str(pinned.paths[root]):
                raise FileOrganizeValidationError("The approved folders changed.")
            ident = _identity_from_dict(raw["src_identity"])
            if op == "restore":
                if trash_pin is None:
                    trash_pin = _trash_pin()
                trash_parts = tuple(str(p) for p in raw["trash_parts"])
                file_root = int(raw["file_root_index"])
                dst = ResolvedFile(
                    file_root,
                    tuple(str(p) for p in raw["dst_parts"]),
                    ident,
                )
                restore_from_trash_resolved(
                    trash_pin,
                    pinned,
                    trash_parts,
                    dst,
                    expected=ident,
                )
                continue
            root_index = int(raw["root_index"])
            src = ResolvedFile(
                root_index,
                tuple(str(p) for p in raw["src_parts"]),
                ident,
            )
            dst_parts = tuple(str(p) for p in raw["dst_parts"])
            rename_resolved(pinned, src, dst_parts, expected=ident)
            remove_created_parents(pinned, root_index, raw.get("created", []))
    finally:
        if trash_pin is not None:
            close_pinned_roots(trash_pin)
        close_pinned_roots(pinned)