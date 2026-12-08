"""Cutover check for the hearth-nb installer.

The installer runs this with the interpreter that will build ``venv-nb``, before
that venv or its third-party packages exist. This module stays on the standard
library and on Python 3.9 (no ``StrEnum`` import of its own).

Exit 0: install may continue.
Exit 2: production Telegram token without cutover.
Exit 4: ``HEARTH_NB_TOKEN_FILE`` is missing or empty. That is not a cutover refusal.
Exit 5: no Telegram token source. That is not a crash and not an interpreter error.
Exit 3: the interpreter could not start the guard. That is not a refusal.
"""

from __future__ import annotations

import sys


def main() -> None:
    try:
        from hearth_nb.cutover import assert_nb_bootstrap_allowed
    except Exception as exc:
        sys.stderr.write(
            "hearth-nb bootstrap guard could not start ({0}).\n".format(type(exc).__name__)
        )
        raise SystemExit(3) from exc
    try:
        assert_nb_bootstrap_allowed()
    except RuntimeError as exc:
        from hearth_nb.cutover import MissingTelegramToken

        message = str(exc)
        sys.stderr.write(message + "\n")
        if isinstance(exc, MissingTelegramToken):
            raise SystemExit(5)
        if "HEARTH_NB_TOKEN_FILE" in message:
            raise SystemExit(4)
        raise SystemExit(2)
    raise SystemExit(0)


if __name__ == "__main__":
    main()
