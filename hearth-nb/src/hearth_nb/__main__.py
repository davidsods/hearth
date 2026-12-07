"""CLI entry for the hearth-nb test daemon (`com.hearth.nb-test`)."""

from __future__ import annotations

import sys


def main() -> None:
    from hearth_nb.egress import maybe_install_egress_logger

    maybe_install_egress_logger()
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "help"):
        print("usage: python -m hearth_nb [telegram|status]")
        raise SystemExit(0)
    command = "telegram"
    if len(sys.argv) > 1 and sys.argv[1] not in ("-h", "--help", "help"):
        command = sys.argv[1]
    if command in ("status", "--status"):
        from hearth_nb.status_cli import run_status

        raise SystemExit(run_status())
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