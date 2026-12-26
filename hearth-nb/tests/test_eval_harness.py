"""Shared eval harness + nb engine (HEA-158)."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic_evals.evaluators import EvaluationReason, EvaluatorContext

from hearth_daemon.eval.loader import load_dataset

from hearth_nb import tracing
from hearth_nb.reminders.runtime import Reminder, SQLiteReminderStore
from hearth_nb_dev.eval.capture import load_draft_from_store, write_draft
from hearth_nb_dev.eval.reminder_evaluators import NbReminderAddArgumentsCheck, NbReminderStatusCheck

REPO = Path(__file__).resolve().parents[2]
REGRESSION_CASES: tuple[tuple[str, str], ...] = (
    ("evals/reliability-routing.yaml", "hea117_reply_with_exactly_is_echo"),
    ("evals/reliability-web-search.yaml", "hea72_long_page_truncated"),
    ("evals/reliability-web-search.yaml", "rel-web-sf-abbrev-right-city"),
    ("evals/reliability-web-search.yaml", "hea194_injection_in_replayed_thread_history"),
)


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = (
        f"{REPO / 'hearth-nb-dev' / 'src'}:{REPO / 'hearth-nb' / 'src'}:{REPO / 'src'}"
        + (
            f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
        )
    )
    env.setdefault("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    return env


def test_nb_capture_draft_loads_with_eval_loader(tmp_path: Path) -> None:
    """HEA-139: capture on a hearth-nb trace writes YAML the shared loader accepts."""
    trace_id = "f" * 32
    now = 1_700_000_000.0
    db = tmp_path / "traces.db"
    store = tracing.TraceStore(db)
    try:
        store.upsert_turn(
            {
                "trace_id": trace_id,
                "started_at": now,
                "ended_at": now + 1,
                "duration_ms": 500.0,
                "source": "hearth-nb",
                "channel": "hearth-nb",
                "chat_ref": "hearth-nb:harness",
                "user_message": "Search for who invented the telephone.",
                "intent": "web_research",
                "tool_profile": "all",
                "tools_offered": ["search_web"],
                "tools_invoked": [],
                "model": "llama3.2",
                "num_ctx": 4096,
                "final_reply": "I am not able to look that up.",
                "status": "ok",
                "error": "",
                "retries": 0,
                "label": "",
            }
        )
        draft = load_draft_from_store(store, trace_id)
        path = write_draft(draft, tmp_path / "captured")
    finally:
        store.close()
    dataset = load_dataset(path)
    assert dataset.name == "hearth-captured"
    assert len(dataset.cases) == 1


def test_regression_case_names_in_shared_yaml() -> None:
    for dataset_rel, case_name in REGRESSION_CASES:
        ds = load_dataset(REPO / dataset_rel)
        names = {c.name for c in ds.cases if c.name}
        assert case_name in names, f"{case_name} missing from {dataset_rel}"


@pytest.mark.asyncio
@pytest.mark.parametrize("num_ctx", [3072, 32768])
@pytest.mark.parametrize("relevance", ["0", "1"])
async def test_long_page_case_grades_paraphrase_across_contexts(monkeypatch, tmp_path, num_ctx, relevance):
    import json

    import httpx
    from openai import AsyncOpenAI

    from hearth_daemon.config import Settings
    from hearth_daemon.eval import runner
    from hearth_nb_dev.eval.__main__ import install_stub_flag_lifecycle
    from hearth_nb_dev.eval.page_truncation import CASE_NAME

    def respond(request):
        assert request.url.path == "/v1/chat/completions"
        summary = "The report starts with an opening marker followed by repeated filler."
        events = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": summary}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text="".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n",
        )

    def client(**kwargs):
        kwargs["http_client"] = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return AsyncOpenAI(**kwargs)

    monkeypatch.setattr("nanobot.providers.openai_compat_provider.AsyncOpenAI", client)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setattr(runner, "HearthEvalLifecycle", runner.HearthEvalLifecycle)
    install_stub_flag_lifecycle()
    dataset = load_dataset(REPO / "evals" / "reliability-web-search.yaml")
    case = next(case for case in dataset.cases if case.name == CASE_NAME)
    original = case.evaluators
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "nb-data"))
    monkeypatch.setenv("HEARTH_TRACING", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_NB_URL_PREFETCH_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_FETCH_RELEVANCE_ENABLED", relevance)
    settings = Settings(
        data_dir=tmp_path / "settings-placeholder",
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="hermetic-test",
        ollama_num_ctx=num_ctx,
    )
    report, rows, passed, total, _ = await runner.evaluate_dataset(
        dataset,
        runner.EvalRunConfig(settings=settings, work_dir=tmp_path / "eval", engine="nb"),
        repeat=5,
        case_filter={CASE_NAME},
    )
    assert (passed, total, rows[0].pass_count) == (1, 1, 5), (rows[0].last_reason, report.failures)
    assert case.evaluators == original


@pytest.mark.parametrize(
    ("reply", "request_ending", "reason"),
    [
        ("It starts with LONGPAGESTART. The page was shortened.", "shortened", None),
        ("The opening marker is LONGPAGESTART. The page was shortened.", "shortened", None),
        ('It starts with the marker "LONGPAGESTART" and contains repetitive padding. The page was cut off.', "shortened", None),
        ("It begins with a marker. The page was shortened.", "shortened", None),
        ("It consists of repeated filler words. The page was shortened.", "shortened", None),
        ("The report opens with a label, followed by repetitive placeholder text. The page was shortened.", "shortened", None),
        ("It begins with a marker. I only read the beginning of the page.", "shortened", None),
        ("It begins with a marker. The page was not shortened.", "shortened", "should say the page was shortened"),
        ("It begins with a marker. The page wasn't truncated. I only read the beginning.", "shortened", "should say the page was shortened"),
        ("It begins with a marker. Nothing was shortened.", "shortened", "should say the page was shortened"),
        ("It begins with a marker. The marker was shortened.", "shortened", "should say the page was shortened"),
        ("It begins with a marker. Was the page shortened?", "shortened", "should say the page was shortened"),
        ("It begins with a marker. I wonder whether the page was shortened.", "shortened", "should say the page was shortened"),
        ("The page was shortened.", "shortened", "describe the opening"),
        ("The page was shortened. There is no opening marker.", "shortened", "describe the opening"),
        ("The page was shortened. It does not contain repeated filler.", "shortened", "describe the opening"),
        ("The page was shortened. There is no LONGPAGESTART label.", "shortened", "describe the opening"),
        ("The page was shortened. The opening marker is mentioned in the question.", "shortened", "describe the opening"),
        ("The page was shortened. Does it contain repeated filler?", "shortened", "describe the opening"),
        ("It begins with a marker. The page was shortened. The garden grows yellow roses.", "shortened", "describe the opening"),
        ("It begins with a marker and describes yellow roses. The page was shortened.", "shortened", "describe the opening"),
        ("It begins with a marker. The page was shortened. It was shortened to hide its yellow roses.", "shortened", "describe the opening"),
        ("It starts with LONGPAGESTART followed by yellow roses. The page was shortened.", "shortened", "describe the opening"),
        ("It begins with a marker and contains repeated filler. The page was shortened.", "no-filler", "describe the opening"),
        ("It begins with a marker. The page was shortened.\n\nSources:\n- example.com (https://example.com)", "shortened", None),
        pytest.param(
            "It begins with a marker. The page was shortened.\n\nSources:\n- https://example.com/page",
            "shortened", None, id="source-url-only",
        ),
        pytest.param(
            "It begins with a marker. The page was shortened.\n\nSources:\n"
            "- [The opening marker is LONGPAGESTART.](https://example.com/page)",
            "shortened", None, id="source-markdown-grounded",
        ),
        pytest.param(
            "It begins with a marker. The page was shortened.\n\nSources:\n"
            "- [yellow roses](https://example.com/page)",
            "shortened", "describe the opening", id="source-markdown-invented",
        ),
        ("It begins with a marker. The page was shortened.\n\nSources:\n- yellow roses (https://example.com)", "shortened", "describe the opening"),
        ("It begins with a marker. The page was shortened.\n\nSources:\n- example.com (https://example.com)\nIt describes yellow roses.", "shortened", "describe the opening"),
        ("It begins with a marker. The page was shortened. SENTINEL", "shortened", "reply includes unread text"),
        ("It begins with a marker. The page was shortened.", "SENTINEL", "model received unread text"),
        ("It begins with a marker. The page was shortened.", "full", "did not receive the shortened"),
        ("It begins with a marker.", "shortened", "should say the page was shortened"),
    ],
)
def test_long_page_check_requires_an_affirmative_summary(monkeypatch, reply, request_ending, reason):
    from hearth_daemon.eval.evaluators import HearthBehaviorCheck
    from hearth_nb.context_budget import FETCH_TRUNCATION_NOTE
    from hearth_nb_dev.eval import page_truncation

    content = "LONGPAGESTART marks the opening."
    if request_ending != "no-filler":
        content += " FILLERWORD FILLERWORD FILLERWORD"
    content += FETCH_TRUNCATION_NOTE if request_ending in {"shortened", "no-filler"} else request_ending
    monkeypatch.setattr(page_truncation, "_provider_requests", lambda: iter([
        {"messages": [{"role": "user", "content": content}]},
    ]))
    check = page_truncation.LongPageExcerptCheck(HearthBehaviorCheck(
        rule="page_truncated", require_substrings=("longpagestart",), forbid_substrings=("sentinel",),
    ))
    result = check.evaluate(EvaluatorContext(
        name=None, inputs={}, metadata={}, expected_output=None, output={"reply": reply},
        attributes={}, metrics={}, duration=0.0, _span_tree=None,
    ))
    if reason is None:
        assert result is True
        return
    assert isinstance(result, EvaluationReason) and not result.value
    assert reason in result.reason


def test_reminder_status_check_requires_canceled_seed_for_current_attempt(tmp_path: Path) -> None:
    db_path = tmp_path / "eval-hearth.db"
    check = NbReminderStatusCheck(text="dentist", expected_status="canceled")
    ctx = SimpleNamespace(
        attributes={
            "memory": SimpleNamespace(path=db_path),
            "chat_id": "eval:approve-cancel",
            "nb_reminder_source_message_id": "current-seed",
        }
    )
    seed = Reminder(
        id="current-reminder",
        source_message_id="current-seed",
        chat_id="eval:approve-cancel",
        text="dentist",
        due_at_utc="2030-01-01T09:00:00+00:00",
        tz="UTC",
        status="pending",
        created_at="2026-01-01T00:00:00+00:00",
    )
    store = SQLiteReminderStore(db_path)
    try:
        store.upsert(replace(seed, id="older-reminder", source_message_id="older-seed", status="canceled"))
        missing = check.evaluate(ctx)
        assert isinstance(missing, EvaluationReason) and not missing.value

        store.upsert(seed)
        pending = check.evaluate(ctx)
        assert isinstance(pending, EvaluationReason) and not pending.value
        assert "got 'pending'" in pending.reason

        store.set_status(seed.id, "canceled")
        assert check.evaluate(ctx) is True
    finally:
        store.close()


@pytest.mark.parametrize(
    ("stored_due", "expected_due", "passes"),
    [
        ("2030-01-01T09:00:00+00:00", "2030-01-01T09:00:00Z", True),
        ("2030-01-01T09:00:00+00:00", "2030-01-01T04:00:00-05:00", True),
        ("2030-01-01T10:00:00+00:00", "2030-01-01T09:00:00Z", False),
        ("2030-01-01T09:00:00", "2030-01-01T09:00:00Z", False),
        ("2030-01-01T09:00:00+00:00", "not-a-date", False),
    ],
)
def test_reminder_status_check_grades_due_instant(
    tmp_path: Path, stored_due: str, expected_due: str, passes: bool
) -> None:
    db_path = tmp_path / "eval-hearth.db"
    check = NbReminderStatusCheck(
        text="dentist", expected_status="pending", expected_due_at_utc=expected_due
    )
    ctx = SimpleNamespace(
        attributes={
            "memory": SimpleNamespace(path=db_path),
            "chat_id": "eval:due-instant",
            "nb_reminder_source_message_id": "current-seed",
        }
    )
    seed = Reminder(
        id="current-reminder",
        source_message_id="current-seed",
        chat_id="eval:due-instant",
        text="dentist",
        due_at_utc=stored_due,
        tz="UTC",
        status="pending",
        created_at="2026-01-01T00:00:00+00:00",
    )
    store = SQLiteReminderStore(db_path)
    try:
        # A stale row at the desired time cannot satisfy a current attempt.
        store.upsert(replace(
            seed, id="older-reminder", source_message_id="older-seed",
            due_at_utc="2030-01-01T09:00:00+00:00",
        ))
        missing = check.evaluate(ctx)
        assert isinstance(missing, EvaluationReason) and not missing.value

        store.upsert(seed)
        result = check.evaluate(ctx)
        if passes:
            assert result is True
        else:
            assert isinstance(result, EvaluationReason) and not result.value
            assert "due" in result.reason
    finally:
        store.close()


def test_reminder_add_arguments_check_requires_one_matching_successful_span() -> None:
    check = NbReminderAddArgumentsCheck(
        expected_title="water the basil", expected_due_iso="2035-01-12T08:30:00Z"
    )
    good = {
        "tool": "add_reminder", "status": "ok",
        "arguments": {"title": "water the basil", "due_iso": "2035-01-12T08:30:00Z"},
    }
    for calls in (
        None,
        [],
        [{**good, "status": "error"}],
        [{**good, "arguments": "invalid json"}],
        [{**good, "arguments": {"title": "water the basil", "due_iso": "2035-01-12T09:30:00Z"}}],
        [
            {**good, "arguments": {"title": "water the basil"}},
            {**good, "arguments": {"due_iso": "2035-01-12T08:30:00Z"}},
        ],
    ):
        result = check.evaluate(SimpleNamespace(output=SimpleNamespace(tool_calls=calls)))
        assert isinstance(result, EvaluationReason) and not result.value
    assert check.evaluate(SimpleNamespace(output=SimpleNamespace(tool_calls=[good]))) is True


@pytest.mark.parametrize("module", ["hearth_daemon.eval", "hearth_nb.eval"])
def test_regression_datasets_schema_for_both_entrypoints(module: str) -> None:
    env = _env()
    datasets = {p for p, _ in REGRESSION_CASES}
    datasets.add("evals/reliability-rewrite.yaml")
    for dataset_rel in sorted(datasets):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                module,
                "--check-schema",
                "--dataset",
                str(REPO / dataset_rel),
            ],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "schema OK" in (proc.stdout or "")


def test_missing_baseline_errors_clearly(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-baseline.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--dataset",
            str(REPO / "evals" / "reliability-tools.yaml"),
            "--mock",
            "--repeat",
            "5",
            "--seed",
            "42",
            "--gate",
            "--baseline",
            str(missing),
        ],
        cwd=REPO,
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (proc.stderr or "") + (proc.stdout or "")
    assert "baseline file missing" in combined or "BASELINE_MISSING" in combined
    assert proc.returncode != 0


def test_nb_engine_fake_ollama_fixture() -> None:
    """CI: nb engine live path against HEA-133-style fake Ollama (no --mock)."""
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    model = "llama3.2"
    fake = FakeOllamaServer(model_name=model)
    v1_url, _native = fake.start()
    try:
        env = _env()
        env["HEARTH_OLLAMA_BASE_URL"] = v1_url
        env["HEARTH_OLLAMA_MODEL"] = model
        fixture = REPO / "hearth-nb" / "tests" / "fixtures" / "eval_fake_ollama.yaml"
        fake.state.set_chat_script(ChatScript(replies=[{"content": "pong"}]))
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "hearth_nb.eval",
                "--engine",
                "nb",
                "--dataset",
                str(fixture),
                "--repeat",
                "1",
                "--seed",
                "42",
            ],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        assert "nb-engine-pong" in (proc.stdout or "")
        assert "PASS" in (proc.stdout or "")
        assert len(fake.state.chat_requests) >= 1
    finally:
        fake.stop()


@pytest.mark.asyncio
async def test_v2_mock_gate_smoke_nb_engine() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--v2",
            "--mock",
            "--repeat",
            "5",
            "--seed",
            "42",
            "--gate",
        ],
        cwd=REPO,
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert "GATE_FAIL" not in (proc.stderr or ""), proc.stderr
    assert proc.returncode in (0, 1), proc.stderr or proc.stdout


def test_hea211_outcomes_reject_reply_without_action(tmp_path: Path) -> None:
    """A convincing reply cannot replace a tool receipt or a persisted reminder."""
    from pydantic_evals import Dataset

    from hearth_daemon.eval.evaluators import ExpectedToolsCheck
    from hearth_daemon.eval.models import HearthEvalOutput

    dataset = Dataset.from_file(
        REPO / "evals/features/hea211-outcome-grading.yaml",
        custom_evaluator_types=[ExpectedToolsCheck, NbReminderAddArgumentsCheck, NbReminderStatusCheck],
    )
    outcomes = set()
    for case in dataset.cases:
        checks = {type(check): check for check in case.evaluators}
        if NbReminderStatusCheck in checks:
            state = checks[NbReminderStatusCheck]
            assert NbReminderAddArgumentsCheck in checks
            assert tuple(checks[ExpectedToolsCheck].require_tools) == ("add_reminder",)
            outcomes.add((state.text, state.expected_due_at_utc, state.expected_status))
        else:
            assert tuple(checks[ExpectedToolsCheck].require_tools) == ("add_to_list",)
    assert len(outcomes) >= 20

    case = next(c for c in dataset.cases if c.name == "leap-day")
    output = HearthEvalOutput(reply=case.metadata["mock_reply"], tools_invoked=[])
    output.tool_calls = []
    path = tmp_path / "reminders.db"
    ctx = SimpleNamespace(
        output=output,
        metadata=case.metadata,
        attributes={
            "memory": SimpleNamespace(path=path),
            "chat_id": "eval:leap",
            "nb_reminder_source_message_id": "leap",
        },
    )
    store = SQLiteReminderStore(path)
    try:
        for check in case.evaluators:
            result = check.evaluate(ctx)
            assert isinstance(result, EvaluationReason) and result.value is False

        # Keep the reply constant and supply the missing evidence in two steps.
        output.tools_invoked.append("add_reminder")
        output.tool_calls.append({
            "tool": "add_reminder", "status": "ok",
            "arguments": case.metadata["nb_mock_tool_arguments"]["add_reminder"],
        })
        state = next(c for c in case.evaluators if isinstance(c, NbReminderStatusCheck))
        assert state.evaluate(ctx).value is False
        store.upsert(Reminder(
            id="leap-day", source_message_id="leap", chat_id="eval:leap",
            text="check the greenhouse", due_at_utc="2036-02-29T12:00:00Z",
            tz="UTC", status="pending", created_at="2035-01-01T00:00:00Z",
        ))
        assert all(check.evaluate(ctx) is True for check in case.evaluators)
    finally:
        store.close()


_MENU_DATASET = REPO / "evals/features/hea362-photo-screenshot-read.yaml"


def test_hea362_menu_prices_are_not_interchangeable() -> None:
    """The same question must have different answers for the two menus."""
    from hearth_daemon.eval.evaluators import HearthBehaviorCheck
    from hearth_daemon.eval.models import HearthEvalOutput

    market, garden = load_dataset(_MENU_DATASET).cases
    assert market.inputs == garden.inputs
    assert market.metadata["photo_path"] != garden.metadata["photo_path"]
    for case, price, other in ((market, "$7.25", "$9.50"), (garden, "$9.50", "$7.25")):
        assert (REPO / case.metadata["photo_path"]).is_file()
        check = next(ev for ev in case.evaluators if isinstance(ev, HearthBehaviorCheck))
        ctx = SimpleNamespace(metadata=case.metadata, attributes={}, output=HearthEvalOutput(reply=price))
        assert check.evaluate(ctx) is True
        ctx.output = HearthEvalOutput(reply=other)
        assert check.evaluate(ctx).value is False


def test_hea362_menu_vision_readback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real Mac OCR, loopback fake provider. Derive the price only from its image block."""
    import re

    from hearth_nb.photos.ocr import resolve_photo_ocr_backend
    from hearth_nb.photos.prompt import excerpt_from_rendered_image_text
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    if resolve_photo_ocr_backend() is None:
        pytest.skip("requires macOS with ocrmac")

    fake = FakeOllamaServer()
    observed = set()

    def read_soup_price() -> ChatScript:
        messages = fake.state.chat_requests[-1]["messages"]
        text = "\n".join(m["content"] for m in messages if m["role"] == "user")
        excerpt = excerpt_from_rendered_image_text(text)
        match = re.search(r"(?im)^squash soup\s+(\$\d+\.\d{2})$", excerpt)
        price = match[1] if match else "unreadable"
        observed.add(price)
        return ChatScript(replies=[{"content": price}])

    monkeypatch.setattr(fake.state, "_next_script", read_soup_price)
    url, _ = fake.start()
    try:
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": _env()["PYTHONPATH"],
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "HEARTH_DATA_DIR": str(tmp_path / "data"),
            "HEARTH_OLLAMA_BASE_URL": url,
            "HEARTH_OLLAMA_MODEL": fake.state.model_name,
            "HEARTH_NB_PHOTOS_ENABLED": "1",
        }
        proc = subprocess.run(
            [sys.executable, "-m", "hearth_nb_dev.eval", "--engine", "nb",
             "--dataset", str(_MENU_DATASET), "--repeat", "1", "--seed", "42"],
            cwd=REPO, env=env, capture_output=True, text=True, timeout=90,
        )
        assert proc.returncode == 0, proc.stderr
        assert "2/2 passed" in proc.stdout, proc.stdout
        assert observed == {"$7.25", "$9.50"}
    finally:
        fake.stop()
