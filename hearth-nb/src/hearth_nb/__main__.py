"""CLI entry for the hearth-nb test daemon (`com.hearth.nb-test`)."""

from __future__ import annotations

import sys


def _cli_backup_restore(argv: list[str]) -> None:
    from hearth_nb.app import load_settings
    from hearth_nb.backup.service import nb_backup_enabled, resolve_restore_bundle, run_backup, run_restore

    if not nb_backup_enabled():
        raise SystemExit("HEARTH_NB_BACKUP_ENABLED is off")
    settings = load_settings()
    sub = argv[0] if argv else ""
    if sub == "backup":
        bundle = run_backup(settings.data_dir)
        print(bundle.directory)
        return
    if sub == "restore":
        if len(argv) < 2 or not argv[1].strip():
            raise SystemExit("usage: python -m hearth_nb restore <backup-dir-or-name>")
        target = resolve_restore_bundle(settings.data_dir, argv[1])
        print(run_restore(settings.data_dir, target))
        return
    raise SystemExit(f"unknown backup subcommand: {sub!r}")


def main() -> None:
    from hearth_nb.egress import maybe_install_egress_logger

    maybe_install_egress_logger()
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "help"):
        print("usage: python -m hearth_nb [telegram|backup|restore <file>]")
        raise SystemExit(0)
    command = "telegram"
    if len(sys.argv) > 1 and sys.argv[1] not in ("-h", "--help", "help"):
        command = sys.argv[1]
    if command == "backup":
        _cli_backup_restore(["backup"])
        return
    if command == "restore":
        _cli_backup_restore(["restore", *sys.argv[2:]])
        return
    if command == "telegram":
        import asyncio

        from hearth_nb.channels.telegram import run_telegram_bot
        from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
        from hearth_nb.egress_policy import channel_egress_lifecycle

        async def _telegram_with_channel_egress() -> None:
            async with channel_egress_lifecycle("telegram", egress_hosts=TELEGRAM_API_HOSTS):
                await run_telegram_bot()

        asyncio.run(_telegram_with_channel_egress())
        return
    raise SystemExit(f"unknown command: {command}")


if __name__ == "__main__":
    main()