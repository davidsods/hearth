"""Document-needle exemption on top of main-line generic credential redaction."""

from __future__ import annotations

import time

import pytest

from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.secret_redaction import (
    is_document_needle_exempt_value,
    redact_credentials,
    redact_secrets,
)
from hearth_nb.watch.privacy import url_has_credentials, watch_url_label
from urllib.parse import urlsplit

_ROUNDTRIP_DOC_TOKEN = "hearth-roundtrip-doc-txt"
_FAKE_HEX = "a3f9b6e4c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6"
_FAKE_XOXD = "xoxd-" + ("a" * 220)
_FAKE_JWT_LABELED = (
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_FAKE_AMZ_QUERY = (
    "https://example.com/s3?X-Amz-Security-Token="
    + ("F" * 180)
)


def assert_fully_redacted(out: str, secret: str, *, min_suffix: int = 4) -> None:
    assert secret not in out
    for index in range(len(secret)):
        suffix = secret[index:]
        if len(suffix) >= min_suffix:
            assert suffix not in out, f"leaked suffix {suffix!r} in {out!r}"


def test_document_needle_exempt_predicate() -> None:
    assert is_document_needle_exempt_value(_ROUNDTRIP_DOC_TOKEN)
    assert not is_document_needle_exempt_value("fixture-request")
    assert not is_document_needle_exempt_value(_FAKE_HEX)


def test_roundtrip_doc_token_survives_labeled_and_finalize() -> None:
    body = f"Token: {_ROUNDTRIP_DOC_TOKEN}\n"
    assert f"Token: {_ROUNDTRIP_DOC_TOKEN}" in redact_secrets(body)
    out = finalize_turn_reply(
        "What is the Token value in this document?",
        f"Token: {_ROUNDTRIP_DOC_TOKEN}",
        tool_results=[],
    )
    assert out == f"Token: {_ROUNDTRIP_DOC_TOKEN}"


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        (f"token={_FAKE_HEX}", _FAKE_HEX),
        (f"token: {_FAKE_XOXD}", _FAKE_XOXD),
        ("token=AKIAIOSFODNN7EXAMPLE,next", "AKIAIOSFODNN7EXAMPLE"),
        ("api_key=ASIAIOSFODNN7EXAMPLE.done", "ASIAIOSFODNN7EXAMPLE"),
        ("access_token=abc123", "abc123"),
        ('https://example.com/x?token="abc123quoted"', "abc123quoted"),
        ("https://example.com/x?x=1&api-key=abc123", "abc123"),
        ("https://example.com/x?x=1;token=abc123semi", "abc123semi"),
        (_FAKE_AMZ_QUERY, "F" * 180),
        ('password="hunter2!', "hunter2"),
        ("password: hunter2&More!", "hunter2&More!"),
        (f"token=auth-{_FAKE_JWT_LABELED}", _FAKE_JWT_LABELED),
        ("token=stderr-secret", "stderr-secret"),
    ],
)
def test_mainline_redaction_regressions_stay_masked(raw: str, secret: str) -> None:
    out = redact_secrets(raw)
    assert_fully_redacted(out, secret)
    assert "REDACTED" in out


def test_password_escaped_quotes_still_masked() -> None:
    raw = r'password="first\"last"'
    out = redact_credentials(raw)
    assert "last" not in out or "REDACTED" in out
    assert "first" not in out
    assert "REDACTED" in out


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/download/token=abc123",
        "https://example.com/download/access_token=abc123",
        "https://example.com/download/x;token=abc123",
        "https://example.com/download/token%3Dabc123",
    ],
)
def test_watch_rejects_credential_paths(url: str) -> None:
    assert url_has_credentials(urlsplit(url)) is True
    labeled = watch_url_label(url)
    assert "abc123" not in labeled
    assert "/download/token=abc123" not in labeled


def test_redact_credentials_stays_fast_on_long_text() -> None:
    filler = "harmless line without credentials. " * 250
    sample = filler + f"Token: {_ROUNDTRIP_DOC_TOKEN}"
    started = time.perf_counter()
    out = redact_credentials(sample)
    assert time.perf_counter() - started < 0.2
    assert _ROUNDTRIP_DOC_TOKEN in out