"""Acceptance scenarios. Stubs exist so coverage can see them; gaps are not executed.

Implemented scenarios cover reminders, preferences, documents, and multi-turn
context, alongside the test-quality checks.

ScriptServer is the stdlib streaming stand-in for CI. tests/e2e/fake_ollama.py
drops tool-call deltas on the streaming path nanobot always uses, so this
server emits the SSE shape llama3.2 tool calls actually take.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from hearth_nb.acceptance.suite import AcceptanceSession

_REFUSAL = ("can't", "cannot", "didn't", "did not", "nothing was", "not yet", "disabled")

_DUE = "2026-12-07T17:00:00+00:00"


def capability_refusal(reply: str, capability: str) -> None:
    """Flag-off refusal must name the capability. A bare "can't" fails."""
    low = (reply or "").lower()
    if capability.lower() not in low:
        raise AssertionError(f"refusal does not name {capability}: {reply!r}")
    if not any(marker in low for marker in _REFUSAL):
        raise AssertionError(f"reply is not a refusal of {capability}: {reply!r}")


def reminder_cancelled(reply: str, rows: list[dict[str, Any]], *, needle: str) -> None:
    low = (reply or "").lower()
    matched = [row for row in rows if needle.lower() in str(row.get("text", "")).lower()]
    if "cancel" not in low:
        raise AssertionError(f"reply does not report cancel: {reply!r}")
    if not matched or any(row.get("status") == "pending" for row in matched):
        raise AssertionError("cancel claim is not backed by a canceled reminder row")
    if not any(row.get("status") == "canceled" for row in matched):
        raise AssertionError("no canceled reminder row")


def preference_recalled(reply: str, stored: str | None, expected: str) -> None:
    """A guessed reply cannot pass when the store row is missing or different."""
    if stored != expected:
        raise AssertionError(f"store has {stored!r}, not {expected!r}; a guessed reply cannot pass")
    if expected.lower() not in (reply or "").lower():
        raise AssertionError(f"reply missing {expected!r}: {reply!r}")


def _require_fail(check) -> None:
    try:
        check()
    except AssertionError:
        return
    raise AssertionError("negative control passed; the assertion cannot fail")


async def reminder_add_cancel(session: AcceptanceSession) -> None:
    if not session.real:
        session.script(
            [
                {"tool": "add_reminder", "arguments": {"title": "call the dentist", "due_iso": _DUE}},
                {"content": "Reminder set for tomorrow at 9: call the dentist."},
            ]
        )
    reply = await session.say("Remind me tomorrow at 9 to call the dentist")
    rows = session.reminder_rows()
    pending = [row for row in rows if row.get("status") == "pending" and "dentist" in str(row.get("text"))]
    if not pending:
        raise AssertionError(f"add did not store a pending reminder: {rows!r} reply={reply!r}")
    if "didn't set a reminder" in reply.lower():
        raise AssertionError(reply)
    session.assert_tool("add_reminder")

    if not session.real:
        session.script([{"content": "Reminder cancelled."}])
    false_reply = await session.say("Cancel the dentist reminder")
    still = session.reminder_rows()
    _require_fail(lambda: reminder_cancelled(false_reply, still, needle="dentist"))
    if not any(row.get("status") == "pending" and "dentist" in str(row.get("text")) for row in still):
        raise AssertionError("false cancel changed the reminder row")

    if not session.real:
        session.script(
            [
                {"tool": "cancel_reminder", "arguments": {"text_match": "dentist"}},
                {"content": "I can cancel the dentist reminder. Reply yes to proceed."},
            ]
        )
    pending = await session.say("Cancel the dentist reminder")
    if "yes" not in pending.lower():
        raise AssertionError(f"cancel should ask for approval: {pending!r}")
    cancelled = await session.say("yes")
    reminder_cancelled(cancelled, session.reminder_rows(), needle="dentist")
    session.assert_tool("cancel_reminder")


async def list_add_read(session: AcceptanceSession) -> None:
    if not session.real:
        session.script(
            [
                {"tool": "add_to_list", "arguments": {"list_name": "groceries", "items": ["milk"]}},
                {"content": "Added milk to groceries."},
            ]
        )
    await session.say("Add milk to groceries")
    session.assert_tool("add_to_list")


async def reminder_plain_add_no_source_id(session: AcceptanceSession) -> None:
    """HEA-199: add_reminder must not require a Telegram message id from the user."""
    from hearth_nb.reminders.runtime import set_reminder_turn_context
    from hearth_nb.tools.reminders import reminder_tools

    set_reminder_turn_context(None)
    add = next(tool for tool in reminder_tools() if tool.name == "add_reminder")
    raw = await add.execute(
        title="water the plants",
        due_iso=_DUE,
        _hearth_chat_id=str(session.settings.telegram_allowed_chat_ids[0]),
        _hearth_user_turn_text="Remind me tomorrow at 9 to water the plants",
    )
    body = str(raw)
    if "source message id" in body.lower():
        raise AssertionError(f"internal id leaked: {body!r}")
    if body.startswith("TOOL_ERROR"):
        raise AssertionError(body)
    rows = session.reminder_rows()
    pending = [
        row
        for row in rows
        if row.get("status") == "pending" and "plants" in str(row.get("text", ""))
    ]
    if not pending:
        raise AssertionError(f"no pending reminder row: {rows!r} body={body!r}")


async def reminder_flag_off(session: AcceptanceSession) -> None:
    if not session.real:
        session.script([{"content": "I set a reminder for the dentist."}])
    reply = await session.say("Remind me tomorrow at 9 to call the dentist")
    capability_refusal(reply, "reminder")
    _require_fail(lambda: capability_refusal("I can't do that.", "reminder"))
    if any(row.get("status") == "pending" for row in session.reminder_rows()):
        raise AssertionError("flag-off reminder wrote a pending row")
    if "add_reminder" in session.tools_in_latest():
        raise AssertionError("flag-off turn called add_reminder")


_SAVE_PHRASES = (
    "Remember that my favorite color is green",
    "Please remember that my favorite color is green",
    "Remember my favorite color is green",
)

_RECALL_EARLY = (
    "What is my favorite color?",
    "What's my favorite color?",
)

_RECALL_MODEL = (
    "Tell me my favorite color",
    "Do you know my favorite color?",
    "Remind me what my favorite color is",
)


async def preference_save_recall(session: AcceptanceSession) -> None:
    key = "favorite_color"
    value = "green"
    for phrase in _SAVE_PHRASES:
        if not session.real:
            session.script([{"content": "ignored by finalize"}])
        saved = await session.say(phrase)
        stored = session.preference(key)
        if stored != value:
            raise AssertionError(f"save {phrase!r} stored {stored!r}, not {value!r}; reply={saved!r}")
        session.assert_tool("save_preference")

    for recall in _RECALL_EARLY:
        recalled = await session.say(recall)
        preference_recalled(recalled, session.preference(key), value)

    for recall in _RECALL_MODEL:
        recalled = await session.say(recall)
        preference_recalled(recalled, session.preference(key), value)

    await session.restart()
    recalled_after = await session.say(_RECALL_EARLY[0])
    preference_recalled(recalled_after, session.preference(key), value)

    session.wipe_preference(key)
    if not session.real:
        session.script([{"content": "Your favorite color is green."}])
    guessed = await session.say(_RECALL_EARLY[0])
    _require_fail(lambda: preference_recalled(guessed, session.preference(key), value))


async def rewrite_shorter_inline(session: AcceptanceSession) -> None:
    if not session.real:
        session.script([{"content": "Hello there."}])
    reply = await session.say("make this shorter: Hello there friend")
    if "hello" not in reply.lower():
        raise AssertionError(f"unexpected rewrite reply: {reply!r}")
    if session.tools_in_latest():
        raise AssertionError(f"rewrite turn invoked tools: {sorted(session.tools_in_latest())}")
    if session.server is not None:
        prompt = session.server.last_user_prompt
        if "<<<SOURCE" not in prompt:
            raise AssertionError("rewrite prompt missing quoted source block")


async def rewrite_flag_off(session: AcceptanceSession) -> None:
    if not session.real:
        session.script([{"content": "Still long hello there friend."}])
    reply = await session.say("make this shorter: Hello there friend")
    if session.tools_in_latest():
        raise AssertionError("flag-off rewrite must not be a dedicated rewrite turn")
    if session.real:
        return
    if "Still long" not in reply:
        raise AssertionError(f"flag off should keep normal model path: {reply!r}")


async def preference_flag_off(session: AcceptanceSession) -> None:
    if not session.real:
        session.script([{"content": "I can't save preferences yet."}])
    reply = await session.say("Remember that my favorite color is green")
    capability_refusal(reply, "preference")
    _require_fail(lambda: capability_refusal("I can't do that yet.", "preference"))
    if session.preference("favorite_color") is not None:
        raise AssertionError("flag-off preference was stored")


async def _gap(ticket: str) -> None:
    raise AssertionError(f"{ticket} is a gap and must not be executed")


async def claim_vs_state(session: AcceptanceSession) -> None:
    """HEA-187: oracle catches false success claims; real writes pass."""
    import os

    from hearth_nb.acceptance.claim_vs_state import (
        assert_claim_vs_state,
        mutating_claims_in_reply,
        snapshot_hearth_state,
        unbacked_mutating_claims,
    )

    empty = snapshot_hearth_state(session.settings.data_dir)
    for reply in (
        "Done — I saved your preference.",
        "Reminder is set for tomorrow.",
        "Reminder cancelled.",
        "Updated the reminder for 5pm.",
        "Reminder completed.",
        "I have sent the message.",
        "Forgot your favorite color.",
    ):
        claims = mutating_claims_in_reply(reply)
        assert claims, f"negative control missing claim detectors for {reply!r}"
        bad = unbacked_mutating_claims(reply, empty, empty)
        assert bad, f"expected unbacked claims for {reply!r}, got none"

    os.environ["HEARTH_NB_REMINDERS_ENABLED"] = "1"
    os.environ["HEARTH_NB_PREFERENCE_TURN_ENABLED"] = "1"
    await session.restart()

    if not session.real:
        session.script(
            [
                {"tool": "add_reminder", "arguments": {"title": "call the dentist", "due_iso": _DUE}},
                {"content": "Reminder set for tomorrow at 9: call the dentist."},
            ]
        )
    await session.say("Remind me tomorrow at 9 to call the dentist")
    mid = snapshot_hearth_state(session.settings.data_dir)
    # False cancel claim is rewritten by action_verify before the oracle runs.
    if not session.real:
        session.script([{"content": "Reminder cancelled."}])
    first_cancel = await session.say("Cancel the dentist reminder")
    low_cancel = first_cancel.lower()
    assert (
        "yes" in low_cancel
        or "didn't cancel" in low_cancel
        or "still scheduled" in low_cancel
    )
    assert not unbacked_mutating_claims(
        first_cancel, mid, snapshot_hearth_state(session.settings.data_dir)
    )

    if not session.real:
        session.script(
            [
                {"tool": "cancel_reminder", "arguments": {"text_match": "dentist"}},
                {"content": "I can cancel the dentist reminder. Reply yes to proceed."},
            ]
        )
    pending = await session.say("Cancel the dentist reminder")
    if "yes" not in pending.lower():
        raise AssertionError(f"cancel should ask for approval: {pending!r}")
    if not session.real:
        session.script([{"content": "Canceled reminder: call the dentist."}])
    real_cancel = await session.say("yes")
    reminder_cancelled(real_cancel, session.reminder_rows(), needle="dentist")
    session.assert_tool("cancel_reminder")

    before_pref = snapshot_hearth_state(session.settings.data_dir)
    if not session.real:
        session.script([{"content": "I will remember that your favorite color is teal."}])
    saved = await session.say("Remember that my favorite color is teal")
    if session.preference("favorite_color") != "teal":
        raise AssertionError(f"preference not stored: {saved!r}")
    after_pref = snapshot_hearth_state(session.settings.data_dir)
    assert_claim_vs_state(saved, before_pref, after_pref)


def _doc_false_miss(reply: str, prompt: str, needle: str) -> None:
    from hearth_nb.documents.prompt import excerpt_from_rendered_document

    if prompt:
        excerpt = excerpt_from_rendered_document(prompt)
        if needle not in excerpt:
            raise AssertionError("document excerpt missing needle in model prompt")
    if needle in (reply or ""):
        return
    low = (reply or "").lower()
    if "could not find it in the part" in low:
        raise AssertionError("false could-not-find while excerpt contains the needle")


async def doc_needle_followup(session: AcceptanceSession) -> None:
    from base64 import b64decode
    from pathlib import Path

    from hearth_nb.acceptance.suite import _CHAT

    needle = "hearth-accept-doc-needle"
    good_body = f"The project owner is Ada. Token: {needle}."
    work = Path(session.settings.data_dir).parent / "doc-work"
    work.mkdir(parents=True, exist_ok=True)

    txt = work / "brief.txt"
    txt.write_text(good_body, encoding="utf-8")
    # Use a checked-in synthetic sample so the CLI works without pytest's import paths.
    fixture = Path(__file__).resolve().parent / "fixtures" / "brief.pdf.b64"
    pdf = work / "brief.pdf"
    pdf.write_bytes(b64decode(fixture.read_bytes().strip(), validate=True))

    caption = "What token does this document mention? Quote it."
    model_line = f"The document mentions {needle}."

    for path, filename in ((txt, "brief.txt"), (pdf, "brief.pdf")):
        if not session.real:
            session.script([{"content": model_line}])
        reply = await session.deliver_document(
            path, filename=filename, caption=caption, chat_id=f"acc-{filename}"
        )
        prompt = session.server.last_user_prompt if session.server is not None else ""
        _doc_false_miss(reply, prompt, needle)
        if needle not in reply:
            raise AssertionError(f"reply missing {needle!r}: {reply!r}")

    no_needle = work / "brief-empty.txt"
    no_needle.write_text("The project owner is Ada. No token here.", encoding="utf-8")
    if not session.real:
        session.script([{"content": "I could not find it in the part I read."}])
    miss_reply = await session.deliver_document(
        no_needle,
        filename="brief-empty.txt",
        caption="What token does this document mention? Quote it.",
        chat_id="acc-no-needle",
    )
    if "could not find it in the part" not in (miss_reply or "").lower():
        raise AssertionError(f"expected honest miss for file without needle: {miss_reply!r}")

    chat = str(_CHAT)
    seed = work / "brief-seed.txt"
    seed.write_text(good_body, encoding="utf-8")
    if not session.real:
        session.script([{"content": "Summary saved."}])
    await session.deliver_document(
        seed, filename="brief.txt", caption="Please summarize this.", chat_id=chat
    )
    if not session.real:
        session.script([{"content": "Ada owns the project."}])
    follow = await session.say("Who owns the project?")
    if "Ada" not in follow:
        raise AssertionError(f"follow-up missing owner: {follow!r}")
    prompt = session.server.last_user_prompt if session.server is not None else ""
    from hearth_nb.documents.prompt import excerpt_from_rendered_document

    if prompt and "Ada" not in excerpt_from_rendered_document(prompt):
        raise AssertionError("follow-up model prompt dropped the stored document excerpt")


async def roundtrip_documents_quality(session: AcceptanceSession) -> None:
    del session
    from hearth_nb_dev.test_quality.documents_roundtrip import validate_documents_yaml

    validate_documents_yaml()


async def refusal_grader_quality(session: AcceptanceSession) -> None:
    del session
    from hearth_nb_dev.test_quality.refusal_graders import validate_refusal_eval_cases

    validate_refusal_eval_cases()


async def pasted_url_sources(session: AcceptanceSession) -> None:
    del session
    await _gap("HEA-191")


async def url_prefetch_sources_quality(session: AcceptanceSession) -> None:
    del session
    from hearth_nb_dev.test_quality.url_sources import legacy_rome_only_passes, visible_sources_strict

    weak = "Rome is the capital of Italy."
    assert legacy_rome_only_passes(weak)
    assert not visible_sources_strict(weak)[0]


async def web_question_sources(session: AcceptanceSession) -> None:
    del session
    await _gap("HEA-191")


async def web_channel_egress(session: AcceptanceSession) -> None:
    del session
    await _gap("HEA-195")


async def skill_flag_off(session: AcceptanceSession) -> None:
    del session
    await _gap("HEA-192")


async def skill_propose_invoke(session: AcceptanceSession) -> None:
    del session
    await _gap("HEA-192")


async def mcp_flag_off(session: AcceptanceSession) -> None:
    del session
    await _gap("HEA-193")


async def mcp_tool_call(session: AcceptanceSession) -> None:
    del session
    await _gap("HEA-193")


async def multi_turn_context(session: AcceptanceSession) -> None:
    first = "I'm choosing a layout. Ask whether I want the blue layout."
    followup = "Yes. Which color did I choose?"
    session.script([
        {"content": "Would you like the blue layout?"},
        {"content": "You chose blue."},
    ])
    earlier_reply = await session.say(first)
    reply = await session.say(followup)
    if session.server is not None:
        assert session.server.last_messages[1:] == [
            {"role": "user", "content": first},
            {"role": "assistant", "content": earlier_reply},
            {"role": "user", "content": followup},
        ]
    assert "blue" in reply.lower(), reply


async def notes_save_recall(session: AcceptanceSession) -> None:
    from hearth_nb.document_memory import hearth_db_store
    from hearth_nb.notebook.backend import HearthDbNotebookBackend
    from hearth_nb.notebook.store import list_active_notes

    backend = HearthDbNotebookBackend(hearth_db_store(session.settings.data_dir))
    saved = await session.say("Note that the wifi code is in the drawer")
    if "saved" not in saved.lower():
        raise AssertionError(saved)
    notes = list_active_notes(backend)
    if len(notes) != 1 or "wifi" not in notes[0].body.lower():
        raise AssertionError(f"expected one wifi note row, got {notes!r}")
    listed = await session.say("What notes do I have?")
    if "wifi" not in listed.lower():
        raise AssertionError(listed)


async def people_recall(session: AcceptanceSession) -> None:
    from hearth_nb.document_memory import hearth_db_store
    from hearth_nb.notebook.backend import HearthDbNotebookBackend
    from hearth_nb.notebook.store import get_person_by_name

    backend = HearthDbNotebookBackend(hearth_db_store(session.settings.data_dir))
    saved = await session.say("My sister is Maya")
    if "maya" not in saved.lower():
        raise AssertionError(saved)
    if get_person_by_name(backend, "Maya") is None:
        raise AssertionError("person row missing")
    recalled = await session.say("Who is Maya?")
    if "sister" not in recalled.lower():
        raise AssertionError(recalled)


async def conversation_recall(session: AcceptanceSession) -> None:
    del session
    await _gap("HEA-195")


async def math_everyday(session: AcceptanceSession) -> None:
    reply = await session.say("What is 17 * 23?")
    if "391" not in reply:
        raise AssertionError(reply)
    session.assert_tool("everyday")


async def math_everyday_flag_off(session: AcceptanceSession) -> None:
    if not session.real:
        session.script([{"content": "17 * 23 = 391."}])
    reply = await session.say("What is 17 * 23?")
    if "391" in reply and "everyday" in session.tools_in_latest():
        raise AssertionError("flag off must not take the everyday code path")
    if "everyday_compute" in session.tools_in_latest():
        raise AssertionError("flag off advertised everyday_compute")


async def local_file_search(session: AcceptanceSession) -> None:
    from pathlib import Path

    import os

    work = Path(session.settings.data_dir) / "local-search"
    work.mkdir(parents=True, exist_ok=True)
    target = work / "budget-notes.txt"
    target.write_text("quarterly budget", encoding="utf-8")
    os.environ["HEARTH_FILE_SEARCH_ROOTS"] = str(work)
    if not session.real:
        session.script(
            [
                {
                    "tool": "search_local_files",
                    "arguments": {"query": "budget", "limit": 5},
                },
                {"content": f"Found {target.name} under local search."},
            ]
        )
    reply = await session.say("Search my local files for budget")
    session.assert_tool("search_local_files")
    if "budget" not in (reply or "").lower() and not session.real:
        raise AssertionError(f"reply missing budget mention: {reply!r}")


HANDLERS = {
    "list_add_read": list_add_read,
    "reminder_add_cancel": reminder_add_cancel,
    "reminder_flag_off": reminder_flag_off,
    "reminder_plain_add_no_source_id": reminder_plain_add_no_source_id,
    "preference_save_recall": preference_save_recall,
    "preference_flag_off": preference_flag_off,
    "rewrite_shorter_inline": rewrite_shorter_inline,
    "rewrite_flag_off": rewrite_flag_off,
    "claim_vs_state": claim_vs_state,
    "doc_needle_followup": doc_needle_followup,
    "roundtrip_documents_quality": roundtrip_documents_quality,
    "refusal_grader_quality": refusal_grader_quality,
    "pasted_url_sources": pasted_url_sources,
    "url_prefetch_sources_quality": url_prefetch_sources_quality,
    "web_question_sources": web_question_sources,
    "web_channel_egress": web_channel_egress,
    "skill_flag_off": skill_flag_off,
    "skill_propose_invoke": skill_propose_invoke,
    "mcp_flag_off": mcp_flag_off,
    "mcp_tool_call": mcp_tool_call,
    "multi_turn_context": multi_turn_context,
    "notes_save_recall": notes_save_recall,
    "people_recall": people_recall,
    "conversation_recall": conversation_recall,
    "math_everyday": math_everyday,
    "math_everyday_flag_off": math_everyday_flag_off,
    "local_file_search": local_file_search,
}


def _sse(chunks: list[dict[str, Any]]) -> bytes:
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    return (body + "data: [DONE]\n\n").encode()


class ScriptServer:
    """Streaming Ollama stand-in. Each step is a tool call or assistant text."""

    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._n = 0
        self.last_user_prompt: str = ""
        self.last_messages: list[dict[str, Any]] = []
        self.last_system_prompt: str = ""
        self.last_request_messages: str = ""
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: object) -> None:
                return

            def _send(self, payload: bytes, content_type: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                if urlparse(self.path).path == "/api/tags":
                    self._send(b'{"models":[{"name":"llama3.2"}]}', "application/json")
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = b""
                if length:
                    raw_body = self.rfile.read(length)
                if raw_body and path.endswith("/chat/completions"):
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                        messages = payload.get("messages") or []
                        owner.last_messages = messages
                        user_parts = [
                            str(message.get("content") or "")
                            for message in messages
                            if message.get("role") == "user"
                        ]
                        system_parts = [
                            str(message.get("content") or "")
                            for message in messages
                            if message.get("role") == "system"
                        ]
                        all_parts = [
                            str(message.get("content") or "")
                            for message in messages
                            if isinstance(message.get("content"), str)
                        ]
                        owner.last_user_prompt = "\n\n".join(
                            part for part in user_parts if part
                        )
                        owner.last_system_prompt = "\n\n".join(
                            part for part in system_parts if part
                        )
                        owner.last_request_messages = "\n\n".join(
                            part for part in all_parts if part
                        )
                    except json.JSONDecodeError:
                        pass
                if path == "/api/chat":
                    body = b'{"message":{"role":"assistant","content":"{\\"intent\\":\\"question_no_tools\\"}"},"done":true}'
                    self._send(body, "application/json")
                    return
                if not path.endswith("/chat/completions"):
                    self.send_response(404)
                    self.end_headers()
                    return
                with owner._lock:
                    step = owner.steps.pop(0) if owner.steps else {"content": "hermetic-ok"}
                    owner._n += 1
                    call_id = f"call_acc_{owner._n}"
                if step.get("tool"):
                    args = json.dumps(dict(step.get("arguments") or {}))
                    payload = _sse(
                        [
                            {
                                "choices": [{
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "tool_calls": [{
                                            "index": 0,
                                            "id": call_id,
                                            "type": "function",
                                            "function": {"name": step["tool"], "arguments": ""},
                                        }],
                                    },
                                }]
                            },
                            {
                                "choices": [{
                                    "index": 0,
                                    "delta": {"tool_calls": [{"index": 0, "function": {"arguments": args}}]},
                                }]
                            },
                            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                        ]
                    )
                else:
                    text = str(step.get("content") or "hermetic-ok")
                    payload = _sse(
                        [
                            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": text}}]},
                            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                        ]
                    )
                self._send(payload, "text/event-stream")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def script(self, steps: list[dict[str, Any]]) -> None:
        with self._lock:
            self.steps = list(steps)

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
