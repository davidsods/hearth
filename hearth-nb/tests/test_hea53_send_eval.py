"""Twin tests for evals/features/hea53-send-on-yes.yaml."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea53-send-on-yes.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_case_send_on_yes(
    case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import ApprovalGate, PERSISTED_APPROVALS_FLAG, PendingApprovalStore
    from hearth_nb.approvals import bind_approval_user_id
    from hearth_nb.app import chat
    from hearth_nb.send.backend import recording_backend
    from hearth_nb.send.delivery_approval import reset_send_delivery_tokens_for_tests
    from hearth_nb.send.flags import HEARTH_NB_SEND_ENABLED_ENV
    from hearth_nb.store.db import resolve_hearth_db_path
    from approval_test_helpers import simulate_confirm_prompt_delivered_for_test
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
        reset_send_delivery_tokens_for_tests()
        recording_backend().reset()
        bind_approval_user_id("eval-user")
        gate = ApprovalGate(PendingApprovalStore(resolve_hearth_db_path(tmp_path / "data")))
        chat_id = f"hea53-eval-{case['name']}"

        async def _run() -> str:
            reply = ""
            for pre in case["inputs"].get("preturns") or []:
                reply = await chat(
                    pre,
                    approval_gate=gate,
                    chat_id=chat_id,
                    user_id="eval-user",
                )
                simulate_confirm_prompt_delivered_for_test(
                    gate, chat_id, reply=reply, user_id="eval-user"
                )
                pending = gate.get_pending(chat_id)
                if pending is not None and pending.action_id:
                    gate.mark_confirm_delivered(
                        pending.action_id,
                        chat_id=chat_id,
                        user_id="eval-user",
                    )

            return await chat(
                case["inputs"]["prompt"],
                approval_gate=gate,
                chat_id=chat_id,
                user_id="eval-user",
            )

        reply = asyncio.run(_run())

        for spec in case["evaluators"]:
            if "HearthBehaviorCheck" in spec:
                behavior = spec["HearthBehaviorCheck"]
                for needle in behavior.get("require_substrings", []):
                    assert needle in reply
                for needle in behavior.get("forbid_substrings", []):
                    assert needle not in reply
            if "OutboundSendCountCheck" in spec:
                expected = spec["OutboundSendCountCheck"]["expected_sends"]
                assert len(recording_backend().sent_by_key) == expected
    finally:
        server.stop()