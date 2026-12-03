"""Runtime status aggregation and crash-loop heuristics."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.runtime_status import (
    CheckDetail,
    LaunchdSnapshot,
    MenuState,
    RuntimeStatusDocument,
    build_menu_status,
    detect_crash_loop_from_history,
    rapid_restart_count,
    record_startup_event,
    should_enter_backoff,
    write_runtime_status,
)
from hearth_daemon.status_cli import run_status
from hearth_daemon.ollama_client import OllamaUnavailableError


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        HEARTH_DATA_DIR=str(tmp_path / "data"),
        HEARTH_TELEGRAM_BOT_TOKEN="123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="1",
        HEARTH_OLLAMA_MODEL="llama3.2",
    )


def test_crash_loop_from_launchd_history() -> None:
    now = time.time()
    history = [
        {"t": now - 90, "runs": 2, "pid": None},
        {"t": now - 60, "runs": 4, "pid": None},
        {"t": now - 30, "runs": 6, "pid": None},
        {"t": now, "runs": 8, "pid": None},
    ]
    assert detect_crash_loop_from_history(history) is True


def test_startup_events_trigger_backoff(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    for _ in range(5):
        events = record_startup_event(data)
        time.sleep(0.01)
    assert rapid_restart_count(events) >= 5
    assert should_enter_backoff(events) is True


@pytest.mark.asyncio
async def test_build_menu_status_ollama_down(settings: Settings) -> None:
    snap = LaunchdSnapshot(registered=True, pid=9999, runs=1, last_exit_status=0)
    with patch(
        "hearth_daemon.runtime_status.check_ollama_tags",
        new_callable=AsyncMock,
        return_value=(
            CheckDetail(ok=False, detail="Ollama stopped."),
            CheckDetail(ok=False, detail="No model."),
        ),
    ):
        with patch(
            "hearth_daemon.runtime_status.check_telegram_getme",
            new_callable=AsyncMock,
            return_value=CheckDetail(ok=True, detail="ok"),
        ):
            doc = await build_menu_status(settings, snapshot=snap)
    assert doc.state == MenuState.NEEDS_ATTENTION
    assert "Ollama" in doc.summary or "ollama" in doc.summary.lower()
    assert doc.fix_action in ("start_ollama", "none")


@pytest.mark.asyncio
async def test_build_menu_status_crash_loop(settings: Settings) -> None:
    now = time.time()
    history_path = settings.data_dir / "launchd-snapshot-history.json"
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    history_path.write_text(
        json.dumps(
            [
                {"t": now - 40, "runs": 1, "pid": None},
                {"t": now - 20, "runs": 5, "pid": None},
            ]
        ),
        encoding="utf-8",
    )
    snap = LaunchdSnapshot(registered=True, pid=None, runs=6, last_exit_status=1)
    with patch(
        "hearth_daemon.runtime_status.check_ollama_tags",
        new_callable=AsyncMock,
        return_value=(
            CheckDetail(ok=True, detail="up"),
            CheckDetail(ok=True, detail="model"),
        ),
    ):
        with patch(
            "hearth_daemon.runtime_status.check_telegram_getme",
            new_callable=AsyncMock,
            return_value=CheckDetail(ok=True, detail="tg"),
        ):
            with patch(
                "hearth_daemon.runtime_status._append_launchd_history",
                return_value=json.loads(history_path.read_text(encoding="utf-8")),
            ):
                doc = await build_menu_status(settings, snapshot=snap)
    assert doc.crash_loop is True
    assert doc.state == MenuState.NEEDS_ATTENTION


def test_run_status_writes_redacted_json(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = RuntimeStatusDocument(
        state=MenuState.WORKING,
        summary="Hearth is working.",
    )
    with patch(
        "hearth_daemon.status_cli.build_menu_status",
        new_callable=AsyncMock,
        return_value=doc,
    ):
        code = run_status(settings)
    assert code == 0
    out = capsys.readouterr().out
    assert "123456789:" not in out
    assert "working" in out
    path = settings.data_dir / "runtime-status.json"
    assert path.is_file()


def test_status_output_never_contains_bot_token(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(settings.data_dir),
        HEARTH_TELEGRAM_BOT_TOKEN="999999999:ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ",
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="42",
    )
    with patch(
        "hearth_daemon.runtime_status.check_ollama_tags",
        new_callable=AsyncMock,
        return_value=(
            CheckDetail(ok=False, detail="down"),
            CheckDetail(ok=False, detail="down"),
        ),
    ):
        with patch(
            "hearth_daemon.runtime_status.check_telegram_getme",
            new_callable=AsyncMock,
            return_value=CheckDetail(ok=True, detail="Telegram bot verified."),
        ):
            with patch(
                "hearth_daemon.runtime_status.read_launchd_snapshot",
                return_value=LaunchdSnapshot(registered=False),
            ):
                code = run_status(settings)
    assert code == 1
    combined = capsys.readouterr().out + capsys.readouterr().err
    assert "999999999:" not in combined
    assert "ZZZZZZZZ" not in combined


def test_write_runtime_status_roundtrip(settings: Settings) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    doc = RuntimeStatusDocument(
        state=MenuState.NEEDS_ATTENTION,
        summary="Daemon keeps exiting.",
        crash_loop=True,
    )
    write_runtime_status(settings.data_dir, doc)
    saved = json.loads((settings.data_dir / "runtime-status.json").read_text(encoding="utf-8"))
    assert saved["state"] == "needs_attention"
    assert saved["crash_loop"] is True