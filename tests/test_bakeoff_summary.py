"""Bake-off comparison logic (no Ollama)."""

from __future__ import annotations

from hearth_daemon.eval.bakeoff import (
    ModelBakeoffResult,
    SuiteResult,
    format_markdown_summary,
    model_clearly_beats_baseline,
)
from hearth_daemon.eval.ollama_metrics import parse_ollama_size_to_mb


def _suite(name: str, rate: float) -> SuiteResult:
    return SuiteResult(
        name=name,  # type: ignore[arg-type]
        dataset="x.yaml",
        ollama_model="llama3.2",
        passed=int(rate * 10),
        total=10,
        pass_rate=rate,
        p50_latency_s=1.0,
        p95_latency_s=2.0,
        peak_memory_mb=100.0,
        ollama_ps_peak_mb=500.0,
    )


def test_clearly_beats_requires_tool_margin() -> None:
    baseline = ModelBakeoffResult(
        model="llama3.2",
        suites={
            "default": _suite("default", 0.8),
            "poisoned_history": _suite("poisoned_history", 0.7),
            "tool_call_accuracy": _suite("tool_call_accuracy", 0.6),
        },
    )

    ok_same_tool = ModelBakeoffResult(
        model="mistral",
        suites={
            "default": _suite("default", 0.85),
            "poisoned_history": _suite("poisoned_history", 0.75),
            "tool_call_accuracy": _suite("tool_call_accuracy", 0.62),
        },
    )

    beats, reasons = model_clearly_beats_baseline(ok_same_tool, baseline)
    assert not beats
    assert any("margin" in r for r in reasons)

    low_consistency = ModelBakeoffResult(
        model="small",
        suites={
            "default": _suite("default", 0.9),
            "poisoned_history": _suite("poisoned_history", 0.8),
            "tool_call_accuracy": _suite("tool_call_accuracy", 0.7),
        },
    )
    low_consistency.suites["default"].outcome_consistency_rate = 0.5
    beats_lc, reasons_lc = model_clearly_beats_baseline(low_consistency, baseline)
    assert not beats_lc
    assert any("consistency" in r for r in reasons_lc)

    winner = ModelBakeoffResult(
        model="qwen",
        suites={
            "default": _suite("default", 0.85),
            "poisoned_history": _suite("poisoned_history", 0.75),
            "tool_call_accuracy": _suite("tool_call_accuracy", 0.70),
        },
    )

    beats2, _ = model_clearly_beats_baseline(winner, baseline)
    assert beats2


def test_markdown_summary_includes_models() -> None:
    res = ModelBakeoffResult(
        model="llama3.2",
        suites={
            "default": _suite("default", 0.9),
            "poisoned_history": _suite("poisoned_history", 0.8),
            "tool_call_accuracy": _suite("tool_call_accuracy", 0.7),
        },
    )
    md = format_markdown_summary([res], baseline_model="llama3.2", winners={"llama3.2": (False, [])})
    assert "llama3.2" in md
    assert "Tool accuracy" in md


def test_parse_ollama_size() -> None:
    assert parse_ollama_size_to_mb("4.1 GB") == 4.1 * 1024
    assert parse_ollama_size_to_mb("512 MB") == 512.0