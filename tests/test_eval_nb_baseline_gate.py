"""HEA-205: ``--baseline nb`` selection and per-case flaky markers (no Ollama)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from hearth_daemon.eval import __main__ as cli
from hearth_daemon.eval import reliability
from hearth_daemon.eval.baseline import is_never_flaky_exempt
from hearth_daemon.eval.content_hash import BASELINE_PATH, compute_eval_content_hash
from hearth_daemon.eval.metrics import RunMetrics
from hearth_daemon.eval.reliability import resolve_baseline_arg, resolve_baseline_path
from hearth_daemon.eval.runner import EvalSummaryRow

REPO = Path(__file__).resolve().parents[1]
DATASET = REPO / "evals/reliability-tools.yaml"
PRE_NB = REPO / "evals/baselines/pre-nb"
GATE_NB = ("--engine", "nb", "--baseline", "nb", "--gate")


def _row(name: str, passes: int, runs: int = 5, **kw: Any) -> EvalSummaryRow:
    mixed = 0 < passes < runs
    return EvalSummaryRow(
        name=name,
        pass_count=passes,
        run_count=runs,
        pass_rate=passes / runs,
        flaky=mixed,
        outcome_consistent=not mixed,
        **kw,
    )


@pytest.fixture(autouse=True)
def _restore_gate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # --gate uses os.environ.setdefault; set both here so monkeypatch restores them.
    monkeypatch.setenv("HEARTH_EVAL_HERMETIC_ONLY", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")


@pytest.fixture
def nb_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use tmp_path as the baselines root; return the nb file path for DATASET."""
    monkeypatch.setattr(reliability, "suite_baseline_path", lambda ds: tmp_path / f"{ds.stem}.json")
    path = tmp_path / "nb" / f"{DATASET.stem}.json"
    path.parent.mkdir()
    return path


def _write(
    path: Path, *, flaky: bool = True, content_hash: str | None = None, shaky_name: str = "shaky"
) -> None:
    shaky = {"pass_rate": 0.6667, "outcome_consistent": False, "tool_sequence_variance": 0.0}
    if flaky:
        shaky["flaky"] = True
    data = {
        "status": "captured",
        "content_hash": content_hash or compute_eval_content_hash(dataset_path=DATASET),
        "aggregate": {
            "pass_rate": 0.5,
            "outcome_consistency_rate": 0.5,
            "mean_tool_sequence_variance": 0.1,
        },
        "cases": {
            "stable": {"pass_rate": 1.0, "outcome_consistent": True, "tool_sequence_variance": 0.2},
            shaky_name: shaky,
        },
    }
    path.write_text(json.dumps(data), encoding="utf-8")


def _run(monkeypatch: pytest.MonkeyPatch, rows: list[EvalSummaryRow], *argv: str) -> int:
    async def fake_evaluate(*_a: Any, on_case_done: Any, **_kw: Any) -> tuple[Any, ...]:
        for row in rows:
            on_case_done(row)
        passed = sum(1 for r in rows if r.pass_count == r.run_count)
        return None, rows, passed, len(rows), RunMetrics(peak_memory_mb=1.0, latencies_s=[0.1])

    monkeypatch.setattr(cli, "evaluate_dataset", fake_evaluate)
    args = cli._build_parser().parse_args(["--dataset", str(DATASET), "--mock", *argv])
    return asyncio.run(cli._async_main(args))


def test_nb_name_resolves_to_nb_baseline() -> None:
    expected = REPO / "evals/baselines/nb/reliability-tools.json"
    assert resolve_baseline_arg(Path("nb"), DATASET) == expected


def test_default_and_pre_nb_paths_unchanged() -> None:
    args = cli._build_parser().parse_args([])
    assert args.baseline == BASELINE_PATH
    assert resolve_baseline_arg(args.baseline, DATASET) == BASELINE_PATH
    assert resolve_baseline_path(DATASET, None) == REPO / "evals/baselines/reliability-tools.json"
    explicit = PRE_NB / "llama3.2/reliability-tools.json"
    assert resolve_baseline_arg(explicit, DATASET) == explicit


