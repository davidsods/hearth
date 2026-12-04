"""HEA-77: local-only per-turn tracing."""

from __future__ import annotations

import json
import os
import sqlite3
import zipfile
from pathlib import Path

import pytest
from opentelemetry import trace as otel_trace
from pydantic_ai.models.test import TestModel

from hearth_daemon import tracing
from hearth_daemon.agent import build_agent
from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry

FAKE_TOKEN = "123456789:AAFakeTelegramTokenValue_abcdefghijk"
CHAT_ID = 987654321


@pytest.fixture(autouse=True)
def _fresh_runtimes():
    tracing._RUNTIMES.clear()
    yield
    for rt in list(tracing._RUNTIMES.values()):
        rt.store.close()
    tracing._RUNTIMES.clear()


def _settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        data_dir=tmp_path / "data",
        telegram_bot_token=FAKE_TOKEN,
        telegram_allowed_chat_ids=[CHAT_ID],
        ollama_model="llama3.2",
    )
    base.update(overrides)
    return Settings(**base)


def _service(settings: Settings) -> ConversationService:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    memory = MemoryStore(settings.sqlite_path())
    skills_dir = settings.data_dir / "skills"
    skills_dir.mkdir(exist_ok=True)
    return ConversationService(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=SkillRegistry(memory, skills_dir),
        agent=build_agent(settings),
        settings=settings,
    )


def _store(settings: Settings) -> tracing.TraceStore:
    rt = tracing.get_tracing(settings)
    assert rt is not None
    return rt.store


# --------------------------------------------------------------------------- redaction


def test_redactor_removes_token_secret_and_chat_id():
    red = tracing.Redactor(secrets=["sk-very-secret-key-123"], chat_ids=[str(CHAT_ID)])
    text = (
        f"token {FAKE_TOKEN} url https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage "
        f"key sk-very-secret-key-123 chat {CHAT_ID}"
    )
    out = red.text(text)
    assert FAKE_TOKEN not in out
    assert "sk-very-secret-key-123" not in out
    assert str(CHAT_ID) not in out
    assert "<CHAT_ID>" in out


def test_chat_ref_is_hashed():
    ref = tracing.chat_ref(f"telegram:{CHAT_ID}")
    assert ref.startswith("telegram:")
    assert str(CHAT_ID) not in ref


# --------------------------------------------------------------------------- full turn


async def test_turn_records_model_and_tool_calls(tmp_path):
    settings = _settings(tmp_path)
    svc = _service(settings)
    model = TestModel(call_tools=["list_preferences"], custom_output_text="All good.")
    result = await svc.handle_turn(str(CHAT_ID), "remember my favorite color is blue", model_override=model)
    assert result.trace_id
    trace = _store(settings).full_trace(result.trace_id)
    assert trace is not None
    assert trace["user_message"].startswith("remember my favorite color")
    assert trace["final_reply"]
    assert trace["intent"]
    assert trace["tool_profile"] == "no_web"
    assert trace["model"] == "llama3.2"
    assert trace["num_ctx"] == settings.ollama_num_ctx
    assert "list_preferences" in trace["tools_offered"]
    kinds = [s["kind"] for s in trace["spans"]]
    assert "model" in kinds and "tool" in kinds and "agent" in kinds
    model_span = next(s for s in trace["spans"] if s["kind"] == "model")
    assert model_span["attrs"]["input_tokens"] > 0
    assert model_span["duration_ms"] >= 0
    tool_span = next(s for s in trace["spans"] if s["kind"] == "tool")
    assert tool_span["attrs"]["tool"] == "list_preferences"
    assert "result" in tool_span["attrs"]
    # chat id never stored raw
    blob = json.dumps(trace)
    assert str(CHAT_ID) not in blob
    assert FAKE_TOKEN not in blob


