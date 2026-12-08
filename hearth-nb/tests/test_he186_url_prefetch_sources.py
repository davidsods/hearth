"""HEA-186: URL prefetch chat tests must assert visible Sources, not Rome alone."""

from __future__ import annotations

from hearth_nb_dev.test_quality.url_sources import legacy_rome_only_passes, visible_sources_strict

_URL = "https://hearth-eval-fixture.example/doc"


def _example_sources_block(url: str, title: str) -> str:
    return f"Sources:\n- {title} ({url})\n"


def test_legacy_rome_assertion_is_too_weak() -> None:
    reply = "Rome is the capital of Italy."
    assert legacy_rome_only_passes(reply)
    ok, reason = visible_sources_strict(reply, url=_URL, title="Fixture doc")
    assert not ok
    assert "sources" in reason.lower()


def test_sources_block_satisfies_strict_grader() -> None:
    reply = (
        "The capital of Italy is Rome.\n\n"
        + _example_sources_block(_URL, "Fixture doc").strip()
    )
    ok, _ = visible_sources_strict(reply, url=_URL, title="Fixture doc")
    assert ok


def test_sources_grader_rejects_stray_citation_marker() -> None:
    reply = "The capital of Italy is Rome. 【source】\n\n" + _example_sources_block(
        _URL, "Fixture doc"
    )
    ok, reason = visible_sources_strict(reply, url=_URL, title="Fixture doc")
    assert not ok
    assert "citation marker" in reason