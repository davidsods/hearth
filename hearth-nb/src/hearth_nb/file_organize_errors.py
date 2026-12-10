"""User-visible errors for file organize (HEA-91)."""

from __future__ import annotations


class FileOrganizeValidationError(Exception):
    def __init__(self, user_message: str) -> None:
        self.user_message = user_message
        super().__init__(user_message)