async def test_tool_error_is_recorded(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    svc = _service(settings)

    import hearth_daemon.agent as agent_mod

    def _boom(*_a, **_k):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(agent_mod, "save_preference_tool_result", _boom)
    model = TestModel(call_tools=["save_preference"], custom_output_text="x")
    result = await svc.handle_turn(str(CHAT_ID), "remember my favorite color is blue", model_override=model)
    trace = _store(settings).full_trace(result.trace_id)
    assert trace is not None
    errors = [s for s in trace["spans"] if s["kind"] == "tool" and s["status"] == "error"]
    assert errors and "db exploded" in (errors[0]["error"] or "")
    # the turn still produced the friendly failure reply
    assert result.reply


async def test_secret_in_user_message_is_redacted(tmp_path):
    settings = _settings(tmp_path)
    svc = _service(settings)
    result = await svc.handle_turn(
        str(CHAT_ID),
        f"what is this token {FAKE_TOKEN} and my chat {CHAT_ID}",
        model_override=TestModel(call_tools=[], custom_output_text="ok"),
    )
    with sqlite3.connect(tracing.traces_db_path(settings)) as conn:
        dump = "\n".join(conn.iterdump())
    assert FAKE_TOKEN not in dump
    assert "AAFakeTelegramTokenValue" not in dump
    assert str(CHAT_ID) not in dump
    assert result.trace_id


async def test_retention_cap(tmp_path):
    settings = _settings(tmp_path, tracing_max_turns=3)
    svc = _service(settings)
    ids = []
    for i in range(5):
        r = await svc.handle_turn(
            str(CHAT_ID), f"hello number {i}", model_override=TestModel(call_tools=[], custom_output_text="hi")
        )
        ids.append(r.trace_id)
    turns = _store(settings).recent_turns(10)
    assert [t["trace_id"] for t in turns] == list(reversed(ids[-3:]))
    with sqlite3.connect(tracing.traces_db_path(settings)) as conn:
        n = conn.execute(
            "SELECT COUNT(*) FROM spans WHERE trace_id IN (?,?)", (ids[0], ids[1])
        ).fetchone()[0]
    assert n == 0


async def test_tracing_off_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_TRACING", "0")
    settings = _settings(tmp_path)
    assert settings.tracing_enabled is False
    svc = _service(settings)
    r = await svc.handle_turn(
        str(CHAT_ID), "hello", model_override=TestModel(call_tools=[], custom_output_text="hi")
    )
    assert r.reply
    assert r.trace_id == ""
    assert not tracing.traces_db_path(settings).exists()


async def test_tracing_failure_never_breaks_turn(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    svc = _service(settings)

    def _fail(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(tracing.TraceStore, "upsert_turn", _fail)
    monkeypatch.setattr(tracing.TraceStore, "insert_span", _fail)
    monkeypatch.setattr(tracing.TraceStore, "insert_event", _fail)
    r = await svc.handle_turn(
        str(CHAT_ID), "hello there", model_override=TestModel(call_tools=[], custom_output_text="hi!")
    )
    assert r.reply == "hi!"


def test_unwritable_store_disables_tracing(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    def _fail(*_a, **_k):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(tracing.TraceStore, "__init__", _fail)
    assert tracing.get_tracing(settings) is None
    with tracing.turn_trace(settings, source="t", channel="telegram", chat_id="1", user_message="x") as tt:
        assert tt.trace_id == ""
        tracing.trace_event("anything", a=1)


# --------------------------------------------------------------------------- local only


def test_no_remote_exporter_even_with_otel_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://collector.example.com:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://collector.example.com/v1/traces")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")
    monkeypatch.setenv("LOGFIRE_TOKEN", "pylf_fake")
    monkeypatch.setenv("LOGFIRE_SEND_TO_LOGFIRE", "true")
    settings = _settings(tmp_path)
    rt = tracing.get_tracing(settings)
    assert rt is not None
    procs = rt.span_processors()
    assert len(procs) == 1
    exporter = getattr(procs[0], "span_exporter", None)
    assert isinstance(exporter, tracing.LocalSqliteSpanExporter)
    # never installed globally
    assert otel_trace.get_tracer_provider() is not rt.provider


def test_tracing_module_imports_no_network_exporters():
    src = Path(tracing.__file__).read_text(encoding="utf-8")
    assert "opentelemetry.exporter" not in src
    assert "OTLPSpanExporter" not in src
    assert "logfire.configure(" not in src
    assert "set_tracer_provider(" not in src


def test_tracing_adds_no_tools(tmp_path, monkeypatch):
    from hearth_daemon.model_observability import registered_function_tool_names

    on = registered_function_tool_names(build_agent(_settings(tmp_path)))
    monkeypatch.setenv("HEARTH_TRACING", "0")
    off = registered_function_tool_names(build_agent(_settings(tmp_path / "off")))
    assert on == off


# --------------------------------------------------------------------------- viewers


async def test_cli_traces_list_and_detail(tmp_path, monkeypatch, capsys):
    settings = _settings(tmp_path)
    svc = _service(settings)
    r = await svc.handle_turn(
        str(CHAT_ID), "remember my favorite color is blue",
        model_override=TestModel(call_tools=["list_preferences"], custom_output_text="done"),
    )
    from hearth_daemon.traces_cli import run_traces

    monkeypatch.setenv("HEARTH_DATA_DIR", str(settings.data_dir))
    assert run_traces(["--last", "5"]) == 0
    out = capsys.readouterr().out
    assert r.trace_id[:12] in out
    assert run_traces(["--id", r.trace_id[:8]]) == 0
    detail = capsys.readouterr().out
    assert "model call #1" in detail and "tool call #1: list_preferences" in detail
    assert "num_ctx=" in detail
    assert str(CHAT_ID) not in detail and FAKE_TOKEN not in detail
    assert run_traces(["--last", "1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data[0]["trace_id"] == r.trace_id
    assert run_traces(["--id", "ffffffffdead"]) == 1


async def test_telegram_traces_command_owner_only(tmp_path):
    from hearth_daemon.traces_cli import telegram_traces_reply

    settings = _settings(tmp_path)
    svc = _service(settings)
    r = await svc.handle_turn(
        str(CHAT_ID), "hello", model_override=TestModel(call_tools=[], custom_output_text="hi")
    )
    assert telegram_traces_reply(settings, 111, "") is None  # not owner
    reply = telegram_traces_reply(settings, CHAT_ID, "")
    assert reply is not None and r.trace_id[:12] in reply
    assert len(reply) <= 4000
    detail = telegram_traces_reply(settings, CHAT_ID, r.trace_id[:10])
    assert detail is not None and "trace " in detail and len(detail) <= 4000
    assert str(CHAT_ID) not in detail
    unrestricted = _settings(tmp_path, telegram_allowed_chat_ids=[], telegram_allow_unrestricted=True)
    assert telegram_traces_reply(unrestricted, CHAT_ID, "") is None


def test_telegram_traces_long_decimal_prefix_is_id_lookup(tmp_path):
    """Regression: /traces 1234567890 must not be parsed as \"last N\" when N looks numeric."""
    from hearth_daemon.traces_cli import telegram_traces_reply

    settings = _settings(tmp_path)
    rt = tracing.get_tracing(settings)
    assert rt is not None
    trace_id = "1234567890abcdef1234567890abcdef"
    rt.store.upsert_turn(
        {
            "trace_id": trace_id,
            "started_at": 1.0,
            "source": "test",
            "status": "ok",
            "user_message": "hi",
        }
    )
    reply = telegram_traces_reply(settings, CHAT_ID, "1234567890")
    assert reply is not None
    assert trace_id in reply
    assert "/traces <id> for one turn in detail." not in reply


async def test_diagnostics_bundle_includes_traces_and_redacted_logs(tmp_path):
    from hearth_daemon.diagnostics import build_diagnostics_bundle

    settings = _settings(tmp_path)
    svc = _service(settings)
    await svc.handle_turn(
        str(CHAT_ID), "hello", model_override=TestModel(call_tools=[], custom_output_text="hi")
    )
    logs = settings.data_dir / "logs"
    logs.mkdir()
    (logs / "daemon.log").write_text(
        f"started with https://api.telegram.org/bot{FAKE_TOKEN}/getUpdates chat {CHAT_ID}\n",
        encoding="utf-8",
    )
    out = build_diagnostics_bundle(settings, out_dir=tmp_path / "out", traces=10)
    assert out.is_file()
    with zipfile.ZipFile(out) as zf:
        names = zf.namelist()
        assert "traces.json" in names
        assert any(n.startswith("logs/") for n in names)
        everything = "\n".join(zf.read(n).decode("utf-8", "replace") for n in names)
    assert FAKE_TOKEN not in everything
    assert "AAFakeTelegramTokenValue" not in everything
    assert str(CHAT_ID) not in everything
    assert json.loads(zipfile.ZipFile(out).read("traces.json"))


# --------------------------------------------------------------------------- evals


async def test_eval_rows_link_trace_ids(tmp_path):
    from hearth_daemon.eval.loader import load_dataset
    from hearth_daemon.eval.runner import EvalRunConfig, evaluate_dataset

    ds_path = Path(__file__).resolve().parents[1] / "evals" / "default.yaml"
    if not ds_path.is_file():
        pytest.skip("routing dataset missing")
    dataset = load_dataset(ds_path)
    first = dataset.cases[0].name
    settings = Settings(data_dir=tmp_path / "eval-data", ollama_model="llama3.2")
    config = EvalRunConfig(
        settings=settings,
        work_dir=tmp_path / "work",
        test_model=TestModel(custom_output_text="Hearth eval mock reply.", call_tools=[], seed=42),
    )
    _, rows, _, _, _ = await evaluate_dataset(dataset, config, repeat=1, case_filter={first})
    row = next(r for r in rows if r.name == first)
    if row.skipped:
        pytest.skip("first case skipped on main")
    assert row.trace_ids and all(row.trace_ids)
    store = tracing.open_store_readonly(tracing.traces_db_path(settings))
    assert store is not None
    trace = store.full_trace(row.trace_ids[0])
    assert trace is not None and trace["source"] == "eval"
    assert trace["label"] == first
