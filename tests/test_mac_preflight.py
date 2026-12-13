"""Unit tests for Mac preflight (mocked hardware facts)."""

from __future__ import annotations

from pathlib import Path

from hearth_daemon.mac_preflight import (
    MacHardwareFacts,
    evaluate_preflight,
    gather_local_facts,
    run_preflight,
)


def _facts(**kwargs: object) -> MacHardwareFacts:
    defaults = dict(
        is_darwin=True,
        cpu_arch="arm64",
        macos_product_version="15.1",
        macos_major=15,
        ram_gib=48,
        free_disk_gib=200.0,
        ollama_cli_installed=True,
        ollama_api_running=True,
    )
    defaults.update(kwargs)
    return MacHardwareFacts(**defaults)  # type: ignore[arg-type]


def test_ready_apple_silicon_high_ram():
    report = evaluate_preflight(_facts())
    assert report.outcome == "ready"
    assert report.can_proceed
    assert report.chosen_model == "gpt-oss:20b"
    assert report.download_gib == 13.0
    assert "ready for Hearth" in report.headline
    assert "brew" not in report.message.lower()
    assert "terminal" not in report.message.lower()
    assert "We will download" in report.message


def test_ready_when_model_already_installed():
    report = evaluate_preflight(
        _facts(ollama_model_installed=True, preferred_base_model="gpt-oss:20b")
    )
    assert report.can_proceed
    assert "already on this Mac" in report.message
    assert "We will download" not in report.message


def test_ready_smaller_model_low_ram():
    report = evaluate_preflight(_facts(ram_gib=8, free_disk_gib=20.0, ollama_api_running=False))
    assert report.outcome == "ready_smaller_model"
    assert report.can_proceed
    assert report.chosen_model == "llama3.2:1b"
    assert "smaller model" in report.headline.lower()


def test_cannot_run_intel():
    report = evaluate_preflight(
        _facts(cpu_arch="x86_64", ram_gib=32, ollama_cli_installed=True)
    )
    assert report.outcome == "cannot_run"
    assert not report.can_proceed
    assert report.fix_hint
    assert "Intel" in report.message or "intel" in report.message.lower()


def test_cannot_run_tiny_disk():
    report = evaluate_preflight(_facts(free_disk_gib=0.5))
    assert report.outcome == "cannot_run"
    assert not report.can_proceed
    assert "storage" in report.headline.lower() or "storage" in report.message.lower()
    assert report.fix_hint


def test_macos_old_recommended_still_ready():
    report = evaluate_preflight(_facts(macos_product_version="13.6", macos_major=13))
    assert report.can_proceed
    assert "macOS 14" in report.message


def test_cli_json_shape():
    report = run_preflight(_facts())
    data = report.to_dict()
    assert data["outcome"] == "ready"
    assert "facts" in data
    assert data["facts"]["cpu_arch"] == "arm64"


def test_vendored_install_preflight_matches_src():
    root = Path(__file__).resolve().parents[1]
    src = (root / "src/hearth_daemon/mac_preflight.py").read_text(encoding="utf-8")
    vendored = (
        root / "scripts/lib/hearth-daemon-preflight/hearth_daemon/mac_preflight.py"
    ).read_text(encoding="utf-8")
    assert src == vendored


def test_gather_local_facts_on_linux_ci():
    facts = gather_local_facts()
    if not facts.is_darwin:
        report = evaluate_preflight(facts)
        assert report.outcome == "cannot_run"

def test_hea46_16gb_gets_llama_as_smaller_model():
    report = evaluate_preflight(_facts(ram_gib=16))
    assert report.outcome == "ready_smaller_model"
    assert report.chosen_model == "llama3.2"
    assert report.download_gib == 2.0


def test_hea46_24gb_gets_gpt_oss():
    report = evaluate_preflight(_facts(ram_gib=24))
    assert report.outcome == "ready"
    assert report.chosen_model == "gpt-oss:20b"


def test_hea46_low_disk_falls_back_to_llama():
    report = evaluate_preflight(_facts(ram_gib=48, free_disk_gib=10.0))
    assert report.chosen_model == "llama3.2"
    assert report.outcome == "ready_smaller_model"


def test_hea46_preferred_model_follows_ram(monkeypatch):
    import hearth_daemon.mac_preflight as mp

    seen: list[str] = []
    monkeypatch.setattr(mp, "detect_ollama_model_installed", lambda name: seen.append(name) or False)
    monkeypatch.setattr(mp, "detect_ollama_api_running", lambda timeout=2.0: True)
    for ram, expected in ((48, "gpt-oss:20b"), (16, "llama3.2")):
        monkeypatch.setattr(mp, "detect_ram_gib", lambda ram=ram: ram)
        facts = mp.gather_local_facts()
        assert facts.preferred_base_model == expected
    assert mp.gather_local_facts(preferred_base_model="llama3.2").preferred_base_model == "llama3.2"
