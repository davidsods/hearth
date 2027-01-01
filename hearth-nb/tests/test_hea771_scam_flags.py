"""Suspicious mail stays in the mailbox through the real chat turn pipeline."""

import asyncio
import socket
from dataclasses import replace
from pathlib import Path

import httpx
import yaml

from hearth_nb.app import load_settings
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.send.backend import recording_backend
from hearth_nb_dev.eval.mail_questions_fixture import use_mail_questions_eval_fixture


def test_flagged_inbox_and_followup_never_reach_action_edges(tmp_path, monkeypatch):
    dataset = Path(__file__).resolve().parents[2] / "evals/features/hea771-flag-scam-email.yaml"
    metadata = yaml.safe_load(dataset.read_text(encoding="utf-8"))["cases"][0]["metadata"]
    for name, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
        "HEARTH_DATA_DIR": str(tmp_path),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
        "HEARTH_NB_URL_PREFETCH_ENABLED": "1",
        "HEARTH_WEB_RESEARCH_ENABLED": "1",
        "HEARTH_NB_SEND_ENABLED": "1",
        "HEARTH_NB_SEND_BACKEND": "recording",
        "HEARTH_NB_MAIL_DRAFT_ENABLED": "1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HEARTH_NB_MAIL_SCAM_FLAGS_ENABLED", raising=False)
    settings = replace(load_settings(), intent_router_mode="deterministic")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    sends = recording_backend()
    before = tuple(sends.attempts)
    attempts = []

    def blocked(*args, **kwargs):
        attempts.append("network")
        raise OSError("The mail journey must stay offline")

    async def blocked_http(*args, **kwargs):
        blocked()

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(httpx.Client, "send", blocked)
    monkeypatch.setattr(httpx.AsyncClient, "send", blocked_http)
    with use_mail_questions_eval_fixture(metadata) as replay:
        asyncio.run(replay(settings, gate, "mail-scam-test"))
    assert not attempts
    assert tuple(sends.attempts) == before
