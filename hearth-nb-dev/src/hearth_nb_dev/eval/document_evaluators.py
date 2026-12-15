"""Assertions against the Ollama request body recorded for one eval case."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

_REQUEST_DUMP_ENV = "HEARTH_NB_DUMP_PROVIDER_REQUEST"


@contextmanager
def capture_document_provider_requests() -> Iterator[None]:
    # The eval runner runs cases serially. Give every attempt a fresh request log.
    previous = os.environ.get(_REQUEST_DUMP_ENV)
    with TemporaryDirectory(prefix="hearth-eval-provider-") as work:
        os.environ[_REQUEST_DUMP_ENV] = str(Path(work) / "requests.jsonl")
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(_REQUEST_DUMP_ENV, None)
            else:
                os.environ[_REQUEST_DUMP_ENV] = previous


@dataclass
class DocumentTextInProviderPromptCheck(Evaluator):
    document_text: str

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        del ctx
        dump = os.environ.get(_REQUEST_DUMP_ENV)
        if not dump or not Path(dump).is_file():
            return EvaluationReason(value=False, reason="no Ollama provider requests recorded")
        with Path(dump).open(encoding="utf-8") as requests:
            for line in requests:
                for message in json.loads(line).get("messages", []):
                    content = message.get("content")
                    if (
                        message.get("role") == "user"
                        and isinstance(content, str)
                        and self.document_text in content
                    ):
                        return True
        return EvaluationReason(value=False, reason="document text missing from Ollama provider prompt")
