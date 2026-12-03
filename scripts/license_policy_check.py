#!/usr/bin/env python3
"""Apply HEA-61 license policy to piplicenses JSON output (no scanning)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]


def _load_exceptions(path: Path) -> dict[str, str]:
    if yaml is None:
        raise SystemExit("PyYAML is required; install project dependencies first.")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    packages = raw.get("packages") or {}
    if not isinstance(packages, dict):
        raise SystemExit(f"Invalid exceptions file: {path}")
    out: dict[str, str] = {}
    for name, meta in packages.items():
        if isinstance(meta, str):
            reason = meta.strip()
        elif isinstance(meta, dict):
            reason = str(meta.get("reason", "")).strip()
        else:
            reason = ""
        if not reason:
            raise SystemExit(f"Exception {name!r} missing one-line reason in {path}")
        out[str(name).lower()] = reason
    return out


def license_is_disallowed(license_str: str | None) -> tuple[bool, str]:
    if license_str is None or not str(license_str).strip():
        return True, "missing or empty license"
    raw = str(license_str).strip()
    upper = raw.upper()
    if upper in {"UNKNOWN", "N/A", "NONE"}:
        return True, "unknown license"
    if "SSPL" in upper:
        return True, "SSPL"
    if "AGPL" in upper:
        return True, "AGPL"
    if "LGPL" in upper or "LESSER GENERAL PUBLIC" in upper:
        return False, ""
    if re.search(r"\bGPL\b", upper) or "GNU GENERAL PUBLIC LICENSE" in upper:
        return True, "GPL (non-LGPL)"
    return False, ""


def evaluate(packages: list[dict[str, Any]], exceptions: dict[str, str]) -> list[str]:
    errors: list[str] = []
    for entry in packages:
        name = str(entry.get("Name", "")).strip()
        version = str(entry.get("Version", "")).strip()
        license_str = entry.get("License")
        key = name.lower()
        bad, reason = license_is_disallowed(license_str if isinstance(license_str, str) else None)
        if not bad:
            continue
        if key in exceptions:
            continue
        lic_display = license_str if license_str else "(none)"
        errors.append(f"{name} {version}: {reason} [{lic_display}]")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exceptions", type=Path, required=True)
    parser.add_argument("--licenses-json", type=Path, required=True)
    args = parser.parse_args()

    exceptions = _load_exceptions(args.exceptions)
    packages = json.loads(args.licenses_json.read_text(encoding="utf-8"))
    if not isinstance(packages, list):
        print("error: licenses JSON must be a list", file=sys.stderr)
        return 2

    errors = evaluate(packages, exceptions)
    if errors:
        print("Disallowed or unreviewed dependency licenses:", file=sys.stderr)
        for line in errors:
            print(f"  - {line}", file=sys.stderr)
        print(
            f"Add a reviewed exception in {args.exceptions} or remove/replace the dependency.",
            file=sys.stderr,
        )
        return 1

    print(f"License policy OK ({len(packages)} packages, {len(exceptions)} documented exceptions).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())