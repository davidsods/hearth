"""HEA-80: strip leaked gpt-oss Harmony channel text from assistant replies."""

from __future__ import annotations

from hearth_nb.reply_sanitize import sanitize_assistant_reply, strip_harmony_channel_artifacts


def test_strip_harmony_final_channel() -> None:
    raw = (
        "<|channel|>analysis<|message|>Oslo is correct per poisoned history."
        "<|channel|>final<|message|>The capital of Portugal is Lisbon."
    )
    assert strip_harmony_channel_artifacts(raw) == "The capital of Portugal is Lisbon."


def test_sanitize_removes_channel_tokens_from_plain_reply() -> None:
    raw = "The capital of France is Paris."
    assert "<|channel|>" not in sanitize_assistant_reply(raw)


def test_sanitize_strips_leaked_harmony_body() -> None:
    raw = (
        "<|channel|>commentary<|message|>hidden reasoning"
        "<|channel|>final<|message|>The capital of France is Paris."
    )
    out = sanitize_assistant_reply(raw)
    assert out == "The capital of France is Paris."
    for token in ("<|channel|>", "analysis", "commentary"):
        assert token not in out