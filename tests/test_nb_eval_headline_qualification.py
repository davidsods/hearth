"""HEA-215 headline qualification export (hermetic; no live model)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from hearth_daemon.eval.runner import EvalSummaryRow
from pydantic_evals.reporting import EvaluationReport, ReportCase, ReportCaseFailure

ROOT = Path(__file__).resolve().parents[1]
EVERYDAY = ROOT / "evals/reliability-everyday.yaml"


@pytest.fixture
def qualification(monkeypatch: pytest.MonkeyPatch):
    """Load this worktree's package even if pytest already imported an installed copy."""
    def is_dev_module(name: str) -> bool:
        return name == "hearth_nb_dev" or name.startswith("hearth_nb_dev.")

    monkeypatch.syspath_prepend(str(ROOT / "hearth-nb-dev" / "src"))
    for name in list(sys.modules):
        if is_dev_module(name):
            monkeypatch.delitem(sys.modules, name)
    try:
        from hearth_nb_dev.eval import headline_qualification

        yield headline_qualification
    finally:
        for name in list(sys.modules):
            if is_dev_module(name):
                del sys.modules[name]


def test_pop_headline_export_path_removes_flag(qualification) -> None:
    from hearth_nb_dev.eval.__main__ import _pop_headline_export_path

    argv = [
        "--engine",
        "nb",
        "--headline-qualification-export",
        "/tmp/out.json",
        "--dataset",
        "evals/x.yaml",
    ]
    stripped, path = _pop_headline_export_path(argv)
    assert path == Path("/tmp/out.json")
    assert "--headline-qualification-export" not in stripped


def test_timezone_stimulus_digests_match_roster(qualification) -> None:
    from tests.test_hea215_candidates import ROSTER, describe

    rows = {
        (row["suite"], row["case"]): row["stimulus"]
        for row in __import__("csv").DictReader(ROSTER.open(encoding="utf-8"))
    }
    raw = yaml.safe_load(EVERYDAY.read_text(encoding="utf-8"))
    for name in qualification.PILOT_TIMEZONE_CASES:
        spec = next(c for c in raw["cases"] if c["name"] == name)
        meta = spec.get("metadata") or {}
        digest = qualification.stimulus_digest(channel="local", metadata=meta, inputs=spec["inputs"])
        key = ("evals/reliability-everyday.yaml", name)
        assert digest == rows[key], name
        assert describe(key[0], name)["provider"] == "deterministic"


def test_build_export_marks_skipped_unsupported_incomplete(qualification) -> None:
    report = EvaluationReport(name="stub", cases=[], failures=[])
    rows = [
        EvalSummaryRow("skipped-a", skipped=True, pass_count=5, run_count=5),
        EvalSummaryRow("gap-b", unsupported=True, pass_count=0, run_count=5),
        EvalSummaryRow("part-c", pass_count=3, run_count=3),
    ]
    doc = qualification.build_headline_qualification_document(
        suite_path=EVERYDAY,
        repo_root=ROOT,
        report=report,
        rows=rows,
        repeat=qualification.QUALIFICATION_REPEAT,
        seed=42,
        model="qwen4:35b-a3b",
        ollama_num_ctx=32768,
        mock=True,
        case_names=["skipped-a", "gap-b", "part-c", "missing-d", "not-run-e"],
        raw_suite={"cases": []},
        case_specs={"not-run-e": {}},
    )
    by_name = {entry["case"]: entry for entry in doc["cases"]}
    assert by_name["skipped-a"]["disposition"] == "skipped"
    assert all(a["outcome"] == "skipped" for a in by_name["skipped-a"]["attempts"])
    assert by_name["gap-b"]["disposition"] == "unsupported"
    assert by_name["part-c"]["disposition"] == "incomplete"
    assert by_name["missing-d"]["disposition"] == "missing"
    assert by_name["not-run-e"]["disposition"] == "incomplete"
    assert by_name["skipped-a"]["run_count"] == 0
    assert doc["schema"].startswith("hea-215")
    assert doc["ticket"] == "HEA-215"
    assert all(c["qualification"] == "unscored" for c in doc["cases"])


def test_feature_case_export_document_matches_yaml(tmp_path: Path, qualification) -> None:
    dataset = ROOT / "evals/features/hea215-headline-qualification.yaml"
    raw = yaml.safe_load(dataset.read_text(encoding="utf-8"))
    spec = raw["cases"][0]
    report = EvaluationReport(name=raw["name"], cases=[], failures=[])
    rows = [
        EvalSummaryRow(
            spec["name"],
            area=str((spec.get("metadata") or {}).get("area") or ""),
            pass_count=qualification.QUALIFICATION_REPEAT,
            run_count=qualification.QUALIFICATION_REPEAT,
            pass_rate=1.0,
        )
    ]
    out = tmp_path / "qual.json"
    document = qualification.build_headline_qualification_document(
        suite_path=dataset,
        repo_root=ROOT,
        report=report,
        rows=rows,
        repeat=qualification.QUALIFICATION_REPEAT,
        seed=42,
        model="qwen4:35b-a3b",
        ollama_num_ctx=32768,
        mock=True,
        case_names=[spec["name"]],
        raw_suite=raw,
        case_specs={spec["name"]: spec},
    )
    qualification.write_headline_qualification_export(out, document)
    payload = json.loads(out.read_text(encoding="utf-8"))
    case = payload["cases"][0]
    assert case["case"] == "hea215-export-smoke"
    assert case["planned_provider"] == "recorded"
    assert case["disposition"] == "incomplete"
    assert len(case["attempts"]) == qualification.QUALIFICATION_REPEAT


