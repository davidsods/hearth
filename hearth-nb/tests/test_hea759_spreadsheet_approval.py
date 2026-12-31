"""A browser spreadsheet preview grants one sender permission to save one snapshot."""

import asyncio
import json
from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from hearth_nb.app import chat, load_settings
from hearth_nb.browser.backend import reset_browser_backend_for_tests, set_browser_backend_for_tests
from hearth_nb.channels.telegram import InboundMessage, deliver_turn
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb_dev.eval.browser_fixture import TABLE_URL, table_csv_browser


def check_preview_approval_saves_only_the_requesters_complete_table(tmp_path, monkeypatch):
    for key, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_HEARTH_DB": str(tmp_path / "hearth.db"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
        "HEARTH_OLLAMA_MODEL": "llama3.2",
        "HEARTH_INTENT_ROUTER": "hybrid",
        "HEARTH_NB_BROWSER_ENABLED": "1",
        "HEARTH_NB_BROWSER_ACTIONS_ENABLED": "0",
        "HEARTH_NB_BROWSER_TABLE_CSV_ENABLED": "1",
        "HEARTH_NB_THREAD_HISTORY_ENABLED": "1",
        "HEARTH_NB_REWRITE_ENABLED": "1",
        "HEARTH_NB_URL_PREFETCH_ENABLED": "0",
    }.items():
        monkeypatch.setenv(key, value)
    flag = "HEARTH_NB_BROWSER_TABLE_CSV_SAVE_ENABLED"
    monkeypatch.delenv(flag, raising=False)
    rows = [["Train", "Time"], *[[f"Train {i}", f"08:0{i}"] for i in range(1, 7)]]
    browser, events = table_csv_browser(rows)
    requests = []

    async def ollama_send(client, request, **kwargs):
        body = json.loads(request.content)
        requests.append(body)
        if not body.get("stream"):
            return httpx.Response(200, request=request, json={
                "choices": [{"message": {"content": '{"intent":"question_no_tools"}'}}],
            })
        chunk = {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "Ordinary answer."},
                               "finish_reason": "stop"}]}
        return httpx.Response(200, request=request, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
                              headers={"content-type": "text/event-stream"})

    async def exercise():
        settings = load_settings()
        gate = approval_gate_for(settings)
        root = Path(settings.data_dir).resolve()
        chat_id = "759"

        async def turn(text, sender="101", room=chat_id):
            return await chat(text, settings=settings, approval_gate=gate, chat_id=room,
                              user_id=sender, trace_channel="telegram")

        sent = []

        async def send(message):
            sent.append(message)

        async def deliver(text, room=chat_id, *, reply_target=None):
            count = len(sent)
            await deliver_turn(SimpleNamespace(send=send), settings, "", InboundMessage(
                channel="telegram", chat_id=room, sender_id="101", content=text,
                metadata={"reply_target_text": reply_target} if reply_target else None,
            ))
            assert len(sent) > count
            return sent[-1].content

        explicit = f"Save the table at {TABLE_URL} as a spreadsheet"

        def fresh_browser():
            fixture, _ = table_csv_browser(rows)
            set_browser_backend_for_tests(fixture)

        recent = "Save this table of train times as a spreadsheet"
        assert "disabled" in await turn(explicit)
        assert not events
        monkeypatch.setenv(flag, "1")
        assert "URL" in await turn(recent)
        assert "Train 6" in await turn(f"Show the table at {TABLE_URL} as CSV")
        assert "URL" in await turn(recent, "102")
        preview = await deliver(recent)
        pending = gate.get_pending(chat_id)
        assert pending is not None
        folder = root / "files" / chat_id
        paths = [line.removeprefix("Destination: ") for line in preview.splitlines()
                 if line.startswith("Destination: ")]
        assert len(paths) == 1, preview
        destination = Path(paths[0])
        assert destination.parent == folder and destination.suffix == ".csv"
        assert "Train,Time" in preview and "Train 5,08:05" in preview and "Train 6" not in preview
        assert not list(folder.glob("*.csv"))
        fresh_browser()
        assert "preview" in (await turn(explicit, room="761")).lower()
        assert "preview" in (await turn("Yes", room="761")).lower()
        assert not list((root / "files" / "761").glob("*.csv"))
        assert "original requester" in await turn("Yes", "102")
        assert "original chat" in await turn(f"yes:{pending.action_id}", room="760")
        assert "Reply Yes" in await turn("Y")
        assert not list(folder.glob("*.csv"))
        assert str(destination) in await deliver("Yes")
        assert destination.read_bytes() == "".join(f"{a},{b}\r\n" for a, b in rows).encode()
        destination.unlink()
        assert "already ended" in await turn(f"yes:{pending.action_id}")
        fresh_browser()
        assert "Spreadsheet preview" in await deliver(explicit)
        assert "cancel" in (await deliver("No")).lower()
        assert not list(folder.glob("*.csv"))
        fresh_browser()
        assert "Spreadsheet preview" in await deliver(explicit)
        expiring = gate.get_pending(chat_id)
        assert expiring is not None
        with closing(connect(tmp_path / "hearth.db")) as db, db:
            db.execute("UPDATE approvals SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
                       (expiring.action_id,))
        assert "expired" in (await deliver("Yes")).lower()
        assert not list(folder.glob("*.csv"))
        assert not requests
        assert await turn("What is the color of an orange?") == "Ordinary answer."
        assert requests and "Train 5" not in json.dumps(requests)
        assert await deliver("Translate this into French", reply_target=preview) == "Ordinary answer."
        assert "Train 5" not in json.dumps(requests)

    set_browser_backend_for_tests(browser)
    try:
        with patch.object(httpx.AsyncClient, "send", ollama_send):
            asyncio.run(exercise())
    finally:
        reset_browser_backend_for_tests()
