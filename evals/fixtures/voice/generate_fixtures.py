#!/usr/bin/env python3
"""Regenerate committed OGG/Opus voice fixtures for HEA-254 / HEA-57 round trips.

Output files are synthetic (no human speakers). Regeneration uses only:

* macOS ``say`` (built-in) when available, or
* ``ffmpeg`` (LGPL) for silence/noise and for converting AIFF to Opus.

Committed ``*.ogg`` bytes are the source of truth in CI; this script is for
maintainers refreshing fixtures on a Mac. See ``README.md`` in this directory.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent

SPEECH = (
    ("two_plus_two.ogg", "what's two plus two"),
    ("silence.ogg", None),
    ("noise.ogg", None),
)


def _require(cmd: str) -> str:
    path = shutil.which(cmd)
    if not path:
        raise SystemExit(f"Missing required command: {cmd}")
    return path


def _ffmpeg_to_opus(dest: Path, *, inputs: list[str]) -> None:
    ffmpeg = _require("ffmpeg")
    cmd = [
        ffmpeg,
        "-y",
        *inputs,
        "-c:a",
        "libopus",
        "-b:a",
        "32k",
        "-application",
        "voip",
        str(dest),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def _speech_ogg(dest: Path, text: str) -> None:
    ffmpeg = _require("ffmpeg")
    say = shutil.which("say")
    if say:
        aiff = dest.with_suffix(".aiff")
        subprocess.run([say, "-o", str(aiff), text], check=True)
        try:
            _ffmpeg_to_opus(dest, inputs=["-i", str(aiff)])
        finally:
            aiff.unlink(missing_ok=True)
        return
    raise SystemExit(
        "Speech fixture needs macOS `say` or an existing committed two_plus_two.ogg. "
        "Run this script on a Mac, or keep the checked-in OGG files."
    )


def _silence_ogg(dest: Path) -> None:
    _ffmpeg_to_opus(
        dest,
        inputs=[
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=mono",
            "-t",
            "2",
        ],
    )


def _noise_ogg(dest: Path) -> None:
    _ffmpeg_to_opus(
        dest,
        inputs=[
            "-f",
            "lavfi",
            "-i",
            "anoisesrc=duration=2.5:color=white:sample_rate=48000:amplitude=0.35",
        ],
    )


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, text in SPEECH:
        path = OUT / name
        if name == "two_plus_two.ogg":
            assert text is not None
            _speech_ogg(path, text)
        elif name == "silence.ogg":
            _silence_ogg(path)
        elif name == "noise.ogg":
            _noise_ogg(path)
        print("wrote", path)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.stderr.write(exc.stderr.decode("utf-8", errors="replace") if exc.stderr else "")
        raise SystemExit(exc.returncode) from exc