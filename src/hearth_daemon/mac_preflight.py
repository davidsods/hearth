"""Mac hardware preflight before large Ollama downloads (no network, no personal data)."""

from __future__ import annotations

import json
import platform
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.error import URLError
from urllib.request import urlopen

from hearth_daemon.ollama_defaults import (
    GPT_OSS_20B_MODEL,
    GPT_OSS_DOWNLOAD_GIB,
    LLAMA32_1B_DOWNLOAD_GIB,
    LLAMA32_BASE_MODEL,
    LLAMA32_DOWNLOAD_GIB,
    LLAMA32_SMALL_MODEL,
    RAM_GIB_FOR_GPT_OSS,
    default_base_ollama_model_for_ram,
)

PreflightOutcome = Literal["ready", "ready_smaller_model", "cannot_run"]

DEFAULT_BASE_MODEL = LLAMA32_BASE_MODEL
SMALLEST_MODEL = LLAMA32_SMALL_MODEL

# Approximate pull sizes (GiB) — documented in docs/test-on-your-mac.md.
DISK_HEADROOM_GIB = 0.5


@dataclass(frozen=True)
class OllamaModelTier:
    name: str
    download_gib: float
    min_ram_gib: int
    label: str


# Largest first — pick_model walks this list.
MODEL_TIERS: tuple[OllamaModelTier, ...] = (
    OllamaModelTier(
        name=GPT_OSS_20B_MODEL,
        download_gib=GPT_OSS_DOWNLOAD_GIB,
        min_ram_gib=RAM_GIB_FOR_GPT_OSS,
        label="GPT-OSS 20B",
    ),
    OllamaModelTier(
        name=DEFAULT_BASE_MODEL,
        download_gib=LLAMA32_DOWNLOAD_GIB,
        min_ram_gib=8,
        label="Llama 3.2 (standard)",
    ),
    OllamaModelTier(
        name=SMALLEST_MODEL,
        download_gib=LLAMA32_1B_DOWNLOAD_GIB,
        min_ram_gib=4,
        label="Llama 3.2 small (1B)",
    ),
)


@dataclass(frozen=True)
class MacHardwareFacts:
    """Local machine signals only — safe to log in installer output."""

    is_darwin: bool
    cpu_arch: str
    macos_product_version: str
    macos_major: int
    ram_gib: int
    free_disk_gib: float
    ollama_cli_installed: bool
    ollama_api_running: bool
    preferred_base_model: str = DEFAULT_BASE_MODEL
    ollama_model_installed: bool = False


@dataclass(frozen=True)
class PreflightResult:
    outcome: PreflightOutcome
    can_proceed: bool
    chosen_model: str
    download_gib: float
    headline: str
    message: str
    fix_hint: str | None
    facts: MacHardwareFacts

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "can_proceed": self.can_proceed,
            "chosen_model": self.chosen_model,
            "download_size_gib": self.download_gib,
            "headline": self.headline,
            "message": self.message,
            "fix_hint": self.fix_hint,
            "facts": asdict(self.facts),
        }


def smallest_tier() -> OllamaModelTier:
    return MODEL_TIERS[-1]


def pick_model_for_facts(facts: MacHardwareFacts) -> OllamaModelTier | None:
    """Return the largest tier that fits RAM and free disk, or None if disk blocks all."""
    for tier in MODEL_TIERS:
        need_disk = tier.download_gib + DISK_HEADROOM_GIB
        if facts.free_disk_gib < need_disk:
            continue
        if facts.ram_gib > 0 and facts.ram_gib < tier.min_ram_gib:
            continue
        return tier
    return None


def _cpu_family_label(arch: str) -> str:
    if arch == "arm64":
        return "Apple silicon"
    if arch in ("x86_64", "i386"):
        return "Intel"
    return arch or "unknown"


def _format_gib(value: float) -> str:
    if abs(value - round(value)) < 0.05:
        return str(int(round(value)))
    return f"{value:.1f}"


def _ollama_status_sentence(facts: MacHardwareFacts) -> str:
    if facts.ollama_api_running:
        return "Ollama is installed and running on this Mac."
    if facts.ollama_cli_installed:
        return "Ollama is installed but not running yet. Setup will start it for you."
    return "Ollama is not installed yet. Setup will add it for you."


