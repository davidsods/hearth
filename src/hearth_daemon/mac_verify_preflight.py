"""Compatibility shim (HEA-238). Implementation moved to ``hearth_nb_dev.mac_verify_preflight``."""

from __future__ import annotations

import importlib
import sys

sys.modules[__name__] = importlib.import_module("hearth_nb_dev.mac_verify_preflight")