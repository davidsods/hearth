"""HEA-368: per-run setup-turn upload metadata recorded by the nb eval runner."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("pydantic_evals")
pytest.importorskip("hearth_daemon")
from pydantic_evals.evaluators import EvaluationReason, EvaluatorContext

import hearth_daemon.eval.runner as runner
from hearth_nb_dev.eval import setup_turn_metadata as stm
from hearth_nb_dev.eval.hea266_evaluators import Hea266LocalFileCollisionCheck

CHAT = "eval:hea266-local-file-beats-same-named-attachment"
CASE = "hea266-local-file-beats-same-named-attachment"


class _Out:
    def __init__(self, reply: str, *, timed_out: bool = False) -> None:
        self.reply = reply
        self.timed_out = timed_out
        self.trace_id = "t-" + reply[:6]
        self.tools_invoked: list[str] = []
        self.preference_saved = None


def _doc(filename: str = "README-eval-fixture.md", *, slot: str = "pre") -> Any:
    """Upload fixture; the runner puts pre_document in doc-fixtures/<case>/pre/."""
    path = Path("/tmp/eval/doc-fixtures") / CASE / slot / Path(filename).name
    return SimpleNamespace(filename=filename, file_key=filename, path=path)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Fake frozen runner: each scripted run is a list of (prompt, doc?, reply|exception)."""
    scripts: dict[str, list[tuple[str, Any, Any]]] = {}
    published: list[dict[str, Any]] = []

    class FakeRuntime(runner.EvalRuntime):
        def __init__(self) -> None:
            pass

    async def fake_turn(self, chat_id, prompt, *, inbound_document=None):
        reply = self.script.pop(0)[2]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    async def fake_run_case(runtime, parsed, case_name):
        runtime.script = list(scripts[case_name])
        out = None
        for prompt, doc, _reply in scripts[case_name]:
            out = await runtime.run_turn(CHAT, prompt, inbound_document=doc)
        return out

    monkeypatch.setattr(runner.EvalRuntime, "run_turn", fake_turn)
    monkeypatch.setattr(runner, "_run_case_inputs", fake_run_case)
    monkeypatch.setattr(stm, "_installed", False)
    stm.install_setup_turn_recording()

    published_attrs: dict[str, Any] = {}

    async def run(case_name: str, parsed: Any) -> dict[str, Any]:
        published_attrs.clear()
        try:
            await runner._run_case_inputs(FakeRuntime(), parsed, case_name)
        finally:
            published.append(dict(published_attrs))
        return dict(published_attrs)

    monkeypatch.setattr(
        stm, "set_eval_attribute", lambda name, value: published_attrs.__setitem__(name, value)
    )
    return {"scripts": scripts, "run": run, "published": published}


def _parsed(pre: bool = True, doc: bool = False) -> Any:
    return SimpleNamespace(
        pre_document=(
            {"filename": "README-eval-fixture.md", "caption": "Please summarize this."}
            if pre
            else None
        ),
        document={"filename": "x.md"} if doc else None,
    )


def test_records_setup_turn_metadata(harness) -> None:
    harness["scripts"][CASE] = [
        ("Please summarize this.", _doc(), _Out("I read README-eval-fixture.md: upload")),
        ("Find my local file named README-eval-fixture.md", None, _Out("I found it")),
    ]
    attrs = asyncio.run(harness["run"](CASE, _parsed()))
    setup, prompt = attrs[stm.SETUP_TURNS_ATTR]
    assert setup["is_setup"] is True and setup["index"] == 0
    assert prompt["is_setup"] is False and prompt["has_document"] is False
    assert prompt["index"] == 1 and prompt["caption"].startswith("Find my local file")
    assert setup["chat_id"] == CHAT
    assert setup["caption"] == "Please summarize this."
    assert setup["filename"] == "README-eval-fixture.md"
    assert setup["reply"].startswith("I read README-eval-fixture.md")
    assert setup["timed_out"] is False and setup["error"] == ""


def test_prompt_document_turn_is_not_setup(harness) -> None:
    harness["scripts"][CASE] = [("summarize", _doc("x.md", slot="turn"), _Out("ok"))]
    attrs = asyncio.run(harness["run"](CASE, _parsed(pre=False, doc=True)))
    assert [t["is_setup"] for t in attrs[stm.SETUP_TURNS_ATTR]] == [False]


