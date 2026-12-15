"""Ollama context tier and Modelfile idempotency."""

from __future__ import annotations

from hearth_daemon.ollama_context import (
    hearth_variant_name,
    modelfile_matches,
    modelfile_text,
    num_ctx_for_ram_gb,
    parse_modelfile,
    plan_hearth_model,
)


def test_num_ctx_tiers() -> None:
    assert num_ctx_for_ram_gb(8) == 4096
    assert num_ctx_for_ram_gb(16) == 8192
    assert num_ctx_for_ram_gb(24) == 16384
    assert num_ctx_for_ram_gb(32) == 16384
    assert num_ctx_for_ram_gb(48) == 32768


def test_variant_name_sanitizes_tags() -> None:
    assert hearth_variant_name("llama3.2") == "hearth-llama3.2"
    assert hearth_variant_name("llama3.2:1b") == "hearth-llama3.2-1b"
    assert (
        hearth_variant_name("nanbeige/Nanbeige4.3-3B:q6_k")
        == "hearth-nanbeige-Nanbeige4.3-3B-q6_k"
    )


def test_modelfile_idempotency_match() -> None:
    body = modelfile_text(base_model="llama3.2", num_ctx=8192)
    base, ctx = parse_modelfile(body)
    assert base == "llama3.2"
    assert ctx == 8192
    assert modelfile_matches(modelfile=body, base_model="llama3.2", num_ctx=8192)
    assert not modelfile_matches(modelfile=body, base_model="llama3.2", num_ctx=16384)


def test_plan_skip_variant() -> None:
    plan = plan_hearth_model(
        base_model="llama3.2",
        ram_gb=48,
        skip_variant=True,
        explicit_model="llama3.2:1b",
    )
    assert plan.run_model == "llama3.2:1b"
    assert plan.num_ctx == 32768
    assert not plan.use_variant


def test_plan_default_variant() -> None:
    plan = plan_hearth_model(base_model="llama3.2", ram_gb=16)
    assert plan.run_model == "hearth-llama3.2"
    assert plan.num_ctx == 8192
    assert plan.use_variant