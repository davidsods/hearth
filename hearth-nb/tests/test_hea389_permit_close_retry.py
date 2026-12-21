"""Verify close-frame cleanup under synthetic transport backpressure."""

import json
from collections import deque

import pytest

from hearth_nb import egress_proxy_client as ipc


class _Transport:
    """An in-memory framed transport; no listener, host or real permit is used."""

    def __init__(self, writes=()):
        self.writes = deque(writes)
        self.frames = []
        self.replies = bytearray()
        self.partial = bytearray()
        self.timeouts = []
        self.detached = 0

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def send(self, data):
        n = self.writes.popleft() if self.writes else len(data)
        if n is None:
            raise TimeoutError
        self.partial.extend(data[:n])
        while b"\n" in self.partial:
            raw, _, rest = self.partial.partition(b"\n")
            self.partial = rest
            frame = json.loads(raw)
            self.frames.append(frame)
            self.replies.extend(json.dumps({"ok": True, "req": frame["req"]}).encode() + b"\n")
        return min(n, len(data))

    def sendall(self, data):
        while data:
            data = data[self.send(data):]

    def recv(self, size):
        data = bytes(self.replies[:size])
        del self.replies[:size]
        return data

    def detach(self):
        self.detached += 1


@pytest.fixture
def transport(monkeypatch):
    current = [_Transport()]
    monkeypatch.setattr(ipc, "_pending_close", None)
    monkeypatch.setattr(ipc, "_path_stream", None)
    monkeypatch.setattr(ipc, "_borrow_ipc_socket", lambda: current[0])
    monkeypatch.setattr(ipc, "_connection_identity", lambda sock: sock)
    return current


@pytest.mark.parametrize("writes", [(None,), (8, None)])
def test_transient_close_timeout_resumes_same_frame(transport, writes):
    stream = _Transport(writes)
    transport[0] = stream

    assert ipc.span_close("finished")
    assert [(f["op"], f["span_id"]) for f in stream.frames] == [("close", "finished")]
    assert stream.detached == 1
    assert stream.timeouts[-1] == ipc._IPC_TIMEOUT
    assert any(0 < timeout <= ipc._CLOSE_RETRY_TIMEOUT for timeout in stream.timeouts)


def test_pending_close_drains_before_next_request(transport):
    stream = _Transport((8, None, None))
    transport[0] = stream

    assert not ipc.span_close("finished")
    assert stream.frames == []
    assert ipc.span_open_tool("unrelated", "fixture-tool", ())
    assert [(f["op"], f["span_id"]) for f in stream.frames] == [
        ("close", "finished"),
        ("open_tool", "unrelated"),
    ]
    assert stream.detached == 2


def test_repeat_close_reads_completed_request_once(transport):
    stream = _Transport((8, None, None))
    transport[0] = stream

    assert not ipc.span_close("finished")
    assert ipc.span_close("finished")
    assert len(stream.frames) == 1


def test_replacement_stream_does_not_replay_close(transport):
    stream = _Transport((8, None, None))
    transport[0] = stream
    assert not ipc.span_close("finished")

    fresh = _Transport()
    transport[0] = fresh
    assert ipc.span_open_tool("unrelated", "fixture-tool", ())
    assert [(f["op"], f["span_id"]) for f in fresh.frames] == [("open_tool", "unrelated")]


def test_unfinished_close_never_writes_an_unrelated_frame(transport):
    stream = _Transport((8, None, None, None, None))
    transport[0] = stream

    assert not ipc.span_close("finished")
    partial_close = bytes(stream.partial)
    assert not ipc.span_open_tool("other", "fixture-tool", ())
    assert not stream.frames
    assert bytes(stream.partial) == partial_close
    assert stream.detached == 2
