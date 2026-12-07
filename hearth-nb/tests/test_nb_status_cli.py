from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from hearth_nb.status_cli import MenuState, build_menu_status


def test_build_menu_status_off_when_launchd_missing(monkeypatch: pytest.MonkeyPatch) -> None:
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
                doc = asyncio.run(build_menu_status())
    assert doc.state == MenuState.OFF


def test_status_does_not_use_production_token_without_cutover(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from hearth_nb.status_cli import check_telegram_token

    home = tmp_path / "home"
    secrets = home / "Library/Application Support/Hearth/secrets"
    secrets.mkdir(parents=True)
    probe = "000000000:FAKE_NOT_A_TOKEN"
    (secrets / "telegram-bot-token").write_text(probe + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.delenv("HEARTH_NB_TOKEN_FILE", raising=False)
    monkeypatch.delenv("HEARTH_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("HEARTH_LAUNCH_AGENT_LABEL", raising=False)
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: False)

    def _forbid_token_use(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("status used a Telegram token without cutover")

    monkeypatch.setattr(
        "hearth_nb.telegram_token_vault.find_token_in_sources", _forbid_token_use
    )
    monkeypatch.setattr(
        "hearth_nb.telegram_token_source.load_token_for_source", _forbid_token_use
    )
    monkeypatch.setattr("hearth_nb.test_bot_token._fetch_get_me", _forbid_token_use)
    monkeypatch.setattr("hearth_nb.status_cli.httpx.AsyncClient", _forbid_token_use)

    detail = asyncio.run(check_telegram_token())
    assert detail.ok is False
    assert "cutover" in detail.detail
    assert probe not in detail.detail


def test_status_checks_production_token_when_cutover_on(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from hearth_nb.status_cli import check_telegram_token

    home = tmp_path / "home"
    secrets = home / "Library/Application Support/Hearth/secrets"
    secrets.mkdir(parents=True)
    probe = "000000000:FAKE_NOT_A_TOKEN"
    (secrets / "telegram-bot-token").write_text(probe + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.delenv("HEARTH_NB_TOKEN_FILE", raising=False)
    monkeypatch.delenv("HEARTH_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("HEARTH_LAUNCH_AGENT_LABEL", "com.hearth.nb")
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: True)

    class _Response:
        def json(self) -> dict[str, object]:
            return {"ok": True, "result": {"username": "example_bot"}}

    class _Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def get(self, url: str) -> _Response:
            assert url.startswith("https://api.telegram.org/bot")
            assert url.endswith("/getMe")
            return _Response()

    monkeypatch.setattr("hearth_nb.status_cli.httpx.AsyncClient", _Client)
    detail = asyncio.run(check_telegram_token())
    assert detail.ok is True
    assert detail.detail == "Telegram bot @example_bot verified."
    assert probe not in detail.detail


def test_status_does_not_load_production_token_without_prod_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HEARTH_NB_TEST_DAEMON", raising=False)
    monkeypatch.delenv("HEARTH_NB_TOKEN_FILE", raising=False)
    monkeypatch.delenv("HEARTH_TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("HEARTH_LAUNCH_AGENT_LABEL", raising=False)
    monkeypatch.delenv("HEARTH_NB_PRODUCTION_TOKEN", raising=False)
    monkeypatch.setattr("hearth_nb.cutover.nb_cutover_enabled", lambda: True)
    secrets = tmp_path / "Library/Application Support/Hearth/secrets"
    secrets.mkdir(parents=True)
    (secrets / "telegram-bot-token").write_text("000000000:FAKE_TOKEN_NOT_REAL\n", encoding="utf-8")
    constructed: list[str] = []

    class _Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            constructed.append("client")

    from hearth_nb.status_cli import check_telegram_token

    monkeypatch.setattr("hearth_nb.status_cli.httpx.AsyncClient", _Client)
    detail = asyncio.run(check_telegram_token())
    assert constructed == []
    assert detail.ok is False
    assert "FAKE_TOKEN" not in detail.detail


def test_run_status_exit_one_is_still_json(capsys) -> None:
    from hearth_nb.status_cli import RuntimeStatusDocument, run_status

    doc = RuntimeStatusDocument(
        state=MenuState.NEEDS_ATTENTION,
        summary="Telegram bot token is not set. Paste it in the Hearth setup wizard.",
        fix_action="setup_wizard",
        fix_label="Open setup wizard",
    )
    with patch("hearth_nb.status_cli.asyncio.run", return_value=doc):
        code = run_status()
    assert code == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["state"] == "needs_attention"
    assert payload["summary"] == doc.summary
    assert "Daemon bootstrap failed" not in captured.out


def test_run_status_emits_json(capsys) -> None:
    from hearth_nb.status_cli import RuntimeStatusDocument, run_status

    doc = RuntimeStatusDocument(state=MenuState.WORKING, summary="Hearth is working.")
    with patch("hearth_nb.status_cli.asyncio.run", return_value=doc):
        code = run_status()
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "working"