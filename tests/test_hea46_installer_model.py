"""Installer Ollama RAM tiers, disk fallbacks, and explicit pins."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL = REPO_ROOT / "scripts" / "install-dev.sh"


def _selection_functions() -> str:
    text = INSTALL.read_text(encoding="utf-8")
    start = text.index('HEARTH_DEFAULT_MODEL="qwen4:35b-a3b"')
    end = text.index("python_version_triple() {")
    return text[start:end]


def _select(
    *,
    ram: int,
    disk: int = 200,
    preflight_model: str = "nanbeige/Nanbeige4.3-3B:q6_k",
    env: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    exports = "".join(f"export {k}={v!r}\n" for k, v in (env or {}).items())
    script = (
        "set -euo pipefail\n"
        "log() { printf '==> %s\\n' \"$*\"; }\n"
        "warn() { printf 'warning: %s\\n' \"$*\"; }\n"
        f"{exports}"
        'OLLAMA_BASE="${HEARTH_OLLAMA_BASE_MODEL:-}"\n'
        f"MODEL={preflight_model!r}\n"
        f"PREFLIGHT_RAM_GB={ram}\nPREFLIGHT_FREE_DISK_GB={disk}\n"
        f"{_selection_functions()}\n"
        "select_ollama_model_for_this_mac\n"
        'printf "BASE=%s\\nMODEL=%s\\n" "${OLLAMA_BASE}" "${MODEL}"\n'
    )
    proc = subprocess.run(
        ["bash", "-c", script],
        text=True,
        capture_output=True,
        check=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    out = proc.stdout
    base = re.search(r"^BASE=(.*)$", out, re.M).group(1)
    model = re.search(r"^MODEL=(.*)$", out, re.M).group(1)
    return base, model, out


@pytest.mark.parametrize("ram", [0, 8, 16, 24, 47])
def test_default_model_nanbeige_below_qwen4_ram_threshold(ram: int) -> None:
    base, model, _ = _select(ram=ram)
    expected = "nanbeige/Nanbeige4.3-3B:q6_k"
    assert base == expected
    assert model == expected


def test_mac_shows_qwen4_download_size() -> None:
    _, _, out = _select(ram=48)
    assert "Assistant model: qwen4:35b-a3b (about 36 GB download)" in out


def test_low_disk_falls_back_and_says_why() -> None:
    base, _, out = _select(ram=48, disk=10)
    assert base == "llama3.2"
    assert "storage is tight" in out.lower()


@pytest.mark.parametrize(("disk", "expected"), [(4, "llama3.2"), (2, "llama3.2:1b")])
def test_low_disk_falls_back_below_qwen4_ram_threshold(disk: int, expected: str) -> None:
    base, model, out = _select(ram=16, disk=disk)
    assert (base, model) == (expected, expected)
    assert "storage is tight" in out.lower()


def test_tiny_mac_keeps_preflight_smallest_model() -> None:
    base, model, _ = _select(ram=8, preflight_model="llama3.2:1b")
    assert (base, model) == ("llama3.2:1b", "llama3.2:1b")


def test_explicit_base_model_wins() -> None:
    base, model, out = _select(ram=48, env={"HEARTH_OLLAMA_BASE_MODEL": "gpt-oss:20b"})
    assert (base, model) == ("gpt-oss:20b", "gpt-oss:20b")
    assert "set by HEARTH_OLLAMA_BASE_MODEL" in out


@pytest.mark.parametrize(
    ("explicit", "base"),
    [
        ("hearth-qwen4-35b-a3b", "qwen4:35b-a3b"),
        ("hearth-gpt-oss-20b", "gpt-oss:20b"),
        ("hearth-nanbeige-Nanbeige4.3-3B-q6_k", "nanbeige/Nanbeige4.3-3B:q6_k"),
        ("hearth-llama3.2", "llama3.2"),
        ("hearth-llama3.2-1b", "llama3.2:1b"),
        ("llama3.2", "llama3.2"),
    ],
)
def test_explicit_run_model_wins_and_maps_to_its_base(explicit: str, base: str) -> None:
    got_base, model, _ = _select(
        ram=16, env={"HEARTH_OLLAMA_MODEL": explicit, "HEARTH_OLLAMA_BASE_MODEL": "gpt-oss:20b"}
    )
    assert (got_base, model) == (base, explicit)


def test_installer_default_matches_hearth_nb() -> None:
    from hearth_nb import ollama_defaults as d

    text = _selection_functions()
    assert f'HEARTH_DEFAULT_MODEL="{d.QWEN4_BASE_MODEL}"' in text
    assert f'HEARTH_LLAMA_MODEL="{d.LLAMA32_BASE_MODEL}"' in text
    for ram in (0, 8, 16, 24, 47, 48, 64):
        base, _, _ = _select(ram=ram)
        assert base == d.default_base_ollama_model_for_ram(ram)


def test_main_selects_the_model_right_after_preflight() -> None:
    text = INSTALL.read_text(encoding="utf-8")
    assert "  run_mac_preflight\n  select_ollama_model_for_this_mac\n" in text


@pytest.mark.parametrize(
    ("model", "version", "returncode"),
    [
        ("qwen4:35b-a3b", "0.40.21", 1),
        ("qwen4:35b-a3b", "0.40.22", 0),
        ("qwen4:35b-a3b", "0.40.22-rc1", 1),
        ("qwen4:35b-a3b", "0.40.22+build.1", 0),
        ("qwen4:35b-a3b", "0.41.0", 0),
        ("qwen4", "0.40.21", 1),
        ("Qwen4:35b-a3b", "0.40.21", 1),
        ("registry.ollama.ai/library/qwen4:35b-a3b", "0.40.21", 1),
        ("registry.ollama.ai/library/qwen4:35b-a3b", "0.40.22", 0),
        ("hearth-qwen4-35b-a3b", "0.40.22-rc1", 1),
        ("nanbeige/Nanbeige4.3-3B:q6_k", "0.40.21", 0),
    ],
)
def test_qwen4_requires_minimum_server_version(model: str, version: str, returncode: int) -> None:
    text = INSTALL.read_text(encoding="utf-8")
    start = text.index("require_qwen4_ollama_version() {")
    end = text.index("ensure_ollama_running() {", start)
    result = subprocess.run(
        ["bash", "-c", (
            'set -euo pipefail\n'
            'OLLAMA_BASE="$1"\n'
            'curl() { printf \'{"version":"%s"}\\n\' "${OLLAMA_TEST_VERSION}"; }\n'
            'die() { printf "%s\\n" "$*" >&2; exit 1; }\n'
            f"{text[start:end]}\nrequire_qwen4_ollama_version\n"
        ), "bash", model],
        env={"PATH": "/usr/bin:/bin", "OLLAMA_TEST_VERSION": version},
        capture_output=True,
        text=True,
    )
    assert result.returncode == returncode
    if returncode:
        assert "Qwen 4 requires Ollama 0.40.22 or newer" in result.stderr
