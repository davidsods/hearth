"""Replay messages after a page was read, with recorded model output and fake Calendar, Reminders and Notes (HEA-428)."""

import os
import sys
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote

_EMPTY = {"title": "", "date_text": "", "start_text": "", "end_text": "", "zone_text": "", "place": "", "several": False, "first_line": 0, "last_line": 0}


@contextmanager
def use_page_save_eval_fixture(metadata):
    script = metadata.get("page_save")
    if not script:
        yield None
        return

    if script.get("archive"):
        if repeat := script.get("repeat_page_text"):
            from hearth_nb.browser.backend import FakeBrowserBackend, set_browser_backend_for_tests

            set_browser_backend_for_tests(FakeBrowserBackend(
                fixtures={"example.com": "<h1>Sample Order Confirmation</h1>" + "<p>Sample item</p>" * repeat},
            ))
        if script.get("pdf"):
            with _pdf_browser_fixture() as pdf:
                yield _archive_replay(script["turns"], pdf=pdf)
        else:
            yield _archive_replay(script["turns"])
        return

    from hearth_nb import apple_reminders, calendar_write, page_save
    from hearth_nb.app import chat
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.tools import apple_notes

    responses = deque(script.get("structured", ()))
    calendar, reminders = calendar_write.FakeCalendarWriteBackend(), apple_reminders.FakeAppleRemindersBackend()

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate({**_EMPTY, **responses.popleft()})

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` phrases, then how many events, reminders and notes exist."""
        for turn in script["turns"]:
            pending = gate.get_pending(chat_id)
            text = f"{turn['say']}:{pending.action_id}" if pending and turn["say"] in {"yes", "no"} else turn["say"]
            reply = await chat(text, settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
            assert all(phrase in reply for phrase in turn["reply"]), reply
            assert not any(phrase in reply for phrase in turn.get("never", ())), reply
            made = {"events": len(calendar.events), "reminders": len(reminders.writes), "notes": len(apple_notes._TEST_NOTES_ROWS or ())}
            assert made == {kind: turn.get(kind, 0) for kind in made}, made
            if pending := gate.get_pending(chat_id):
                mark_confirm_delivered_after_send(gate, chat_id, pending.action_id, user_id=chat_id, sent_text=reply)
        assert not responses, "Unused structured responses"
        if pending := gate.get_pending(chat_id):  # repeats share one approval store
            await chat(f"no:{pending.action_id}", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)

    names = ("CALENDAR_WRITE", "APPLE_REMINDERS", "APPLE_NOTES", "APPLE_NOTES_WRITE")
    env = {f"HEARTH_NB_{name}_ENABLED": "1" for name in names} | {"HEARTH_USER_TIMEZONE": "America/New_York"}
    calendar_write.set_calendar_write_backend_for_tests(calendar)
    apple_reminders.set_apple_reminders_backend_for_tests(reminders)
    apple_notes.set_apple_notes_fixture_for_tests(())
    page_save._PAGES.clear()
    try:
        with patch.dict(os.environ, env), patch("hearth_nb.research_ollama.ollama_json_chat", respond):
            yield replay
    finally:
        page_save._PAGES.clear()
        calendar_write.set_calendar_write_backend_for_tests(None)
        apple_reminders.set_apple_reminders_backend_for_tests(None)
        apple_notes.set_apple_notes_fixture_for_tests(None)


_PDF_FIXTURE_BYTES = b"%PDF-1.4\nSynthetic renderer output\n%%EOF\n"


@contextmanager
def _pdf_browser_fixture():
    """Replace only Playwright, including on eval hosts without the package."""
    page = AsyncMock()
    page.pdf.return_value = _PDF_FIXTURE_BYTES
    browser = AsyncMock()
    browser.new_page.return_value = page
    playwright = MagicMock()
    playwright.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
    sdk = SimpleNamespace(Error=RuntimeError, async_playwright=lambda: playwright)
    module_name = "playwright.async_api"
    original = sys.modules.get(module_name)
    sys.modules[module_name] = sdk
    try:
        yield page.pdf
    finally:
        if original is None:
            del sys.modules[module_name]
        else:
            sys.modules[module_name] = original


def _archive_replay(turns, *, pdf=None):
    async def replay(settings, gate, chat_id):
        from hearth_nb.app import chat
        from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

        root = Path(settings.data_dir).resolve()
        archive = root / "browser-archive" / ("chat-" + quote(chat_id, safe=""))
        outside = root / "outside-archive"
        extension = ".pdf" if pdf is not None else ".md"

        def archives():
            return set(root.rglob(f"*{extension}"))

        before = archives()
        previewed = None
        try:
            for turn in turns:
                pending = gate.get_pending(chat_id)
                sender = turn.get("sender", chat_id)
                target = "another-chat" if turn.get("other_chat") else chat_id
                text = turn["say"]
                if turn.get("bound"):
                    assert pending is not None
                    text = f"{text}:{pending.action_id}"
                if turn.get("symlink"):
                    outside.mkdir()
                    archive.parent.mkdir(exist_ok=True)
                    archive.symlink_to(outside, target_is_directory=True)
                if pdf is not None:
                    pdf.reset_mock(side_effect=True)
                    if turn.get("render_failure"):
                        pdf.side_effect = RuntimeError("Synthetic Chromium failure")
                reply = await chat(text, settings=settings, approval_gate=gate, chat_id=target, user_id=sender)
                if pdf is not None:
                    if turn.get("saved") or turn.get("render_failure"):
                        pdf.assert_awaited()
                    elif not turn.get("symlink"):
                        pdf.assert_not_awaited()
                assert all(phrase in reply for phrase in turn["reply"]), (turn, reply)
                assert "fixture-secret" not in reply
                if turn.get("inspect_approval"):
                    approval = gate.get_pending(chat_id)
                    assert approval is not None
                    row = gate._approval_row_by_id(approval.action_id)
                    assert row is not None and row.args.keys() == {"capture_ref", "destination"}
                    assert Path(row.args["destination"]).parent == archive
                    stored = repr(row)
                    for value in ("Sample Order Confirmation", "Order TEST-539", "example.com", "Captured at"):
                        assert value not in stored, stored
                if pdf is not None and turn.get("preview"):
                    approval = gate.get_pending(chat_id)
                    assert approval is not None
                    previewed = Path(approval.payload["destination"])
                    assert previewed.parent == archive and previewed.suffix == extension and str(previewed) in reply
                created = archives() - before
                if pdf is not None and turn.get("saved"):
                    assert created == {previewed} and str(previewed) in reply
                    assert previewed.read_bytes() == _PDF_FIXTURE_BYTES
                elif turn.get("saved"):
                    assert len(created) == 1, created
                    (path,) = created
                    assert path.parent == archive and str(path) in reply
                    body = path.read_text(encoding="utf-8")
                    for value in ("Sample Order Confirmation", "Order TEST-539", "Two sample notebooks",
                                  "https://example.com/confirmation"):
                        assert value in body, body
                    assert "fixture-secret" not in body and "HEARTH_UNTRUSTED_PAGE" not in body
                    captured = next(line.removeprefix("Captured at: ") for line in body.splitlines()
                                    if line.startswith("Captured at: "))
                    assert datetime.fromisoformat(captured).utcoffset() == timedelta(0)
                else:
                    assert not created, created
                if pdf is not None:
                    assert not set(root.rglob(".page-*"))
                    if outside.exists():
                        assert not list(outside.iterdir())
                if turn.get("deliver", True) and target == sender == chat_id:
                    if pending := gate.get_pending(chat_id):
                        mark_confirm_delivered_after_send(gate, chat_id, pending.action_id, user_id=chat_id,
                                                          sent_text=reply, message_ids=[1])
        finally:
            if archive.is_symlink():
                archive.unlink()
                outside.rmdir()
            for path in archives() - before:
                path.unlink()

    return replay
