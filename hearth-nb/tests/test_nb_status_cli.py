from __future__ import annotations

import asyncio
import json
import logging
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

    monkeypatch.setattr(
        "hearth_nb.test_bot_token._fetch_get_me",
        lambda _token: {"ok": True, "result": {"username": "example_bot"}},
    )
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
    fetched: list[str] = []

    class _Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            constructed.append("client")

    from hearth_nb.status_cli import check_telegram_token

    monkeypatch.setattr("hearth_nb.status_cli.httpx.AsyncClient", _Client)
    monkeypatch.setattr(
        "hearth_nb.test_bot_token._fetch_get_me",
        lambda token: fetched.append(token),
    )
    detail = asyncio.run(check_telegram_token())
    assert constructed == []
    assert fetched == []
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


def test_status_ollama_check_does_not_request_non_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from hearth_nb.status_cli import check_ollama_model

    host = "203.0.113.10"
    created: list[str] = []

    class _Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            created.append("client")

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def get(self, url: str) -> object:
            created.append(url)
            raise AssertionError("status must not request a non-loopback Ollama URL")

    monkeypatch.setattr("hearth_nb.status_cli.httpx.AsyncClient", _Client)
    settings = SimpleNamespace(
        ollama_base_url=f"http://{host}:11434/v1",
        ollama_model="llama3.2",
    )
    ollama, model = asyncio.run(check_ollama_model(settings))
    assert created == []
    assert ollama.ok is False
    assert model.ok is False
    assert "loopback" in ollama.detail
    assert host not in ollama.detail
    assert host not in model.detail


def test_status_ollama_http_error_redacts_url_userinfo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import httpx

    from hearth_nb.status_cli import check_ollama_model

    user = "ollama-user"
    password = "ollama-secret"
    host = "127.0.0.1"
    bad_url = f"http://{user}:{password}@{host}:11434/api/tags?api_key=leaked"

    class _Response:
        def raise_for_status(self) -> None:
            req = httpx.Request("GET", bad_url)
            raise httpx.HTTPStatusError(
                f"Client error '503 Service Unavailable' for url '{bad_url}'",
                request=req,
                response=httpx.Response(503, request=req),
            )

    class _Client:
        def __init__(self, *_args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def get(self, _url: str) -> _Response:
            return _Response()

    monkeypatch.setattr("hearth_nb.status_cli.httpx.AsyncClient", _Client)
    settings = SimpleNamespace(
        ollama_base_url=f"http://{host}:11434/v1",
        ollama_model="llama3.2",
    )
    ollama, model = asyncio.run(check_ollama_model(settings))
    assert ollama.ok is False
    assert user not in ollama.detail
    assert password not in ollama.detail
    assert "leaked" not in ollama.detail
    assert "http://<redacted>" in ollama.detail
    assert model.detail == ollama.detail


def test_status_ollama_check_requests_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from hearth_nb.status_cli import check_ollama_model

    seen: list[str] = []

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"models": [{"name": "llama3.2:latest"}]}

    class _Client:
        def __init__(self, *_args: object, **kwargs: object) -> None:
            assert kwargs.get("follow_redirects") is False
            assert kwargs.get("trust_env") is False

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

        async def get(self, url: str) -> _Response:
            seen.append(url)
            return _Response()

    monkeypatch.setattr("hearth_nb.status_cli.httpx.AsyncClient", _Client)
    settings = SimpleNamespace(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
    )
    ollama, model = asyncio.run(check_ollama_model(settings))
    assert seen == ["http://127.0.0.1:11434/api/tags"]
    assert ollama.ok is True
    assert model.ok is True


def test_run_status_bad_ollama_url_redacts_userinfo_and_host(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hearth_nb.status_cli import LaunchdSnapshot, run_status

    user = "status-user"
    password = "status-secret"
    host = "203.0.113.10"
    monkeypatch.setenv(
        "HEARTH_OLLAMA_BASE_URL",
        f"http://{user}:{password}@{host}:11434/v1",
    )
    monkeypatch.setattr(
        "hearth_nb.status_cli.read_launchd_snapshot",
        lambda label=None: LaunchdSnapshot(registered=False),
    )
    code = run_status()
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    assert code == 1
    assert "Traceback" not in blob
    payload = json.loads(captured.out)
    assert payload["state"] == "needs_attention"
    assert user not in blob
    assert password not in blob
    assert host not in blob
    assert "loopback" in payload["summary"]
    assert "loopback" in payload["checks"]["ollama"]["detail"]


def test_run_status_missing_ollama_url_is_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hearth_nb.status_cli import LaunchdSnapshot, run_status

    monkeypatch.delenv("HEARTH_OLLAMA_BASE_URL", raising=False)
    monkeypatch.setattr(
        "hearth_nb.status_cli.read_launchd_snapshot",
        lambda label=None: LaunchdSnapshot(registered=False),
    )
    code = run_status()
    captured = capsys.readouterr()
    assert code == 1
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    payload = json.loads(captured.out)
    assert payload["state"] == "needs_attention"
    assert "HEARTH_OLLAMA_BASE_URL" in payload["summary"]
    assert payload["checks"]["ollama"]["ok"] is False


def test_status_getme_debug_logs_omit_the_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    probe = "000000000:FAKE_NOT_A_TOKEN"
    opened: list[str] = []

    class _Resp:
        def read(self) -> bytes:
            return b'{"ok": true, "result": {"username": "example_bot"}}'

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    def _urlopen(url: object, timeout: float = 10) -> _Resp:
        opened.append(str(url))
        return _Resp()

    class _HttpClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            logging.getLogger("httpx").debug(
                "HTTP Request: GET https://api.telegram.org/bot%s/getMe",
                probe,
            )

    monkeypatch.setattr("hearth_nb.test_bot_token.urllib.request.urlopen", _urlopen)
    monkeypatch.setattr("hearth_nb.status_cli.httpx.AsyncClient", _HttpClient)
    from hearth_nb.status_cli import _telegram_getme

    with caplog.at_level(logging.DEBUG):
        detail = asyncio.run(_telegram_getme(probe))
    assert detail.ok is True
    assert detail.detail == "Telegram bot @example_bot verified."
    assert opened
    assert probe not in caplog.text
    assert probe not in detail.detail


def test_status_check_catches_value_error_from_allowed_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.status_cli import check_telegram_token
    from hearth_nb.telegram_token_source import TokenSourceKind, TokenSourceRef

    probe = "000000000:FAKE_NOT_A_TOKEN"
    ref = TokenSourceRef(TokenSourceKind.TEST, "test-bot.env")
    monkeypatch.setattr(
        "hearth_nb.telegram_token_source.resolve_nb_telegram_token_source",
        lambda *_args, **_kwargs: ref,
    )
    monkeypatch.setattr(
        "hearth_nb.cutover.resolve_nb_telegram_token_source",
        lambda *_args, **_kwargs: ref,
    )
    monkeypatch.setattr(
        "hearth_nb.telegram_token_source.load_token_for_source",
        lambda *_args, **_kwargs: probe,
    )

    def _bad(_token: str) -> str:
        raise ValueError("allowed test bot ids are malformed. The value was not printed.")

    monkeypatch.setattr("hearth_nb.test_bot_token.verify_test_bot_token", _bad)
    detail = asyncio.run(check_telegram_token())
    assert detail.ok is False
    assert "malformed" in detail.detail
    assert probe not in detail.detail
    assert "Traceback" not in detail.detail