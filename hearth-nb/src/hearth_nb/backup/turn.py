"""Deterministic backup / restore chat handling (HEA-105)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.backup.routing import (
    restore_backup_path_from_message,
    user_message_requests_backup,
    user_message_requests_restore_from_backup,
)
from hearth_nb.backup.service import nb_backup_enabled, resolve_restore_bundle, run_backup, run_restore

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

logger = logging.getLogger(__name__)

_RESTORE_ACTION = "restore_from_backup"


def register_restore_executor(gate: ApprovalGate, *, data_dir: Path) -> None:
    if not nb_backup_enabled():
        return

    def _execute(payload: dict) -> str:
        bundle = str(payload.get("backup_dir") or "").strip()
        if not bundle:
            raise RuntimeError("restore payload missing backup_dir")
        return run_restore(data_dir, Path(bundle))

    gate.register_executor(_RESTORE_ACTION, _execute)


@dataclass
class BackupTurnSetup:
    early_reply: str | None = None


def try_backup_turn(
    user_text: str,
    *,
    settings: HearthSettings,
    approval_gate: ApprovalGate | None,
    chat_id: str,
) -> BackupTurnSetup:
    if not nb_backup_enabled():
        return BackupTurnSetup()
    text = user_text.strip()
    if user_message_requests_backup(text):
        try:
            bundle = run_backup(settings.data_dir)
            manifest = json.loads(bundle.manifest_path.read_text(encoding="utf-8"))
            count = len(manifest.get("files") or [])
            return BackupTurnSetup(
                early_reply=(
                    f"Backup complete: saved {count} database file(s) to {bundle.directory.name}."
                )
            )
        except Exception:
            logger.exception("chat backup failed")
            return BackupTurnSetup(
                early_reply=(
                    "I could not complete the backup. Check the logs for details; "
                    "your data was not changed."
                )
            )
    if user_message_requests_restore_from_backup(text):
        if approval_gate is None:
            return BackupTurnSetup(
                early_reply="Restore needs an approval gate, but none is configured for this turn."
            )
        try:
            bundle = resolve_restore_bundle(settings.data_dir, restore_backup_path_from_message(text))
        except FileNotFoundError as exc:
            return BackupTurnSetup(early_reply=f"I could not find a backup to restore: {exc}")
        prompt = approval_gate.request(
            chat_id,
            action_type=_RESTORE_ACTION,
            impact=ImpactTag.DESTRUCTIVE,
            summary=f"Restore local Hearth data from backup {bundle.name}",
            payload={"backup_dir": str(bundle)},
        )
        return BackupTurnSetup(early_reply=prompt)
    return BackupTurnSetup()