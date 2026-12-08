"""HEA-222: document Q&A grounding strips invented tokens (hermetic)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from hearth_nb.documents.grounding import (
    enforce_document_answer_grounding,
    invented_document_strings,
    strip_invented_document_content,
)
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.types import InboundDocument
from hearth_nb.app import load_settings
from hearth_nb_dev.test_quality.documents_roundtrip import grade_document_reply_no_invented_strings
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_DATASET = Path(__file__).resolve().parents[2] / "evals" / "hea222-document-grounding.yaml"
_ROUNDTRIP = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "roundtrip"
_INVENTED = "1234567890abcdef"
_NEEDLE = "hearth-roundtrip-doc-pdf"


def _settings_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_mixed_line_keeps_grounded_text_when_one_invented_number() -> None:
    doc = f"Recorded token: {_NEEDLE}"
    invented_only = "4242"
    reply = f"The token in the file is {_NEEDLE}, batch {invented_only}."
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="What token?"
    )
    assert invented_only in invented
    stripped = strip_invented_document_content(reply, invented)
    assert _NEEDLE in stripped
    assert invented_only not in stripped
    assert "batch" in stripped


def test_same_line_needle_and_labeled_invented_token_keeps_needle() -> None:
    doc = f"Token: {_NEEDLE}"
    reply = f"{_NEEDLE} Token string: \"{_INVENTED}\""
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="What token?"
    )
    stripped = strip_invented_document_content(reply, invented)
    assert _NEEDLE in stripped
    assert _INVENTED not in stripped
    assert "Token string" not in stripped


def test_entirely_invented_line_is_dropped() -> None:
    doc = f"Token: {_NEEDLE}"
    reply = f"{_INVENTED}\nOnly real value: {_NEEDLE}"
    invented = invented_document_strings(
        reply, document_excerpt=doc, user_text="What token?"
    )
    stripped = strip_invented_document_content(reply, invented)
    assert _INVENTED not in stripped
    assert stripped == f"Only real value: {_NEEDLE}"


def test_invented_hex_token_is_detected() -> None:
    doc = f"Token: {_NEEDLE}"
    reply = f"{_NEEDLE}\nToken string: \"{_INVENTED}\""
    assert _INVENTED in invented_document_strings(reply, document_excerpt=doc, user_text="needle?")


def test_needle_only_reply_passes_grounding() -> None:
    doc = f"Token: {_NEEDLE}"
    reply = _NEEDLE
    out, retry = enforce_document_answer_grounding(
        reply, document_excerpt=doc, user_text="What token?"
    )
    assert out == reply
    assert retry is False


def test_invented_token_stripped_without_retry() -> None:
    doc = f"Token: {_NEEDLE}"
    reply = f"{_NEEDLE}\n\nToken string: \"{_INVENTED}\""
    out, retry = enforce_document_answer_grounding(
        reply, document_excerpt=doc, user_text="What token?"
    )
    assert _INVENTED not in out
    assert _NEEDLE in out
    assert retry is False


def test_scripted_model_invented_token_removed_from_pipeline_reply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    bad = f"{_NEEDLE}\nToken string: \"{_INVENTED}\""
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": bad}]))
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    fixture = _ROUNDTRIP / "hearth-roundtrip-sample.pdf"
    copy = tmp_path / fixture.name
    copy.write_bytes(fixture.read_bytes())
    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings,
            "hea222-pdf",
            "What token string appears in this PDF? Reply with only that token.",
            InboundDocument(
                filename=copy.name,
                file_key="hea222",
                path=copy,
                declared_bytes=copy.stat().st_size,
            ),
        )
    )
    assert _NEEDLE in reply
    assert _INVENTED not in reply


def test_scripted_model_correct_needle_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": _NEEDLE}]))
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    path = tmp_path / "token.txt"
    path.write_text(f"Token: {_NEEDLE}\n", encoding="utf-8")
    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings,
            "hea222-txt",
            "What is the token?",
            InboundDocument(
                filename=path.name,
                file_key="txt",
                path=path,
                declared_bytes=path.stat().st_size,
            ),
        )
    )
    assert _NEEDLE in reply
    assert "could not find" not in reply.lower()


def test_hea222_eval_yaml_case_document_grader() -> None:
    payload = yaml.safe_load(_DATASET.read_text(encoding="utf-8"))
    case = next(c for c in payload["cases"] if c["name"] == "hea222_roundtrip_pdf_no_invented_token")
    spec = case["inputs"]["document"]
    path = _ROUNDTRIP / "hearth-roundtrip-sample.pdf"
    doc_text = spec["text"]
    mock_reply = case["metadata"]["mock_reply"]
    grounded, _ = enforce_document_answer_grounding(
        mock_reply,
        document_excerpt=doc_text,
        user_text=case["inputs"]["prompt"],
        allow_retry=False,
    )
    ok, reason = grade_document_reply_no_invented_strings(
        grounded,
        document_text=doc_text,
        user_text=case["inputs"]["prompt"],
        required_substrings=case["evaluators"][1]["HearthBehaviorCheck"][
            "require_substrings"
        ],
        forbid_substrings=case["evaluators"][1]["HearthBehaviorCheck"][
            "forbid_substrings"
        ],
    )
    assert ok, reason
    assert path.is_file()


def test_hea252_eval_yaml_dangling_sales_total_grader(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED", "1")
    payload = yaml.safe_load(_DATASET.read_text(encoding="utf-8"))
    case = next(
        c for c in payload["cases"] if c["name"] == "hea252_dangling_sales_column_total_no_invented_value"
    )
    doc_text = case["inputs"]["document"]["text"]
    mock_reply = case["metadata"]["mock_reply"]
    grounded, _ = enforce_document_answer_grounding(
        mock_reply,
        document_excerpt=doc_text,
        user_text=case["inputs"]["prompt"],
        allow_retry=False,
    )
    behavior = case["evaluators"][1]["HearthBehaviorCheck"]
    ok, reason = grade_document_reply_no_invented_strings(
        grounded,
        document_text=doc_text,
        user_text=case["inputs"]["prompt"],
        required_substrings=behavior["require_substrings"],
        forbid_substrings=behavior["forbid_substrings"],
    )
    assert ok, reason
    assert "could not find" in grounded.lower()