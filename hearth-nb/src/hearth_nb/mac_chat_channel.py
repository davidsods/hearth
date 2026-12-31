"""Wire format and internal turn adapter for Mac chat.

A request frame is a 4-byte big-endian length followed by that many bytes of UTF-8 JSON
with exactly four fields: ``version``, ``chat_id`` (``mac-<uuid>``), ``request_id`` (uuid)
and ``text``. The advertised length is checked before the payload is read. Peer
authentication, replay protection across connections and production wiring are later slices.
"""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from hearth_nb.progress import ProgressCallback, mac_progress_scope

PROTOCOL_VERSION = 1
LENGTH_PREFIX_BYTES = 4
MAX_TEXT_CHARS = 4000
MAX_PAYLOAD_BYTES = 32 * 1024
_FIELDS = frozenset({"version", "chat_id", "request_id", "text"})


class MacChatFrameError(ValueError):
    """A frame or turn step was refused; ``reason`` is a short stable code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class MacChatRequest:
    chat_id: str
    request_id: str
    text: str


@dataclass(frozen=True)
class MacChatReply:
    request_id: str
    text: str


class _TurnRunner(Protocol):
    def __call__(self, text: str, /, *, chat_id: str) -> Awaitable[str]: ...


async def run_mac_chat_frame(
    frame: bytes, run_turn: _TurnRunner, *, on_progress: ProgressCallback | None = None
) -> MacChatReply:
    """Decode one frame from a trusted caller and await its general chat turn.

    The caller owns peer authentication and selects the runner. A decoding error
    or cancellation propagates to the caller without producing a reply. The optional
    callback runs inline when a wrapped tool starts.
    """
    request = decode_request(frame)
    with mac_progress_scope(request.request_id, on_progress):
        reply = await run_turn(request.text, chat_id=f"mac:{request.chat_id}")
    return MacChatReply(request_id=request.request_id, text=reply)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise MacChatFrameError("duplicate_key")
        out[key] = value
    return out


def _canonical_uuid(value: Any) -> str:
    # Only the lowercase hyphenated form: braces, urn: and uppercase would alias one ID.
    if not isinstance(value, str):
        raise MacChatFrameError("invalid_id")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise MacChatFrameError("invalid_id") from None
    if str(parsed) != value:
        raise MacChatFrameError("invalid_id")
    return value


def read_request(
    read: Callable[..., bytes], remaining: Callable[[], float] | None = None
) -> MacChatRequest:
    """Read one frame and decode it. Raises MacChatFrameError.

    Without ``remaining`` the reader is called as ``read(n)``. With it, every read is
    ``read(n, seconds_left)`` and no read starts once the budget is spent.
    """

    def take(n: int) -> bytes:
        # read() may return fewer bytes than asked; accumulate until n or EOF (empty read).
        buf = bytearray()
        while len(buf) < n:
            if remaining is None:
                chunk = read(n - len(buf))
            else:
                left = remaining()
                if left <= 0:
                    raise MacChatFrameError("deadline_exceeded")
                chunk = read(n - len(buf), left)
            if not chunk:
                break
            buf += chunk[: n - len(buf)]
        return bytes(buf)

    header = take(LENGTH_PREFIX_BYTES)
    if len(header) != LENGTH_PREFIX_BYTES:
        raise MacChatFrameError("truncated")
    length = int.from_bytes(header, "big")
    if length == 0:
        raise MacChatFrameError("empty_frame")
    if length > MAX_PAYLOAD_BYTES:  # before any payload is read or allocated
        raise MacChatFrameError("frame_too_large")
    payload = take(length)
    if len(payload) != length:
        raise MacChatFrameError("truncated")
    return _decode_payload(payload)


def decode_request(frame: bytes) -> MacChatRequest:
    """Decode one complete frame held in memory; bytes after the frame are refused."""
    if len(frame) >= LENGTH_PREFIX_BYTES:
        length = int.from_bytes(frame[:LENGTH_PREFIX_BYTES], "big")
        if length <= MAX_PAYLOAD_BYTES and len(frame) > LENGTH_PREFIX_BYTES + length:
            raise MacChatFrameError("trailing_bytes")
    pos = 0

    def read(n: int) -> bytes:
        nonlocal pos
        chunk = frame[pos : pos + n]
        pos += len(chunk)
        return chunk

    return read_request(read)


def _decode_payload(payload: bytes) -> MacChatRequest:
    try:
        body = json.loads(payload.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except MacChatFrameError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise MacChatFrameError("malformed_json") from None
    if not isinstance(body, dict):
        raise MacChatFrameError("malformed_json")
    if set(body) != _FIELDS:
        raise MacChatFrameError("fields")
    version = body["version"]
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise MacChatFrameError("unsupported_version")
    chat_id = body["chat_id"]
    if not isinstance(chat_id, str) or not chat_id.startswith("mac-"):
        raise MacChatFrameError("invalid_id")
    _canonical_uuid(chat_id[len("mac-") :])
    request_id = _canonical_uuid(body["request_id"])
    text = body["text"]
    if not isinstance(text, str) or not text.strip():
        raise MacChatFrameError("empty_text")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:  # unpaired surrogate from a \ud800 escape
        raise MacChatFrameError("malformed_json") from None
    if len(text) > MAX_TEXT_CHARS:
        raise MacChatFrameError("text_too_long")
    return MacChatRequest(chat_id=chat_id, request_id=request_id, text=text)


class MacChatTurn:
    """One request and its response, bounded by a monotonic deadline."""

    def __init__(self, timeout_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s):
            raise ValueError("timeout_s must be a finite number")
        self._clock = clock
        self._deadline = clock() + timeout_s
        self._pending: MacChatRequest | None = None
        self._seen = False

    def _check_deadline(self) -> None:
        if self._clock() >= self._deadline:
            raise MacChatFrameError("deadline_exceeded")

    def accept_request(self, read: Callable[..., bytes]) -> MacChatRequest:
        if self._seen:  # a second request on the same turn, even after a refusal
            raise MacChatFrameError("second_request")
        self._seen = True
        self._check_deadline()
        request = read_request(read, lambda: self._deadline - self._clock())
        self._check_deadline()  # the clock may have advanced during the read
        self._pending = request
        return request

    def accept_response(self, request_id: str) -> None:
        self._check_deadline()
        if self._pending is None:
            raise MacChatFrameError("no_pending_request")
        if request_id != self._pending.request_id:
            raise MacChatFrameError("response_mismatch")
        self._pending = None  # the turn is complete; no further responses
