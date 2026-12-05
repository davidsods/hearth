#!/usr/bin/env python3
"""Apply HEA-61 / HEA-123 license allowlist to piplicenses JSON (no scanning)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

SKIP_PACKAGES = frozenset({"hearth-daemon", "hearth-nb"})
LGPL_EXCEPTIONS = frozenset({"python-telegram-bot", "chardet"})

_ALLOWED_CLAUSE_RE = re.compile(
    r"""
    \bMIT\b
    | Apache-2\.0
    | Apache\s+Software\s+License
    | BSD
    | \bISC\b
    | PSF
    | MPL-2\.0
    | CNRI-Python
    | Python\s+Software\s+Foundation
    | MIT-0
    | Unlicense
    | THE\s+UNLICENSE
    """,
    re.IGNORECASE | re.VERBOSE,
)


@dataclass(frozen=True)
class PackageException:
    reason: str
    license_override: str | None = None


def _load_exceptions(path: Path) -> dict[str, PackageException]:
    if yaml is None:
        raise SystemExit("PyYAML is required; install project dependencies first.")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    packages = raw.get("packages") or {}
    if not isinstance(packages, dict):
        raise SystemExit(f"Invalid exceptions file: {path}")
    out: dict[str, PackageException] = {}
    for name, meta in packages.items():
        if isinstance(meta, str):
            reason = meta.strip()
            override = None
        elif isinstance(meta, dict):
            reason = str(meta.get("reason", "")).strip()
            lic = meta.get("license")
            override = str(lic).strip() if lic else None
        else:
            reason = ""
            override = None
        if not reason:
            raise SystemExit(f"Exception {name!r} missing one-line reason in {path}")
        out[str(name).lower()] = PackageException(reason=reason, license_override=override)
    return out


def _split_or_clauses(license_str: str) -> list[str]:
    # pip-licenses uses ";" between SPDX ids on one line. Multiline license bodies
    # include " OR " and ";" in prose — treat them as a single clause.
    if "\n" in license_str:
        return [license_str.strip()] if license_str.strip() else []
    text = license_str.replace(";", " OR ")
    parts = re.split(r"\s+OR\s+", text, flags=re.IGNORECASE)
    return [part.strip() for part in parts if part.strip()]


def _split_and_clauses(clause: str) -> list[str]:
    if "\n" in clause:
        return [clause.strip()] if clause.strip() else []
    parts = re.split(r"\s+AND\s+", clause, flags=re.IGNORECASE)
    return [part.strip() for part in parts if part.strip()]


def _clause_has_hard_disallow(clause: str) -> tuple[bool, str]:
    upper = clause.upper()
    if upper in {"UNKNOWN", "N/A", "NONE"} or not clause.strip():
        return True, "unknown license"
    if "SSPL" in upper:
        return True, "SSPL"
    if "AGPL" in upper:
        return True, "AGPL"
    if "LESSER GENERAL PUBLIC" in upper or re.search(r"\bLGPL\b", upper):
        return False, ""
    if re.search(r"\bGPL\b", upper) or "GNU GENERAL PUBLIC LICENSE" in upper:
        return True, "GPL (non-LGPL)"
    return False, ""


def _clause_is_allowed_permissive(clause: str) -> bool:
    bad, _ = _clause_has_hard_disallow(clause)
    if bad:
        return False
    upper = clause.upper()
    if re.search(r"\bLGPL\b", upper) or "LESSER GENERAL PUBLIC" in upper:
        return False
    return _ALLOWED_CLAUSE_RE.search(clause) is not None


def _license_is_lgpl_only(license_str: str) -> bool:
    upper = license_str.upper()
    return bool(re.search(r"\bLGPL\b", upper) or "LESSER GENERAL PUBLIC" in upper)


def license_is_allowed(license_str: str | None, *, package_key: str) -> tuple[bool, str]:
    if license_str is None or not str(license_str).strip():
        return False, "missing or empty license"
    raw = str(license_str).strip()
    if _license_is_lgpl_only(raw):
        if package_key in LGPL_EXCEPTIONS:
            return True, ""
        return False, "LGPL (not in named exceptions)"

    for or_clause in _split_or_clauses(raw):
        and_parts = _split_and_clauses(or_clause)
        if not and_parts:
            continue
        disallowed = False
        disallowed_reason = ""
        for part in and_parts:
            bad, reason = _clause_has_hard_disallow(part)
            if bad:
                disallowed = True
                disallowed_reason = reason
                break
        if disallowed:
            continue
        if all(_clause_is_allowed_permissive(part) for part in and_parts):
            return True, ""

    if raw.upper() in {"UNKNOWN", "N/A", "NONE"}:
        return False, "unknown license"
    return False, "not on allowlist (MIT, Apache-2.0, BSD, ISC, PSF, MPL-2.0)"


def evaluate(
    packages: list[dict[str, Any]],
    exceptions: dict[str, PackageException],
) -> list[str]:
    errors: list[str] = []
    for entry in packages:
        name = str(entry.get("Name", "")).strip()
        version = str(entry.get("Version", "")).strip()
        key = name.lower()
        if key in SKIP_PACKAGES:
            continue

        license_str = entry.get("License")
        if not isinstance(license_str, str):
            license_str = None

        if key in exceptions:
            continue

        allowed, reason = license_is_allowed(license_str, package_key=key)
        if allowed:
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

    print(
        f"License policy OK ({len(packages)} packages, {len(exceptions)} documented exceptions)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())