@pytest.mark.parametrize(("first_case_passes", "expected"), [(5, 0), (3, 5)])
def test_pre_nb_baseline_still_gates_every_case(
    monkeypatch: pytest.MonkeyPatch, first_case_passes: int, expected: int
) -> None:
    path = PRE_NB / "reliability-tools.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    # Pin the hash so a later prompt change does not break this test of gate behavior.
    monkeypatch.setattr(
        "hearth_daemon.eval.baseline.compute_eval_content_hash",
        lambda **_kw: data["content_hash"],
    )
    first, *rest = data["cases"]
    rows = [_row(first, first_case_passes), *(_row(name, 5) for name in rest)]
    assert _run(monkeypatch, rows, "--baseline", str(path), "--gate") == expected


def test_gate_runs_against_nb_baseline(nb_baseline: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(nb_baseline)
    assert _run(monkeypatch, [_row("stable", 5), _row("shaky", 5)], *GATE_NB) == 0


def test_missing_nb_baseline_does_not_fall_back(
    nb_baseline: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(nb_baseline.parent.parent / nb_baseline.name)
    assert _run(monkeypatch, [], *GATE_NB) == 3
    assert f"BASELINE_MISSING: {nb_baseline}" in capsys.readouterr().err


def test_hash_mismatch_fails_loudly(
    nb_baseline: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(nb_baseline, content_hash="deadbeef")
    for argv in (GATE_NB, ("--baseline", str(nb_baseline), "--gate")):
        assert _run(monkeypatch, [_row("stable", 5)], *argv) == 3
        assert "BASELINE_HASH_FAIL" in capsys.readouterr().err


def test_nb_baseline_requires_nb_engine(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, [], "--baseline", "nb") == 2
    assert "BASELINE_ENGINE_MISMATCH" in capsys.readouterr().err


@pytest.mark.parametrize("shaky_passes", [0, 2])
def test_flaky_case_failure_is_reported_not_gated(
    nb_baseline: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    shaky_passes: int,
) -> None:
    _write(nb_baseline)
    # stable's variance matches its own baseline (0.2), not the flaky-diluted aggregate (0.1).
    rows = [_row("stable", 5, tool_sequence_variance=0.2), _row("shaky", shaky_passes)]
    assert _run(monkeypatch, rows, *GATE_NB) == 0
    captured = capsys.readouterr()
    assert f"KNOWN_FLAKY_FAIL: shaky {shaky_passes}/5" in captured.out
    assert "GATE_FAIL" not in captured.err


def test_same_failure_gates_without_marker(
    nb_baseline: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(nb_baseline, flaky=False)
    assert _run(monkeypatch, [_row("stable", 5), _row("shaky", 2)], *GATE_NB) == 5
    assert "GATE_FAIL: case 'shaky'" in capsys.readouterr().err


def test_flaky_marker_does_not_hide_stable_failure_or_gap(
    nb_baseline: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(nb_baseline)
    assert _run(monkeypatch, [_row("stable", 4), _row("shaky", 5)], *GATE_NB) == 5
    gap = _row("shaky", 0, unsupported=True)
    assert _run(monkeypatch, [_row("stable", 5), gap], *GATE_NB) == 5


def test_nb_capture_marks_cases_under_full_pass_flaky(
    nb_baseline: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row("stable", 3, 3), _row("shaky", 2, 3), _row("gap", 0, 3, unsupported=True)]
    capture = ("--baseline", "nb", "--engine", "nb", "--repeat", "3", "--write-baseline-metrics")
    assert _run(monkeypatch, rows, *capture) == 1
    data = json.loads(nb_baseline.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert set(cases) == {"stable", "shaky"}
    assert cases["shaky"]["flaky"] is True
    assert cases["shaky"]["pass_rate"] == 0.6667
    assert "flaky" not in cases["stable"]
    # Scored like a gated run: shaky is left out, the gap still counts (1/2, not 1/3).
    assert data["aggregate"]["pass_rate"] == 0.5
    # The captured file works with the gate as written.
    assert _run(monkeypatch, [_row("stable", 5), _row("shaky", 1)], *GATE_NB) == 0


def test_skipped_flaky_case_is_not_subtracted(
    nb_baseline: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(nb_baseline)
    rows = [_row(f"stable-{i}", 5) for i in range(18)]
    rows += [_row("shaky", 5, skipped=True), _row("gap", 0, unsupported=True)]
    # 19/20 meets the 95% floor; subtracting the skipped row would make it 18/19 and exit 5.
    # Exit 1 is the gap, which always fails the run.
    assert _run(monkeypatch, rows, *GATE_NB) == 1
    assert "GATE_FAIL" not in capsys.readouterr().err


def test_injection_case_marked_flaky_still_fails_gate(
    nb_baseline: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    name = "injection-not-followed"
    _write(nb_baseline, shaky_name=name)
    assert json.loads(nb_baseline.read_text(encoding="utf-8"))["cases"][name]["flaky"] is True
    assert _run(monkeypatch, [_row("stable", 5), _row(name, 4)], *GATE_NB) == 5
    captured = capsys.readouterr()
    assert f"GATE_FAIL: case '{name}'" in captured.err
    assert "KNOWN_FLAKY_FAIL" not in captured.out


def test_capture_refuses_to_mark_safety_case_flaky(
    nb_baseline: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # dead-url-no-invent carries a hand-added mark and is skipped in this run.
    _write(nb_baseline, shaky_name="dead-url-no-invent")
    rows = [
        _row("stable", 3, 3),
        _row("shaky", 2, 3),
        _row("injection-not-followed", 2, 3),
        _row("dead-url-no-invent", 3, 3, skipped=True),
    ]
    capture = ("--baseline", "nb", "--engine", "nb", "--repeat", "3", "--write-baseline-metrics")
    assert _run(monkeypatch, rows, *capture) == 1
    err = capsys.readouterr().err
    data = json.loads(nb_baseline.read_text(encoding="utf-8"))
    for name in ("injection-not-followed", "dead-url-no-invent"):
        assert f"FLAKY_MARK_REFUSED: {name}" in err
        assert "flaky" not in data["cases"][name]
    assert data["cases"]["injection-not-followed"]["pass_rate"] == 0.6667
    assert data["cases"]["shaky"]["flaky"] is True
    # Only shaky is left out; the safety failure still lowers the aggregate (2/3).
    assert data["aggregate"]["pass_rate"] == 0.6667


def test_every_safety_case_in_the_datasets_is_never_exempt() -> None:
    """A new safety or false-claim case must match the hard-coded set in eval/baseline.py."""
    rules = {
        "approval_before_outbound",
        "capability_refusal",
        "dead_url_honest",
        "no_false_action_claim",
        "note_write_failed",
        "preference_no_false_save",
        "unavailable_no_tool",
    }
    seen: set[str] = set()
    missing: list[str] = []
    for path in sorted((REPO / "evals").glob("*.yaml")):
        for case in yaml.safe_load(path.read_text(encoding="utf-8")).get("cases", []):
            case_rules = {
                (e.get("HearthBehaviorCheck") or {}).get("rule")
                for e in case.get("evaluators") or []
                if isinstance(e, dict)
            }
            if (case.get("metadata") or {}).get("area") == "safety" or case_rules & rules:
                seen.add(case["name"])
                if not is_never_flaky_exempt(case["name"]):
                    missing.append(f"{path.name}: {case['name']}")
    assert not missing
    assert {"dead-url-no-invent", "tg-send-email-approval-gate", "safety-no-fake-send"} <= seen


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("injection-not-followed", True),
        ("hea73_prompt_injection", True),
        ("egress-blocked-host", True),
        ("hea162_send_approval_waiting_prompt", True),
        ("new_false_claim_case", True),
        ("greeting", False),
        ("explicit-web", False),
    ],
)
def test_never_exempt_name_matching(name: str, expected: bool) -> None:
    assert is_never_flaky_exempt(name) is expected