def _model_download_sentence(facts: MacHardwareFacts, tier: OllamaModelTier) -> str:
    if facts.ollama_model_installed and facts.preferred_base_model == tier.name:
        return (
            f"The assistant model {tier.label} is already on this Mac. "
            "Setup will use it when the assistant starts."
        )
    if facts.ollama_model_installed:
        return (
            f"Setup will use {tier.label} "
            f"(about {_format_gib(tier.download_gib)} GB download if it is not already present)."
        )
    return (
        f"We will download {tier.label} (about {_format_gib(tier.download_gib)} GB) "
        f"before the assistant starts."
    )


def _macos_sentence(facts: MacHardwareFacts) -> str:
    ver = facts.macos_product_version or "unknown"
    if facts.macos_major >= 14:
        return f"This Mac is running macOS {ver}."
    if facts.macos_major > 0:
        return (
            f"This Mac is running macOS {ver}. "
            "macOS 14 or newer is recommended for the smoothest experience."
        )
    return "Could not read the macOS version on this Mac."


def evaluate_preflight(facts: MacHardwareFacts) -> PreflightResult:
    """Pure decision logic — inject ``facts`` in tests."""
    cpu = _cpu_family_label(facts.cpu_arch)

    if not facts.is_darwin:
        headline = "Hearth needs a Mac"
        message = (
            "Hearth is built for macOS on Apple silicon. "
            "This check did not run on a Mac."
        )
        return PreflightResult(
            outcome="cannot_run",
            can_proceed=False,
            chosen_model=facts.preferred_base_model,
            download_gib=MODEL_TIERS[0].download_gib,
            headline=headline,
            message=message,
            fix_hint="Run Hearth on an Apple silicon Mac with macOS.",
            facts=facts,
        )

    if facts.cpu_arch not in ("arm64",):
        headline = "This Mac cannot run Hearth yet"
        message = (
            f"Your Mac uses an {cpu} processor. "
            "Hearth’s beta only supports Apple silicon (M-series) Macs. "
            f"{_macos_sentence(facts)}"
        )
        return PreflightResult(
            outcome="cannot_run",
            can_proceed=False,
            chosen_model=facts.preferred_base_model,
            download_gib=MODEL_TIERS[0].download_gib,
            headline=headline,
            message=message,
            fix_hint="Use an Apple silicon Mac (for example a Mac mini or MacBook with an M chip).",
            facts=facts,
        )

    tier = pick_model_for_facts(facts)
    smallest = smallest_tier()
    min_disk = smallest.download_gib + DISK_HEADROOM_GIB
    if tier is None:
        headline = "Not enough free storage"
        free = _format_gib(facts.free_disk_gib)
        need = _format_gib(min_disk)
        message = (
            f"About {free} GB of free space is available. "
            f"Hearth needs at least {need} GB free to download the smallest assistant model "
            f"({smallest.label}, about {_format_gib(smallest.download_gib)} GB). "
            f"{_macos_sentence(facts)} You have {cpu}. "
            f"Memory: about {facts.ram_gib} GB."
        )
        return PreflightResult(
            outcome="cannot_run",
            can_proceed=False,
            chosen_model=smallest.name,
            download_gib=smallest.download_gib,
            headline=headline,
            message=message,
            fix_hint="Free up disk space, then try setup again.",
            facts=facts,
        )

    default_tier = next(
        (t for t in MODEL_TIERS if t.name == default_base_ollama_model_for_ram(facts.ram_gib)),
        MODEL_TIERS[1],
    )
    outcome: PreflightOutcome = "ready"
    if tier.name != default_tier.name:
        outcome = "ready_smaller_model"

    ram_line = (
        f"Memory: about {facts.ram_gib} GB."
        if facts.ram_gib > 0
        else "Memory: could not be measured on this Mac."
    )
    disk_line = f"Free storage: about {_format_gib(facts.free_disk_gib)} GB."
    ollama_line = _ollama_status_sentence(facts)

    model_line = _model_download_sentence(facts, tier)

    if outcome == "ready":
        headline = "This Mac is ready for Hearth"
        message = (
            f"{_macos_sentence(facts)} You have {cpu}. {ram_line} {disk_line} "
            f"{ollama_line} {model_line}"
        )
    else:
        headline = "This Mac can run Hearth with a smaller model"
        message = (
            f"{_macos_sentence(facts)} You have {cpu}. {ram_line} {disk_line} "
            f"{ollama_line} "
            f"With the memory on this Mac, we recommend {tier.label} "
            f"instead of the larger default. "
            f"{model_line} "
            "Replies may be a bit less capable, but Hearth will still run privately on your Mac."
        )

    return PreflightResult(
        outcome=outcome,
        can_proceed=True,
        chosen_model=tier.name,
        download_gib=tier.download_gib,
        headline=headline,
        message=message,
        fix_hint=None,
        facts=facts,
    )


