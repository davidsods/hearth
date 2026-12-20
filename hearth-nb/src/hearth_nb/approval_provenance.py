"""HEA-382: decide approval_required provenance from the record, not substrings.

``classify_tool_result`` marks any tool return whose text merely contains
``approval_required`` as ``status="approval_required"``. Read-only output (a web
page, a search hit, a note) can carry that word, so approval-prompt and
approval-outcome relays must not trust the status alone. A record is a genuine
approval-gating record only when it comes from a trusted gated tool and its
content is one of the envelopes the approval gate itself writes.
"""

from __future__ import annotations

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.approvals_store import BROWSER_APPROVAL_TOOLS, PERSISTED_ONLY_APPROVAL_TOOLS
from hearth_nb.tools.tool_impact import TOOL_IMPACT_BY_NAME

# Envelopes written by ApprovalGatedTool / browser actions and by propose_skill.
_GATE_ENVELOPE_PREFIXES = (
    "approval_required — do not claim the action completed.",
    "approval_required - do not claim the action completed.",
    "approval_required — behavior change.",
    "approval_required - behavior change.",
)
# browser/actions.py returns the bare marker when the confirm cannot be displayed.
_BARE_GATE_MARKER = "approval_required"


def _mcp_name_part(text: str) -> str:
    """Mirror nanobot's MCP tool-name sanitizing without adding a regex."""
    cleaned = "".join(
        ch if (ch.isascii() and (ch.isalnum() or ch in "_-")) else "_" for ch in text
    )
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    return cleaned


def _mcp_wrapped_name(server: str, original: str) -> str:
    name = _mcp_name_part(f"mcp_{server}_{original}")
    if len(name) <= 64:
        return name
    import hashlib

    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    return f"{name[:55]}_{digest}"


def _gated_mcp_tool(name: str) -> bool:
    """True only for MCP tools the allow-list config gates (side_effect_tools).

    Read-only MCP tools (impact None) run directly and return server output, so
    their text is not approval provenance. Unknown or unreadable config fails
    closed: the MCP record is not trusted as an approval.
    """
    try:
        from hearth_nb.mcp.client import load_mcp_config_from_settings

        config = load_mcp_config_from_settings()
    except Exception:
        return False
    if config is None:
        return False
    for server in config.servers:
        for original in server.side_effect_tools:
            if _mcp_wrapped_name(server.name, original) == name:
                return True
    return False


def trusted_gated_tool(name: str) -> bool:
    """True for tools whose approval gate can create a pending approval."""
    tool = (name or "").strip()
    if tool.startswith("mcp_"):
        return _gated_mcp_tool(tool)
    return (
        tool in TOOL_IMPACT_BY_NAME
        or tool in BROWSER_APPROVAL_TOOLS
        or tool in PERSISTED_ONLY_APPROVAL_TOOLS
    )


def gate_envelope_content(content: str) -> bool:
    """True when tool content is an envelope the approval gate wrote."""
    low = (content or "").strip().lower()
    return low.startswith(_GATE_ENVELOPE_PREFIXES)


def gate_envelope_content_for_tool(name: str, content: str) -> bool:
    """Envelope check; the bare marker counts only for browser approval tools."""
    if gate_envelope_content(content):
        return True
    low = (content or "").strip().lower()
    return low == _BARE_GATE_MARKER and (name or "").strip() in BROWSER_APPROVAL_TOOLS


def is_genuine_approval_record(rec: ToolResultRecord) -> bool:
    """True only for an approval-gating record from a trusted gated tool."""
    if rec.status != "approval_required":
        return False
    if not trusted_gated_tool(rec.name):
        return False
    return gate_envelope_content_for_tool(rec.name, rec.content)
