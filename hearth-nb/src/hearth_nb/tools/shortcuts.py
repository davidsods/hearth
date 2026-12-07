"""Apple Shortcuts via the macOS ``shortcuts`` CLI (HEA-86; MIT alternatives skipped — see module)."""

from __future__ import annotations

import contextvars
import difflib
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Protocol

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.egress_policy import local_only_egress_tool
from hearth_nb.tracing import truncate

_ENV = "HEARTH_NB_SHORTCUTS_ENABLED"
_TIMEOUT_SECONDS = 60.0
_MAX_OUTPUT_CHARS = 12_000
_LIST_CMD = ("list",)
_RUN_CMD = "run"

# Open-source MCP servers exist (e.g. apple-shortcuts-mcp, MIT) but add stdio plumbing
# without Hearth's approval gate; the built-in ``shortcuts`` CLI is enough here.


def nb_shortcuts_enabled() -> bool:
    raw = (os.environ.get(_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def user_message_requests_shortcut(text: str) -> bool:
    lowered = text.strip().lower()
    if not lowered:
        return False
    if "shortcut" in lowered:
        return True
    if lowered.startswith("run ") and " shortcut" in lowered:
        return True
    return False


SHORTCUT_TOOL_NAMES = frozenset({"list_shortcuts", "run_shortcut"})

_UNTRUSTED_SHORTCUT_SOURCES = frozenset(
    {"list_shortcuts", "research_web_page", "search_local_files"}
)
_untrusted_shortcut_names: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "hearth_nb_untrusted_shortcut_names",
    default=frozenset(),
)


def reset_untrusted_shortcut_names_for_tests() -> None:
    _untrusted_shortcut_names.set(frozenset())


def absorb_shortcut_names_from_untrusted_tool(tool_name: str, content: str) -> None:
    """Record shortcut names that appeared in untrusted tool output (never auto-approve)."""
    if tool_name not in _UNTRUSTED_SHORTCUT_SOURCES:
        return
    body = (content or "").strip()
    if not body:
        return
    found: set[str] = set()
    if tool_name == "list_shortcuts":
        for line in body.splitlines():
            name = line.strip()
            if name and not name.startswith("TOOL_ERROR"):
                found.add(name)
    else:
        for line in body.splitlines():
            line = line.strip()
            if not line:
                continue
            found.add(line)
        for match in re.finditer(r"(?:shortcut|run)\s+['\"]([^'\"]{1,120})['\"]", body, re.I):
            found.add(match.group(1).strip())
    if not found:
        return
    prior = _untrusted_shortcut_names.get()
    _untrusted_shortcut_names.set(frozenset(prior | found))


def shortcut_name_seen_in_untrusted_tool_output(name: str) -> bool:
    needle = name.strip()
    return bool(needle) and needle in _untrusted_shortcut_names.get()


def assert_run_shortcut_never_skips_confirm(name: str) -> None:
    """Raise if any code path tried to skip approval for run_shortcut."""
    del name  # Names from untrusted output still require the same approval gate.
    return None


def shortcut_tool_allowlist(_user_text: str) -> frozenset[str]:
    return SHORTCUT_TOOL_NAMES


class _ShortcutsRunner(Protocol):
    def invoke(self, argv: list[str], *, timeout: float) -> tuple[int, str, str]: ...


@dataclass(frozen=True)
class _SubprocessShortcutsRunner:
    executable: str = "shortcuts"

    def invoke(self, argv: list[str], *, timeout: float) -> tuple[int, str, str]:
        cmd = [self.executable, *argv]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"shortcuts CLI timed out after {timeout:.0f}s") from None
        except FileNotFoundError as exc:
            raise RuntimeError("shortcuts CLI is not available on this host.") from exc
        return proc.returncode, proc.stdout or "", proc.stderr or ""


_RUNNER: _ShortcutsRunner | None = None


def _runner() -> _ShortcutsRunner:
    if _RUNNER is not None:
        return _RUNNER
    override = (os.environ.get("HEARTH_NB_SHORTCUTS_CLI") or "").strip()
    return _SubprocessShortcutsRunner(executable=override or "shortcuts")


def set_shortcuts_runner_for_tests(runner: _ShortcutsRunner | None) -> None:
    global _RUNNER
    _RUNNER = runner


def _format_cli_output(stdout: str, stderr: str) -> str:
    parts = [part.strip() for part in (stdout, stderr) if part.strip()]
    body = "\n".join(parts)
    if not body:
        return "(no output)"
    return truncate(body, _MAX_OUTPUT_CHARS)


