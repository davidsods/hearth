"""Remove model-inlined 【…】 citation markers from web reply bodies (HEA-218).

Third-party citation parsers (ragcite, piragi, rag-citation) target document-id
citations or embedding pipelines; this path uses stdlib ``re`` only, aligned with
``hearth_nb.web_citations``.
"""

from __future__ import annotations

import os
import re

HEARTH_NB_STRIP_CITATION_MARKERS_ENABLED_ENV = "HEARTH_NB_STRIP_CITATION_MARKERS_ENABLED"

_BRACKET_CHUNK_RE = re.compile(r"【([^】]*)】")
_SOURCES_TAIL_RE = re.compile(r"\n+Sources:\s*.+\Z", re.IGNORECASE | re.DOTALL)
_DOUBLE_SPACE_RE = re.compile(r" {2,}")


def strip_citation_markers_enabled() -> bool:
    raw = os.environ.get(HEARTH_NB_STRIP_CITATION_MARKERS_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    val = str(raw).strip().lower()
    if val in {"0", "false", "no", "off"}:
        return False
    return val in {"1", "true", "yes", "on"}


def _is_citation_bracket_content(inner: str) -> bool:
    text = (inner or "").strip()
    if not text:
        return False
    if re.fullmatch(r"(?:†\s*)?source", text, flags=re.IGNORECASE):
        return True
    if re.fullmatch(r"\d+", text):
        return True
    if re.fullmatch(r"\d+†.+", text):
        return True
    return False


def strip_stray_citation_markers(text: str) -> str:
    """Drop citation-shaped 【…】 markers; leave other bracket uses (e.g. titles)."""

    def repl(match: re.Match[str]) -> str:
        if _is_citation_bracket_content(match.group(1)):
            return ""
        return match.group(0)

    cleaned = _BRACKET_CHUNK_RE.sub(repl, text or "")
    return _DOUBLE_SPACE_RE.sub(" ", cleaned)


def strip_stray_citation_markers_from_reply_if_enabled(reply: str) -> str:
    if not strip_citation_markers_enabled():
        return reply
    body = reply or ""
    tail = ""
    match = _SOURCES_TAIL_RE.search(body)
    if match:
        body = reply[: match.start()]
        tail = reply[match.start() :]
    stripped = strip_stray_citation_markers(body)
    return stripped + tail