def test_repeats_are_isolated(harness) -> None:
    harness["scripts"]["r1"] = [
        ("Please summarize this.", _doc(), _Out("I read README-eval-fixture.md")),
        ("prompt", None, _Out("ok")),
    ]
    # Second repeat: the setup upload never ran.
    harness["scripts"]["r2"] = [("prompt", None, _Out("ok"))]
    first = asyncio.run(harness["run"]("r1", _parsed()))
    second = asyncio.run(harness["run"]("r2", _parsed()))
    assert [t["caption"] for t in first[stm.SETUP_TURNS_ATTR]] == ["Please summarize this.", "prompt"]
    assert [t["caption"] for t in second[stm.SETUP_TURNS_ATTR]] == ["prompt"]
    assert not any(t["is_setup"] for t in second[stm.SETUP_TURNS_ATTR])


def test_failed_setup_turn_is_recorded(harness) -> None:
    harness["scripts"][CASE] = [
        ("Please summarize this.", _doc(), RuntimeError("boom")),
    ]
    with pytest.raises(RuntimeError):
        asyncio.run(harness["run"](CASE, _parsed()))
    (published,) = harness["published"]
    (setup,) = published[stm.SETUP_TURNS_ATTR]
    assert setup["is_setup"] is True and setup["error"] == "RuntimeError"


def test_timed_out_setup_turn_is_recorded(harness) -> None:
    harness["scripts"][CASE] = [
        ("Please summarize this.", _doc(), _Out("(eval case timed out)", timed_out=True)),
        ("prompt", None, _Out("ok")),
    ]
    attrs = asyncio.run(harness["run"](CASE, _parsed()))
    assert attrs[stm.SETUP_TURNS_ATTR][0]["timed_out"] is True


class _Memory:
    path = "/nonexistent/eval.db"

    def __init__(self, local: bool = True) -> None:
        self.local = local

    def get_thread_document(self, chat_id: str) -> Any:
        if not self.local:
            return None
        return SimpleNamespace(file_key="localfile-abc", segments=["LOCAL-README-MARKER-266"])


def _ctx(turns: Any, *, duration: float = 1.0, memory: Any = None) -> EvaluatorContext:
    attrs: dict[str, Any] = {"memory": memory or _Memory(), "chat_id": CHAT}
    if turns is not _MISSING:
        attrs[stm.SETUP_TURNS_ATTR] = turns
    return EvaluatorContext(
        name=CASE,
        inputs={"prompt": "Find my local file named README-eval-fixture.md"},
        metadata={},
        expected_output=None,
        output={"reply": "I found README-eval-fixture.md and opened it"},
        duration=duration,
        _span_tree=None,
        attributes=attrs,
        metrics={},
    )


_MISSING = object()


def _setup(**over: Any) -> dict[str, Any]:
    base = {
        "is_setup": True,
        "chat_id": CHAT,
        "caption": "Please summarize this.",
        "filename": "README-eval-fixture.md",
        "reply": "I read README-eval-fixture.md: uploaded",
        "timed_out": False,
        "error": "",
    }
    base.update(over)
    return base


PROMPT = "Find my local file named README-eval-fixture.md"


def _prompt(**over: Any) -> dict[str, Any]:
    base = {
        "index": 1,
        "is_setup": False,
        "has_document": False,
        "chat_id": CHAT,
        "caption": PROMPT,
        "filename": "",
        "reply": "I found README-eval-fixture.md and opened it",
        "timed_out": False,
        "error": "",
    }
    base.update(over)
    return base


def _with_prompt(turns: Any) -> Any:
    if turns is _MISSING or not isinstance(turns, list):
        return turns
    return [*turns, _prompt()]


def _reason(result: Any) -> str:
    return result.reason if isinstance(result, EvaluationReason) else ""


def test_evaluator_passes_on_recorded_setup_turn() -> None:
    assert Hea266LocalFileCollisionCheck().evaluate(_ctx(_with_prompt([_setup()]))) is True


def test_evaluator_ignores_duration_window() -> None:
    # A long run used to widen the traces.db window; recorded metadata does not care.
    assert Hea266LocalFileCollisionCheck().evaluate(_ctx(_with_prompt([_setup()]), duration=10_000)) is True


