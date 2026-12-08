"""HEA-196: nb eval must not silently run document (or mock) cases on the old engine."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{REPO / 'hearth-nb' / 'src'}:{REPO / 'src'}" + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )
    return env


def test_document_case_nb_engine_is_gap_not_pass() -> None:
    """Would PASS on base main via old-engine fallback; must be GAP under --engine nb."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_nb.eval",
            "--dataset",
            str(REPO / "evals" / "reliability-telegram-documents.yaml"),
            "--mock",
            "--case",
            "hea73_short_pdf",
            "--repeat",
            "1",
            "--engine",
            "nb",
        ],
        cwd=REPO,
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 1, combined
    assert "GAP\thea73_short_pdf" in combined
    assert "PASS\thea73_short_pdf" not in combined
    assert "hearth_daemon.documents" not in combined
    assert "UNSUPPORTED:" in combined


def test_nb_eval_engine_support_unit() -> None:
    from hearth_daemon.eval.nb_engine_support import nb_engine_gap_reason

    class _Cfg:
        engine = "nb"
        test_model = object()
        mode = "full_agent"

    reason = nb_engine_gap_reason(
        case_inputs={"prompt": "hi"},
        case_metadata={"area": "routing"},
        config=_Cfg(),
    )
    assert reason is not None
    assert "TestModel" in reason


_FLAG = "HEARTH_NB_DOCUMENT_QA_ENABLED"
_DOC = {"filename": "brief.txt", "kind": "text", "text": "The project owner is Sam."}


def _gap(inputs: dict, *, test_model: object = None) -> str | None:
    from hearth_daemon.eval.nb_engine_support import nb_engine_gap_reason

    return nb_engine_gap_reason(
        case_inputs={"prompt": "hi", **inputs},
        case_metadata={"area": "documents"},
        config=SimpleNamespace(engine="nb", test_model=test_model, mode="full_agent"),
    )


@pytest.mark.parametrize("key", ["document", "pre_document"])
@pytest.mark.parametrize("flag", [None, "1"])
def test_inbound_document_case_is_runnable(
    key: str, flag: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    if flag:
        monkeypatch.setenv(_FLAG, flag)
    assert _gap({key: _DOC}) is None


def test_document_gaps_that_remain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_FLAG, raising=False)
    assert "TestModel" in (_gap({"document": _DOC}, test_model=object()) or "")
    assert "area='documents'" in (_gap({}) or "")
    unsupported = {"document": _DOC, "restart_before_prompt": True}
    assert "restart_before_prompt" in (_gap(unsupported) or "")
    monkeypatch.setenv(_FLAG, "0")
    assert "DOCUMENT_QA" in (_gap({"document": _DOC}) or "")


