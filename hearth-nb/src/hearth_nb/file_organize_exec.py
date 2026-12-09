"""Execute bound organize plans with durable journaling (HEA-91 slice B)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from hearth_nb.file_organize_errors import FileOrganizeValidationError
from hearth_nb.file_organize_config import nb_file_organize_enabled
from hearth_nb.file_organize_journal import (
    OrganizeClaim,
    abandon_empty_claim,
    begin_claim,
    bound_plan_hash,
    finish_claim,
    journal_inverse_before_mutation,
    load_inverse,
    mark_last_step_applied,
    rollback_last_journal_step,
)
from hearth_nb.file_organize_paths import (
    FileIdentity,
    PinnedRoots,
    ResolvedFile,
    close_pinned_roots,
    default_organize_root_paths,
    identities_match,
    move_to_trash_resolved,
    pin_organize_roots,
    rename_resolved,
    resolve_existing_file,
    restore_from_trash_resolved,
    set_organize_roots_for_tests,
)
from hearth_nb.file_organize_plan import format_bound_plan_summary

_TEST_TRASH: Path | None = None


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


def _record_chat_undo(
    *,
    approval_id: str,
    chat_id: str,
    inverse_steps: list[dict[str, Any]],
    source_message_id: str | None,
    summary: str,
) -> None:
    from hearth_nb.action_journal import upsert_file_organize_undo

    upsert_file_organize_undo(
        approval_id=approval_id,
        chat_id=chat_id,
        inverse_steps=inverse_steps,
        source_message_id=source_message_id,
        forward_summary=summary,
    )


def execute_bound_plan(
    steps: list[dict[str, Any]],
    *,
    approval_id: str,
    chat_id: str = "",
    source_message_id: str | None = None,
    pinned: PinnedRoots | None = None,
) -> str:
    if not nb_file_organize_enabled():
        return "File organize is disabled (HEARTH_NB_FILE_ORGANIZE_ENABLED=false)."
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

    own_pin = pinned is None
    pinned = pinned or pin_organize_roots(default_organize_root_paths())
    inverse = list(resumed or load_inverse(aid))
    if inverse and not inverse[-1].get("applied", True):
        # Prepared but never applied (crash before the rename): redo that step.
        inverse = rollback_last_journal_step(aid)
    trash_pin: PinnedRoots | None = None
    try:
        start = len(inverse)
        for idx, raw in enumerate(steps):
            if idx < start:
                continue
            op = str(raw.get("op") or "")
            root_index = int(raw["root_index"])
            src = ResolvedFile(
                root_index,
                tuple(str(p) for p in raw["src_parts"]),
                _identity_from_dict(raw["src_identity"]),
            )
            src_path = pinned.paths[root_index].joinpath(*src.rel_parts)
            got = resolve_existing_file(pinned, src_path)
            if not identities_match(src.identity, got.identity):
                raise FileOrganizeValidationError(
                    "A file changed since the preview. Ask me to organize again."
                )
            if op == "trash":
                if trash_pin is None:
                    trash_pin = _trash_pin()
                inv = {
                    "op": "restore",
                    "file_root_index": root_index,
                    "trash_parts": [raw["trash_name"]],
                    "dst_parts": list(src.rel_parts),
                    "src_identity": raw["src_identity"],
                }
                inverse = journal_inverse_before_mutation(
                    aid,
                    inverse_step=inv,
                    partial_label=f"step {idx + 1}/{len(steps)}",
                )
                _record_chat_undo(
                    approval_id=aid,
                    chat_id=chat_id or "hearth-nb",
                    inverse_steps=inverse,
                    source_message_id=source_message_id,
                    summary=format_bound_plan_summary(steps[: idx + 1], pinned=pinned),
                )
                move_to_trash_resolved(
                    pinned,
                    trash_pin,
                    src,
                    expected=src.identity,
                    trash_name=str(raw["trash_name"]),
                )
                inverse = mark_last_step_applied(aid)
                _record_chat_undo(
                    approval_id=aid,
                    chat_id=chat_id or "hearth-nb",
                    inverse_steps=inverse,
                    source_message_id=source_message_id,
                    summary=format_bound_plan_summary(steps[: idx + 1], pinned=pinned),
                )
            else:
                dst_parts = tuple(str(p) for p in raw["dst_parts"])
                inv = {
                    "op": "move",
                    "root_index": root_index,
                    "src_parts": list(dst_parts),
                    "dst_parts": list(src.rel_parts),
                    "src_identity": raw["src_identity"],
                }
                inverse = journal_inverse_before_mutation(
                    aid,
                    inverse_step=inv,
                    partial_label=f"step {idx + 1}/{len(steps)}",
                )
                _record_chat_undo(
                    approval_id=aid,
                    chat_id=chat_id or "hearth-nb",
                    inverse_steps=inverse,
                    source_message_id=source_message_id,
                    summary=format_bound_plan_summary(steps[: idx + 1], pinned=pinned),
                )
                rename_resolved(pinned, src, dst_parts, expected=src.identity)
                inverse = mark_last_step_applied(aid)
                _record_chat_undo(
                    approval_id=aid,
                    chat_id=chat_id or "hearth-nb",
                    inverse_steps=inverse,
                    source_message_id=source_message_id,
                    summary=format_bound_plan_summary(steps[: idx + 1], pinned=pinned),
                )
        msg = f"Done. Applied {len(steps)} file change(s)."
        finish_claim(aid, plan_hash=plan_hash, outcome=msg, inverse_steps=inverse)
        return msg
    except FileOrganizeValidationError as exc:
        if not inverse:
            abandon_empty_claim(aid)
            return exc.user_message
        partial = f"{exc.user_message} Stopped after {len(inverse)} step(s); say undo to revert."
        from hearth_nb.file_organize_journal import _PARTIAL

        finish_claim(
            aid,
            plan_hash=plan_hash,
            outcome=f"{_PARTIAL}{len(inverse)}/{len(steps)}",
            inverse_steps=inverse,
        )
        return partial
    except OSError:
        if inverse:
            inverse = rollback_last_journal_step(aid)
            partial = f"I couldn't finish. Say undo to revert {len(inverse)} step(s)."
            from hearth_nb.file_organize_journal import _PARTIAL

            finish_claim(
                aid,
                plan_hash=plan_hash,
                outcome=f"{_PARTIAL}{len(inverse)}/{len(steps)}",
                inverse_steps=inverse,
            )
            return partial
        abandon_empty_claim(aid)
        return "I couldn't organize those files."
    finally:
        if trash_pin is not None:
            close_pinned_roots(trash_pin)
        if own_pin:
            close_pinned_roots(pinned)


def apply_organize_undo_steps(steps: list[dict[str, Any]]) -> None:
    pinned = pin_organize_roots(default_organize_root_paths())
    trash_pin: PinnedRoots | None = None
    try:
        for raw in reversed(steps):
            if not raw.get("applied", True):
                continue  # prepared only; the filesystem was never changed
            op = str(raw.get("op") or "")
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
    finally:
        if trash_pin is not None:
            close_pinned_roots(trash_pin)
        close_pinned_roots(pinned)