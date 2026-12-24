"""HEA-486 recall regressions with synthetic sources and provider replies."""

import asyncio
import json
import sqlite3

import pytest
from nanobot.providers.base import LLMResponse

from hearth_nb import app
from hearth_nb_dev.eval.notes_fixture import apply_notes_eval_fixture
from test_hea431_recall import APPLE_FLAG, HISTORY_FLAG, _apple_note, chat_settings, local_data  # noqa: F401


@pytest.mark.parametrize("body", [
    "Mia's recital: Thursday at 8 am for parking only.",
    "Mia's recital: Thursday at 8 am, for parking only.",
    "Mia's recital: Thursday at 8 am; for parking only.",
    "Mia's recital: Thursday at 8 am; parking only.",
    "Mia's recital: Thursday at 8 am; time applies to volunteers.",
    "Mia's recital: Thursday at 8 a.m. for parking only.",
    "Mia's recital: Thursday at 8 a.m. For parking only.",
    "Mia's recital: Thursday at 8 p.m. For parking only.",
    "Mia's recital: Thursday at 8 am in the school parking garage.",
    "Mia's recital: Thursday at 8 am in line for the school auditorium.",
    "Mia's recital: Thursday at 8 am at Will Call.",
    "Mia's recital: Thursday at 8 am in Case Of Rain",
    "Mia's recital: Thursday at 8 am in The Event Of Rain.",
    "Thursday at 8 am is when parking opens for Mia's recital.",
])
def test_logistics_and_conditions_do_not_become_recital_time(chat_settings, monkeypatch, body):
    monkeypatch.setenv(APPLE_FLAG, "1")
    _apple_note("Winter program", body)
    requests = []

    async def provider_chat(_provider, messages, *, tools):
        assert tools is None
        request = json.loads(messages[1]["content"])
        assert request["excerpts"] == [{"id": 1, "text": body}]
        requests.append(request)
        # Both passes make the same attribution error whenever the spans qualify.
        return LLMResponse(content=json.dumps({"evidence": [{
            "id": 1, "event": "Mia's recital", "time": "Thursday at 8 am",
        }]}))

    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider_chat)
    answer = asyncio.run(app.chat("When is Mia's recital?", settings=chat_settings, tool_pool=[]))
    assert "I didn't find an answer" in answer and "Thursday" not in answer
    assert requests
    if body.startswith("Thursday"):
        assert len(requests) == 2


@pytest.mark.parametrize("attribution", ["start time", "confirmed time", "confirmed start time", "scheduled start time"])
def test_qualified_parking_time_does_not_hide_actual_recital_time(chat_settings, monkeypatch, attribution):
    monkeypatch.setenv(APPLE_FLAG, "1")
    recital = f"Friday at 6:30 pm is the {attribution} for Mia's recital."
    _apple_note("Winter program", f"Mia's recital: Thursday at 8 am for parking only.\n{recital}")

    async def provider_chat(_provider, messages, *, tools):
        assert tools is None
        request = json.loads(messages[1]["content"])
        entry, = [row for row in request["excerpts"] if row["text"] == recital]
        return LLMResponse(content=json.dumps({"evidence": [{
            "id": entry["id"], "event": "Mia's recital", "time": "Friday at 6:30 pm",
        }]}))

    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider_chat)
    answer = asyncio.run(app.chat("When is Mia's recital?", settings=chat_settings, tool_pool=[]))
    assert f"“{recital}” — Apple Notes (Winter program, 2026-12-11)" in answer
    assert "Thursday" not in answer


@pytest.mark.parametrize("body, following", [
    ("Mia's recital is Thursday at 6 pm in the school auditorium.", ""),
    ("Mia's recital is Friday at 6 pm at 123 Main Street.", ""),
    ("Mia's recital is Thursday at 6 p.m.", " Programs are available at the door."),
    ("Mia’s recital starts Friday at 6 pm", "; programs are available at the door."),
])
def test_explicit_recital_time_preserves_its_citation(chat_settings, monkeypatch, body, following):
    monkeypatch.setenv(APPLE_FLAG, "1")
    _apple_note("Winter program", body + following)

    async def provider_chat(*_args, **_kwargs):
        pytest.fail("The direct recital time should work without the provider")

    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider_chat)
    answer = asyncio.run(app.chat("When is Mia's recital?", settings=chat_settings, tool_pool=[]))
    quoted = body.replace("’", "'")
    assert f"“{quoted}” — Apple Notes (Winter program, 2026-12-11)" in answer


