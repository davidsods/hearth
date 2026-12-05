"""HEA-139 part 2: tracing stays local and redacts secrets before traces.db writes."""

from __future__ import annotations

import socket
import sqlite3
from pathlib import Path

import pytest

from hearth_nb import tracing as nb_tracing
from hearth_nb.app import HearthSettings, load_settings

FAKE_TELEGRAM_TOKEN = "123456789:AAFakeTelegramTokenValue_abcdefghijk"
FAKE_SK_KEY = "sk-very-secret-key-123-for-traces"
CHAT_ID = "987654321"


@pytest.fixture(autouse=True)
def _fresh_tracing_runtimes() -> None:
    nb_tracing._RUNTIMES.clear()
    yield
    for rt in list(nb_tracing._RUNTIMES.values()):
        rt.store.close()
    nb_tracing._RUNTIMES.clear()


@pytest.fixture(autouse=True)
def _loopback_ollama_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))


def _settings(tmp_path: Path) -> HearthSettings:
    base = load_settings()
    return HearthSettings(
        ollama_base_url=base.ollama_base_url,
        ollama_model=base.ollama_model,
        ollama_num_ctx=base.ollama_num_ctx,
        ollama_api_key=FAKE_SK_KEY,
        ollama_keep_alive=base.ollama_keep_alive,
        ollama_preload_on_startup=base.ollama_preload_on_startup,
        ollama_reasoning_effort=base.ollama_reasoning_effort,
        data_dir=tmp_path / "data",
        intent_router_mode=base.intent_router_mode,
        tracing_enabled=True,
        tracing_max_turns=base.tracing_max_turns,
        tracing_max_mb=base.tracing_max_mb,
        telegram_allowed_chat_ids=(int(CHAT_ID),),
    )


def test_default_tracing_has_no_network_exporter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """OTEL_* / LOGFIRE_* env vars must not add a remote exporter (when OTel SDK is present)."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://collector.example.com:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://collector.example.com/v1/traces")
    monkeypatch.setenv("OTEL_TRACES_EXPORTER", "otlp")
    monkeypatch.setenv("LOGFIRE_TOKEN", "pylf_fake")
    monkeypatch.setenv("LOGFIRE_SEND_TO_LOGFIRE", "true")
    rt = nb_tracing.get_tracing(_settings(tmp_path))
    assert rt is not None
    procs = rt.span_processors()
    if not nb_tracing._OTEL_OK:
        assert procs == []
        return
    otel_trace = pytest.importorskip("opentelemetry.trace")
    assert len(procs) == 1
    exporter = getattr(procs[0], "span_exporter", None)
    assert isinstance(exporter, nb_tracing.LocalSqliteSpanExporter)
    assert otel_trace.get_tracer_provider() is not rt.provider
    assert rt.provider is not None
    resource = getattr(rt.provider, "resource", None)
    if resource is not None:
        attrs = resource.attributes or {}
        assert attrs.get("service.name") == "hearth-nb"


def test_tracing_module_imports_no_network_exporters() -> None:
    src = Path(nb_tracing.__file__).read_text(encoding="utf-8")
    assert "opentelemetry.exporter" not in src
    assert "OTLPSpanExporter" not in src
    assert "logfire.configure(" not in src
    assert "set_tracer_provider(" not in src


def test_traced_turn_survives_blocked_remote_connect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A traced turn must not need remote sockets when tracing is on."""
    real_connect = socket.socket.connect

    def _connect(self: socket.socket, address: object) -> None:
        host = address[0] if isinstance(address, tuple) and address else ""
        if str(host) not in ("127.0.0.1", "::1", "localhost", ""):
            raise OSError("blocked non-loopback connect for privacy test")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", _connect)
    settings = _settings(tmp_path)
    rt = nb_tracing.get_tracing(settings)
    assert rt is not None
    user = f"say hi; token {FAKE_TELEGRAM_TOKEN} key {FAKE_SK_KEY}"
    reply = f"ok {FAKE_TELEGRAM_TOKEN} {FAKE_SK_KEY}"
    trace_id = ""
    with rt.turn(source="hearth-nb", channel="hearth-nb", chat_id=CHAT_ID, user_message=user) as tt:
        assert tt.enabled
        trace_id = tt.trace_id
        tt.final_reply = reply
        red = rt.redactor
        rt.store.insert_span(
            {
                "trace_id": trace_id,
                "span_id": "tool1",
                "parent_span_id": None,
                "name": "running tool",
                "kind": "tool",
                "started_at": tt.started_at,
                "duration_ms": 1.0,
                "status": "ok",
                "error": None,
                "attrs": {
                    "tool": "list_preferences",
                    "arguments": red.text({"q": FAKE_SK_KEY}, nb_tracing.MAX_MESSAGE_CHARS),
                    "result": red.text(f"prefs {FAKE_TELEGRAM_TOKEN}", nb_tracing.MAX_MESSAGE_CHARS),
                },
            }
        )
    trace = rt.store.full_trace(trace_id)
    assert trace is not None
    assert trace["user_message"]


def test_trace_db_redacts_planted_secrets(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    rt = nb_tracing.get_tracing(settings)
    assert rt is not None
    user = f"my token is {FAKE_TELEGRAM_TOKEN} and api_key={FAKE_SK_KEY}"
    reply = f"echo {FAKE_TELEGRAM_TOKEN} and {FAKE_SK_KEY}"
    with rt.turn(source="hearth-nb", channel="hearth-nb", chat_id=CHAT_ID, user_message=user) as tt:
        tt.final_reply = reply
        red = rt.redactor
        rt.store.insert_span(
            {
                "trace_id": tt.trace_id,
                "span_id": "tool1",
                "parent_span_id": None,
                "name": "running tool",
                "kind": "tool",
                "started_at": tt.started_at,
                "duration_ms": 1.0,
                "status": "ok",
                "error": None,
                "attrs": {
                    "tool": "list_preferences",
                    "arguments": red.text(user, nb_tracing.MAX_MESSAGE_CHARS),
                    "result": red.text(reply, nb_tracing.MAX_MESSAGE_CHARS),
                },
            }
        )
    db_path = nb_tracing.traces_db_path(settings)
    with sqlite3.connect(db_path) as conn:
        dump = "\n".join(conn.iterdump())
    assert FAKE_TELEGRAM_TOKEN not in dump
    assert "AAFakeTelegramTokenValue" not in dump
    assert FAKE_SK_KEY not in dump
    assert "[REDACTED]" in dump or "<REDACTED>" in dump
    assert str(CHAT_ID) not in dump