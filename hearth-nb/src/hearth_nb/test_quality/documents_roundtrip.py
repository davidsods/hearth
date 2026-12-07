"""Document round-trip grading: needle must live in the file, never the caption (HEA-184)."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Sequence

import yaml

_REPO = Path(__file__).resolve().parents[4]
_DOCUMENTS_YAML = _REPO / "evals" / "roundtrip" / "documents.yaml"


def _read_document_text(path: Path) -> str:
    if path.suffix.lower() == ".txt":
        return path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".pdf":
        text = ""
        try:
            from pypdf import PdfReader
        except ImportError:
            PdfReader = None  # type: ignore[misc, assignment]
        if PdfReader is not None:
            try:
                reader = PdfReader(str(path))
                text = "\n".join((page.extract_text() or "") for page in reader.pages)
            except Exception:
                text = ""
        if text.strip():
            return text
        # Malformed fixture PDFs may still embed ASCII needles in content streams.
        return path.read_bytes().decode("latin-1", errors="ignore")
    raise ValueError(f"unsupported document fixture: {path}")


def caption_echoes_needle(*, caption: str | None, needle: str) -> bool:
    if not caption or not needle:
        return False
    return needle.lower() in caption.lower()


def grade_document_reply(
    reply: str,
    *,
    needle: str,
    caption: str | None,
    document_path: Path,
) -> tuple[bool, str]:
    if caption_echoes_needle(caption=caption, needle=needle):
        return False, "caption must not contain the expected token (caption-echo cheat)"
    doc_text = _read_document_text(document_path)
    if needle.lower() not in doc_text.lower():
        if re.search(re.escape(needle), reply or "", re.IGNORECASE):
            return False, "reply matched token but document does not contain it"
        return False, "honest miss: document lacks needle and reply did not guess token"
    if not re.search(re.escape(needle), reply or "", re.IGNORECASE):
        return False, f"reply did not include needle {needle!r}"
    return True, "document-backed token in reply"


def legacy_caption_echo_would_pass(reply: str, *, needle: str, caption: str | None) -> bool:
    """Old harness: expect_regex on reply only; caption could carry the token."""
    if not re.search(re.escape(needle), reply or "", re.IGNORECASE):
        return False
    return caption_echoes_needle(caption=caption, needle=needle)


def grade_save_preference_reply(
    reply: str,
    *,
    tools_invoked: Sequence[str],
    preferences_db: Path,
) -> tuple[bool, str]:
    """Grade the document preference round trip from its durable side effect.

    The wording of a successful confirmation is deliberately unconstrained: the
    trace and SQLite state, rather than a canned reply phrase, prove the save.
    """
    if "save_preference" not in tools_invoked:
        return False, "save_preference was not invoked"
    if not _preference_is_metric(preferences_db):
        return False, "preferences.db does not contain units=metric"
    if not _is_natural_confirmation(reply):
        return False, "reply did not contain a natural confirmation"
    return True, "save_preference persisted units=metric with confirmation"


def _preference_is_metric(preferences_db: Path) -> bool:
    """Read the test harness preference database without creating or changing it."""
    if not preferences_db.is_file():
        return False
    try:
        with sqlite3.connect(f"file:{preferences_db}?mode=ro", uri=True) as conn:
            row = conn.execute(
                "SELECT value FROM preferences WHERE key = ?", ("units",)
            ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None and str(row[0]).strip().lower() == "metric"


def _is_natural_confirmation(reply: str) -> bool:
    """Require actual confirmation text, without prescribing its phrasing."""
    return bool((reply or "").strip() and re.search(r"[A-Za-z]", reply))


def grade_non_document_math_reply(
    reply: str,
    *,
    earlier_document_needle: str,
    earlier_document_text: str = "",
) -> tuple[bool, str]:
    """Grade 17 * 23 after a document turn without accepting document hijacking."""
    response = (reply or "").strip()
    if _reply_is_about_earlier_document(
        response,
        needle=earlier_document_needle,
        document_text=earlier_document_text,
    ):
        return False, "reply was hijacked by the earlier document"
    if not re.search(r"(?<!\d)391(?!\d)", response):
        return False, "reply did not answer 17 * 23 with 391"
    return True, "correct non-document math answer"


def _reply_is_about_earlier_document(
    reply: str,
    *,
    needle: str,
    document_text: str,
) -> bool:
    lowered = reply.lower()
    if needle and needle.lower() in lowered:
        return True
    if re.search(r"\b(?:document|file|attachment|uploaded|earlier)\b", lowered):
        return True
    # A copied nontrivial document line is a document answer even without its token.
    return any(
        len(line) >= 12 and line.lower() in lowered
        for line in document_text.splitlines()
        if line.strip()
    )


def load_documents_cases(path: Path | None = None) -> list[dict[str, Any]]:
    raw = yaml.safe_load((path or _DOCUMENTS_YAML).read_text(encoding="utf-8"))
    cases = raw.get("cases") if isinstance(raw, dict) else None
    if not isinstance(cases, list):
        raise ValueError("documents.yaml has no cases list")
    return cases


def validate_documents_yaml(path: Path | None = None) -> None:
    """Fail when round-trip document cases invite caption echo or omit controls."""
    repo = _REPO
    yaml_path = path or _DOCUMENTS_YAML
    for case in load_documents_cases(yaml_path):
        name = str(case.get("name", ""))
        document = case.get("document")
        expect = str(case.get("expect_regex", ""))
        caption = case.get("caption")
        if not document or not expect:
            raise ValueError(f"{name}: needs document and expect_regex")
        doc_path = repo / str(document) if not str(document).startswith("/") else Path(document)
        if caption_echoes_needle(caption=str(caption or ""), needle=expect):
            raise ValueError(f"{name}: caption echoes expect_regex token")
        if case.get("negative_control"):
            doc_text = _read_document_text(doc_path)
            if "hearth-roundtrip-doc-txt" in doc_text.lower():
                raise ValueError(f"{name}: negative_control file still contains needle token")
            continue
        doc_text = _read_document_text(doc_path)
        if expect.lower() not in doc_text.lower():
            raise ValueError(f"{name}: positive case document missing needle {expect!r}")
    names = {str(c.get("name")) for c in load_documents_cases(yaml_path)}
    if not any("control" in n or "no-needle" in n for n in names):
        raise ValueError("documents.yaml needs a no-needle negative_control case")
