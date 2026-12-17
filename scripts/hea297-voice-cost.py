#!/usr/bin/env python3
"""Print wall time and peak RSS for local Whisper models on synthetic speech (macOS)."""

import argparse
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

MODEL_NAMES = ("ggml-base.en.bin", "ggml-small.en.bin")
SOURCE_AUDIO = Path(__file__).resolve().parents[1] / "evals/fixtures/voice/two_plus_two.ogg"
MAC_VLC = Path("/Applications/VLC.app/Contents/MacOS/VLC")
SAMPLE_RATE = 16_000
DURATION_SECONDS = 10


def make_fixture(directory: Path) -> Path:
    converted = directory / "speech.wav"
    fixture = directory / "synthetic-10s.wav"
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        command = [
            ffmpeg, "-nostdin", "-loglevel", "error", "-i", str(SOURCE_AUDIO),
            "-ar", str(SAMPLE_RATE), "-ac", "1", "-c:a", "pcm_s16le", str(converted),
        ]
    elif MAC_VLC.is_file():
        command = [
            str(MAC_VLC), "-I", "dummy", "--ignore-config", "--no-media-library", "--play-and-exit",
            "--sout", f"#transcode{{acodec=s16l,channels=1,samplerate={SAMPLE_RATE}}}"
            f":std{{access=file,mux=wav,dst={converted}}}",
            str(SOURCE_AUDIO),
        ]
    else:
        raise RuntimeError("Install ffmpeg or VLC to decode the synthetic Ogg fixture.")
    subprocess.run(command, check=True, timeout=30)
    with wave.open(str(converted), "rb") as source:
        if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, SAMPLE_RATE):
            raise ValueError("Expected 16 kHz mono, 16-bit PCM.")
        size = DURATION_SECONDS * SAMPLE_RATE * source.getsampwidth()
        samples = source.readframes(DURATION_SECONDS * SAMPLE_RATE)
        if not any(samples):
            raise ValueError("The decoded fixture contains no audible samples.")
        with wave.open(str(fixture), "wb") as target:
            target.setparams(source.getparams())
            target.writeframes(samples.ljust(size, b"\x00"))
    return fixture


def measure(cli: str, model: Path, fixture: Path, *, cpu: bool) -> tuple[float, float]:
    log = fixture.with_name("whisper.log")
    command = [cli, "-m", str(model), "-f", str(fixture), "-np"]
    if cpu:
        command.append("-ng")
    with log.open("wb") as output:
        actions = [
            (os.POSIX_SPAWN_DUP2, output.fileno(), fd)
            for fd in (sys.stdout.fileno(), sys.stderr.fileno())
        ]
        start = time.perf_counter()
        pid = os.posix_spawn(cli, command, os.environ, file_actions=actions)
        _, status, usage = os.wait4(pid, 0)
        elapsed = time.perf_counter() - start
    exit_code = os.waitstatus_to_exitcode(status)
    if exit_code:
        detail = log.read_text(encoding="utf-8", errors="replace").strip()
        raise RuntimeError(f"{model.name}: whisper-cli exited with {exit_code}\n{detail}")
    # macOS reports ru_maxrss in bytes. wait4 tracks only the Whisper child.
    return elapsed, usage.ru_maxrss / (1024**2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpu", action="store_true", help="Disable GPU acceleration in whisper-cli.")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("macOS is required for RSS accounting.")

    model_dir = Path(os.environ.get("HEARTH_NB_WHISPER_MODEL_DIR") or "~/.hearth/models").expanduser()
    models = [model_dir / name for name in MODEL_NAMES]
    cli = shutil.which(os.path.expanduser(os.environ.get("HEARTH_NB_WHISPER_CLI") or "whisper-cli"))
    have_models = any(model.is_file() for model in models)
    if have_models and not cli:
        parser.error("Install whisper-cli or set HEARTH_NB_WHISPER_CLI.")

    mode = "CPU only" if args.cpu else "default acceleration"
    print(f"Whisper on macOS ({platform.machine()}, {mode}), one run per model on 10 s of synthetic audio.")
    print("The synthetic two-plus-two fixture is padded to 10 s. Wall time includes model loading and transcription.\n")
    print("| Model | Wall time (s) | Peak RSS (MiB) |")
    print("| --- | ---: | ---: |")
    failed = False
    with tempfile.TemporaryDirectory(prefix="hea297-voice-") as tmp:
        fixture = make_fixture(Path(tmp)) if have_models else None
        for model in models:
            if not model.is_file():
                print(f"| `{model.name}` (missing) | — | — |")
                continue
            assert cli is not None and fixture is not None
            try:
                seconds, peak_mib = measure(cli, model, fixture, cpu=args.cpu)
            except RuntimeError as exc:
                print(exc, file=sys.stderr)
                print(f"| `{model.name}` (failed) | — | — |")
                failed = True
            else:
                print(f"| `{model.name}` | {seconds:.3f} | {peak_mib:.1f} |")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
