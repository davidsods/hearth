"""Hermetic eval socket guard: loopback connects only (HEA-258; stdlib)."""

from __future__ import annotations

import ipaddress
import socket
from contextlib import contextmanager
from typing import Any, Iterator


def _host_is_loopback(host: str) -> bool:
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _refuse_public(address: Any) -> None:
    if isinstance(address, tuple) and address:
        host = address[0]
        if isinstance(host, str) and not _host_is_loopback(host):
            raise OSError(f"google eval blocked non-loopback connect to {host}")


@contextmanager
def block_non_loopback_connects() -> Iterator[None]:
    original = socket.socket

    class _GuardedSocket(original):  # type: ignore[misc, valid-type]
        def connect(self, address: Any) -> None:
            _refuse_public(address)
            super().connect(address)

        def connect_ex(self, address: Any) -> int:
            _refuse_public(address)
            return super().connect_ex(address)

    socket.socket = _GuardedSocket  # type: ignore[misc]
    try:
        yield
    finally:
        socket.socket = original  # type: ignore[misc]