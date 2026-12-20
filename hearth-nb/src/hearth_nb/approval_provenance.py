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


def trusted_gated_tool(name: str) -> bool:
    """True for tools whose approval gate can create a pending approval."""
    tool = (name or "").strip()
    if tool.startswith("mcp_"):
        return True
    return (
        tool in TOOL_IMPACT_BY_NAME
        or tool in BROWSER_APPROVAL_TOOLS
        or tool in PERSISTED_ONLY_APPROVAL_TOOLS
    )


def gate_envelope_content(content: str) -> bool:
    """True when tool content is an envelope the approval gate wrote."""
    low = (content or "").strip().lower()
    if low == _BARE_GATE_MARKER:
        return True
    return low.startswith(_GATE_ENVELOPE_PREFIXES)


def is_genuine_approval_record(rec: ToolResultRecord) -> bool:
    """True only for an approval-gating record from a trusted gated tool."""
    if rec.status != "approval_required":
        return False
    if not trusted_gated_tool(rec.name):
        return False
    return gate_envelope_content(rec.content)
