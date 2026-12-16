"""Known tool names for round-trip YAML validation (catalog + browser + trace markers)."""

from __future__ import annotations

from functools import cache


@cache
def known_roundtrip_tool_names() -> frozenset[str]:
    """Names that may appear in ``required_tool`` or ``expect_deny`` on a round-trip case."""
    from hearth_nb.tools.catalog import HEARTH_TOOL_CATALOG

    names = {entry.name for entry in HEARTH_TOOL_CATALOG}
    try:
        from hearth_nb.browser.tools import _BROWSER_TOOL_NAMES
        from hearth_nb.everyday import EVERYDAY_PATH_MARKER
        from hearth_nb.mail.drafts import DRAFT_TOOL_NAME
        from hearth_nb.skills.routines import ROUTINE

        names |= set(_BROWSER_TOOL_NAMES)
        names.update((EVERYDAY_PATH_MARKER, ROUTINE, DRAFT_TOOL_NAME))
        # HEA-319: the research handler records the deterministic marker "research_report"
        # (turn/handlers/research.py); it is not a catalog tool, so the hea98 suite could not load.
        names.add("research_report")
    except ModuleNotFoundError:
        names.update({"everyday", "routine", "draft_reply", "research_report"})
    return frozenset(names)
