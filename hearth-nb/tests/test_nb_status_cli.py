from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from hearth_nb.status_cli import MenuState, build_menu_status


@pytest.mark.asyncio
async def test_build_menu_status_off_when_launchd_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_DATA_DIR", "/tmp/hearth-nb-status-test")
    with patch("hearth_nb.status_cli.read_launchd_snapshot") as snap:
        snap.return_value.registered = False
        with patch(
            "hearth_nb.status_cli.check_ollama_model",
            new=AsyncMock(
                return_value=(
                    type("C", (), {"ok": True, "detail": "ok"})(),
                    type("C", (), {"ok": True, "detail": "ok"})(),
                )
            ),
        ):
            with patch(
                "hearth_nb.status_cli.check_telegram_token",
                new=AsyncMock(return_value=type("C", (), {"ok": True, "detail": "ok"})()),
            ):
                doc = await build_menu_status()
    assert doc.state == MenuState.OFF


def test_run_status_emits_json(capsys) -> None:
    from hearth_nb.status_cli import RuntimeStatusDocument, run_status

    doc = RuntimeStatusDocument(state=MenuState.WORKING, summary="Hearth is working.")
    with patch("hearth_nb.status_cli.asyncio.run", return_value=doc):
        code = run_status()
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "working"