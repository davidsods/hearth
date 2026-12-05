"""hearth-nb tools: approval-gated registry + egress wrappers."""

from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.tools.registry import (
    RegistrySealError,
    assert_registry_wrapped,
    build_routed_tool_registry,
    build_tool_registry,
    wrap_tool,
)

__all__ = [
    "ApprovalGatedTool",
    "RegistrySealError",
    "assert_registry_wrapped",
    "build_routed_tool_registry",
    "build_tool_registry",
    "wrap_tool",
]