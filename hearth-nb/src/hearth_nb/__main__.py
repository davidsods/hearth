"""CLI entry for the hearth-nb test daemon (`com.hearth.nb-test`)."""

from __future__ import annotations

import sys


def main() -> None:
    from hearth_nb.egress import maybe_install_egress_logger

    maybe_install_egress_logger()
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "help"):
        print("usage: python -m hearth_nb [telegram]")
        raise SystemExit(0)
    command = "telegram"
    if len(sys.argv) > 1 and sys.argv[1] not in ("-h", "--help", "help"):
        command = sys.argv[1]
    if command == "telegram":
        from hearth_nb.channels.telegram import main as run_telegram

        run_telegram()
        return
    raise SystemExit(f"unknown command: {command}")


if __name__ == "__main__":
    main()