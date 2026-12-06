"""HEA-186: URL prefetch chat tests must assert visible Sources, not Rome alone."""

from __future__ import annotations

from hearth_daemon.web_citations import format_sources_block
from hearth_nb.test_quality.url_sources import legacy_rome_only_passes, visible_sources_strict

_URL = "https://hearth-eval-fixture.example/doc"


def test_legacy_rome_assertion_is_too_weak() -> None:
    reply = "Rome is the capital of Italy."
    assert legacy_rome_only_passes(reply)
    ok, reason = visible_sources_strict(reply, url=_URL, title="Fixture doc")
    assert not ok
    assert "sources" in reason.lower()


def test_sources_block_satisfies_strict_grader() -> None:
    reply = (
        "The capital of Italy is Rome.\n\n"
        + format_sources_block([_URL], {_URL: "Fixture doc"})
    )
    ok, _ = visible_sources_strict(reply, url=_URL, title="Fixture doc")
    assert ok