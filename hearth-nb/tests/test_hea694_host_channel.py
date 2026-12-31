"""HEA-694: the Mac chat wire format accepts one strict frame and refuses everything else."""

from __future__ import annotations

import json

import pytest

from hearth_nb.mac_chat_channel import (
    MAX_PAYLOAD_BYTES,
    MAX_TEXT_CHARS,
    MacChatFrameError,
    MacChatTurn,
    decode_request,
    read_request,
)

CHAT = "mac-123e4567-e89b-42d3-a456-426614174000"
REQ = "223e4567-e89b-42d3-a456-426614174001"


def frame_of(raw: str | bytes) -> bytes:
    payload = raw.encode() if isinstance(raw, str) else raw
    return len(payload).to_bytes(4, "big") + payload


def body(**changes: object) -> dict[str, object]:
    base: dict[str, object] = {"version": 1, "chat_id": CHAT, "request_id": REQ, "text": "hello"}
    base.update(changes)
    return {k: v for k, v in base.items() if v is not ...}


def frame(**changes: object) -> bytes:
    return frame_of(json.dumps(body(**changes)))


def reason(data: bytes) -> str:
    with pytest.raises(MacChatFrameError) as caught:
        decode_request(data)
    return caught.value.reason


def test_valid_frame_decodes_to_the_request():
    request = decode_request(frame(text="héllo ☕"))
    assert (request.chat_id, request.request_id, request.text) == (CHAT, REQ, "héllo ☕")


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (frame(version=2), "unsupported_version"),
        (frame(version=True), "unsupported_version"),
        (frame(version="1"), "unsupported_version"),
        (frame(chat_id="mac-not-a-uuid"), "invalid_id"),
        (frame(chat_id="123e4567-e89b-42d3-a456-426614174000"), "invalid_id"),
        (frame(chat_id=CHAT.upper().replace("MAC-", "mac-")), "invalid_id"),
        (frame(request_id="{" + REQ + "}"), "invalid_id"),
        (frame(request_id=7), "invalid_id"),
        (frame(text=""), "empty_text"),
        (frame(text="   "), "empty_text"),
        (frame(text=5), "empty_text"),
        (frame(text="a\ud800b"), "malformed_json"),
        (frame(text="x" * (MAX_TEXT_CHARS + 1)), "text_too_long"),
        (frame(extra="x"), "fields"),
        (frame(text=...), "fields"),
        (
            frame_of('{"version":1,"chat_id":"%s","request_id":"%s","text":"a","text":"b"}' % (CHAT, REQ)),
            "duplicate_key",
        ),
        (frame_of("[1]"), "malformed_json"),
        (frame_of("{not json"), "malformed_json"),
        (frame_of(b"\xff\xfe"), "malformed_json"),
        ((0).to_bytes(4, "big"), "empty_frame"),
        (frame()[:-3], "truncated"),
        (frame()[:2], "truncated"),
        (b"", "truncated"),
        (frame() + b"x", "trailing_bytes"),
    ],
)
def test_malformed_frames_are_refused_with_a_reason(data: bytes, expected: str):
    assert reason(data) == expected


def test_parser_depth_failure_is_a_frame_refusal(monkeypatch: pytest.MonkeyPatch):
    # Python 3.13's parser raises RecursionError on a deeply nested "text" value.
    def too_deep(*args: object, **kwargs: object) -> object:
        raise RecursionError

    monkeypatch.setattr(json, "loads", too_deep)
    assert reason(frame()) == "malformed_json"
    nested = '{"version":1,"chat_id":"%s","request_id":"%s","text":%s%s}' % (CHAT, REQ, "[" * 16000, "]" * 16000)
    monkeypatch.undo()
    try:
        assert reason(frame_of(nested)) in {"malformed_json", "empty_text"}
    except RecursionError:  # pragma: no cover - would be the bug
        pytest.fail("RecursionError escaped the codec")


def test_oversized_length_is_refused_before_the_payload_is_read():
    reads: list[int] = []
    stream = (MAX_PAYLOAD_BYTES + 1).to_bytes(4, "big")

    def read(n: int, timeout: float) -> bytes:
        reads.append(n)
        return stream if len(reads) == 1 else b""

    with pytest.raises(MacChatFrameError) as caught:
        MacChatTurn(5).accept_request(read)
    assert caught.value.reason == "frame_too_large"
    assert reads == [4]


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def reader(data: bytes):
    chunks = [data]

    def read(n: int, timeout: float | None = None) -> bytes:
        taken, chunks[0] = chunks[0][:n], chunks[0][n:]
        return taken

    return read


