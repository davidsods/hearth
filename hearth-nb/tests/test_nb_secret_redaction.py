"""hearth-nb credential redaction (HEA-165 / documents round-trip needle tokens)."""

from __future__ import annotations

import time

import pytest

from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.secret_redaction import redact_credentials, redact_secrets
from hearth_nb.watch.privacy import url_has_credentials
from urllib.parse import urlsplit

_ROUNDTRIP_DOC_TOKEN = "hearth-roundtrip-doc-txt"
_FAKE_SK = "sk-test-roundtrip-redaction-only"
_FAKE_SK_QUOTED = "sk-proj-fake-quoted-api-key-for-tests-only"
_FAKE_GHP = "ghp_FakeGitHubPatForRedactionTestsOnly12"
_FAKE_GHO = "gho_fakeGitHubOauthTokenForTestsOnlySuffix"
_FAKE_GITHUB_PAT = "github_pat_11AAAAAFakeGitHubPatForTestsOnly"
_FAKE_SLACK = "xoxb-fake-slack-token-for-redaction-tests"
_FAKE_AWS_ID = "AKIAIOSFODNN7EXAMPLE"
_FAKE_AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYFAKEKEY"
_FAKE_AIZA = "AIzaSyD-FAKE_GOOGLE_API_KEY_FOR_TESTS_ONLY"
_FAKE_TELEGRAM_LABELED = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcde"
_FAKE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_FAKE_JWT_TRAILING_HYPHEN = (
    "eyJhbGciOiJIUzI1NiJ9."
    "eyJzdWIiOiIxIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c-"
)
_FAKE_PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEpAIBAAKCAQEAfake\n"
    "-----END RSA PRIVATE KEY-----"
)
_FAKE_HIGH_ENTROPY = "pA55w0rd-SuperSecret-Entropy-Example"
_SHORT_PASSWORD = "hunter2!"
_SHORT_PWD = "Summer2024"


def assert_credential_fully_redacted(out: str, secret: str, *, min_suffix: int = 4) -> None:
    assert secret not in out
    for start in range(len(secret)):
        suffix = secret[start:]
        if len(suffix) < min_suffix:
            continue
        assert suffix not in out, f"leaked suffix {suffix!r} in {out!r}"


def test_roundtrip_doc_token_survives_in_document_line() -> None:
    body = f"Hearth round-trip fixture.\nToken: {_ROUNDTRIP_DOC_TOKEN}\n"
    out = redact_secrets(body)
    assert f"Token: {_ROUNDTRIP_DOC_TOKEN}" in out
    assert "<REDACTED>" not in out


def test_roundtrip_doc_token_survives_in_model_reply() -> None:
    reply = _ROUNDTRIP_DOC_TOKEN
    assert redact_secrets(reply) == reply


def test_finalize_turn_reply_keeps_labeled_roundtrip_doc_token() -> None:
    labeled_reply = f"Token: {_ROUNDTRIP_DOC_TOKEN}"
    out = finalize_turn_reply(
        "What is the Token value in this document?",
        labeled_reply,
        tool_results=[],
    )
    assert out == labeled_reply
    assert "<REDACTED>" not in out


def test_labeled_real_credential_formats_are_scrubbed() -> None:
    cases = (
        (f"api_key: {_FAKE_SK}", _FAKE_SK),
        (f'api_key="{_FAKE_SK_QUOTED}"', _FAKE_SK_QUOTED),
        (f"Token= {_FAKE_GHP}", _FAKE_GHP),
        (f"token= {_FAKE_GHO}", _FAKE_GHO),
        (f"secret: {_FAKE_GITHUB_PAT}", _FAKE_GITHUB_PAT),
        (f"password={_FAKE_HIGH_ENTROPY}", _FAKE_HIGH_ENTROPY),
        (f"api-key: {_FAKE_SLACK}", _FAKE_SLACK),
        (f"token: {_FAKE_AWS_ID}", _FAKE_AWS_ID),
        (f"api_key: {_FAKE_AWS_SECRET}", _FAKE_AWS_SECRET),
        (f"token: {_FAKE_AIZA}", _FAKE_AIZA),
        (f"Token: {_FAKE_TELEGRAM_LABELED}", _FAKE_TELEGRAM_LABELED),
        (f"api_key={_FAKE_JWT}", _FAKE_JWT),
        (f"password: {_SHORT_PASSWORD}", _SHORT_PASSWORD),
        (f"pwd={_SHORT_PWD}", _SHORT_PWD),
    )
    for raw, needle in cases:
        out = redact_secrets(raw)
        assert_credential_fully_redacted(out, needle)
        assert "REDACTED" in out

    key_block_out = redact_credentials(f"config dump:\n{_FAKE_PRIVATE_KEY}\nend")
    assert "BEGIN RSA PRIVATE KEY" not in key_block_out
    assert "<REDACTED_PRIVATE_KEY>" in key_block_out

    jwt_only = redact_credentials(f"value is {_FAKE_JWT_TRAILING_HYPHEN} done")
    assert_credential_fully_redacted(jwt_only, _FAKE_JWT_TRAILING_HYPHEN)
    assert "<REDACTED>" in jwt_only


@pytest.mark.parametrize(
    ("url", "needle"),
    [
        ("https://example.com/report?token=supersecret123", "supersecret123"),
        ("https://example.com/a?token=abc&key=sealed-query", "sealed-query"),
        ("https://example.com/a?x=1&api_key=z9fakequeryapikey", "z9fakequeryapikey"),
        ("https://example.com/a?refresh_token=z9xqf7valueonly", "z9xqf7valueonly"),
    ],
)
def test_credential_named_query_params_redacted(url: str, needle: str) -> None:
    out = redact_secrets(url)
    assert_credential_fully_redacted(out, needle)
    assert "=<REDACTED>" in out


def test_watch_rejects_credential_bearing_url_paths() -> None:
    url = "https://example.com/download/token=fake-path-secret-value"
    assert url_has_credentials(urlsplit(url)) is True


def test_redact_credentials_linear_on_long_benign_text() -> None:
    filler = "plain sentence without credentials " * 250  # ~8k chars
    sample = filler + f"Token: {_ROUNDTRIP_DOC_TOKEN}"
    started = time.perf_counter()
    out = redact_credentials(sample)
    elapsed = time.perf_counter() - started
    assert f"Token: {_ROUNDTRIP_DOC_TOKEN}" in out
    assert elapsed < 0.2


def test_existing_telegram_and_bearer_redaction_unchanged() -> None:
    fake_secret = "AAFakeTestTokenForLoggingRedactionOnlyxxxxxxxx"
    fake_id = "123456789"
    fake_token = f"{fake_id}:{fake_secret}"
    url = f"https://api.telegram.org/bot{fake_token}/getUpdates"
    redacted = redact_secrets(url)
    assert_credential_fully_redacted(redacted, fake_secret)
    assert f"bot{fake_id}:[REDACTED]" in redacted

    bearer = "Authorization: Bearer EAAFakeMetaTokenForTestsOnly12345"
    redacted_bearer = redact_secrets(bearer)
    assert_credential_fully_redacted(redacted_bearer, "EAAFakeMetaTokenForTestsOnly12345")
    assert "Bearer <REDACTED>" in redacted_bearer