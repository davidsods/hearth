"""In-memory keychain backend for hermetic tests only."""

from __future__ import annotations

from typing import Protocol


class KeychainBackend(Protocol):
    def get(self, service: str, account: str) -> bytes | None: ...

    def set(self, service: str, account: str, value: bytes) -> None: ...

    def delete(self, service: str, account: str) -> bool: ...


class MemoryKeychainBackend:
    """Process-local store. Never persists; not for production."""

    __slots__ = ("_items",)

    def __init__(self) -> None:
        self._items: dict[tuple[str, str], bytes] = {}

    def get(self, service: str, account: str) -> bytes | None:
        return self._items.get((service, account))

    def set(self, service: str, account: str, value: bytes) -> None:
        self._items[(service, account)] = bytes(value)

    def delete(self, service: str, account: str) -> bool:
        return self._items.pop((service, account), None) is not None