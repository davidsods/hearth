"""Latency probe module smoke (no Ollama)."""

from __future__ import annotations

from hearth_daemon.eval.latency import _format_table, _outliers, ScenarioMetrics
from hearth_daemon.eval.metrics import _percentile


def test_outliers_listed() -> None:
    latencies = [1.0, 1.1, 1.0, 1.0, 9.0]
    outs = _outliers(latencies)
    assert 9.0 in outs


def test_percentile_interpolates() -> None:
    values = [1.0, 2.0, 3.0, 4.0, 10.0]
    assert _percentile(values, 50) == 3.0


def test_format_table_markdown() -> None:
    from hearth_daemon.config import Settings

    settings = Settings()
    scenarios = [
        ScenarioMetrics(
            name="latency-chat_cold",
            repeat=1,
            turn_p50_s=1.0,
            turn_p95_s=1.0,
            latencies_s=[1.0],
            outliers_s=[],
        )
    ]
    text = _format_table(scenarios, settings=settings)
    assert "latency-chat_cold" in text
    assert "30m" in text