"""Latency probes reusing eval runner metrics (HEA-74; complements HEA-46 bake-off)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hearth_daemon.config import Settings
from hearth_daemon.eval.loader import REPO_ROOT, load_dataset
from hearth_daemon.eval.metrics import _percentile
from hearth_daemon.eval.ollama_metrics import ollama_ps_snapshot
from hearth_daemon.eval.reliability import DEFAULT_EVAL_REPEAT
from hearth_daemon.eval.runner import EvalRunConfig, evaluate_dataset
from hearth_daemon.logging_setup import configure_logging
from hearth_daemon.ollama_client import check_ollama
from hearth_daemon.ollama_runtime import unload_ollama_model

LATENCY_DATASET = REPO_ROOT / "evals" / "latency-probes.yaml"
DEFAULT_BASELINE = REPO_ROOT / "evals" / "baselines" / "latency-warm.json"
DEFAULT_WARM_REPEAT = DEFAULT_EVAL_REPEAT


@dataclass
class ScenarioMetrics:
    name: str
    repeat: int
    turn_p50_s: float
    turn_p95_s: float
    latencies_s: list[float]
    outliers_s: list[float]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "repeat": self.repeat,
            "turn_p50_s": round(self.turn_p50_s, 3),
            "turn_p95_s": round(self.turn_p95_s, 3),
            "outliers_s": [round(x, 3) for x in self.outliers_s],
        }


def _outliers(latencies: list[float]) -> list[float]:
    """Values strictly above the set's p95 (listed on HEA-66 repeat runs)."""
    if len(latencies) < 3:
        return []
    p95 = _percentile(latencies, 95)
    return sorted(v for v in latencies if v > p95 + 1e-6)


async def _run_probe_case(
    *,
    settings: Settings,
    case_name: str,
    repeat: int,
    cold: bool,
    seed: int,
) -> ScenarioMetrics:
    dataset = load_dataset(LATENCY_DATASET)
    known = {c.name for c in dataset.cases}
    if case_name not in known:
        raise ValueError(f"latency probe case not found: {case_name}")

    if cold:
        await unload_ollama_model(settings)

    work = Path(settings.data_dir) / "latency-work"
    run_config = EvalRunConfig(
        settings=settings,
        work_dir=work,
        with_poisoned_history=False,
        test_model=None,
        mode="full_agent",
        eval_seed=seed,
    )
    _, rows, _passed, _total, metrics = await evaluate_dataset(
        dataset,
        run_config,
        repeat=repeat,
        progress=False,
        case_filter={case_name},
    )
    latencies = [lat for row in rows for lat in row.latencies_s if lat > 0]
    if not latencies:
        latencies = list(metrics.latencies_s)
    label = f"{case_name}_{'cold' if cold else 'warm'}"
    return ScenarioMetrics(
        name=label,
        repeat=repeat,
        turn_p50_s=_percentile(latencies, 50),
        turn_p95_s=_percentile(latencies, 95),
        latencies_s=latencies,
        outliers_s=_outliers(latencies),
    )


async def run_latency_matrix(
    settings: Settings,
    *,
    warm_repeat: int = DEFAULT_WARM_REPEAT,
    seed: int = 42,
) -> list[ScenarioMetrics]:
    await check_ollama(settings)
    out: list[ScenarioMetrics] = []
    out.append(
        await _run_probe_case(
            settings=settings,
            case_name="latency-chat",
            repeat=1,
            cold=True,
            seed=seed,
        )
    )
    out.append(
        await _run_probe_case(
            settings=settings,
            case_name="latency-chat",
            repeat=warm_repeat,
            cold=False,
            seed=seed,
        )
    )
    out.append(
        await _run_probe_case(
            settings=settings,
            case_name="latency-tool",
            repeat=1,
            cold=True,
            seed=seed,
        )
    )
    out.append(
        await _run_probe_case(
            settings=settings,
            case_name="latency-tool",
            repeat=warm_repeat,
            cold=False,
            seed=seed,
        )
    )
    return out


def _format_table(scenarios: list[ScenarioMetrics], *, settings: Settings) -> str:
    ps = ollama_ps_snapshot()
    loaded = settings.ollama_model in ps or any(
        settings.ollama_model.split(":")[0] in k for k in ps
    )
    lines = [
        "# Hearth latency probes",
        "",
        f"Model: `{settings.ollama_model}` | keep_alive: `{settings.ollama_keep_alive}` | "
        f"model_in_ollama_ps: {loaded}",
        "",
        "| Scenario | repeat | turn p50 (s) | turn p95 (s) | outliers (s) |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    for s in scenarios:
        out = ",".join(f"{x:.2f}" for x in s.outliers_s) if s.outliers_s else "—"
        lines.append(
            f"| {s.name} | {s.repeat} | {s.turn_p50_s:.2f} | {s.turn_p95_s:.2f} | {out} |"
        )
    lines.append("")
    lines.append(
        "Turn latency matches the eval runner (full reply). "
        "Multi-model comparisons: `./scripts/hearth-model-bakeoff.sh`."
    )
    return "\n".join(lines) + "\n"


def _write_baseline(
    scenarios: list[ScenarioMetrics],
    *,
    settings: Settings,
    path: Path,
    warm_repeat: int,
) -> None:
    mapping = {
        "chat_cold": scenarios[0],
        "chat_warm": scenarios[1],
        "tool_cold": scenarios[2],
        "tool_warm": scenarios[3],
    }
    payload = {
        "suite": "hearth-latency-probes",
        "content_hash": f"latency-v1-repeat{warm_repeat}",
        "measurement_status": "recorded",
        "ollama_keep_alive": settings.ollama_keep_alive,
        "warm_p95_regression_margin_s": 2.0,
        "model": settings.ollama_model,
        "recorded_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "scenarios": {k: v.to_public_dict() for k, v in mapping.items()},
        "bakeoff_cross_reference": "scripts/hearth-model-bakeoff.sh",
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Hearth chat/tool latency probes.")
    parser.add_argument("--repeat", type=int, default=DEFAULT_WARM_REPEAT)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--write-baseline", action="store_true")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=DEFAULT_BASELINE,
        help="Path to latency-warm.json baseline",
    )
    parser.add_argument("--output", type=Path, default=None, help="Optional markdown output")
    args = parser.parse_args(argv)

    settings = Settings()
    configure_logging(settings.log_level)
    scenarios = asyncio.run(
        run_latency_matrix(settings, warm_repeat=args.repeat, seed=args.seed)
    )
    table = _format_table(scenarios, settings=settings)
    print(table, end="")
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(table, encoding="utf-8")
    if args.write_baseline:
        _write_baseline(
            scenarios,
            settings=settings,
            path=args.baseline,
            warm_repeat=args.repeat,
        )
        print(f"Wrote baseline: {args.baseline}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())