@pytest.fixture
def eval_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from hearth_daemon.config import Settings
    from hearth_daemon.eval.runner import EvalRunConfig, EvalRuntime

    monkeypatch.delenv(_FLAG, raising=False)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "outer"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    runtime = EvalRuntime(
        EvalRunConfig(
            settings=Settings(data_dir=tmp_path / "daemon"),
            work_dir=tmp_path / "work",
            engine="nb",
        )
    )

    async def _old_engine(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("old engine handle_turn must not run under --engine nb")

    monkeypatch.setattr(runtime.service, "handle_turn", _old_engine)
    yield runtime
    runtime.close()


def _assert_env_restored(tmp_path: Path) -> None:
    assert _FLAG not in os.environ
    assert os.environ["HEARTH_DATA_DIR"] == str(tmp_path / "outer")
    assert "HEARTH_HEARTH_DB" not in os.environ


def test_run_turn_delivers_nb_inbound_document(
    eval_runtime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_daemon.eval.document_fixtures import materialize_eval_document
    from hearth_nb.documents.types import InboundDocument
    from hearth_nb.tracing import get_tracing

    source = materialize_eval_document({**_DOC, "declared_bytes": 25}, tmp_path / "doc")
    seen: dict = {}

    async def fake_deliver(settings, chat_id, caption, document, **_kwargs) -> str:
        seen.update(settings=settings, caption=caption, document=document)
        with get_tracing(settings).turn(
            source="hearth-nb", channel="telegram", chat_id=chat_id, user_message=caption
        ) as turn:
            turn.tools_invoked = ["save_preference"]
            seen["trace_id"] = turn.trace_id
        return "Sam owns it."

    monkeypatch.setattr(
        "hearth_nb.documents.pipeline.deliver_inbound_document_turn", fake_deliver
    )
    out = asyncio.run(eval_runtime.run_turn("eval:doc", "Who?", inbound_document=source))

    assert out.reply == "Sam owns it."
    assert out.tools_invoked == ["save_preference"]
    assert out.trace_id == seen["trace_id"]
    assert type(seen["document"]) is InboundDocument
    for name in InboundDocument.__dataclass_fields__:
        assert getattr(seen["document"], name) == getattr(source, name)
    assert seen["caption"] == "Who?"
    assert seen["settings"].document_qa_enabled is True
    assert seen["settings"].data_dir == (tmp_path / "work").resolve()
    _assert_env_restored(tmp_path)


def test_followup_reads_pre_document_from_throwaway_store(
    eval_runtime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_daemon.eval.models import HearthEvalInputs
    from hearth_daemon.eval.runner import _run_case_inputs
    from hearth_nb.document_memory import document_memory_store

    stored: list[tuple[str, str]] = []

    async def fake_chat(prompt: str, *, settings, chat_id: str, **_kwargs) -> str:
        assert settings.document_qa_enabled is True
        memory = document_memory_store(settings.data_dir)
        assert memory.path == eval_runtime.db_path
        stored.append((prompt, memory.get_thread_document(chat_id).filename))
        return "Sam."

    monkeypatch.setattr("hearth_nb.app.chat", fake_chat)
    parsed = HearthEvalInputs.parse({"prompt": "Who owns the project?", "pre_document": _DOC})
    out = asyncio.run(_run_case_inputs(eval_runtime, parsed, "followup"))

    assert out.reply == "Sam."
    assert [name for _, name in stored] == ["brief.txt", "brief.txt"]
    assert stored[-1][0] == "Who owns the project?"
    _assert_env_restored(tmp_path)


def test_dataset_rejection_cases_get_exact_reply_without_model(
    eval_runtime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real nb extract, no model: the dataset's own exact_text must come back."""
    import yaml

    from hearth_daemon.eval.models import HearthEvalInputs
    from hearth_daemon.eval.runner import _run_case_inputs

    async def _no_model(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("rejected documents must not reach the model")

    monkeypatch.setattr("hearth_nb.app.chat", _no_model)
    dataset = yaml.safe_load(
        (REPO / "evals" / "reliability-telegram-documents.yaml").read_text("utf-8")
    )
    checked = 0
    for case in dataset["cases"]:
        for evaluator in case["evaluators"]:
            expected = evaluator.get("HearthBehaviorCheck", {}).get("exact_text")
            if not expected:
                continue
            parsed = HearthEvalInputs.parse(case["inputs"])
            out = asyncio.run(_run_case_inputs(eval_runtime, parsed, case["name"]))
            assert out.reply == expected, case["name"]
            checked += 1
    assert checked == 5
    _assert_env_restored(tmp_path)


_HISTORY_FLAG = "HEARTH_NB_HISTORY_ENABLED"
_LEGACY_HISTORY_FLAG = "HEARTH_NB_THREAD_HISTORY_ENABLED"


def _history_gap(*, pre_turns: list[str] | None = None, seed_messages: list | None = None) -> str | None:
    from hearth_daemon.eval.nb_engine_support import nb_engine_gap_reason

    inputs: dict = {"prompt": "Cancel it"}
    if pre_turns is not None:
        inputs["preturns"] = pre_turns
    if seed_messages is not None:
        inputs["seed_messages"] = seed_messages
    return nb_engine_gap_reason(
        case_inputs=inputs,
        case_metadata={
            "area": "multi-turn",
            "engine_supported_when": _HISTORY_FLAG,
        },
        config=SimpleNamespace(engine="nb", test_model=None, mode="full_agent"),
    )


@pytest.mark.parametrize("flag_name", [_HISTORY_FLAG, _LEGACY_HISTORY_FLAG])
def test_multi_turn_eval_runnable_when_history_flag_on(
    monkeypatch: pytest.MonkeyPatch, flag_name: str
) -> None:
    monkeypatch.delenv(_HISTORY_FLAG, raising=False)
    monkeypatch.delenv(_LEGACY_HISTORY_FLAG, raising=False)
    monkeypatch.setenv(flag_name, "1")
    assert _history_gap(pre_turns=["List my reminders"]) is None
    assert _history_gap(
        seed_messages=[
            {"role": "user", "content": "What is in the attached document?"},
            {"role": "assistant", "content": "A memo about renovations."},
        ]
    ) is None


def test_multi_turn_eval_gap_when_history_flags_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_daemon.eval.nb_engine_support import nb_engine_gap_reason

    monkeypatch.delenv(_HISTORY_FLAG, raising=False)
    monkeypatch.delenv(_LEGACY_HISTORY_FLAG, raising=False)
    assert _history_gap(pre_turns=["List my reminders"]) == "engine_supported=false"
    assert (
        nb_engine_gap_reason(
            case_inputs={"prompt": "Yes", "preturns": ["Help me choose a layout"]},
            case_metadata={
                "area": "multi-turn",
                "engine_supported_when": _HISTORY_FLAG,
            },
            config=SimpleNamespace(engine="nb", test_model=None, mode="full_agent"),
        )
        == "engine_supported=false"
    )


def test_flag_off_document_turn_is_unsupported(
    eval_runtime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_daemon.eval.document_fixtures import materialize_eval_document

    monkeypatch.setenv(_FLAG, "off")
    source = materialize_eval_document(_DOC, tmp_path / "doc")
    out = asyncio.run(eval_runtime.run_turn("eval:doc", "Who?", inbound_document=source))

    assert out.reply.startswith("(eval unsupported on nb engine:")
    assert os.environ[_FLAG] == "off"