def test_legacy_chat_fact_survives_three_newer_mentions(chat_settings, monkeypatch):
    monkeypatch.setenv(HISTORY_FLAG, "1")
    fact = "The garden shed marker is a violet triangle hand-painted on the lower hinge."
    with sqlite3.connect(chat_settings.data_dir / "hearth.db") as db:
        db.execute("""CREATE TABLE thread_messages (
            id INTEGER PRIMARY KEY, chat_id TEXT, role TEXT, content TEXT, created_at TEXT
        )""")
        db.executemany("INSERT INTO thread_messages VALUES (NULL, ?, 'user', ?, ?)", [
            ("fixture", fact, "2026-09-05"),
            ("fixture", "The garden shed marker came up again.", "2026-12-10"),
            ("fixture", "We mentioned the garden shed marker today.", "2026-12-11"),
            ("fixture", "Still discussing the garden shed marker.", "2026-12-12"),
            ("other", "The garden shed marker is a red circle.", "2026-12-13"),
        ])
        before = db.execute("SELECT * FROM thread_messages ORDER BY id").fetchall()

    async def provider_chat(*_args, **_kwargs):
        pytest.fail("Recall of the stored fact should work without the provider")

    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider_chat)
    answer = asyncio.run(app.chat(
        "Recall the garden shed marker", settings=chat_settings, chat_id="fixture", tool_pool=[],
    ))
    assert f"“{fact}” — Past chats (2026-09-05)" in answer
    assert answer.count("• ") == 3 and "red circle" not in answer
    with sqlite3.connect(chat_settings.data_dir / "hearth.db") as db:
        assert db.execute("SELECT * FROM thread_messages ORDER BY id").fetchall() == before


def test_title_only_decision_reaches_both_model_passes(chat_settings, monkeypatch):
    monkeypatch.setenv(APPLE_FLAG, "1")
    updates = [f"Kitchen remodel measurements update {i}." for i in range(8)]
    title = "Kitchen remodel decision"
    decision = "White cabinets are final."
    unrelated = "Membership renewal is due next month."
    status = "No final decision on flooring."
    apply_notes_eval_fixture({"notes_eval_messages": [
        *({"id": str(i), "title": "Measurements", "body": update, "modified_date": "2026-12-12"}
          for i, update in enumerate(updates)),
        {"id": "september", "title": title, "body": f"{decision} {unrelated} {status}",
         "modified_date": "2026-09-05"},
    ]})
    seen = set()
    checked = []

    async def provider_chat(_provider, messages, *, tools):
        assert tools is None
        assert title not in messages[1]["content"]
        assert unrelated not in messages[1]["content"]
        rows = json.loads(messages[1]["content"])["excerpts"]
        assert len(rows) <= 8 and all(row.keys() == {"id", "text"} for row in rows)
        if "independently establish" in messages[0]["content"]:
            checked.extend(row["text"] for row in rows)
            evidence = [row["id"] for row in rows if row["text"] == decision]
        else:
            seen.update(row["text"] for row in rows)
            evidence = [{"id": row["id"], "choice": "White cabinets"} for row in rows if row["text"] == decision]
        return LLMResponse(content=json.dumps({"evidence": evidence}))

    monkeypatch.setattr(app.HearthOllamaProvider, "chat", provider_chat)
    answer = asyncio.run(app.chat(
        "What did we decide about the kitchen remodel?", settings=chat_settings, tool_pool=[],
    ))
    assert seen == {decision, *updates}
    assert checked == [decision]
    assert f"“{decision}” — Apple Notes ({title}, 2026-09-05)" in answer
    assert "measurements update" not in answer and unrelated not in answer
