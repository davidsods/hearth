"""Hermetic coverage of the document provider-prompt assertion and fake reply."""

from types import SimpleNamespace

from pydantic_evals.evaluators import EvaluationReason

from hearth_nb.provider_request_log import maybe_dump_provider_request
from hearth_nb_dev.eval.document_evaluators import (
    DocumentTextInProviderPromptCheck,
    capture_document_provider_requests,
)
from tests.e2e.fake_ollama import document_quote_reply


def test_document_check_requires_provider_prompt_evidence() -> None:
    document_text = "The token is a-fixture-token."
    check = DocumentTextInProviderPromptCheck(document_text=document_text)
    ctx = SimpleNamespace(
        inputs={"document": {"text": document_text}},
        output={"reply": document_text},
    )
    with capture_document_provider_requests():
        missing_request = check.evaluate(ctx)
        assert isinstance(missing_request, EvaluationReason) and not missing_request.value

        maybe_dump_provider_request({
            "messages": [
                {"role": "assistant", "content": document_text},
                {"role": "user", "content": "What does the document say?"},
            ]
        })
        missing_document = check.evaluate(ctx)
        assert isinstance(missing_document, EvaluationReason) and not missing_document.value

        maybe_dump_provider_request({"messages": [{"role": "user", "content": document_text}]})
        assert check.evaluate(ctx) is True

    with capture_document_provider_requests():
        next_attempt = check.evaluate(ctx)
        assert isinstance(next_attempt, EvaluationReason) and not next_attempt.value


def test_fake_ollama_quotes_only_the_received_document_excerpt() -> None:
    request = {
        "messages": [
            {"role": "user", "content": "What does the file say about a-decoy-token?"},
            {
                "role": "user",
                "content": (
                    "Document data\n\nDOCUMENT_START_cafe\nfilename: memo.pdf\npart: the full text\n\n"
                    "The token is a-fixture-token.\nDOCUMENT_END_cafe"
                ),
            },
        ]
    }
    assert document_quote_reply(request) == 'The document says: "The token is a-fixture-token."'
    request["messages"].pop()
    assert document_quote_reply(request) == "I could not find it in the part I read."
