"""Latency percentiles and memory sampling for eval runs."""

from __future__ import annotations

import statistics
from dataclasses import dataclass


@dataclass
class RunMetrics:
    peak_memory_mb: float
    latencies_s: list[float]

    @property
    def p50_latency_s(self) -> float:
        return _percentile(self.latencies_s, 50)

    @property
    def p95_latency_s(self) -> float:
        return _percentile(self.latencies_s, 95)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(ordered) - 1)
    if f == c:
        return ordered[f]
    return ordered[f] + (ordered[c] - ordered[f]) * (k - f)


def peak_rss_mb() -> float:
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF)
        # Linux: ru_maxrss in kilobytes; macOS: bytes
        rss = usage.ru_maxrss
        if rss > 10_000_000:
            return rss / (1024 * 1024)
        return rss / 1024.0
    except Exception:
        return 0.0