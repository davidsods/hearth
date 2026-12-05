"""Preference reply helpers (subset ported for action_verify)."""

from __future__ import annotations


def format_preference_saved_reply(key: str, value: str) -> str:
    label = key.replace("_", " ")
    return f"Saved your preference: {label} is {value}."