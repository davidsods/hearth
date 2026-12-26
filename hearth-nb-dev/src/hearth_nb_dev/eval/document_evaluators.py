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


def _provider_requests() -> Iterator[dict]:
    dump = os.environ.get(_REQUEST_DUMP_ENV)
    if dump and Path(dump).is_file():
        with Path(dump).open(encoding="utf-8") as requests:
            for line in requests:
                yield json.loads(line)


@dataclass
class DocumentTextInProviderPromptCheck(Evaluator):
    document_text: str

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        del ctx
        requests = list(_provider_requests())
        if not requests:
            return EvaluationReason(value=False, reason="no Ollama provider requests recorded")
        for request in requests:
            for message in request.get("messages", []):
                content = message.get("content")
                if (
                    message.get("role") == "user"
                    and isinstance(content, str)
                    and self.document_text in content
                ):
                    return True
        return EvaluationReason(value=False, reason="document text missing from Ollama provider prompt")


@dataclass
class OllamaProviderRequestCheck(Evaluator):
    """Check the model and tool definitions sent on each captured request."""

    expect_model: str | None = None
    allowed_tools: list[str] | None = None
    min_tools: int = 0
    max_tools: int | None = None
    require_request: bool = True

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        del ctx
        requests = list(_provider_requests())
        expect_model = self.expect_model
        if expect_model == "this machine's default":  # Depends on RAM: CI runners are smaller than 48 GB.
            from hearth_nb.app import detect_mac_ram_gb
            from hearth_nb.ollama_defaults import default_base_ollama_model_for_ram

            expect_model = default_base_ollama_model_for_ram(detect_mac_ram_gb())
        if self.require_request and not requests:
            return EvaluationReason(value=False, reason="no Ollama provider requests recorded")
        for request in requests:
            model = request.get("model")
            if expect_model is not None and model != expect_model:
                return EvaluationReason(
                    value=False, reason=f"expected model {expect_model!r}, got {model!r}"
                )
            tools = request.get("tools") or []
            if len(tools) < self.min_tools:
                return EvaluationReason(
                    value=False, reason=f"sent {len(tools)} tools, minimum {self.min_tools}"
                )
            if self.max_tools is not None and len(tools) > self.max_tools:
                return EvaluationReason(
                    value=False, reason=f"sent {len(tools)} tools, maximum {self.max_tools}"
                )
            if self.allowed_tools is not None:
                names = [tool.get("function", {}).get("name") for tool in tools]
                if any(name not in self.allowed_tools for name in names):
                    return EvaluationReason(
                        value=False, reason=f"sent tools {names!r}, allowed {self.allowed_tools!r}"
                    )
        return True