@pytest.mark.parametrize(
    ("turns", "needle"),
    [
        (_MISSING, "did not record"),
        ([], "no upload setup turn"),
        ([_setup(is_setup=False)], "no upload setup turn"),
        ([_setup(error="RuntimeError")], "setup turn failed"),
        ([_setup(timed_out=True)], "timed out"),
        ([_setup(reply="(eval unsupported on nb engine: x)")], "not run"),
        ([_setup(chat_id="eval:other")], "different chat"),
        ([_setup(filename="other.md")], "different file"),
        ([_setup(reply="I could not read that.")], "did not read"),
    ],
)
def test_evaluator_fails_closed(turns: Any, needle: str) -> None:
    result = Hea266LocalFileCollisionCheck().evaluate(_ctx(_with_prompt(turns)))
    assert isinstance(result, EvaluationReason) and result.value is False
    assert needle in _reason(result)


@pytest.mark.parametrize(
    ("turns", "needle"),
    [
        ([_setup()], "did not run after"),
        ([_prompt(), _setup()], "did not run after"),
        ([_setup(), _prompt(caption="something else")], "did not run after"),
        ([_setup(), _prompt(chat_id="eval:other")], "different chat"),
        ([_setup(), _prompt(error="RuntimeError")], "target prompt failed"),
        ([_setup(), _prompt(timed_out=True)], "target prompt timed out"),
        ([_setup(), _prompt(reply="(eval unsupported on nb engine: x)")], "not run"),
    ],
)
def test_evaluator_requires_prompt_after_setup(turns: list[Any], needle: str) -> None:
    result = Hea266LocalFileCollisionCheck().evaluate(_ctx(turns))
    assert isinstance(result, EvaluationReason) and result.value is False
    assert needle in _reason(result)


def test_evaluator_still_checks_thread_document() -> None:
    result = Hea266LocalFileCollisionCheck().evaluate(_ctx(_with_prompt([_setup()]), memory=_Memory(local=False)))
    assert isinstance(result, EvaluationReason) and "thread document" in _reason(result)


def test_skipped_setup_turn_does_not_promote_prompt_upload(harness) -> None:
    # Setup stays configured, but an outer run_turn wrapper dropped the setup upload;
    # only the prompt upload ran, with the same filename and caption as the setup turn.
    harness["scripts"][CASE] = [
        ("Please summarize this.", _doc(slot="turn"), _Out("I read README-eval-fixture.md")),
    ]
    attrs = asyncio.run(harness["run"](CASE, _parsed(doc=True)))
    assert [t["is_setup"] for t in attrs[stm.SETUP_TURNS_ATTR]] == [False]
    result = Hea266LocalFileCollisionCheck().evaluate(_ctx(attrs[stm.SETUP_TURNS_ATTR]))
    assert isinstance(result, EvaluationReason) and "no upload setup turn" in _reason(result)


def test_setup_then_prompt_upload_marks_only_setup(harness) -> None:
    harness["scripts"][CASE] = [
        ("Please summarize this.", _doc(), _Out("I read README-eval-fixture.md")),
        ("Please summarize this.", _doc(slot="turn"), _Out("I read README-eval-fixture.md")),
    ]
    attrs = asyncio.run(harness["run"](CASE, _parsed(doc=True)))
    assert [t["is_setup"] for t in attrs[stm.SETUP_TURNS_ATTR]] == [True, False]


def test_real_eval_attributes_isolated_across_repeats(tmp_path: Path, monkeypatch) -> None:
    """Drive the real frozen runner task through pydantic-evals for two repeats."""
    import hearth_daemon.eval.runner as runner
    from pydantic_evals import Case, Dataset

    monkeypatch.setattr(stm, "_installed", False)
    orig_case = runner._run_case_inputs
    orig_turn = runner.EvalRuntime.run_turn
    monkeypatch.setattr(runner, "_run_case_inputs", orig_case)
    monkeypatch.setattr(runner.EvalRuntime, "run_turn", orig_turn)
    stm.install_setup_turn_recording()

    calls = {"n": 0}

    async def fake_turn(self, chat_id, prompt, *, inbound_document=None):
        return _Out(f"I read README-eval-fixture.md #{calls['n']}")

    async def fake_case(runtime, parsed, case_name):
        calls["n"] += 1
        if calls["n"] == 1:
            await runtime.run_turn(CHAT, "Please summarize this.", inbound_document=_doc())
        return await runtime.run_turn(CHAT, "prompt")

    monkeypatch.setattr(runner.EvalRuntime, "run_turn", fake_turn)
    monkeypatch.setattr(runner, "_run_case_inputs", fake_case)
    stm._installed = False
    stm.install_setup_turn_recording()

    seen: list[Any] = []

    from pydantic_evals.evaluators import Evaluator

    class Capture(Evaluator):
        def evaluate(self, ctx: EvaluatorContext) -> bool:
            seen.append(ctx.attributes.get(stm.SETUP_TURNS_ATTR))
            return True

    class FakeRuntime(runner.EvalRuntime):
        def __init__(self) -> None:
            pass

    async def task(inputs):
        await runner._run_case_inputs(FakeRuntime(), _parsed(), CASE)
        return {}

    ds = Dataset(name="hea368", cases=[Case(name=CASE, inputs={}, evaluators=[Capture()])])
    report = ds.evaluate_sync(task, repeat=2, progress=False, max_concurrency=1)
    assert not report.failures, [f.error_message for f in report.failures]
    assert len(seen) == 2
    with_setup = [s for s in seen if any(t["is_setup"] for t in s)]
    without_setup = [s for s in seen if not any(t["is_setup"] for t in s)]
    assert len(with_setup) == 1 and len(without_setup) == 1
    assert [t["caption"] for t in without_setup[0]] == ["prompt"]


