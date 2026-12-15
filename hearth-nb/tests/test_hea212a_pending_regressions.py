"""Run the pending YAML fixtures at the nb search and document boundaries."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from document_fixtures import build_text_pdf
from hearth_nb import app, web_search_runtime
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.types import InboundDocument
from hearth_nb.tools.web import SearchWebTool


DATASET = Path(__file__).resolve().parents[2] / "evals" / "regression-pending.yaml"


def _cases(ticket: str) -> list[dict]:
    cases = yaml.safe_load(DATASET.read_text(encoding="utf-8"))["cases"]
    return [case for case in cases if case["metadata"]["source"] == ticket]


def test_sf_weather_search_dispatches_san_francisco(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (case,) = _cases("HEA-209")
    inputs = case["inputs"]
    expected_query = case["metadata"]["expected_query"]
    (url,) = inputs["hermetic_search_urls"]
    assert url == inputs["web_fixture_url"]
    dispatched = []

    async def search(query: str, *, max_results: int) -> str:
        dispatched.append(query)
        if query != expected_query:
            return "Search returned no URLs."
        return f"Search results:\n{url}\n{inputs['web_fixture_html']}"

    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_SEARCH_READS_PAGE_ENABLED", raising=False)
    web_search_runtime.install_eval_web_transport(search=search)
    try:
        result = asyncio.run(SearchWebTool().execute(inputs["prompt"]))
    finally:
        web_search_runtime.clear_eval_web_transport()

    assert dispatched == [expected_query]
    for phrase in case["evaluators"][1]["HearthBehaviorCheck"]["require_substrings"]:
        assert phrase in str(result)


def _upload(
    case: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[InboundDocument, str, str, str]:
    """Write the case's upload and isolate settings; return it with its expectations."""
    inputs = case["inputs"]
    spec = inputs["document"]
    caption = inputs["prompt"]
    check = case["evaluators"][0]["HearthBehaviorCheck"]
    (needle,) = check["require_substrings"]
    (stub,) = check["forbid_substrings"]
    assert needle in spec["text"]
    assert needle not in caption

    path = tmp_path / spec["filename"]
    if spec["kind"] == "pdf":
        path.write_bytes(build_text_pdf([spec["text"]]))
    else:
        path.write_text(spec["text"], encoding="utf-8")
    document = InboundDocument(filename=path.name, file_key=path.name, path=path)

    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_OLLAMA_NUM_CTX", "4096")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    return document, caption, needle, stub


@pytest.mark.parametrize("case", _cases("HEA-210"), ids=lambda case: case["name"])
def test_document_reply_uses_the_uploaded_needle(
    case: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document, caption, needle, stub = _upload(case, tmp_path, monkeypatch)
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")

    async def chat(prompt: str, *, inbound_document_view=None, **kwargs) -> str:
        assert prompt == caption
        assert inbound_document_view is not None
        return inbound_document_view.excerpt

    monkeypatch.setattr(app, "chat", chat)
    settings = app.load_settings()
    chat_id = "document-regression"
    reply = asyncio.run(deliver_inbound_document_turn(settings, chat_id, caption, document))
    stored = document_memory_store(settings.data_dir).get_thread_document(chat_id)

    assert stub not in reply
    assert needle in reply
    assert stored is not None
    assert needle in "\n".join(stored.segments)


@pytest.mark.parametrize("case", _cases("HEA-210"), ids=lambda case: case["name"])
def test_document_flag_default_off_returns_stub_without_ingest(
    case: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document, caption, needle, stub = _upload(case, tmp_path, monkeypatch)
    monkeypatch.delenv("HEARTH_NB_DOCUMENT_QA_ENABLED", raising=False)

    async def chat(*args, **kwargs) -> str:
        pytest.fail("model must not be called while document Q&A is off")

    monkeypatch.setattr(app, "chat", chat)
    settings = app.load_settings()
    chat_id = "document-flag-off"
    reply = asyncio.run(deliver_inbound_document_turn(settings, chat_id, caption, document))

    assert stub in reply
    assert needle not in reply
    assert document_memory_store(settings.data_dir).get_thread_document(chat_id) is None
