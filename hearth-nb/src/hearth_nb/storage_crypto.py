"""Authenticated encryption for local storage payloads."""

from __future__ import annotations

from secrets import token_bytes

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from hearth_nb.keychain.security_framework import STORAGE_KEY_ITEM, SecurityFrameworkBackend
from hearth_nb.keychain.types import KeychainError

_HEADER = b"hearth-storage\x01"
_NONCE_SIZE = 12
_TAG_SIZE = 16
_KEY_BITS = 256


class StorageCryptoError(Exception):
    """A local storage encryption failure with no payload or key material."""


class StorageCrypto:
    """Seal and open byte payloads using Hearth's device-only Keychain key."""

    def __init__(self, keychain: SecurityFrameworkBackend | None = None) -> None:
        self._keychain = keychain if keychain is not None else SecurityFrameworkBackend()

    def _cipher(self, *, create: bool) -> AESGCM:
        try:
            key = self._keychain.get(*STORAGE_KEY_ITEM)
            if key is None and create:
                self._keychain.add_storage_key(AESGCM.generate_key(bit_length=_KEY_BITS))
                # A concurrent creator may have won. Always use the stored key.
                key = self._keychain.get(*STORAGE_KEY_ITEM)
        except KeychainError:
            raise StorageCryptoError("Hearth could not access the storage key in macOS Keychain.") from None
        if key is None:
            raise StorageCryptoError("The Hearth storage key is missing from macOS Keychain.")
        if len(key) != _KEY_BITS // 8:
            raise StorageCryptoError("The Hearth storage key in macOS Keychain is invalid.")
        return AESGCM(key)

    def seal(self, payload: bytes) -> bytes:
        """Return a versioned envelope with a fresh nonce and an authentication tag."""
        cipher = self._cipher(create=True)
        nonce = token_bytes(_NONCE_SIZE)
        return _HEADER + nonce + cipher.encrypt(nonce, payload, _HEADER)

    def open(self, sealed: bytes) -> bytes:
        """Authenticate the envelope with the original key before returning plaintext."""
        nonce_end = len(_HEADER) + _NONCE_SIZE
        if len(sealed) < nonce_end + _TAG_SIZE or not sealed.startswith(_HEADER):
            raise StorageCryptoError("Hearth found an invalid sealed storage payload.")
        cipher = self._cipher(create=False)
        try:
            return cipher.decrypt(sealed[len(_HEADER):nonce_end], sealed[nonce_end:], _HEADER)
        except InvalidTag:
            raise StorageCryptoError("Hearth could not open sealed storage: wrong key or corrupt data.") from None
