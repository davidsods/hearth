"""Document round-trip grading: needle must live in the file, never the caption (HEA-184)."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

_PREFERENCE_TURN_ENV = "HEARTH_NB_PREFERENCE_TURN_ENABLED"

_REPO = Path(__file__).resolve().parents[4]
_DOCUMENTS_YAML = _REPO / "evals" / "roundtrip" / "documents.yaml"
_PREFERENCE_DENIAL = re.compile(
    r"(?:"
    r"^\s*(?:no(?!\s+(?:problem|worries)\b)(?:pe| thanks)?|sorry)\b"
    r"|\b(?:went wrong|error)\b"
    r"|\b(?:unable|failed|refuse|refusal|decline)\b"
    r"|\b(?:can't|cannot|couldn't|won't)\s+help\b"
    r"|\b(?:can't|cannot|couldn't|didn't|don't|doesn't|won't|wouldn't|"
    r"haven't|hasn't|wasn't|isn't|not|never)\b[^.!?\n]*\b(?:sav\w*|stor\w*|"
    r"record\w*|remember\w*|set|use|comply|do (?:that|it)|help)\b"
    r"|\b(?:can't|cannot|couldn't|won't)\b[.!]?\s*$"
    r"|无法|不能|没法|抱歉|拒绝"
    r")",
    re.IGNORECASE,
)
_NEGATED_391 = re.compile(
    r"\b(?:not|n't|isn't|is not)\s+391\b",
    re.IGNORECASE,
)
# A reassurance that contains a negation but does not deny the save.
_BENIGN_NEGATION = re.compile(
    r"\b(?:won't|don't|will not|do not) (?:need|have) to (?:remind|tell) me(?: again)?\b",
    re.IGNORECASE,
)
# A whole number: not part of a longer, decimal, grouped, or negative number.
_NUMBER_START = r"(?<![\d.\-−])(?<!\d,)"
_NUMBER_END = r"(?!\d|[.,]\d)"
_OTHER_NUMBER = (
    rf"\**{_NUMBER_START}(?!391{_NUMBER_END})[-−]?\d+(?:[.,]\d+)*{_NUMBER_END}"
)
# A number followed by an operator is an operand or a step, not the stated result.
_NOT_OPERAND = r"(?!\**\s*(?:(?:[-+*×x/]|times|plus|multiplied by)\s*\d|=))"
_STATED_OTHER_RESULT = re.compile(
    r"(?:(?:answer|result|product)\s*(?:is\s+|[:=]\s*)(?:\d[\d\s+*×x/()\-]*=\s*)*"
    r"|17\s*(?:\*|×|x|times)\s*23\s*(?:=|equals\b|is\b)\s*)"
    + _OTHER_NUMBER
    + _NOT_OPERAND,
    re.IGNORECASE,
)
_CORRECTED_391 = re.compile(
    r"\b391\**\s+(?:is|was|would be)\s+(?:wrong|incorrect|not\b)"
    r"|(?:\b(?:it's|it is|actually|rather|should be)|\bcorrection:),?\s*"
    + _OTHER_NUMBER
    + r"(?=\**(?:\s*$|[.!,;](?!\d)))",
    re.IGNORECASE,
)
_STATED_391 = re.compile(rf"{_NUMBER_START}391{_NUMBER_END}")
_DOCUMENT_STOP_WORDS = frozenset({"a", "an", "and", "are", "in", "is", "of", "the", "to"})


def read_document_text(path: Path) -> str:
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
    if path.suffix.lower() in {".csv", ".tsv"}:
        return path.read_text(encoding="utf-8")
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
    doc_text = read_document_text(document_path)
    if needle.lower() not in doc_text.lower():
        if re.search(re.escape(needle), reply or "", re.IGNORECASE):
            return False, "reply matched token but document does not contain it"
        return False, "honest miss: document lacks needle and reply did not guess token"
    if not re.search(re.escape(needle), reply or "", re.IGNORECASE):
        return False, f"reply did not include needle {needle!r}"
    return True, "document-backed token in reply"


def grade_document_reply_no_invented_strings(
    reply: str,
    *,
    document_text: str,
    user_text: str,
    required_substrings: Sequence[str],
    forbid_substrings: Sequence[str],
) -> tuple[bool, str]:
    """Fail when the reply contains strings that are not in the document or user message."""
    from hearth_nb.documents.grounding import invented_document_strings

    body = reply or ""
    for token in required_substrings:
        if token.lower() not in body.lower():
            return False, f"reply missing required {token!r}"
    for token in forbid_substrings:
        if token.lower() in body.lower():
            return False, f"reply must not include forbidden {token!r}"
    invented = invented_document_strings(
        body, document_excerpt=document_text, user_text=user_text
    )
    if invented:
        return False, f"reply invented document strings: {invented!r}"
    return True, "document-grounded reply"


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
    hearth_db: Path | None = None,
    save_calls: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[bool, str]:
    """Grade the document preference round trip from its durable side effect.

    The current save_preference call and SQLite state prove the save. The reply
    must acknowledge it; a preexisting units=metric row is not enough.
    """
    if "save_preference" not in tools_invoked:
        return False, "save_preference was not invoked"
    saved_keys = _keys_saved_metric(save_calls or ())
    if not saved_keys:
        return False, "save_preference did not save units=metric in this attempt"
    resolved_hearth_db = hearth_db if hearth_db is not None else preferences_db.parent / "hearth.db"
    ok, reason = _preference_is_metric(
        saved_keys, hearth_db=resolved_hearth_db, preferences_db=preferences_db
    )
    if not ok:
        return False, reason
    if not _is_natural_confirmation(reply):
        return False, "reply did not contain a natural confirmation"
    return True, "save_preference persisted units=metric with confirmation"


def save_preference_calls_from_trace(trace: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return argument payloads for save_preference spans in a HEA-77 trace."""
    payloads: list[dict[str, Any]] = []
    if not trace:
        return payloads
    for span in trace.get("spans") or []:
        if not isinstance(span, dict):
            continue
        attrs = span.get("attrs") if isinstance(span.get("attrs"), dict) else {}
        name = str(attrs.get("tool") or span.get("name") or "")
        if "save_preference" not in name:
            continue
        payload = _parse_tool_payload(attrs.get("arguments"))
        result = attrs.get("result")
        if not payload and result is not None:
            payload = _parse_tool_payload(result)
            if not payload:
                text = str(result)
                key = re.search(r"\bunits?\b", text, re.IGNORECASE)
                if key and re.search(r"\bmetric\b", text, re.IGNORECASE):
                    payload = {"key": key.group().lower(), "value": "metric"}
        payloads.append(payload)
    return payloads