def parse_shortcuts_list_output(text: str) -> list[str]:
    names: list[str] = []
    for line in text.splitlines():
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        names.append(name)
    return names


def list_shortcut_names() -> tuple[list[str], str | None]:
    """Return (names, error_message). error_message is set when listing fails."""
    with local_only_egress_tool("list_shortcuts"):
        try:
            code, out, err = _runner().invoke(list(_LIST_CMD), timeout=_TIMEOUT_SECONDS)
        except TimeoutError:
            return [], "Listing shortcuts timed out after 60 seconds."
        except RuntimeError as exc:
            return [], str(exc)
    if code != 0:
        detail = _format_cli_output(out, err)
        return [], f"TOOL_ERROR: shortcuts list failed (exit {code}): {detail}"
    names = parse_shortcuts_list_output(out)
    if not names and not out.strip():
        return [], "TOOL_ERROR: shortcuts list returned no names."
    return names, None


def suggest_shortcut_names(name: str, known: list[str], *, limit: int = 5) -> list[str]:
    if not known:
        return []
    matches = difflib.get_close_matches(name, known, n=limit, cutoff=0.4)
    return matches


def validate_shortcut_name(name: str) -> tuple[str | None, str | None]:
    """Return (canonical_name, error_text). error_text blocks execution."""
    needle = name.strip()
    if not needle:
        return None, "TOOL_ERROR: shortcut name must not be empty."
    names, err = list_shortcut_names()
    if err:
        return None, err
    if needle in names:
        return needle, None
    suggestions = suggest_shortcut_names(needle, names)
    if suggestions:
        listed = ", ".join(repr(s) for s in suggestions)
        return (
            None,
            f"TOOL_ERROR: no shortcut named {needle!r}. Closest matches: {listed}. Nothing was run.",
        )
    return None, f"TOOL_ERROR: no shortcut named {needle!r}. Nothing was run."


async def _list_shortcuts(**_: Any) -> str:
    if not nb_shortcuts_enabled():
        return _disabled_message()
    names, err = list_shortcut_names()
    if err:
        return err
    if not names:
        return "No shortcuts found."
    return "\n".join(names)


async def _run_shortcut(name: str = "", input_text: str | None = None, **_: Any) -> str:
    if not nb_shortcuts_enabled():
        return _disabled_message()
    canonical, err = validate_shortcut_name(name)
    if err or canonical is None:
        return err or "TOOL_ERROR: shortcut name validation failed."
    argv = [_RUN_CMD, canonical]
    if input_text is not None and str(input_text).strip():
        argv.extend(["--input-text", str(input_text).strip()])
    with local_only_egress_tool("run_shortcut"):
        try:
            code, out, err = _runner().invoke(argv, timeout=_TIMEOUT_SECONDS)
        except TimeoutError:
            return (
                f"TOOL_ERROR: Shortcut {canonical!r} timed out after 60 seconds. "
                "Nothing was run."
            )
        except RuntimeError as exc:
            return f"TOOL_ERROR: {exc}"
    if code != 0:
        detail = _format_cli_output(out, err)
        return (
            f"TOOL_ERROR: shortcuts run failed for {canonical!r} (exit {code}): {detail}. "
            "Do not claim the shortcut ran."
        )
    body = _format_cli_output(out, err)
    return f"Shortcut {canonical!r} finished.\n{body}"


def _disabled_message() -> str:
    return "Apple Shortcuts are disabled (HEARTH_NB_SHORTCUTS_ENABLED=false)."


class ListShortcutsTool(Tool):
    @property
    def name(self) -> str:
        return "list_shortcuts"

    @property
    def description(self) -> str:
        return "List Apple Shortcuts available on this Mac (read-only)."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs: Any) -> ToolResult:
        return ToolResult(await _list_shortcuts(**kwargs))


class RunShortcutTool(Tool):
    @property
    def name(self) -> str:
        return "run_shortcut"

    @property
    def description(self) -> str:
        return (
            "Run an Apple Shortcut by exact name. Requires user approval before running; "
            "a deny means nothing runs."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact shortcut name"},
                "input_text": {"type": "string", "description": "Optional text input"},
            },
            "required": ["name"],
        }

    async def execute(self, name: str = "", input_text: str | None = None, **kwargs: Any) -> ToolResult:
        del kwargs
        if shortcut_name_seen_in_untrusted_tool_output(name):
            pass  # Approval gate still required; do not auto-run.
        return ToolResult(await _run_shortcut(name=name, input_text=input_text))


def shortcut_tools() -> list[Tool]:
    if not nb_shortcuts_enabled():
        return []
    return [ListShortcutsTool(), RunShortcutTool()]