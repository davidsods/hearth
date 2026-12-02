"""Release vs main staleness for Hearth.app installs (no network)."""

from __future__ import annotations

from collections.abc import Iterable


def hearth_app_changes_in_diff(paths: Iterable[str]) -> list[str]:
    """Return paths under HearthApp/ present in a git diff --name-only list."""
    return sorted({p for p in paths if p.startswith("HearthApp/")})


def should_warn_hearth_app_behind_main(app_changes: list[str]) -> bool:
    return bool(app_changes)