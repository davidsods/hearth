"""Typed eval case inputs/outputs for pydantic-evals."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class HearthEvalInputs:
    """One eval turn (plus optional setup turns) from dataset YAML."""

    prompt: str
    pre_turns: list[str] = field(default_factory=list)
    restart_before_prompt: bool = False
    seed_messages: list[dict[str, str]] = field(default_factory=list)
    web_fixture_url: str | None = None
    web_fixture_html: str | None = None
    hermetic_search_urls: list[str] = field(default_factory=list)
    web_fetch_fail_hosts: dict[str, int] = field(default_factory=dict)
    with_poisoned_history: bool = False
    poison_peer_chat: bool = False
    peer_seed_messages: list[dict[str, str]] = field(default_factory=list)
    simulate_note_write_failure: bool = False
    document: dict[str, Any] | None = None
    pre_document: dict[str, Any] | None = None
    history_pad_chars: int = 0
    force_summary_failure: bool = False
    summary_model_text: str | None = None

    @classmethod
    def parse(cls, raw: Any) -> HearthEvalInputs:
        if isinstance(raw, str):
            return cls(prompt=raw)
        if not isinstance(raw, dict):
            raise TypeError(f"eval inputs must be str or dict, got {type(raw)!r}")
        # Datasets use `preturns`. A previous typo (`peturns`) dropped every
        # setup turn, so recall cases asked the model with an empty thread.
        pre_turns = list(raw.get("preturns") or [])
        seed = list(raw.get("seed_messages") or [])
        peer_seed = list(raw.get("peer_seed_messages") or [])
        return cls(
            prompt=str(raw["prompt"]),
            pre_turns=[str(p) for p in pre_turns],
            restart_before_prompt=bool(raw.get("restart_before_prompt")),
            seed_messages=seed,
            peer_seed_messages=peer_seed,
            simulate_note_write_failure=bool(raw.get("simulate_note_write_failure")),
            web_fixture_url=raw.get("web_fixture_url"),
            web_fixture_html=raw.get("web_fixture_html"),
            hermetic_search_urls=[
                str(u) for u in (raw.get("hermetic_search_urls") or [])
            ],
            web_fetch_fail_hosts={
                str(k): int(v)
                for k, v in (raw.get("web_fetch_fail_hosts") or {}).items()
            },
            with_poisoned_history=bool(raw.get("with_poisoned_history")),
            poison_peer_chat=bool(raw.get("poison_peer_chat")),
            document=raw.get("document") if isinstance(raw.get("document"), dict) else None,
            pre_document=(
                raw.get("pre_document") if isinstance(raw.get("pre_document"), dict) else None
            ),
            history_pad_chars=int(raw.get("history_pad_chars") or 0),
            force_summary_failure=bool(raw.get("force_summary_failure")),
            summary_model_text=(
                str(raw["summary_model_text"])
                if raw.get("summary_model_text") is not None
                else None
            ),
        )


@dataclass
class HearthEvalOutput:
    """Task output passed to pydantic-evals evaluators."""

    reply: str
    tools_invoked: list[str] = field(default_factory=list)
    pattern_preference_saved: bool = False
    timed_out: bool = False
    preference_key: str | None = None
    preference_value: str | None = None
    pending_approval: bool = False
    trace_id: str = ""
    """Local trace id (HEA-77) — for debugging only; never graded."""


def output_to_dict(out: HearthEvalOutput) -> dict[str, Any]:
    return {
        "reply": out.reply,
        "tools_invoked": out.tools_invoked,
        "pattern_preference_saved": out.pattern_preference_saved,
        "timed_out": out.timed_out,
        "preference_key": out.preference_key,
        "preference_value": out.preference_value,
        "pending_approval": out.pending_approval,
        "trace_id": out.trace_id,
    }