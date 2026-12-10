"""Name the binary macOS TCC charges for this process (read-only; HEA-255 follow-up).

TCC attributes access to the *responsible* process. Under a launchd job that is the
job's ProgramArguments[0] (or, for a script, its shebang interpreter), not the python
we happen to be running in. We only read the job plist and the script's first line;
nothing is modified and no env values are surfaced, only the binary path.
"""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}")
_LAUNCHD_DEFAULT_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def _launchd_label(env: Mapping[str, str]) -> str | None:
    for key in ("LAUNCH_JOB_LABEL", "XPC_SERVICE_NAME"):
        label = (env.get(key) or "").strip()
        if label and _LABEL_RE.fullmatch(label) and ".." not in label:
            return label
    return None


def _read_job_plist(label: str, agents_dir: Path) -> dict | None:
    try:
        with (agents_dir / f"{label}.plist").open("rb") as fh:
            data = plistlib.load(fh)
    except Exception:  # missing, unreadable, or malformed plist: fall back
        return None
    return data if isinstance(data, dict) else None


def _job_program(data: dict) -> str | None:
    args = data.get("ProgramArguments")
    if isinstance(args, list) and args and isinstance(args[0], str) and args[0].strip():
        return args[0].strip()
    prog = data.get("Program")
    return prog.strip() if isinstance(prog, str) and prog.strip() else None


def _job_search_path(data: dict) -> str:
    env = data.get("EnvironmentVariables")
    if isinstance(env, dict) and isinstance(env.get("PATH"), str):
        return env["PATH"]
    return _LAUNCHD_DEFAULT_PATH


def shebang_interpreter(script: str, search_path: str) -> str | None:
    """Return the interpreter named by ``script``'s first line, or None if not a script."""
    try:
        with open(script, "rb") as fh:
            first = fh.readline(512)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    parts = first[2:].decode("utf-8", errors="replace").split()
    if not parts:
        return None
    if os.path.basename(parts[0]) != "env":
        return parts[0]
    # `/usr/bin/env [-S] [VAR=val ...] name [args]`: take the first plain word.
    for word in parts[1:]:
        if word.startswith("-") or "=" in word:
            continue
        return word if "/" in word else shutil.which(word, path=search_path)
    return None


def responsible_binary(
    *,
    env: Mapping[str, str] | None = None,
    executable: str | None = None,
    agents_dir: Path | None = None,
) -> str:
    """Best-effort path of the binary TCC lists for this process."""
    env = os.environ if env is None else env
    label = _launchd_label(env)
    if label:
        data = _read_job_plist(label, agents_dir or Path.home() / "Library" / "LaunchAgents")
        program = _job_program(data) if data else None
        if program:
            search = _job_search_path(data or {})
            if "/" not in program:
                program = shutil.which(program, path=search) or program
            interp = shebang_interpreter(program, search)
            if interp:
                return interp
            return os.path.realpath(program)
    return os.path.realpath(executable or sys.executable)


def display_path(path: str) -> str:
    """Show a binary path with the user's home folded to ``~`` (no account names)."""
    home = str(Path.home())
    if home not in {"", "/"} and (path == home or path.startswith(home + os.sep)):
        return "~" + path[len(home):]
    return re.sub(r"^/(?:Users|home)/[^/]+", "~", path)
