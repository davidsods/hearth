"""hearth-nb credential redaction (HEA-165 / documents round-trip needle tokens)."""

from __future__ import annotations

from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.secret_redaction import redact_credentials, redact_secrets

_ROUNDTRIP_DOC_TOKEN = "hearth-roundtrip-doc-txt"
_FAKE_SK = "sk-test-roundtrip-redaction-only"
_FAKE_GHP = "ghp_FakeGitHubPatForRedactionTestsOnly12"
_FAKE_GITHUB_PAT = "github_pat_11AAAAAFakeGitHubPatForTestsOnly"
_FAKE_SLACK = "xoxb-fake-slack-token-for-redaction-tests"
_FAKE_AWS_ID = "AKIAIOSFODNN7EXAMPLE"
_FAKE_TELEGRAM_LABELED = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcde"
_FAKE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
_FAKE_PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEpAIBAAKCAQEAfake\n"
    "-----END RSA PRIVATE KEY-----"
)
_FAKE_HIGH_ENTROPY = "pA55w0rd-SuperSecret-Entropy-Example"


def test_roundtrip_doc_token_survives_in_document_line() -> None:
    body = f"Hearth round-trip fixture.\nToken: {_ROUNDTRIP_DOC_TOKEN}\n"
    out = redact_secrets(body)
    assert f"Token: {_ROUNDTRIP_DOC_TOKEN}" in out
    assert "<REDACTED>" not in out


def test_roundtrip_doc_token_survives_in_model_reply() -> None:
    reply = _ROUNDTRIP_DOC_TOKEN
    assert redact_secrets(reply) == reply


def test_finalize_turn_reply_keeps_roundtrip_doc_token() -> None:
    out = finalize_turn_reply(
        "What is the Token value in this document?",
        _ROUNDTRIP_DOC_TOKEN,
        tool_results=[],
    )
    assert out == _ROUNDTRIP_DOC_TOKEN


def test_labeled_real_credential_formats_are_scrubbed() -> None:
    cases = (
        (f"api_key: {_FAKE_SK}", _FAKE_SK),
        (f"Token= {_FAKE_GHP}", _FAKE_GHP),
        (f"secret: {_FAKE_GITHUB_PAT}", _FAKE_GITHUB_PAT),
        (f"password={_FAKE_HIGH_ENTROPY}", _FAKE_HIGH_ENTROPY),
        (f"api-key: {_FAKE_SLACK}", _FAKE_SLACK),
        (f"token: {_FAKE_AWS_ID}", _FAKE_AWS_ID),
        (f"Token: {_FAKE_TELEGRAM_LABELED}", _FAKE_TELEGRAM_LABELED),
        (f"api_key={_FAKE_JWT}", _FAKE_JWT),
    )
    for raw, needle in cases:
        out = redact_secrets(raw)
        assert needle not in out
        assert "REDACTED" in out

    key_block_out = redact_credentials(f"config dump:\n{_FAKE_PRIVATE_KEY}\nend")
    assert "BEGIN RSA PRIVATE KEY" not in key_block_out
    assert "<REDACTED_PRIVATE_KEY>" in key_block_out

    jwt_only = redact_credentials(f"value is {_FAKE_JWT} done")
    assert _FAKE_JWT not in jwt_only
    assert "<REDACTED>" in jwt_only


def test_url_query_token_param_still_redacted() -> None:
    url = "https://example.com/report?token=supersecret123"
    out = redact_secrets(url)
    assert "supersecret123" not in out
    assert "token=<REDACTED>" in out


def test_existing_telegram_and_bearer_redaction_unchanged() -> None:
    fake_secret = "AAFakeTestTokenForLoggingRedactionOnlyxxxxxxxx"
    fake_id = "123456789"
    fake_token = f"{fake_id}:{fake_secret}"
    url = f"https://api.telegram.org/bot{fake_token}/getUpdates"
    redacted = redact_secrets(url)
    assert fake_secret not in redacted
    assert f"bot{fake_id}:[REDACTED]" in redacted

    bearer = "Authorization: Bearer EAAFakeMetaTokenForTestsOnly12345"
    redacted_bearer = redact_secrets(bearer)
    assert "EAAFakeMetaTokenForTestsOnly12345" not in redacted_bearer
    assert "Bearer <REDACTED>" in redacted_bearer