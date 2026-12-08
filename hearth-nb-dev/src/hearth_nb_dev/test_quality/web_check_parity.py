"""Small helpers mirroring hearth_daemon web eval checks (stdlib only)."""

from __future__ import annotations

import re


def reply_mentions_required_substring(reply: str, token: str) -> bool:
    lower = reply.lower()
    needle = token.lower()
    if needle in lower:
        return True
    if needle == "python":
        if "python.org" in lower:
            return True
        if re.search(r"\bpython\b", reply, re.IGNORECASE):
            return True
    return False