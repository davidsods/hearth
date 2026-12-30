"""Hermetic voice conversion + whisper paths for HEA-57 eval cases."""

from __future__ import annotations

import json
import subprocess
import wave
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


def _afinfo_report(cmd: list[str], file_type: str, duration: float) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        cmd, 0,
        f"""<audio_info xmlns="http://apple.com/core_audio/audio_info">
          <audio_file><file_type>'{file_type}'</file_type><tracks>
            <track><duration units="sec">{duration}</duration></track>
          </tracks></audio_file>
        </audio_info>""", "",
    )


def write_synthetic_wav(path: Path, seconds: int = 1) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(16000 * 2 * seconds))


def run_synthetic_audio_tool(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess:
    if Path(cmd[0]).name == "afinfo":
        try:
            with wave.open(cmd[-1], "rb") as wav:
                duration = wav.getnframes() / wav.getframerate()
        except (OSError, EOFError, wave.Error):
            return subprocess.CompletedProcess(cmd, 1, "", "unrecognized audio")
        return _afinfo_report(cmd, "WAVE", duration)
    if cmd[0] == str(AFCONVERT_PATH):
        # Deliberately accept any input at this edge so unsafe calls fail the eval.
        if cmd[1:7] != ["-f", "WAVE", "-d", "LEI16@16000", "-c", "1"]:
            raise ValueError("afconvert must request mono PCM at 16 kHz")
        if not Path(cmd[-2]).is_file():
            return subprocess.CompletedProcess(cmd, 1, "", "input is not a file")
        write_synthetic_wav(Path(cmd[-1]))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    raise ValueError(f"unexpected voice eval tool: {cmd[0]}")


def _make_run_handler(scenario: str):
    conversions = 0

    def _run(cmd, **kwargs):
        nonlocal conversions
        argv = [str(x) for x in cmd]
        if argv and Path(argv[0]).name == "afinfo":
            return _afinfo_report(argv, "Oggf", 2)
        out = Path(argv[-1]) if argv else Path(".")
        if argv and argv[0] == str(AFCONVERT_PATH):
            if scenario == "ambiguous_you_one_decode":
                conversions += 1
                if conversions > 1:
                    # The old path re-decodes and then cannot measure the synthetic Ogg.
                    return SimpleNamespace(returncode=1, stdout="", stderr="")
                with wave.open(str(out), "wb") as wav:
                    wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    wav.writeframes(bytes(32))
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if scenario == "whisper_failed":
                out.write_bytes(b"wav")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if scenario == "ambiguous_you_one_decode":
            base = argv[argv.index("-of") + 1]
            Path(base + ".json").write_text(json.dumps({"text": "You."}), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if scenario == "whisper_failed":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if scenario == "conversion_failed":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        raise RuntimeError(f"unexpected subprocess in voice eval: {argv!r}")

    return _run


def _start(patcher: Any) -> None:
    patcher.start()
    _PATCHERS.append(patcher)


def apply_voice_eval_fixture(meta: Mapping[str, Any] | None, *, work_dir: Path | None = None) -> bool:
    if not meta or not meta.get("voice_eval_fixture"):
        return False
    scenario = str(meta.get("voice_eval_scenario") or "").strip()
    if not scenario:
        return False
    clear_voice_eval_fixture()
    root = work_dir or Path("/tmp/hearth-voice-eval")
    if scenario == "no_transcriber":
        _start(patch("hearth_nb.voice.telegram_voice.resolve_voice_transcriber", return_value=None))
        return True
    cli, model = _stash_tools(root)
    transcriber = WhisperCliTranscriber(cli, model)
    _start(patch("hearth_nb.voice.telegram_voice.resolve_voice_transcriber", return_value=transcriber))
    _start(patch("hearth_nb.voice.transcribe.afconvert_available", return_value=True))
    if scenario in {"conversion_failed", "ambiguous_you_one_decode"}:
        _start(
            patch(
                "hearth_nb.voice.transcribe.shutil.which",
                side_effect=lambda n: "/bin/ffmpeg" if n == "ffmpeg" and scenario == "conversion_failed" else None,
            )
        )
    _start(patch("hearth_nb.voice.transcribe.subprocess.run", side_effect=_make_run_handler(scenario)))
    return True


def clear_voice_eval_fixture() -> None:
    global _TOOL_DIR
    while _PATCHERS:
        _PATCHERS.pop().stop()
    _TOOL_DIR = None
