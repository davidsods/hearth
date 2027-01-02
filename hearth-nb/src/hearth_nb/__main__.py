"""CLI entry for the hearth-nb test daemon (`com.hearth.nb-test`)."""

from __future__ import annotations

import sys


def _exit_for_telegram_refusal(exc: BaseException) -> None:
    """Print the refusal and exit. Never a traceback, and never the token.

    A missing token exits 0. The LaunchAgent restarts only a non-zero exit, so
    launchd does not hot-loop. Any other refusal stays exit 2.
    """
    from hearth_nb.cutover import MissingTelegramToken

    print(str(exc), file=sys.stderr)
    if isinstance(exc, MissingTelegramToken):
        raise SystemExit(0) from exc
    raise SystemExit(2) from exc


def main() -> None:
    from hearth_nb.os_egress import require_os_egress_sandbox_when_enforced

    require_os_egress_sandbox_when_enforced()
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "help"):
        from hearth_nb.connection_scopes import enabled as connection_scopes_enabled
        from hearth_nb.store.backup import nb_backup_enabled

        parts = ["telegram", "status", "doctor", "keychain …", "browser install", "--version"]
        if nb_backup_enabled():
            parts.extend(["backup", "restore"])
        if connection_scopes_enabled():
            parts.append("index-clear")
        parts.append("cutover …")
        print(f"usage: python -m hearth_nb [{'|'.join(parts)}]")
        raise SystemExit(0)
    command = "telegram"
    if len(sys.argv) > 1 and sys.argv[1] not in ("-h", "--help", "help"):
        command = sys.argv[1]
    if command == "keychain":
        from hearth_nb.keychain import HEARTH_KEYCHAIN_ITEMS, KeychainError, purge_data_protection_items

        args = sys.argv[2:]
        if args == ["list-items"]:
            for service, account in HEARTH_KEYCHAIN_ITEMS:
                print(f"{service}\t{account}")
        elif args == ["purge-data-protection"]:
            try:
                purge_data_protection_items()
            except KeychainError as exc:
                print(str(exc), file=sys.stderr)
                raise SystemExit(1) from None
        else:
            raise SystemExit("usage: python -m hearth_nb keychain [list-items|purge-data-protection]")
        raise SystemExit(0)
    if command in ("--version", "-V", "version"):
        from hearth_nb import __version__
        from hearth_nb.python_runtime import require_supported_python

        require_supported_python()
        print(__version__)
        raise SystemExit(0)
    if command in ("doctor", "--doctor"):
        from hearth_nb.egress import maybe_install_egress_hooks
        from hearth_nb.doctor import run_doctor

        maybe_install_egress_hooks()
        raise SystemExit(run_doctor())
    if command == "cutover":
        from hearth_nb.cutover import assert_nb_bootstrap_allowed, assert_nb_may_use_telegram_source

        sub = sys.argv[2] if len(sys.argv) > 2 else ""
        try:
            if sub == "bootstrap-guard":
                assert_nb_bootstrap_allowed()
            elif sub == "telegram-guard":
                assert_nb_may_use_telegram_source()
            else:
                raise SystemExit("usage: python -m hearth_nb cutover [bootstrap-guard|telegram-guard]")
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(1) from exc
        raise SystemExit(0)
    if command in ("status", "--status"):
        from hearth_nb.egress import maybe_install_egress_hooks
        from hearth_nb.status_cli import run_status

        maybe_install_egress_hooks()
        raise SystemExit(run_status())
    if command == "backup":
        from hearth_nb.store.backup import nb_backup_enabled

        if not nb_backup_enabled():
            raise SystemExit(f"unknown command: {command}")
        from hearth_nb.backup_cli import run_backup_cli

        raise SystemExit(run_backup_cli(sys.argv[2:]))
    if command == "browser":
        from hearth_nb.browser.install import run_browser_cli

        raise SystemExit(run_browser_cli(sys.argv[2:]))
    if command == "index-clear":
        import sqlite3

        from hearth_nb.connection_scopes import enabled as connection_scopes_enabled

        if not (scopes_enabled := connection_scopes_enabled()):
            raise SystemExit("Connection scopes are off. Hearth's local index was left intact.")
        if len(sys.argv) != 2:
            raise SystemExit("usage: python -m hearth_nb index-clear")

        from hearth_nb.documents.file_index import IndexCheckpointBusy, clear_index
        from hearth_nb.settings import get_settings

        try:
            removed = clear_index(get_settings().data_dir, scopes_enabled=scopes_enabled)
        except IndexCheckpointBusy:
            raise SystemExit("Hearth's local index is busy. Try again to finish clearing cached contents.") from None
        except (OSError, ValueError, sqlite3.Error):
            raise SystemExit("Hearth couldn't clear its local index. Check access and try again.") from None
        if removed:
            folders = "folder" if removed == 1 else "folders"
            print(f"Local index cleared. Removed cached file contents and index entries for {removed} {folders}.")
        else:
            print("Local index already clear. Nothing remained to remove.")
        raise SystemExit(0)
    if command == "mac-check":
        from hearth_nb import mac_checks
        from hearth_nb.egress import maybe_install_egress_hooks

        if not mac_checks.enabled():
            raise SystemExit("Checks are off.")
        maybe_install_egress_hooks()
        print(mac_checks.run_cli(sys.stdin.read()))
        raise SystemExit(0)
    if command == "mac-memory":
        import json

        from hearth_nb.memory_review import run_mac_memory_cli

        print(json.dumps(run_mac_memory_cli(sys.stdin.read())))
        raise SystemExit(0)
    if command == "mac-debug":
        from hearth_nb import mac_debug

        print(mac_debug.run_cli())
        raise SystemExit(0)
    if command in {"index-folder", "search-my-files", "forget-folder"}:
        from hearth_nb.flags import is_flag_enabled

        if is_flag_enabled("HEARTH_NB_SEARCH_MY_FILES"):
            from hearth_nb.documents.file_index import ERROR, run_command
            from hearth_nb.settings import get_settings

            try:
                model = ""
                if command == "search-my-files":
                    from hearth_nb.app import load_settings

                    model = load_settings().ollama_model
                action = command if command == "index-folder" else "/" + command
                reply = run_command(get_settings().data_dir, model, action, " ".join(sys.argv[2:]))
            except (OSError, ValueError):
                reply = ERROR
            print(reply)
            raise SystemExit(int(reply == ERROR))
    if command == "restore":
        from hearth_nb.store.backup import nb_backup_enabled

        if not nb_backup_enabled():
            raise SystemExit(f"unknown command: {command}")
        from hearth_nb.backup_cli import run_restore_cli

        raise SystemExit(run_restore_cli(sys.argv[2:]))
    if command == "telegram":
        import asyncio
        import signal
        from contextlib import suppress

        from hearth_nb.cutover import MissingTelegramToken, assert_nb_may_use_telegram_source

        try:
            assert_nb_may_use_telegram_source()
        except (MissingTelegramToken, RuntimeError, ValueError) as exc:
            _exit_for_telegram_refusal(exc)
        # Import nanobot/hearth stack before egress hooks so import-time work is
        # not mistaken for unattributed connects (and webui lazy aliases stay off).
        from hearth_nb.app import warmup_ollama
        from hearth_nb.channels.telegram import run_telegram_bot
        from hearth_nb.egress import maybe_install_egress_hooks
        from hearth_nb.egress_hosts import TELEGRAM_API_HOSTS
        from hearth_nb.egress_policy import channel_egress_lifecycle
        from hearth_nb.mac_chat_channel import mac_chat_listener
        from hearth_nb.ollama_client import OllamaUnavailableError

        maybe_install_egress_hooks()

        async def _preload() -> None:
            try:
                preload = await warmup_ollama()
                if not preload.ok:
                    print(preload.detail, file=sys.stderr)
            except OllamaUnavailableError as exc:
                print(str(exc), file=sys.stderr)

        async def _telegram_with_channel_egress() -> None:
            async with channel_egress_lifecycle("telegram", egress_hosts=TELEGRAM_API_HOSTS):
                preload_task = asyncio.create_task(_preload(), name="ollama-startup-preload")
                try:
                    await run_telegram_bot()
                finally:
                    preload_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await preload_task

        async def _run_engine() -> None:
            loop = asyncio.get_running_loop()
            engine = asyncio.current_task()
            stopping = False

            def _stop_during_startup() -> None:
                nonlocal stopping
                if not stopping and engine is not None:
                    stopping = True
                    engine.cancel()

            # Telegram takes over SIGTERM once its channel is ready to stop.
            with suppress(NotImplementedError):
                loop.add_signal_handler(signal.SIGTERM, _stop_during_startup)
            try:
                async with mac_chat_listener():
                    try:
                        await _telegram_with_channel_egress()
                    except MissingTelegramToken as exc:
                        # The source can disappear after the startup guard succeeds.
                        _exit_for_telegram_refusal(exc)
            except asyncio.CancelledError:
                if not stopping:
                    raise

        asyncio.run(_run_engine())
        return
    raise SystemExit(f"unknown command: {command}")


if __name__ == "__main__":
    main()
