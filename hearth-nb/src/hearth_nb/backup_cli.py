"""``python -m hearth_nb backup`` when HEARTH_NB_BACKUP_ENABLED is on."""

from __future__ import annotations

import sys
from pathlib import Path

from hearth_nb.app import load_settings
from hearth_nb.local_backup import backup_enabled, list_backups, restore_backup, run_backup_now


def run_backup_cli(argv: list[str]) -> int:
    if not backup_enabled():
        print("hearth-nb backup requires HEARTH_NB_BACKUP_ENABLED", file=sys.stderr)
        return 2
    sub = (argv[0] if argv else "help").strip().lower()
    settings = load_settings()
    data_dir = Path(settings.data_dir)

    if sub in ("help", "-h", "--help"):
        print("usage: python -m hearth_nb backup [now|list|restore [--force] <id>]")
        print("restore removes *.pre-restore-<stamp> safety copies after a successful run")
        return 0
    if sub == "now":
        try:
            backup = run_backup_now(data_dir)
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"backup {backup.backup_id} files={len(backup.files)}")
        return 0
    if sub == "list":
        rows = list_backups(data_dir)
        if not rows:
            print("no backups")
            return 0
        for row in rows:
            print(f"{row.backup_id}\t{row.created_at}\tfiles={len(row.files)}")
        return 0
    if sub == "restore":
        force = False
        rest = argv[1:]
        if rest and rest[0] == "--force":
            force = True
            rest = rest[1:]
        if len(rest) < 1:
            print("usage: python -m hearth_nb backup restore [--force] <backup-id>", file=sys.stderr)
            return 2
        try:
            chosen = restore_backup(data_dir, rest[0], force=force)
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"restored from {chosen.backup_id}")
        return 0
    print(f"unknown backup subcommand: {sub}", file=sys.stderr)
    return 2