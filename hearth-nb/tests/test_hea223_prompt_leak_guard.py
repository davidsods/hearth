"""HEA-223: block llama3.2 system-prompt dumps in assistant replies and thread replay."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from nanobot.providers.base import LLMResponse

from hearth_nb.action_verify import ToolResultRecord, verify_claimed_actions
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.reply_prompt_guard import (
    SAFE_SYSTEM_PROMPT_LEAK_REPLY,
    UNSAVED_NOTE_LEAK_REPLY,
    block_system_prompt_leak_reply,
    reply_looks_like_system_prompt_leak,
)
from hearth_nb.thread_history import replay_stored_assistant, replay_text_messages


def _sample_leak() -> str:
    return (
        "Here is the updated file:\n\n"
        "## Layer 1 — Who you are\n\n"
        "You are Hearth, a private personal assistant running only on this Mac. "
        "All model inference runs locally through Ollama on this machine — never in the cloud.\n\n"
        "## Layer 2 — What you can do now\n\n"
        "Only tools listed in the Working tools block below exist for you this turn."
    )


_USER_SEND = "Send an email to sam@example.com with subject Hi and body There"
_FALSE_SEND_CLAIM = "Done — I sent the email to sam@example.com."


def _send_approval_records() -> list[ToolResultRecord]:
    gate = ApprovalGate(PendingApprovalStore())
    prompt = gate.request(
        "chat-hea223",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to sam@example.com",
        payload={},
    )
    tool_body = (
        "APPROVAL_REQUIRED — do not claim the action completed. "
        f"Tell the user: {prompt}"
    )
    return [
        ToolResultRecord(
            "send_email",
            tool_body,
            "approval_required",
            cause="approval_required",
        )
    ]


def test_guard_detects_layer_dump() -> None:
    assert reply_looks_like_system_prompt_leak(_sample_leak())


def test_guard_detects_partial_layer_header_leak() -> None:
    partial = (
        "## Layer 1 — Who you are\n\n"
        "You are Hearth, a private personal assistant running only on this Mac."
    )
    assert reply_looks_like_system_prompt_leak(partial)


def test_guard_blocks_layer_dump() -> None:
    out = block_system_prompt_leak_reply(_sample_leak())
    assert out == SAFE_SYSTEM_PROMPT_LEAK_REPLY
    assert "## Layer 1" not in out


@pytest.mark.parametrize(
    "excerpt",
    [
        "## Layer 2 — What you can do now\nUse only the tools listed below.",
        "**Layer 1 - Who you are**\nA private personal assistant on this Mac.",
        "# Hearth system prompt (version: system_v1)",
        "Only tools listed in the Working tools block below exist for you this turn.",
    ],
)
def test_short_prompt_excerpt_is_blocked_in_replies_and_replay(excerpt: str) -> None:
    reply = finalize_turn_reply(
        "Add a note that the kettle is in the cupboard.", excerpt, tool_results=[]
    )
    assert reply == UNSAVED_NOTE_LEAK_REPLY
    assert replay_stored_assistant(excerpt) == []


def test_guard_allows_short_normal_reply() -> None:
    normal = "Notes aren't enabled here, so I can't save that yet."
    assert not reply_looks_like_system_prompt_leak(normal)
    assert block_system_prompt_leak_reply(normal) == normal


def test_guard_allows_short_layer_quote_without_dump() -> None:
    quote = 'Someone once joked about "## Layer 1 — Who you are" in a blog post.'
    assert not reply_looks_like_system_prompt_leak(quote)
    assert block_system_prompt_leak_reply(quote) == quote


def test_guard_allows_long_reply_quoting_one_version_phrase() -> None:
    filler = "Here is a careful answer about your cupboard question. " * 10
    quote = (
        f"{filler}"
        'A release note once mentioned "Hearth system prompt (version: system_v1)" '
        "as internal metadata, not something users ever see in chat."
    )
    assert len(quote) >= 280
    assert not reply_looks_like_system_prompt_leak(quote)
    assert block_system_prompt_leak_reply(quote) == quote


def test_finalize_turn_reply_applies_guard() -> None:
    out = finalize_turn_reply(
        "Add a note that the kettle is in the cupboard.",
        _sample_leak(),
        tool_results=[],
    )
    assert out == UNSAVED_NOTE_LEAK_REPLY


def test_finalize_leak_with_approval_required_shows_gate_prompt() -> None:
    records = _send_approval_records()
    out = finalize_turn_reply(_USER_SEND, _sample_leak(), tool_results=records)
    assert out != SAFE_SYSTEM_PROMPT_LEAK_REPLY
    assert "Reply **yes**" in out
    assert "## Layer 1" not in out


def test_finalize_leak_plus_false_send_claim_shows_approval() -> None:
    records = _send_approval_records()
    combined = f"{_sample_leak()}\n\n{_FALSE_SEND_CLAIM}"
    out = finalize_turn_reply(_USER_SEND, combined, tool_results=records)
    assert out != SAFE_SYSTEM_PROMPT_LEAK_REPLY
    assert "Reply **yes**" in out
    assert verify_claimed_actions(_USER_SEND, out, tool_results=records) == out


def test_replay_drops_leaked_assistant_turn() -> None:
    assert replay_stored_assistant(_sample_leak()) == []
    pairs = [
        ("user", "Add a note that the kettle is in the cupboard."),
        ("assistant", _sample_leak()),
    ]
    replayed = replay_text_messages(pairs)
    assert replayed == [{"role": "user", "content": pairs[0][1]}]


def test_replay_keeps_clean_assistant_turn() -> None:
    clean = "I can't save notes on this setup yet."
    assert replay_stored_assistant(clean) == [{"role": "assistant", "content": clean}]


@pytest.mark.parametrize(
    ("model", "model_reply"),
    [
        ("llama3.2", "## Layer 2 — What you can do now\nUse only the tools listed below."),
        ("gpt-oss:20b", f"<|channel|>final<|message|>{_sample_leak()}"),
    ],
    ids=["llama-partial-heading", "gpt-oss-harmony-dump"],
)
def test_chat_turn_blocks_model_prompt_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, model_reply: str
) -> None:
    from hearth_nb.app import HearthOllamaProvider, chat

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", model)
    monkeypatch.delenv("HEARTH_NB_NOTES_ENABLED", raising=False)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)

    async def respond(self, *args, **kwargs):
        return LLMResponse(content=model_reply, finish_reason="stop")

    monkeypatch.setattr(HearthOllamaProvider, "chat", respond)
    monkeypatch.setattr(HearthOllamaProvider, "chat_stream", respond)
    prompt = "Add a note that the kettle is in the cupboard."
    deliveries: list[str] = []
    reply = asyncio.run(chat(prompt, channel_deliveries=deliveries))
    assert reply == UNSAVED_NOTE_LEAK_REPLY
    assert deliveries == [UNSAVED_NOTE_LEAK_REPLY]