def test_attempts_preserve_original_slots(qualification) -> None:
    name = "hea79-dst-gap"
    run = ReportCase(
        name=f"{name} [3/5]",
        source_case_name=name,
        inputs={},
        metadata={},
        expected_output=None,
        output={"tools_invoked": ["everyday"], "trace_id": "local-trace"},
        metrics={},
        attributes={},
        scores={},
        labels={},
        assertions={},
        task_duration=0.1,
        total_duration=0.1,
    )
    failure = ReportCaseFailure(
        name=f"{name} [2/5]",
        source_case_name=name,
        inputs={},
        metadata={},
        expected_output=None,
        error_message="fixture failed",
        error_stacktrace="",
    )
    report = EvaluationReport(name="stub", cases=[run], failures=[failure])
    attempts = qualification._attempt_records(
        report, case_name=name, repeat=5, disposition="incomplete", mock=False
    )
    assert [attempt["outcome"] for attempt in attempts] == [
        "unobserved", "error", "completed", "unobserved", "unobserved",
    ]
    assert [attempt["passed"] for attempt in attempts] == [None, False, True, None, None]
    assert attempts[1]["error"] == "fixture failed"
    assert attempts[2]["trace_id"] == "local-trace"
    assert attempts[2]["observed_provider"] == "deterministic"
    assert attempts[2]["tools"] == ["everyday"]


def test_headline_export_hook_writes_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualification
) -> None:
    import argparse
    import asyncio

    import hearth_daemon.eval.__main__ as dm
    from hearth_daemon.eval.runner import RunMetrics
    from hearth_nb_dev.eval.__main__ import install_headline_qualification_export

    dataset_path = ROOT / "evals/features/hea215-headline-qualification.yaml"
    export = tmp_path / "hook.json"
    from types import SimpleNamespace

    dataset = SimpleNamespace(
        cases=[SimpleNamespace(name="hea215-export-smoke")],
    )
    config = SimpleNamespace(
        settings=SimpleNamespace(ollama_model="qwen4:35b-a3b", ollama_num_ctx=32768),
    )

    async def fake_evaluate(ds, cfg, *, repeat=1, **kwargs):
        report = EvaluationReport(name="hea215-headline-qualification", cases=[], failures=[])
        rows = [
            EvalSummaryRow(
                "hea215-export-smoke",
                area="memory",
                pass_count=repeat,
                run_count=repeat,
                pass_rate=1.0,
            )
        ]
        metrics = RunMetrics(peak_memory_mb=0.0, latencies_s=[])
        return report, rows, 1, 1, metrics

    async def fake_async_main(args: object) -> int:
        await dm.evaluate_dataset(
            dataset, config, repeat=getattr(args, "repeat", 5), case_filter=None
        )
        return 0

    monkeypatch.setattr(dm, "evaluate_dataset", fake_evaluate)
    monkeypatch.setattr(dm, "_async_main", fake_async_main)

    args = argparse.Namespace(
        check_schema=False,
        seed=42,
        mock=True,
        repeat=qualification.QUALIFICATION_REPEAT,
        cases=None,
        dataset=dataset_path,
        with_history_from_fixture=False,
        v2=False,
    )
    with install_headline_qualification_export(export):
        assert asyncio.run(dm._async_main(args)) == 0
    assert dm._async_main is fake_async_main
    assert dm.evaluate_dataset is fake_evaluate
    payload = json.loads(export.read_text(encoding="utf-8"))
    assert payload["cases"][0]["case"] == "hea215-export-smoke"


def test_unknown_selection_exports_without_changing_eval_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualification
) -> None:
    import asyncio
    from types import SimpleNamespace

    import hearth_daemon.eval.__main__ as dm
    from hearth_nb_dev.eval.__main__ import install_headline_qualification_export

    settings = SimpleNamespace(ollama_model="qwen4:35b-a3b", ollama_num_ctx=32768)
    monkeypatch.setattr(dm, "Settings", lambda **kwargs: settings)
    monkeypatch.setattr(dm, "configure_logging", lambda level: None)
    settings.log_level = "INFO"
    args = dm._build_parser().parse_args([
        "--mock", "--engine", "nb", "--repeat", "5", "--dataset", str(EVERYDAY),
        "--case", "hea79-dst-gap", "--case", "missing-case",
    ])
    export = tmp_path / "missing.json"
    with install_headline_qualification_export(export):
        assert asyncio.run(dm._async_main(args)) == 2

    payload = json.loads(export.read_text(encoding="utf-8"))
    assert payload["model"] == "qwen4:35b-a3b"
    known, missing = payload["cases"]
    assert known["disposition"] == "incomplete"
    assert [attempt["outcome"] for attempt in known["attempts"]] == ["unobserved"] * 5
    assert missing["disposition"] == "missing"
    assert [attempt["outcome"] for attempt in missing["attempts"]] == ["missing"] * 5
