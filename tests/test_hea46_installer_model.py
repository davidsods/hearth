"""HEA-46: the installer picks gpt-oss:20b on 24 GB+ Macs and says so when it can't.

Before this, install-dev.sh always passed HEARTH_OLLAMA_BASE_MODEL=llama3.2 to the
variant step, so a fresh install chose llama3.2 even on a 48 GB Mac.
The installer functions run here in bash with mocked preflight memory and disk.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL = REPO_ROOT / "scripts" / "install-dev.sh"


def _selection_functions() -> str:
    text = INSTALL.read_text(encoding="utf-8")
    start = text.index('HEARTH_GPT_OSS_MODEL="gpt-oss:20b"')
    end = text.index("python_version_triple() {")
    return text[start:end]


def _select(
    *,
    ram: int,
    disk: int = 200,
    preflight_model: str = "llama3.2",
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


@pytest.mark.parametrize(
    ("ram", "expected"),
    [(8, "llama3.2"), (16, "llama3.2"), (23, "llama3.2"), (24, "gpt-oss:20b"), (48, "gpt-oss:20b")],
)
def test_default_model_by_memory(ram: int, expected: str) -> None:
    base, model, _ = _select(ram=ram)
    assert base == expected
    assert model == expected


def test_large_mac_shows_gpt_oss_download_size() -> None:
    _, _, out = _select(ram=48)
    assert "Assistant model: gpt-oss:20b (about 13 GB download)" in out


def test_small_mac_fallback_is_not_silent() -> None:
    _, _, out = _select(ram=16)
    assert "gpt-oss:20b, Hearth's default model, needs 24 GB of memory. This Mac has 16 GB." in out
    assert "Assistant model: llama3.2 (about 2 GB download)" in out
    assert "less reliable with tools" in out


def test_low_disk_on_large_mac_falls_back_and_says_why() -> None:
    base, _, out = _select(ram=48, disk=10)
    assert base == "llama3.2"
    assert "not enough free storage" in out


def test_unknown_memory_does_not_pick_gpt_oss() -> None:
    base, _, _ = _select(ram=0)
    assert base == "llama3.2"


def test_tiny_mac_keeps_preflight_smallest_model() -> None:
    base, model, _ = _select(ram=8, preflight_model="llama3.2:1b")
    assert (base, model) == ("llama3.2:1b", "llama3.2:1b")


def test_explicit_base_model_wins() -> None:
    base, _, out = _select(ram=48, env={"HEARTH_OLLAMA_BASE_MODEL": "llama3.2"})
    assert base == "llama3.2"
    assert "set by HEARTH_OLLAMA_BASE_MODEL" in out


@pytest.mark.parametrize(
    ("explicit", "base"),
    [
        ("hearth-gpt-oss-20b", "gpt-oss:20b"),
        ("hearth-llama3.2", "llama3.2"),
        ("hearth-llama3.2-1b", "llama3.2:1b"),
        ("llama3.2", "llama3.2"),
    ],
)
def test_explicit_run_model_wins_and_maps_to_its_base(explicit: str, base: str) -> None:
    got_base, model, _ = _select(ram=16, env={"HEARTH_OLLAMA_MODEL": explicit})
    assert (got_base, model) == (base, explicit)


def test_installer_tiers_match_hearth_nb_defaults() -> None:
    from hearth_nb import ollama_defaults as d

    text = _selection_functions()
    assert f'HEARTH_GPT_OSS_MODEL="{d.GPT_OSS_20B_MODEL}"' in text
    assert f"HEARTH_GPT_OSS_MIN_RAM_GB={d.RAM_GIB_FOR_GPT_OSS}" in text
    assert f"HEARTH_GPT_OSS_DOWNLOAD_GB={int(d.GPT_OSS_DOWNLOAD_GIB)}" in text
    assert f'HEARTH_LLAMA_MODEL="{d.LLAMA32_BASE_MODEL}"' in text
    for ram in (8, 16, 24, 48):
        base, _, _ = _select(ram=ram)
        assert base == d.default_base_ollama_model_for_ram(ram)


def test_main_selects_the_model_right_after_preflight() -> None:
    text = INSTALL.read_text(encoding="utf-8")
    assert "  run_mac_preflight\n  select_ollama_model_for_this_mac\n" in text