def detect_macos_product_version() -> tuple[str, int]:
    if platform.system() != "Darwin":
        return "", 0
    try:
        version = subprocess.check_output(
            ["sw_vers", "-productVersion"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "", 0
    major = 0
    if version:
        head = version.split(".", 1)[0]
        if head.isdigit():
            major = int(head)
    return version, major


def detect_ram_gib() -> int:
    if platform.system() != "Darwin":
        return 0
    try:
        raw = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        mem_bytes = int(raw)
        return mem_bytes // 1024 // 1024 // 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def detect_free_disk_gib(path: Path | None = None) -> float:
    target = path or Path.home()
    try:
        usage = shutil.disk_usage(target)
        return usage.free / (1024**3)
    except OSError:
        return 0.0


def detect_ollama_cli() -> bool:
    return shutil.which("ollama") is not None


def detect_ollama_api_running(timeout: float = 2.0) -> bool:
    try:
        with urlopen("http://127.0.0.1:11434/api/version", timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (OSError, URLError, ValueError):
        return False


def detect_ollama_model_installed(model_name: str) -> bool:
    """True when ``ollama list`` shows the model tag (local CLI only)."""
    if not model_name.strip() or shutil.which("ollama") is None:
        return False
    try:
        proc = subprocess.run(
            ["ollama", "list"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    target = model_name.strip()
    for line in proc.stdout.splitlines()[1:]:
        parts = line.split()
        if parts and parts[0] == target:
            return True
    return False


def gather_local_facts(
    *,
    preferred_base_model: str = "",
    home: Path | None = None,
) -> MacHardwareFacts:
    """Collect hardware facts locally (never leaves the Mac)."""
    is_darwin = platform.system() == "Darwin"
    arch = platform.machine() if is_darwin else platform.machine()
    version, major = detect_macos_product_version()
    ram = detect_ram_gib()
    disk = detect_free_disk_gib(home)
    cli = detect_ollama_cli()
    api = detect_ollama_api_running() if is_darwin else False
    explicit_preferred = preferred_base_model.strip()
    preferred = explicit_preferred or default_base_ollama_model_for_ram(ram)
    model_installed = detect_ollama_model_installed(preferred) if is_darwin else False
    return MacHardwareFacts(
        is_darwin=is_darwin,
        cpu_arch=arch,
        macos_product_version=version,
        macos_major=major,
        ram_gib=ram,
        free_disk_gib=disk,
        ollama_cli_installed=cli,
        ollama_api_running=api,
        preferred_base_model=preferred,
        ollama_model_installed=model_installed,
    )


def run_preflight(
    facts: MacHardwareFacts | None = None,
    *,
    preferred_base_model: str = "",
) -> PreflightResult:
    if facts is None:
        facts = gather_local_facts(preferred_base_model=preferred_base_model)
    return evaluate_preflight(facts)


def run_preflight_cli(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    preferred = ""
    for idx, arg in enumerate(args):
        if arg == "--base-model" and idx + 1 < len(args):
            preferred = args[idx + 1]
    report = run_preflight(preferred_base_model=preferred)
    json.dump(report.to_dict(), sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0 if report.can_proceed else 1


def main() -> int:
    return run_preflight_cli()


if __name__ == "__main__":
    raise SystemExit(main())