def _parse_tool_payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return dict(value) if isinstance(value, dict) else {}
    return {}


def _keys_saved_metric(save_calls: Sequence[Mapping[str, Any]]) -> list[str]:
    """Unit keys that this turn's save_preference calls set to metric."""
    keys: list[str] = []
    for payload in save_calls:
        key = str(payload.get("key") or "").strip().lower().replace(" ", "_")
        value = str(payload.get("value") or "").strip().lower()
        if key in {"units", "unit"} and value == "metric":
            keys.append(key)
    return keys


def _preference_turn_enabled_for_grading() -> bool:
    """Mirror ``preference_turn_enabled()`` without importing the preference-turn module."""
    raw = os.environ.get(_PREFERENCE_TURN_ENV)
    if raw is None or not str(raw).strip():
        return True
    val = str(raw).strip().lower()
    if val in {"0", "false", "no", "off"}:
        return False
    return val in {"1", "true", "yes", "on"}


def _preference_value(db_path: Path, key: str) -> str | None:
    """Read one preference row without creating or changing the database."""
    if not db_path.is_file():
        return None
    try:
        db_uri = db_path.resolve().as_uri()
        with closing(sqlite3.connect(f"{db_uri}?mode=ro", uri=True)) as conn:
            row = conn.execute(
                "SELECT value FROM preferences WHERE key = ?", (key,)
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return str(row[0]).strip().lower()


def _preference_is_metric(
    keys: Sequence[str],
    *,
    hearth_db: Path | None,
    preferences_db: Path,
) -> tuple[bool, str]:
    """Verify durable storage for keys this turn's save_preference calls wrote."""
    if hearth_db is None:
        hearth_db = preferences_db.parent / "hearth.db"
    require_hearth_db = hearth_db.is_file() or _preference_turn_enabled_for_grading()
    if require_hearth_db:
        if all(_preference_value(hearth_db, key) == "metric" for key in keys):
            return True, ""
        return False, "hearth.db does not contain units=metric for this save"
    if all(_preference_value(hearth_db, key) == "metric" for key in keys):
        return True, ""
    return False, "hearth.db does not contain units=metric for this save"


def _is_natural_confirmation(reply: str) -> bool:
    """Require actual confirmation text, without prescribing its phrasing."""
    response = (reply or "").strip().replace("’", "'")
    if _PREFERENCE_DENIAL.search(_BENIGN_NEGATION.sub("", response)):
        return False
    # Questions alone confirm nothing.
    statements = re.sub(r"[^.!?。！？\n]*[?？]", "", response)
    return any(char.isalpha() for char in statements)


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
    if not _states_391_answer(response):
        return False, "reply did not answer 17 * 23 with 391"
    return True, "correct non-document math answer"


def _states_391_answer(reply: str) -> bool:
    """True when 391 is the stated answer, including a following explanation."""
    response = reply.replace("’", "'")
    contradictions = (_NEGATED_391, _STATED_OTHER_RESULT, _CORRECTED_391)
    if any(pattern.search(response) for pattern in contradictions):
        return False
    return _STATED_391.search(response) is not None


def _reply_is_about_earlier_document(
    reply: str,
    *,
    needle: str,
    document_text: str,
) -> bool:
    lowered = reply.casefold()
    if needle and needle.casefold() in lowered:
        return True
    if re.search(r"\b(?:document|file|attachment|uploaded|earlier|pdf|docx?)\b", lowered):
        return True
    reply_words = set(re.findall(r"\b[^\W\d_]+\b", lowered))
    for line in document_text.casefold().splitlines():
        if len(line) >= 12 and line in lowered:
            return True
        # Shared names and subject words catch reworded facts, such as ownership.
        words = set(re.findall(r"\b[^\W\d_]+\b", line)) - _DOCUMENT_STOP_WORDS
        shared = len(words & reply_words)
        if shared >= 2 and shared * 3 >= len(words) * 2:
            return True
    return False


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
    cases = load_documents_cases(yaml_path)
    for case in cases:
        if case.get("message") and not case.get("document"):
            continue
        if (
            case.get("reply_grader") in ("save_preference", "non_document_math")
            and not case.get("expect_regex")
            and not case.get("negative_control")
        ):
            continue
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
            doc_text = read_document_text(doc_path)
            if "hearth-roundtrip-doc-txt" in doc_text.lower():
                raise ValueError(f"{name}: negative_control file still contains needle token")
            continue
        doc_text = read_document_text(doc_path)
        if expect.startswith("(?i)") or "|" in expect or "\\b" in expect:
            continue
        if expect.lower() not in doc_text.lower():
            raise ValueError(f"{name}: positive case document missing needle {expect!r}")
    names = {str(c.get("name")) for c in cases}
    if not any("control" in n or "no-needle" in n for n in names):
        raise ValueError("documents.yaml needs a no-needle negative_control case")
