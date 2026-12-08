"""Dev shim: delegate ``python -m hearth_nb_dev.eval`` to hearth_nb_dev."""

from hearth_nb_dev.eval.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())