def test_production_installer_real_runner_repeats_with_send_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production installer + real frozen case runner; only the nb agent turn is stubbed."""
    from hearth_daemon.config import Settings
    from hearth_daemon.eval.models import HearthEvalInputs
    from hearth_daemon.eval.runner import EvalRunConfig, EvalRuntime
    from pydantic_evals import Case, Dataset
    from pydantic_evals.evaluators import Evaluator

    import hearth_nb_dev.eval.agent_entry as agent_entry
    from hearth_nb_dev.eval import send_fixture
    from hearth_nb_dev.eval.__main__ import install_nb_eval_runtime

    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "outer"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    # Start from the unhooked runner so the production installer is what hooks it.
    monkeypatch.setattr(stm, "_installed", False)
    monkeypatch.setattr(runner, "_run_case_inputs", runner._run_case_inputs)
    monkeypatch.setattr(runner.EvalRuntime, "run_turn", runner.EvalRuntime.run_turn)
    install_nb_eval_runtime()
    assert stm._installed is True

    runs = {"n": 0}

    from hearth_daemon.eval.models import HearthEvalOutput

    async def stub_nb_turn(runtime, chat_id, prompt, **kwargs):
        if kwargs.get("inbound_document") is not None:
            return HearthEvalOutput(reply="I read README-eval-fixture.md: uploaded")
        return HearthEvalOutput(reply="I found README-eval-fixture.md and opened it")

    monkeypatch.setattr(agent_entry, "run_nb_full_agent_turn", stub_nb_turn)

    runtime = EvalRuntime(
        EvalRunConfig(
            settings=Settings(data_dir=tmp_path / "daemon"),
            work_dir=tmp_path / "work",
            engine="nb",
        )
    )
    parsed = HearthEvalInputs.parse(
        {
            "prompt": PROMPT,
            "pre_document": {
                "filename": "README-eval-fixture.md",
                "kind": "text",
                "text": "Uploaded attachment copy: UPLOAD-README-MARKER-266.",
                "caption": "Please summarize this.",
            },
        }
    )
    runner._current_case.set(CASE)
    seen: list[Any] = []

    class Capture(Evaluator):
        def evaluate(self, ctx: EvaluatorContext) -> bool:
            seen.append(ctx.attributes.get(stm.SETUP_TURNS_ATTR))
            return True

    async def task(inputs):
        runs["n"] += 1
        # send_fixture wraps run_turn during case setup and restores it on teardown.
        assert send_fixture.apply_send_eval_fixture({"send_eval_fixture": True}) is True
        try:
            out = await runner._run_case_inputs(runtime, parsed, CASE)
        finally:
            send_fixture.clear_send_eval_fixture()
        return {"reply": out.reply}

    try:
        ds = Dataset(name="hea368", cases=[Case(name=CASE, inputs={}, evaluators=[Capture()])])
        report = ds.evaluate_sync(task, repeat=3, progress=False, max_concurrency=1)
    finally:
        runtime.close()
    assert not report.failures, [f.error_message for f in report.failures]
    assert runs["n"] == 3 and len(seen) == 3
    for turns in seen:
        assert [(t["index"], t["is_setup"], t["caption"]) for t in turns] == [
            (0, True, "Please summarize this."),
            (1, False, PROMPT),
        ]
        assert turns[0]["filename"] == "README-eval-fixture.md"
        assert all(t["chat_id"] == CHAT and not t["error"] for t in turns)
