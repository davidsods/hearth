"""``python -m hearth_nb backup`` when HEARTH_NB_BACKUP_ENABLED is on."""

from __future__ import annotations

import sys
from pathlib import Path

from hearth_nb.app import load_settings
from hearth_nb.store.backup import list_hearth_backups, nb_backup_enabled, run_backup_now


def run_backup_cli(argv: list[str]) -> int:
    if not nb_backup_enabled():
        print("hearth-nb backup requires HEARTH_NB_BACKUP_ENABLED", file=sys.stderr)
        return 2
    sub = (argv[0] if argv else "now").strip().lower()
    settings = load_settings()
    data_dir = Path(settings.data_dir)

    if sub in ("help", "-h", "--help"):
        print("usage: python -m hearth_nb backup [now|list]")
        print("       python -m hearth_nb restore [--force] <backup-file>")
        return 0
    if sub == "now":
        try:
            backup = run_backup_now(data_dir)
        except Exception as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"backup {backup.backup_id} -> {backup.path}")
        return 0
    if sub == "list":
        rows = list_hearth_backups(data_dir)
        if not rows:
            print("no backups")
            return 0
        for row in rows:
            print(f"{row.backup_id}\t{row.path}")
        return 0
    print(f"unknown backup subcommand: {sub}", file=sys.stderr)
    return 2


def run_restore_cli(argv: list[str]) -> int:
    if not nb_backup_enabled():
        print("hearth-nb restore requires HEARTH_NB_BACKUP_ENABLED", file=sys.stderr)
        return 2
    force = False
    rest = list(argv)
    if rest and rest[0] == "--force":
        force = True
        rest = rest[1:]
    if len(rest) != 1:
        print("usage: python -m hearth_nb restore [--force] <backup-file>", file=sys.stderr)
        return 2
    settings = load_settings()
    data_dir = Path(settings.data_dir)
    from hearth_nb.store.backup import restore_hearth_db

    try:
        restored = restore_hearth_db(data_dir, rest[0], force=force)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"restored from {restored}")
    return 0