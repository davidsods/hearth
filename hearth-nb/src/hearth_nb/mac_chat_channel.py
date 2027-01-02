"""Wire format and internal turn adapter for Mac chat.

A request frame is a 4-byte big-endian length followed by that many bytes of UTF-8 JSON
with exactly four fields: ``version``, ``chat_id`` (``mac-<uuid>``), ``request_id`` (uuid)
and ``text``. The advertised length is checked before the payload is read. The internal
connection gate authenticates peers and reserves request IDs across connections.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import math
import os
import re
import socket
import stat
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, Protocol

from pydantic import Field
from pydantic_settings import BaseSettings

from hearth_nb.progress import ProgressCallback, mac_progress_scope

PROTOCOL_VERSION = 1
LENGTH_PREFIX_BYTES = 4
MAX_TEXT_CHARS = 4000
MAX_PAYLOAD_BYTES = 32 * 1024
_FIELDS = frozenset({"version", "chat_id", "request_id", "text"})
_TURN_TIMEOUT_S = 120
_log = logging.getLogger(__name__)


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
    return await _run_request(decode_request(frame), run_turn, on_progress)


async def _run_request(
    request: MacChatRequest, run_turn: _TurnRunner, on_progress: ProgressCallback | None = None
) -> MacChatReply:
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

    length = _payload_length(take(LENGTH_PREFIX_BYTES))
    payload = take(length)
    if len(payload) != length:
        raise MacChatFrameError("truncated")
    return _decode_payload(payload)


def _payload_length(header: bytes) -> int:
    if len(header) != LENGTH_PREFIX_BYTES:
        raise MacChatFrameError("truncated")
    length = int.from_bytes(header, "big")
    if length == 0:
        raise MacChatFrameError("empty_frame")
    if length > MAX_PAYLOAD_BYTES:
        raise MacChatFrameError("frame_too_large")
    return length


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


# Darwin sys/un.h and the eight uint32_t words of audit_token_t.
_SOL_LOCAL = 0
_LOCAL_PEERTOKEN = 0x006
_AUDIT_TOKEN_BYTES = 32


class _PeerSecurity(Protocol):
    def peer_uid(self, connection: socket.socket) -> int: ...
    def audit_token(self, connection: socket.socket) -> bytes: ...
    def verify(self, token: bytes, requirement: str) -> bool: ...


class _DarwinPeerSecurity:
    def peer_uid(self, connection: socket.socket) -> int:
        if sys.platform != "darwin":
            raise OSError("Darwin peer credentials unavailable")
        uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
        getpeereid = ctypes.CDLL("/usr/lib/libSystem.B.dylib").getpeereid
        getpeereid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)]
        getpeereid.restype = ctypes.c_int
        if getpeereid(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
            raise OSError("Peer credentials unavailable")
        return uid.value

    def audit_token(self, connection: socket.socket) -> bytes:
        return connection.getsockopt(_SOL_LOCAL, _LOCAL_PEERTOKEN, _AUDIT_TOKEN_BYTES)

    def verify(self, token: bytes, requirement: str) -> bool:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        security = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        ptr, index, flags, status = ctypes.c_void_p, ctypes.c_long, ctypes.c_uint32, ctypes.c_int32
        out = ctypes.POINTER(ptr)

        def bind(library: ctypes.CDLL, name: str, result: Any, *args: Any) -> Any:
            function = getattr(library, name)
            function.restype = result
            function.argtypes = args
            return function

        release = bind(cf, "CFRelease", None, ptr)
        create_data = bind(cf, "CFDataCreate", ptr, ptr, ctypes.c_char_p, index)
        create_string = bind(cf, "CFStringCreateWithCString", ptr, ptr, ctypes.c_char_p, flags)
        create_dict = bind(cf, "CFDictionaryCreate", ptr, ptr, out, out, index, ptr, ptr)
        compile_requirement = bind(security, "SecRequirementCreateWithString", status, ptr, flags, out)
        copy_guest = bind(security, "SecCodeCopyGuestWithAttributes", status, ptr, ptr, flags, out)
        check_validity = bind(security, "SecCodeCheckValidity", status, ptr, flags, ptr)

        with ExitStack() as refs:
            def own(value):
                if not value:
                    raise OSError("Code verification object unavailable")
                refs.callback(release, value)
                return value

            key = ptr.in_dll(security, "kSecGuestAttributeAudit")
            data = own(create_data(None, token, len(token)))
            # The key is a framework constant and ExitStack keeps data alive through lookup.
            attrs = own(create_dict(None, (ptr * 1)(key.value), (ptr * 1)(data), 1, None, None))
            string = own(create_string(None, requirement.encode("utf-8"), 0x08000100))  # kCFStringEncodingUTF8
            compiled, guest = ptr(), ptr()
            if compile_requirement(string, 0, ctypes.byref(compiled)) != 0:
                return False
            own(compiled)
            if copy_guest(None, attrs, 0, ctypes.byref(guest)) != 0:
                return False
            own(guest)
            return check_validity(guest, 0, compiled) == 0


class MacChatConnectionGate:
    """Authenticate one request per accepted socket. Keep one gate for the engine lifetime.

    The engine supplies the trusted Developer ID team from its own configuration.
    Use serve() to hand off ownership of a socket for the full turn.
    """

    def __init__(self, approved_team_id: str | None, *, peer_security: _PeerSecurity | None = None) -> None:
        self._requirement = None
        # The leaf extension restricts the approved team to Developer ID Application certificates.
        if isinstance(approved_team_id, str) and re.fullmatch(r"[A-Z0-9]{10}", approved_team_id):
            self._requirement = (
                'identifier "com.hearth.app" and info[CFBundleIdentifier] = "com.hearth.app"'
                f' and anchor apple generic and certificate leaf[subject.OU] = "{approved_team_id}"'
                ' and certificate leaf[field.1.2.840.113635.100.6.1.13] exists'
            )
        self._peer_security = peer_security if peer_security is not None else _DarwinPeerSecurity()
        self._reserved_ids: set[str] = set()
        self._lock = Lock()

    def _authenticated(self, connection: socket.socket) -> bool:
        if self._requirement is None or connection.family != socket.AF_UNIX:
            return False
        try:
            if self._peer_security.peer_uid(connection) != os.geteuid():
                return False
            token = self._peer_security.audit_token(connection)
            return len(token) == _AUDIT_TOKEN_BYTES and self._peer_security.verify(token, self._requirement) is True
        except Exception:
            # The platform boundary fails closed without exposing OS details to the peer.
            return False

    def _require_peer(self, connection: socket.socket) -> None:
        if not self._authenticated(connection):
            raise MacChatFrameError("peer_refused")

    def _reserve(self, request: MacChatRequest) -> None:
        with self._lock:
            if request.request_id in self._reserved_ids:
                raise MacChatFrameError("replayed_request")
            self._reserved_ids.add(request.request_id)

    def accept_request(self, connection: socket.socket) -> MacChatRequest:
        self._require_peer(connection)
        request = read_request(connection.recv)
        self._reserve(request)
        return request

    async def serve(
        self, connection: socket.socket, run_turn: _TurnRunner, *, timeout_s: float
    ) -> None:
        """Own an accepted socket for one turn and close it on every outcome.

        The client keeps its write side open while waiting for a reply. EOF,
        a socket read failure, or extra bytes ends the turn without a reply.
        A reply uses the request's length prefix and carries version, request_id
        and text. Protocol refusals and timeouts propagate to the listener.
        """
        loop = asyncio.get_running_loop()

        async def take(length: int) -> bytes:
            data = bytearray()
            while len(data) < length:
                chunk = await loop.sock_recv(connection, length - len(data))
                if not chunk:
                    raise MacChatFrameError("truncated")
                data.extend(chunk)
            return bytes(data)

        with connection:
            self._require_peer(connection)
            connection.setblocking(False)
            async with asyncio.timeout(timeout_s):
                length = _payload_length(await take(LENGTH_PREFIX_BYTES))
                request = _decode_payload(await take(length))
                self._reserve(request)

                disconnected = asyncio.create_task(loop.sock_recv(connection, 1))
                turn = asyncio.create_task(_run_request(request, run_turn))
                try:
                    done, _ = await asyncio.wait({turn, disconnected}, return_when=asyncio.FIRST_COMPLETED)
                    if disconnected not in done:
                        await loop.sock_sendall(connection, _reply_frame(turn.result()))
                finally:
                    disconnected.cancel()
                    turn.cancel()
                    await asyncio.gather(disconnected, turn, return_exceptions=True)


def _reply_frame(reply: MacChatReply) -> bytes:
    body = {"version": PROTOCOL_VERSION, "request_id": reply.request_id, "text": reply.text}
    # Bound serialization work even when the engine returns a very large string.
    payload = json.dumps(body).encode() if len(reply.text) <= MAX_PAYLOAD_BYTES else b""
    if not payload or len(payload) > MAX_PAYLOAD_BYTES:
        body["text"] = "Hearth's reply was too long. Try asking for a shorter answer."
        payload = json.dumps(body).encode()
    return len(payload).to_bytes(LENGTH_PREFIX_BYTES, "big") + payload


class _MacChatSettings(BaseSettings):
    socket_path: str = Field(default="", validation_alias="HEARTH_NB_MAC_CHAT_SOCKET_PATH")
    team_id: str = Field(default="", validation_alias="HEARTH_NB_MAC_CHAT_TEAM_ID")


@asynccontextmanager
async def mac_chat_listener(*, peer_security: _PeerSecurity | None = None) -> AsyncIterator[None]:
    """Own the configured socket and its turns for the lifetime of the local engine."""
    settings = _MacChatSettings()
    gate = MacChatConnectionGate(settings.team_id, peer_security=peer_security)
    if not settings.socket_path or gate._requirement is None:
        yield
        return

    from hearth_nb.app import chat

    path = Path(settings.socket_path)
    if not path.is_absolute():
        raise ValueError("Mac chat needs an absolute socket path.")
    # The directory protects the address even on systems that ignore socket permissions.
    parent = path.parent.stat()
    if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) & 0o077:
        raise ValueError("Mac chat needs a private socket folder owned by the engine user.")

    async def serve(connection: socket.socket) -> None:
        try:
            await gate.serve(connection, chat, timeout_s=_TURN_TIMEOUT_S)
        except (MacChatFrameError, OSError, TimeoutError):
            # A refusal, disconnect or timeout ends only this connection.
            pass
        except Exception:
            _log.error("Mac chat could not complete a turn.")

    loop = asyncio.get_running_loop()
    clients: dict[asyncio.Task[None], socket.socket] = {}

    def close_client(task: asyncio.Task[None]) -> None:
        # A task cancelled before it first runs still owns an accepted socket.
        clients.pop(task).close()

    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        owned = path.lstat()
        try:
            path.chmod(0o600)
            listener.listen()
            listener.setblocking(False)

            async with asyncio.TaskGroup() as tasks:
                async def accept() -> None:
                    while True:
                        connection, _ = await loop.sock_accept(listener)
                        task = tasks.create_task(serve(connection))
                        clients[task] = connection
                        task.add_done_callback(close_client)

                accepting = tasks.create_task(accept())
                try:
                    yield
                finally:
                    accepting.cancel()
                    for task in clients:
                        task.cancel()
        finally:
            with suppress(FileNotFoundError):
                if os.path.samestat(path.lstat(), owned):
                    path.unlink()
