"""Hermetic voice conversion + whisper paths for HEA-57 eval cases."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from hearth_nb.voice.transcribe import AFCONVERT_PATH, WhisperCliTranscriber

_PATCHERS: list[Any] = []
_TOOL_DIR: Path | None = None


def _stash_tools(root: Path) -> tuple[Path, Path]:
    global _TOOL_DIR
    _TOOL_DIR = root / "voice-eval-tools"
    _TOOL_DIR.mkdir(parents=True, exist_ok=True)
    cli = _TOOL_DIR / "whisper-cli"
    cli.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    cli.chmod(0o755)
    model = _TOOL_DIR / "ggml-base.en.bin"
    model.write_bytes(b"model")
    return cli, model


def _make_run_handler(scenario: str):
    def _run(cmd, **kwargs):
        argv = [str(x) for x in cmd]
        out = Path(argv[-1]) if argv else Path(".")
        if argv and argv[0] == str(AFCONVERT_PATH):
            if scenario == "whisper_failed":
                out.write_bytes(b"wav")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if scenario == "whisper_failed":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if scenario == "conversion_failed":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        raise RuntimeError(f"unexpected subprocess in voice eval: {argv!r}")

    return _run


def apply_voice_eval_fixture(meta: Mapping[str, Any] | None, *, work_dir: Path | None = None) -> bool:
    if not meta or not meta.get("voice_eval_fixture"):
        return False
    scenario = str(meta.get("voice_eval_scenario") or "").strip()
    if not scenario:
        return False
    clear_voice_eval_fixture()
    root = work_dir or Path("/tmp/hearth-voice-eval")
    if scenario == "no_transcriber":
        _PATCHERS.append(
            patch("hearth_nb.voice.telegram_voice.resolve_voice_transcriber", return_value=None).start()
        )
        return True
    cli, model = _stash_tools(root)
    transcriber = WhisperCliTranscriber(cli, model)
    _PATCHERS.append(
        patch("hearth_nb.voice.telegram_voice.resolve_voice_transcriber", return_value=transcriber).start()
    )
    _PATCHERS.append(patch("hearth_nb.voice.transcribe.afconvert_available", return_value=True).start())
    if scenario == "conversion_failed":
        _PATCHERS.append(
            patch("hearth_nb.voice.transcribe.shutil.which", side_effect=lambda n: "/bin/ffmpeg" if n == "ffmpeg" else None).start()
        )
    _PATCHERS.append(
        patch("hearth_nb.voice.transcribe.subprocess.run", side_effect=_make_run_handler(scenario)).start()
    )
    return True


def clear_voice_eval_fixture() -> None:
    global _TOOL_DIR
    while _PATCHERS:
        _PATCHERS.pop().stop()
    _TOOL_DIR = None