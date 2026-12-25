"""HEA-522: the Telegram log filter keeps dict arguments usable and still hides the token."""

import logging

import pytest

from hearth_nb.channels.telegram import _SecretLogFilter
from hearth_nb.flags import flag_env_value

TOKEN = "99887766:SYNTHETICsyntheticSYNTHETICsynthetic"


@pytest.mark.parametrize(("message", "args", "expected"), [
    ("page %(page)d of %(file)s", ({"page": 2, "file": f"bot{TOKEN}"},), "page 2 of bot<REDACTED>"),
    ("%s took %d ms", (TOKEN, 5), "<REDACTED> took 5 ms"),
    ("plain", (), "plain"),
    ("empty %s", ({},), "empty {}"),
])
def test_arguments_still_format_without_the_token(message, args, expected):
    given = [dict(arg) if isinstance(arg, dict) else arg for arg in args]
    record = logging.LogRecord("pypdf", logging.WARNING, __file__, 1, message, args, None)
    assert _SecretLogFilter((TOKEN,)).filter(record)
    assert record.getMessage() == expected
    assert list(args) == given  # the caller's dict is left alone


def test_pairing_flag_is_registered(monkeypatch):
    monkeypatch.delenv("HEARTH_NB_TELEGRAM_PAIRING", raising=False)
    assert not flag_env_value("HEARTH_NB_TELEGRAM_PAIRING")
    monkeypatch.setenv("HEARTH_NB_TELEGRAM_PAIRING", "on")
    assert flag_env_value("HEARTH_NB_TELEGRAM_PAIRING")
