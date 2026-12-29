"""HEA-215 headline qualification export (hermetic; no live model)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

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


def _document(qualification, dataset, selected, report=None, rows=()):
    revision = subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
    ).strip()
    return qualification.build_headline_qualification_document(
        dataset,
        SimpleNamespace(seed=42, mock=True, with_history_from_fixture=False),
        SimpleNamespace(ollama_model="qwen4:35b-a3b", ollama_num_ctx=32768),
        selected,
        report,
        rows,
        {},
        suite_text=dataset.read_text(encoding="utf-8"),
        revision=revision,
    )


def test_timezone_stimulus_digests_match_roster(qualification) -> None:
    import csv

    from tests.test_hea215_candidates import ROSTER, ZONES

    with ROSTER.open(encoding="utf-8") as source:
        roster = {(row["suite"], row["case"]): row for row in csv.DictReader(source)}
    for case in _document(qualification, EVERYDAY, ZONES)["cases"]:
        row = roster[case["suite"], case["case"]]
        assert case["stimulus_digest"] == row["stimulus"]
        assert case["outcome_digest"] == row["outcome"]
        assert case["planned_provider"] == row["provider"] == "deterministic"


def test_build_export_marks_skipped_unsupported_missing_incomplete(qualification) -> None:
    rows = [
        EvalSummaryRow("hea79-dst-gap", skipped=True, pass_count=5, run_count=5),
        EvalSummaryRow("hea79-ambiguous-ist", unsupported=True, run_count=5),
    ]
    selected = ["hea79-dst-gap", "hea79-ambiguous-ist", "hea79-timezone-pt-london", "missing"]
    doc = _document(qualification, EVERYDAY, selected, rows=rows)
    by_name = {case["case"]: case for case in doc["cases"]}
    for name, disposition, outcome in zip(
        selected,
        ("skipped", "unsupported", "incomplete", "missing"),
        ("skipped", "unsupported", "unobserved", "missing"),
        strict=True,
    ):
        case = by_name[name]
        assert case["disposition"] == disposition
        assert [attempt["outcome"] for attempt in case["attempts"]] == [outcome] * 5
        assert case["run_count"] == 0
        assert case["qualification"] == "unscored"
    assert doc["schema"].startswith("hea-215")
    assert doc["ticket"] == "HEA-215"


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
        report, {}, name, "incomplete"
    )
    assert [attempt["outcome"] for attempt in attempts] == [
        "unobserved", "error", "completed", "unobserved", "unobserved",
    ]
    assert [attempt["passed"] for attempt in attempts] == [None, False, True, None, None]
    assert attempts[1]["error"] == "fixture failed"
    assert attempts[2]["trace_id"] == "local-trace"
    assert attempts[2]["observed_provider"] == "deterministic"
    assert attempts[2]["tools"] == ["everyday"]


def test_calendar_export_distinguishes_direct_handler_from_replay(tmp_path: Path) -> None:
    export = tmp_path / "calendar.json"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": os.pathsep.join(
            str(ROOT / path) for path in ("src", "hearth-nb/src", "hearth-nb-dev/src")
        ),
        "HOME": str(tmp_path),
        "HEARTH_DATA_DIR": str(tmp_path / "hearth-data"),
        "HEARTH_EGRESS_LOG": str(tmp_path / "egress.jsonl"),
        "HEARTH_EVAL_HERMETIC_ONLY": "1",
        "HEARTH_NB_EXPLICIT_WEB_SEARCH_ENABLED": "0",
        "HEARTH_WEB_RESEARCH_ENABLED": "0",
    }
    subprocess.run(
        [
            sys.executable, "-m", "hearth_nb_dev.eval", "--mock", "--repeat", "5",
            "--dataset", str(ROOT / "evals/features/hea51-calendar-read.yaml"),
            "--case", "agenda-today", "--case", "busy-during-workshop",
            "--headline-qualification-export", str(export),
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=60,
    )
    cases = {case["case"]: case for case in json.loads(export.read_text(encoding="utf-8"))["cases"]}
    for name, provider, kind in (
        ("agenda-today", "deterministic", "deterministic"),
        ("busy-during-workshop", "recorded", "recorded_replay"),
    ):
        case = cases[name]
        assert case["planned_provider"] == "recorded"
        assert case["run_count"] == 5
        assert [
            (attempt["observed_provider"], attempt["evidence_kind"], attempt["tools"])
            for attempt in case["attempts"]
        ] == [(provider, kind, ["list_calendar_events"])] * 5


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("completion_id", ["chatcmpl-hermetic", "chatcmpl-123"])
def test_ollama_completion_provenance(qualification, monkeypatch, streamed, completion_id):
    import asyncio

    import httpx
    from openai import AsyncOpenAI
    from pydantic_evals import dataset

    from hearth_nb.app import HearthOllamaProvider

    async def run_case(task, case, report_case_name):
        provider = HearthOllamaProvider(
            api_key="fixture", api_base="http://127.0.0.1:11434/v1",
            model="qwen4:35b-a3b", keep_alive="0", num_ctx=32768,
        )

        def respond(request):
            assert json.loads(request.content).get("stream", False) is streamed
            payload = {"id": completion_id, "created": 0, "model": "qwen4:35b-a3b"}
            reply = {"role": "assistant", "content": "Fixture answer"}
            if streamed:
                payload.update(object="chat.completion.chunk", choices=[
                    {"index": 0, "finish_reason": "stop", "delta": reply},
                ])
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                      text=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n")
            payload.update(object="chat.completion", choices=[
                {"index": 0, "finish_reason": "stop", "message": reply},
            ])
            return httpx.Response(200, json=payload)

        async with AsyncOpenAI(
            api_key="fixture", base_url="http://127.0.0.1:11434/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            provider._client = client
            chat = provider.chat_stream if streamed else provider.chat
            response = await chat([{"role": "user", "content": "Test prompt"}])
        assert response.content == "Fixture answer"
        return SimpleNamespace(name=report_case_name)

    monkeypatch.setattr(dataset, "_run_task_and_evaluators", run_case)
    with qualification.observe_headline_attempts() as (_, provenance):
        asyncio.run(dataset._run_task_and_evaluators(None, None, "case [1/5]"))
    attempt = qualification._attempt_records(None, provenance, "case", "incomplete")[0]
    expected = ("recorded", "recorded_replay") if completion_id == "chatcmpl-hermetic" else (
        "ollama", "inference"
    )
    assert (attempt["observed_provider"], attempt["evidence_kind"]) == expected


@pytest.mark.parametrize(("timestamp", "source", "kind"), [
    ("2026-12-29T00:00:00Z", "ollama_native_chat", "inference"),
    ("1970-01-01T00:00:00Z", "recorded_native_chat", "recorded_replay"),
])
def test_native_router_and_deterministic_handler_provenance(
    qualification, monkeypatch, timestamp, source, kind
):
    import asyncio

    import httpx
    from pydantic_evals import dataset

    from hearth_nb.intent_router_ollama import classify_turn_intent_ollama
    from hearth_nb.tracing_hook import TracingHook

    def respond(request):
        assert request.url.path == "/api/chat"
        return httpx.Response(200, json={
            "created_at": timestamp,
            "message": {"content": "{}"},
        })

    async def run_case(task, case, report_case_name):
        settings = SimpleNamespace(
            ollama_base_url="http://127.0.0.1:11434/v1",
            ollama_model="qwen4:35b-a3b",
            ollama_num_ctx=32768,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            await classify_turn_intent_ollama("Convert noon Pacific to London time", settings, client=client)
        hook = TracingHook(None, model_name=settings.ollama_model, num_ctx=32768, registry=None)
        hook.record_deterministic_tool("everyday")
        return SimpleNamespace(name=report_case_name)

    monkeypatch.setattr(dataset, "_run_task_and_evaluators", run_case)
    with qualification.observe_headline_attempts() as (_, provenance):
        asyncio.run(dataset._run_task_and_evaluators(None, None, "case [1/5]"))
    attempt = qualification._attempt_records(None, provenance, "case", "incomplete")[0]
    assert attempt["observed_sources"] == ["deterministic", source]
    assert attempt["observed_provider"] == "mixed"
    assert attempt["evidence_kind"] == kind


def test_export_refuses_existing_file(tmp_path: Path, qualification) -> None:
    out = tmp_path / "out.json"
    qualification.write_headline_qualification_export(out, {"original": True})
    with pytest.raises(FileExistsError):
        qualification.write_headline_qualification_export(out, {"replacement": True})
    assert json.loads(out.read_text(encoding="utf-8")) == {"original": True}


@pytest.mark.parametrize("baseline_kind", [
    None, "explicit", "gate_default", "nb", "absent_explicit", "absent_gate", "absent_nb",
])
def test_headline_export_hook_writes_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualification, baseline_kind, capsys,
) -> None:
    import argparse
    import asyncio

    import hearth_daemon.eval.__main__ as dm
    from hearth_daemon.eval.runner import RunMetrics
    from hearth_nb_dev.eval.headline_qualification import install_headline_qualification_export

    dataset_path = ROOT / "evals/features/hea215-headline-qualification.yaml"
    export = tmp_path / "hook.json"
    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"baseline": true}', encoding="utf-8")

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
        dm.Settings()
        await dm.evaluate_dataset(
            dataset, config, repeat=getattr(args, "repeat", 5), case_filter=None
        )
        return 0

    monkeypatch.setattr(dm, "Settings", lambda: config.settings)
    monkeypatch.setattr(dm, "evaluate_dataset", fake_evaluate)
    monkeypatch.setattr(dm, "_async_main", fake_async_main)

    baseline_arg = dm.BASELINE_PATH
    if baseline_kind == "explicit":
        baseline_arg = baseline
        export.symlink_to(baseline)
    elif baseline_kind in {"gate_default", "nb"}:
        export.hardlink_to(baseline)
        if baseline_kind == "gate_default":
            monkeypatch.setattr(dm, "resolve_baseline_path", lambda dataset, override: baseline)
        else:
            baseline_arg = Path("nb")
            monkeypatch.setattr(dm, "resolve_baseline_arg", lambda value, dataset: baseline)
    elif baseline_kind and baseline_kind.startswith("absent_"):
        if baseline_kind == "absent_explicit":
            alias = tmp_path / "baseline-dir"
            alias.symlink_to(tmp_path, target_is_directory=True)
            baseline_arg = alias / export.name
        elif baseline_kind == "absent_gate":
            monkeypatch.setattr(dm, "resolve_baseline_path", lambda dataset, override: export)
        else:
            baseline_arg = Path("nb")
            monkeypatch.setattr(dm, "resolve_baseline_arg", lambda value, dataset: export)
    args = argparse.Namespace(
        check_schema=False,
        seed=42,
        mock=True,
        repeat=qualification.QUALIFICATION_REPEAT,
        cases=None,
        dataset=dataset_path,
        with_history_from_fixture=False,
        v2=False,
        gate=baseline_kind in {"gate_default", "absent_gate"},
        baseline=baseline_arg,
    )
    with install_headline_qualification_export(export):
        assert asyncio.run(dm._async_main(args)) == 0
    assert dm._async_main is fake_async_main
    assert dm.evaluate_dataset is fake_evaluate
    if baseline_kind and baseline_kind.startswith("absent_"):
        assert not export.exists()
        assert "export destination resolves to the eval baseline" in capsys.readouterr().err
        return
    payload = json.loads(export.read_text(encoding="utf-8"))
    if baseline_kind is None:
        assert payload["cases"][0]["case"] == "hea215-export-smoke"
    else:
        assert payload == {"baseline": True}
        assert baseline.read_text(encoding="utf-8") == '{"baseline": true}'


def test_suite_timeout_keeps_graded_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualification
) -> None:
    import asyncio

    import hearth_daemon.eval.__main__ as dm
    from hearth_daemon.eval import runner
    from hearth_nb.tracing_hook import TracingHook
    from hearth_nb_dev.eval.headline_qualification import install_headline_qualification_export

    attempt_count = 0

    async def run_case(runtime, inputs, name):
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count == 2:
            raise ValueError("synthetic attempt error")
        if attempt_count == 3:
            hook = TracingHook(None, model_name="fixture", num_ctx=32768, registry=None)
            hook.record_deterministic_tool("everyday")
            # Cancel at the suite boundary without depending on wall-clock timing.
            suite_task.cancel()
            await asyncio.Future()
        return runner.HearthEvalOutput(
            reply="This time does not exist in America/New_York due to daylight saving.",
            tools_invoked=["everyday"],
        )

    evaluate = dm.evaluate_dataset

    async def time_out_evaluation(dataset, config, **kwargs):
        nonlocal suite_task
        # Cancel the inner suite task as asyncio.wait_for would on a real deadline.
        real_wait_for = asyncio.wait_for

        async def wait_for(coro, timeout):
            nonlocal suite_task
            suite_task = asyncio.create_task(coro)
            try:
                return await real_wait_for(suite_task, timeout)
            except asyncio.CancelledError as exc:
                raise asyncio.TimeoutError from exc

        with monkeypatch.context() as context:
            context.setattr(runner.asyncio, "wait_for", wait_for)
            return await evaluate(dataset, config, **kwargs)

    suite_task = None
    monkeypatch.setattr(runner, "_run_case_inputs", run_case)
    monkeypatch.setattr(dm, "evaluate_dataset", time_out_evaluation)
    # Use the runner's full-agent path without the CLI's unrelated Ollama preflight.
    async def no_preflight(settings):
        pass

    monkeypatch.setattr(dm, "check_ollama", no_preflight)
    args = dm._build_parser().parse_args([
        "--engine", "nb", "--repeat", "5", "--dataset", str(EVERYDAY),
        "--case", "hea79-dst-gap",
    ])
    export = tmp_path / "timeout.json"
    with install_headline_qualification_export(export):
        assert asyncio.run(dm._async_main(args)) == 4

    case = json.loads(export.read_text(encoding="utf-8"))["cases"][0]
    assert case["disposition"] == "incomplete"
    assert case["run_count"] == 2
    assert [attempt["outcome"] for attempt in case["attempts"]] == [
        "completed", "error", "unobserved", "unobserved", "unobserved",
    ]
    assert case["attempts"][0]["passed"] is True
    assert case["attempts"][1]["error"] == "ValueError: synthetic attempt error"
    assert case["attempts"][2]["observed_sources"] == ["deterministic"]


@pytest.mark.parametrize(("mode_args", "disposition", "reason"), [
    ([], "incomplete", ""),
    (["--mock"], "unsupported", "nb engine does not run pydantic-ai TestModel (--mock)"),
    (["--mode", "model-only"], "unsupported", "model_only eval is not wired for nb"),
])
def test_unknown_selection_exports_without_changing_eval_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualification, mode_args, disposition, reason
) -> None:
    import asyncio

    import hearth_daemon.eval.__main__ as dm
    from hearth_nb_dev.eval.headline_qualification import install_headline_qualification_export

    settings = SimpleNamespace(ollama_model="qwen4:35b-a3b", ollama_num_ctx=32768)
    monkeypatch.setattr(dm, "Settings", lambda **kwargs: settings)
    monkeypatch.setattr(dm, "configure_logging", lambda level: None)
    async def no_preflight(settings):
        pass

    monkeypatch.setattr(dm, "check_ollama", no_preflight)
    suite = tmp_path / "mixed.yaml"
    suite.write_text("""name: mixed
cases:
  - name: routing-exact-0
    inputs: {prompt: Sample}
  - name: skipped-case
    inputs: {prompt: Sample}
    metadata: {expected_skip: true}
""", encoding="utf-8")
    settings.log_level = "INFO"
    args = dm._build_parser().parse_args([
        "--engine", "nb", "--repeat", "5", "--dataset", str(suite),
        "--case", "routing-exact-0", "--case", "missing-case", "--case", "skipped-case",
        *mode_args,
    ])
    export = tmp_path / "missing.json"
    with install_headline_qualification_export(export):
        assert asyncio.run(dm._async_main(args)) == 2

    payload = json.loads(export.read_text(encoding="utf-8"))
    assert payload["model"] == "qwen4:35b-a3b"
    missing, known, skipped = payload["cases"]
    assert known["last_reason"] == reason
    for case, expected in [(known, disposition), (skipped, "skipped"), (missing, "missing")]:
        assert case["disposition"] == expected
        outcome = "unobserved" if expected == "incomplete" else expected
        assert [attempt["outcome"] for attempt in case["attempts"]] == [outcome] * 5
