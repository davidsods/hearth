"""Archive a synthetic receipt through chat and open the published PDF."""

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from unicodedata import normalize
from urllib.parse import quote

import pytest
from nanobot.providers.base import LLMResponse, ToolCallRequest
from pypdf import PdfReader

from hearth_nb.app import HearthOllamaProvider, chat, load_settings
from hearth_nb.browser.backend import FakeBrowserBackend, reset_browser_backend_for_tests, set_browser_backend_for_tests
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send


def test_confirmed_browser_receipt_is_saved_as_readable_pdf(tmp_path, monkeypatch):
    # Preserve access to the installed browser when the test isolates HOME.
    playwright = pytest.importorskip("playwright.sync_api", reason="PDF integration needs installed Playwright")
    with playwright.sync_playwright() as driver:
        executable = Path(driver.chromium.executable_path)
    if not executable.is_file():
        if os.environ.get("HEARTH_REQUIRE_CHROMIUM") == "1":
            pytest.fail("The installed Playwright Chromium is required")
        pytest.skip("PDF integration needs the Playwright Chromium installation")
    browser_cache = next(parent.parent for parent in executable.parents if parent.name.startswith("chromium-"))
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(browser_cache))
    monkeypatch.setattr("tiktoken.get_encoding", Mock(side_effect=OSError("Synthetic test without token downloads")))
    for key, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_HEARTH_DB": str(tmp_path / "hearth.db"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_TRACING": "0",
        "HEARTH_NB_BROWSER_ENABLED": "1",
        "HEARTH_NB_BROWSER_ARCHIVE_ENABLED": "0",
        "HEARTH_NB_BROWSER_ARCHIVE_PDF_ENABLED": "1",
        "HEARTH_NB_URL_PREFETCH_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)

    url = "https://example.com/confirmation"
    receipt = "Order TEST-735 for two notebooks"
    literal = "&lt;em&gt;Paid in full&lt;/em&gt;"
    set_browser_backend_for_tests(FakeBrowserBackend(fixtures={
        "example.com": f"<h1>Sample Order Confirmation</h1><p>{receipt}</p><p>{literal}</p>",
    }))
    model = AsyncMock(side_effect=[
        LLMResponse(None, [ToolCallRequest("open", "browser_open", {"url": url})]),
        LLMResponse("Sample Order Confirmation"),
        LLMResponse("No archive was offered."),
    ])
    monkeypatch.setattr(HearthOllamaProvider, "chat", model)
    monkeypatch.setattr(HearthOllamaProvider, "chat_stream", model)

    settings = load_settings()
    gate = approval_gate_for(settings)
    chat_id, user_id = "receipt:chat", "receipt-owner"
    folder = Path(settings.data_dir).resolve() / "browser-archive" / ("chat-" + quote(chat_id, safe=""))

    async def say(text):
        return await chat(text, settings=settings, approval_gate=gate, chat_id=chat_id, user_id=user_id)

    async def archive_receipt():
        assert "Sample Order Confirmation" in await say(f"Use your browser to open {url} and tell me the heading.")
        prompt = await say("Save this receipt as a PDF.")
        approval = gate.get_pending(chat_id)
        assert approval is not None, prompt
        destination = Path(approval.payload["destination"])
        assert destination.parent == folder and destination.suffix == ".pdf" and str(destination) in prompt
        assert not folder.exists()
        mark_confirm_delivered_after_send(gate, chat_id, approval.action_id, user_id=user_id, sent_text=prompt, message_ids=[1])

        result = await say(f"yes:{approval.action_id}")
        assert f"Saved PDF archive to {destination}" in result
        assert list(folder.iterdir()) == [destination]
        with destination.open("rb") as handle:
            pdf = PdfReader(handle)
            text = normalize("NFKC", "\n".join(page.extract_text() for page in pdf.pages))
        assert receipt in text and literal in text and url in text

    try:
        asyncio.run(archive_receipt())
    finally:
        reset_browser_backend_for_tests()
