"""CLI entry for the hearth-nb test daemon (`com.hearth.nb-test`)."""

from __future__ import annotations

import sys


def main() -> None:
    from hearth_nb.egress import maybe_install_egress_hooks

    maybe_install_egress_hooks()
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "help"):
        print("usage: python -m hearth_nb [telegram|status|doctor|--version|cutover …]")
        raise SystemExit(0)
    command = "telegram"
    if len(sys.argv) > 1 and sys.argv[1] not in ("-h", "--help", "help"):
        command = sys.argv[1]
    if command in ("--version", "-V", "version"):
        from hearth_nb import __version__
        from hearth_nb.python_runtime import require_supported_python

        require_supported_python()
        print(__version__)
        raise SystemExit(0)
    if command in ("doctor", "--doctor"):
        from hearth_nb.doctor import run_doctor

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
        from hearth_nb.status_cli import run_status

        raise SystemExit(run_status())
    if command == "telegram":
        import asyncio

        from hearth_nb.cutover import assert_nb_may_use_telegram_source

        try:
            assert_nb_may_use_telegram_source()
        except (RuntimeError, ValueError) as exc:
            # A traceback here is a crash. launchd KeepAlive would restart it
            # and fill the log. Exit 2 is the refusal, with the message only.
            print(str(exc), file=sys.stderr)
            raise SystemExit(2) from exc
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