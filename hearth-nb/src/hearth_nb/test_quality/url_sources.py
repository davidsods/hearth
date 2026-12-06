"""Visible Sources assertions for URL prefetch tests (HEA-186)."""

from __future__ import annotations

import re

from hearth_daemon.eval.checks import BehaviorCheckConfig, check_behavior

_FIXTURE_URL = "https://hearth-eval-fixture.example/doc"
_FIXTURE_FACT = "hearth-eval-fixture-only-term"


def visible_sources_strict(
    reply: str,
    *,
    url: str = _FIXTURE_URL,
    title: str = "Hearth eval fixture page",
    fact: str | None = None,
) -> tuple[bool, str]:
    """Require a Sources line with title+URL and optionally a fixture-only fact."""
    config = BehaviorCheckConfig(
        rule="visible_sources",
        require_substrings=tuple([fact]) if fact else (),
    )
    ok, reason = check_behavior(
        config,
        reply,
        model_name="llama3.2",
        tool_names_used=["research_web_page"],
    )
    if not ok:
        return ok, reason
    if title.lower() not in reply.lower():
        return False, "Sources block should include the page title"
    if url not in reply:
        return False, "Sources block should include the fetched URL"
    return True, "visible sources"


def legacy_rome_only_passes(reply: str) -> bool:
    """Old prefetch chat test only asserted Rome appeared in the model reply."""
    return bool(re.search(r"\brome\b", reply, re.IGNORECASE))


def reply_without_sources(reply: str) -> str:
    return re.sub(r"(?is)\nsources:.*\Z", "", reply).strip()