def test_turn_takes_one_request_and_only_its_own_response():
    turn = MacChatTurn(5)
    request = turn.accept_request(reader(frame()))
    turn.accept_response(request.request_id)
    with pytest.raises(MacChatFrameError) as second:
        turn.accept_request(reader(frame(request_id="323e4567-e89b-42d3-a456-426614174002")))
    assert second.value.reason == "second_request"


def test_response_with_another_request_id_is_refused():
    turn = MacChatTurn(5)
    turn.accept_request(reader(frame()))
    with pytest.raises(MacChatFrameError) as caught:
        turn.accept_response("323e4567-e89b-42d3-a456-426614174002")
    assert caught.value.reason == "response_mismatch"


def test_response_before_any_request_is_refused():
    with pytest.raises(MacChatFrameError) as caught:
        MacChatTurn(5).accept_response(REQ)
    assert caught.value.reason == "no_pending_request"


def test_refused_request_still_uses_up_the_turn():
    turn = MacChatTurn(5)
    with pytest.raises(MacChatFrameError):
        turn.accept_request(reader(frame(version=9)))
    with pytest.raises(MacChatFrameError) as caught:
        turn.accept_request(reader(frame()))
    assert caught.value.reason == "second_request"


def test_request_completed_after_the_deadline_is_refused():
    clock = FakeClock()
    turn = MacChatTurn(5, clock=clock)
    inner = reader(frame())

    def slow(n: int, timeout: float) -> bytes:
        data = inner(n)
        if n > 4:
            clock.now += 6
        return data

    with pytest.raises(MacChatFrameError) as caught:
        turn.accept_request(slow)
    assert caught.value.reason == "deadline_exceeded"
    with pytest.raises(MacChatFrameError) as after:
        turn.accept_response(REQ)
    assert after.value.reason == "deadline_exceeded"


def test_expired_header_read_never_starts_a_payload_read():
    clock = FakeClock()
    turn = MacChatTurn(5, clock=clock)
    inner = reader(frame())
    calls: list[tuple[int, float]] = []

    def read(n: int, timeout: float) -> bytes:
        calls.append((n, timeout))
        data = inner(n)
        clock.now += 6
        return data

    with pytest.raises(MacChatFrameError) as caught:
        turn.accept_request(read)
    assert caught.value.reason == "deadline_exceeded"
    assert calls == [(4, 5.0)]


def test_completed_turn_refuses_a_second_response():
    turn = MacChatTurn(5)
    request = turn.accept_request(reader(frame()))
    turn.accept_response(request.request_id)
    with pytest.raises(MacChatFrameError) as caught:
        turn.accept_response(request.request_id)
    assert caught.value.reason == "no_pending_request"


def test_deadline_is_monotonic_and_ends_the_turn():
    clock = FakeClock()
    turn = MacChatTurn(5, clock=clock)
    request = turn.accept_request(reader(frame()))
    clock.now += 4.9
    turn.accept_response(request.request_id)
    clock.now += 0.2
    with pytest.raises(MacChatFrameError) as caught:
        turn.accept_response(request.request_id)
    assert caught.value.reason == "deadline_exceeded"


def trickle(data: bytes, step: int):
    """A reader that returns at most ``step`` bytes per call."""
    pos = 0

    def read(n: int, *_timeout: float) -> bytes:
        nonlocal pos
        chunk = data[pos : pos + min(n, step)]
        pos += len(chunk)
        return chunk

    return read


@pytest.mark.parametrize("step", [1, 2, 3, 7])
def test_fragmented_header_and_payload_still_decode(step: int):
    assert read_request(trickle(frame(), step)).request_id == REQ


def test_fragmented_frame_truncated_at_eof_is_refused():
    with pytest.raises(MacChatFrameError) as caught:
        read_request(trickle(frame()[:-3], 2))
    assert caught.value.reason == "truncated"


def test_deadline_is_rechecked_between_fragments():
    clock = FakeClock()
    turn = MacChatTurn(5, clock=clock)
    inner = trickle(frame(), 2)

    def read(n: int, timeout: float) -> bytes:
        clock.now += 3
        return inner(n)

    with pytest.raises(MacChatFrameError) as caught:
        turn.accept_request(read)
    assert caught.value.reason == "deadline_exceeded"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_timeout_is_rejected_at_construction(bad: float):
    with pytest.raises(ValueError):
        MacChatTurn(bad)
