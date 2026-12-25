"""HEA-519: an unattended mail or calendar report always comes from a real read (synthetic data)."""

from __future__ import annotations

import pytest
from nanobot.agent.tools.base import ToolResult
from nanobot.providers.base import LLMResponse
from test_hea336_scheduled_runner import _call, _Fake, _job, _run, _script, env  # noqa: F401

from hearth_nb.scheduled_tasks.read_first import sources_needed

INVENTED = "You have 2 emails that need a reply: Ada Phantom and Bo Phantom."
MAIL_ASK = "search my email for messages that need a reply from me"


@pytest.fixture(autouse=True)
def readers_on(monkeypatch):
    for name in ("MAIL_READ", "CALENDAR_READ"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")


def say(text: str) -> LLMResponse:
    return LLMResponse(content=text, finish_reason="stop")


def test_answer_without_a_read_is_dropped_and_the_mail_is_read(env, monkeypatch) -> None:  # noqa: F811
    mail = _Fake("mail_list_recent", "Sam Chen: Juniper workshop")
    seen = _script(monkeypatch, say(INVENTED), say("Sam Chen is waiting for a reply."))
    result = _run(_job(MAIL_ASK), [mail], env)
    assert result.reply == "Sam Chen is waiting for a reply." and len(mail.calls) == 1
    assert "Phantom" not in str(seen[1])  # the invented draft never goes back to the model


def test_a_run_that_read_the_mail_is_unchanged(env, monkeypatch) -> None:  # noqa: F811
    mail = _Fake("mail_list_recent", "Sam Chen: Juniper workshop")
    seen = _script(monkeypatch, _call("mail_list_recent", {}), say("Sam Chen wrote."))
    assert _run(_job(MAIL_ASK), [mail], env).reply == "Sam Chen wrote."
    assert len(mail.calls) == 1 and len(seen) == 2


def test_each_named_source_is_read(env, monkeypatch) -> None:  # noqa: F811
    mail, calendar = _Fake("mail_list_recent", "Sam Chen: Juniper"), _Fake("list_calendar_events", "10:00 Standup")
    _script(monkeypatch, _call("mail_list_recent", {}), say(INVENTED), say("Standup at 10. Sam wrote."))
    assert _run(_job("brief me on my calendar and my email"), [mail, calendar], env).reply == "Standup at 10. Sam wrote."
    assert len(mail.calls) == 1 and calendar.calls == [{}]


def test_calendar_keeps_the_day_in_the_request(env, monkeypatch) -> None:  # noqa: F811
    calendar = _Fake("list_calendar_events", "9:00 Dentist")
    _script(monkeypatch, say("Nothing tomorrow."), say("Dentist at 9."))
    assert _run(_job("tell me what's on my calendar tomorrow"), [calendar], env).reply == "Dentist at 9."
    assert calendar.calls == [{}]  # the reader takes the day from the request itself


def test_failed_read_says_so_instead_of_guessing(env, monkeypatch) -> None:  # noqa: F811
    class Broken(_Fake):
        async def execute(self, **kw) -> ToolResult:
            self.calls.append(kw)
            raise OSError("mail unavailable")

    mail = Broken("mail_list_recent")
    _script(monkeypatch, say(INVENTED))
    assert _run(_job(MAIL_ASK), [mail], env).reply == "I couldn't check your mail this time."
    assert len(mail.calls) == 1


def test_no_reader_says_so_instead_of_guessing(env, monkeypatch) -> None:  # noqa: F811
    _script(monkeypatch, say(INVENTED))
    assert _run(_job(MAIL_ASK), [], env).reply == "I couldn't check your mail this time."


@pytest.mark.parametrize(("text", "sources"), [
    (MAIL_ASK, ["mail"]), ("tell me which emails need a reply", ["mail"]), ("summarize my inbox", ["mail"]), ("give me my agenda", ["calendar"]),
    ("tell me about my meetings and my work email", ["mail", "calendar"]), ("tell me the weather", []), ("search the web for train strikes", []),
    ("email a@example.com that I am running late", []), ("give me a dinner idea", []),
])
def test_only_mail_and_calendar_requests_need_a_read(text, sources) -> None:
    assert sources_needed(text) == sources
