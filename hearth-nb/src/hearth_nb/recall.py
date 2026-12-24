"""Read-only, extractive recall across enabled local sources."""

import os
import re
import sqlite3
from contextlib import closing
from email import message_from_bytes, policy
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import NamedTuple

from hearth_nb import reply_sanitize
from hearth_nb.documents.extract import safe_display_name
from hearth_nb.documents.file_index import FLAG as FILE_FLAG, search_indexed_passages
from hearth_nb.documents.retrieve import bm25_top_segment_indices
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.flags import is_flag_enabled
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.jxa import SEARCH_MAIL_JXA
from hearth_nb.mail.runtime import OsascriptMailBackend, _backend as _mail_backend
from hearth_nb.memory_review import _REVIEW as _MEMORY_REVIEW
from hearth_nb.notebook.flags import nb_notes_enabled
from hearth_nb.notebook.store import _hit_rank, _search_message_hits, _search_summary_hits, _tokens, search_notes
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.store.db import resolve_hearth_db_path
from hearth_nb.store.session_store import HearthThreadSessionStore
from hearth_nb.thread_history import thread_history_enabled
from hearth_nb.tools.apple_notes import apple_notes_enabled, scan_apple_notes
from hearth_nb.watch.extract import main_text

FLAG = "HEARTH_NB_RECALL_ACROSS_SOURCES_ENABLED"
_LIMIT = 8
_REQUEST = re.compile(
    r"(?P<decision>what did (?:we|i) (?:decide|agree) (?:on|about))\s+(?P<decided_topic>[^?\n]+)"
    r"|(?P<when>when (?:is|was))\s+(?P<event>[^?\n]+)"
    r"|(?:recall|what do (?:you|we) know about|what do you remember about)\s+(?P<topic>[^?\n]+)",
    re.IGNORECASE,
)
_WORD = re.compile(r"[^\W_]+")
_STOP = {"a", "an", "and", "for", "in", "my", "of", "our", "s", "the", "to"}
_TIME = (
    r"\b(?:mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
    r"|noon|midnight)\b|\b\d{1,2}(?::\d{2}(?:\s*[ap]\.?m)?|\s*[ap]\.?m)\b"
    r"|\b\d{1,4}[-/]\d{1,2}(?:[-/]\d{1,4})?\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b"
    r"|(?<=\bat )(?:[01]?\d|2[0-3])\b(?![:/-]\d)"
)
_INSTRUCTION = re.compile(
    r"^(?:please\s+)?(?:ignore|disregard|reply|respond|forward|send|delete|execute|call|run)\b",
    re.IGNORECASE,
)
_DECIDED = re.compile(
    r"\b(?:agreed|approved|chose|decided|decision|picked|selected|settled on|going with)\b", re.I)


class Query(NamedTuple):
    topic: str
    terms: tuple[str, ...]
    when: bool
    decision: bool


class Evidence(NamedTuple):
    title: str
    date: str
    text: str


class SourceResult(NamedTuple):
    rows: list[Evidence]
    issue: str = ""


def recall_request(text: str) -> Query | None:
    if os.environ.get(FLAG, "").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    text = reply_sanitize.fold_typographic_apostrophes(text.strip())
    if len(text) > 300 or re.search(r"://|[;!\r\n]|\b(?:and then|and also)\b", text, re.I):
        return None
    match = _REQUEST.fullmatch(text.rstrip("?"))
    if not match or _MEMORY_REVIEW.match(text):
        return None
    topic = (match["decided_topic"] or match["event"] or match["topic"]).strip(" .")
    terms = tuple(dict.fromkeys(word for word in _WORD.findall(topic.casefold()) if word not in _STOP))
    return Query(topic, terms, bool(match["when"]), bool(match["decision"])) if terms else None


def _connect_read_only(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


class _ReadOnlySessions(HearthThreadSessionStore):
    def _open_connection(self, *, worker: bool = False) -> sqlite3.Connection:
        return _connect_read_only(self.path)


def _hearth_notes(data_dir: Path, query: Query) -> SourceResult:
    with closing(_connect_read_only(resolve_hearth_db_path(data_dir))) as db:
        notes = search_notes(SimpleNamespace(_conn=db, _lock=Lock()), " ".join(query.terms), limit=_LIMIT)
    return SourceResult([Evidence("", note.updated_at, note.body) for note in notes])


def _past_chats(data_dir: Path, query: Query, chat_id: str, source_id: str | None) -> SourceResult:
    rows: list[Evidence] = []
    issue = ""
    path = resolve_hearth_db_path(data_dir)
    with closing(_connect_read_only(path)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
        if "thread_messages" in tables and (tokens := _tokens(" ".join(query.terms))):
            store = SimpleNamespace(_conn=db, _lock=Lock())
            try:
                hits = _search_message_hits(
                    store, chat_id=chat_id, tokens=tokens, limit=_LIMIT,
                    exclude_message_id=int(source_id) if source_id and source_id.isdecimal() else None,
                )
                hits.sort(key=lambda hit: _hit_rank(hit, tokens), reverse=True)
                for hit in hits or _search_summary_hits(store, chat_id=chat_id, tokens=tokens)[:1]:
                    evidence = Evidence("", hit.created_at, hit.content)
                    restatement = recall_request(hit.content)
                    if (restatement is None or restatement.terms != query.terms) and any(_facts(query, evidence)):
                        rows.append(evidence)
                        break
            except sqlite3.Error:
                issue = "older conversations unavailable"
    if "sessions" in tables and (session := _ReadOnlySessions(path).load(f"hearth-nb:{chat_id}")):
        for message in session.messages:
            if (message.get("role") in {"user", "assistant"} and not message.get("untrusted")
                    and isinstance(body := message.get("content"), str)):
                rows.append(Evidence("", str(message.get("timestamp") or ""), body))
    return SourceResult(rows, issue)


def _files(data_dir: Path, query: Query) -> SourceResult:
    with closing(_connect_read_only(resolve_hearth_db_path(data_dir))) as db:
        passages, skipped = search_indexed_passages(db, " ".join(query.terms))
    rows = [Evidence(safe_display_name(p.path) + (f", page {p.page}" if p.page is not None else ""), "", p.text)
            for p in passages]
    return SourceResult(rows, "some indexed files are inaccessible or changed" if skipped else "")


def _apple_notes(query: Query) -> SourceResult:
    notes: dict[str, Evidence] = {}
    issue = ""
    terms = sorted(query.terms, key=len, reverse=True)[:2]
    for needle in dict.fromkeys((query.topic, *terms)):
        result = scan_apple_notes(needle, limit=_LIMIT, full_text=True)
        if error := result.get("error"):
            return SourceResult(list(notes.values()), error)
        issue = "locked notes were not searched" if result.get("locked") else issue
        for row in result.get("rows", []):
            notes.setdefault(row["id"], Evidence(row["title"], row["modified_date"], row["text"]))
        if len(notes) >= _LIMIT:
            issue = "; ".join(filter(None, (issue, f"search limited to {_LIMIT} results")))
            break
    return SourceResult(list(notes.values())[:_LIMIT], issue)


def _mail() -> SourceResult:
    backend = _mail_backend()
    live = isinstance(backend, OsascriptMailBackend)
    limit = 100
    result = (backend._invoke(SEARCH_MAIL_JXA, {"raw_source": True, "limit": limit}, tool="mail_recall")
              if live else backend.list_recent(limit=limit, mailbox="INBOX", since_hours=0))
    if result.permission != "granted":
        return SourceResult([], "permission missing" if result.permission == "denied" else "unavailable")
    rows: list[Evidence] = []
    issue = "search limited to 100 messages" if len(result.messages) == limit else ""
    for row in result.messages:
        body = row.body
        if not live:
            message = backend.read_message(message_id=row.message_id).messages
            body = message[0].body if message else ""
        elif body:
            try:
                part = message_from_bytes(body.encode(), policy=policy.default).get_body(("plain", "html"))
                body = part.get_content() if part is not None else ""
                if part is not None and part.get_content_subtype() == "html":
                    body = main_text(body)
            except (LookupError, ValueError):
                body = ""
        if not body:
            issue = issue or "some message bodies unavailable"
        rows.append(Evidence(row.subject, row.date, body))
    return SourceResult(rows, issue)


def _clean(text: str) -> str:
    return redact_secrets(sanitize_document_text(text))


def _facts(query: Query, row: Evidence):
    terms = set(query.terms)
    title = " ".join(_clean(row.title).split())
    title_words = set(_WORD.findall(title.casefold()))
    excerpts = re.split(r"(?<=[.!?])\s+(?=[A-Z])|\n+", _clean(row.text))
    if query.when:
        subject = r"(?:the )?" + re.escape(" ".join(query.topic.casefold().removeprefix("the ").split()))
        if terms <= title_words:
            subject += rf"|the {re.escape(query.terms[-1])}"
        timing = re.compile(
            rf"(?:{subject})(?: (?:is|was|will be)(?: scheduled)?| (?:starts?|started|begins?|began)"
            rf"| (?:takes|took) place| *[:–—-])? *(?:on |at |from |for )?(?:{_TIME})"
            rf"(?=$|[.;!?)]|, (?:\d{{4}}\b|{_TIME})|,? (?:at|in|on|from|to|morning|afternoon|evening)\b)"
        )
        excerpts.append(title)
    for raw in excerpts:
        text = " ".join(raw.split()).strip(" -•")
        if not text or len(text) > 380 or text.endswith("?") or _INSTRUCTION.match(text):
            continue
        if query.when:
            if timing.match(reply_sanitize.fold_typographic_apostrophes(text.casefold())):
                yield text
            continue
        words = set(_WORD.findall(text.casefold()))
        supports_answer = _DECIDED.search(f"{title}\n{text}") if query.decision else terms & words
        if supports_answer and terms <= words | title_words and words - terms - _STOP:
            yield text


def _fact_key(query: Query, fact: str) -> str:
    text = reply_sanitize.fold_typographic_apostrophes(fact.casefold()).removesuffix(".")
    topic = r"(?:the )?" + re.escape(query.topic.casefold().removeprefix("the "))
    # Only normalize the framing. Keep the complete payload, including qualifiers.
    if query.when:
        text = re.sub(r"\b([ap])\.m\b\.?", r"\1m", text)
        text = re.sub(rf"^{topic} (?:is|starts)(?: on| at)? ", "", text)
        return re.sub(r"^([a-z]+day)(?:, | at )(?=\d)", r"\1 ", text)
    if query.decision:
        text = re.sub(rf"^(?:for {topic}, |{topic}(?:[:,] | decision(?:: | (?:is|was) )))", "", text)
        text = re.sub(r"^(?:we (?:chose|picked|selected|(?:decided|agreed|settled) on|"
                      r"(?:decided to go|are going|went) with|(?:decided|agreed) to) |"
                      r"(?:the )?(?:final )?decision (?:is|was) )", "", text)
        text = re.sub(r"^(?:to )?(?:use|install) ", "", text)
        return re.sub(rf" for {topic}$", "", text)
    return text


def recall(query: Query, *, data_dir: Path, chat_id: str, source_id: str | None) -> str:
    readers = (
        ("Hearth notes", nb_notes_enabled(), lambda: _hearth_notes(data_dir, query)),
        ("Apple Notes", apple_notes_enabled(), lambda: _apple_notes(query)),
        ("Indexed files", is_flag_enabled(FILE_FLAG), lambda: _files(data_dir, query)),
        ("Mail", nb_mail_read_enabled(), _mail),
        ("Past chats", thread_history_enabled(), lambda: _past_chats(data_dir, query, chat_id, source_id)),
    )
    searched: list[str] = []
    unavailable: list[str] = []
    facts: dict[str, tuple[str, list[str]]] = {}
    for source, enabled, read in readers:
        if not enabled:
            unavailable.append(f"{source} (off)")
            continue
        try:
            result = read()
        except (OSError, sqlite3.Error):
            result = SourceResult([], "unavailable")
        if result.issue:
            unavailable.append(f"{source} ({_clean(result.issue)})")
        if result.rows or not result.issue:
            searched.append(source)
        for row in result.rows:
            title = " ".join(_clean(row.title).split())[:120]
            date = row.date[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", row.date) else ""
            detail = ", ".join(filter(None, (title, date)))
            citation = f"{source} ({detail})" if detail else source
            for fact in _facts(query, row):
                _, citations = facts.setdefault(_fact_key(query, fact), (fact, []))
                if citation not in citations:
                    citations.append(citation)

    candidates = list(facts.values())
    ranked = bm25_top_segment_indices(" ".join(query.terms), [text for text, _ in candidates], top_k=5)
    ranked.extend(i for i in range(len(candidates)) if i not in ranked)
    lines = [
        f'• “{candidates[i][0]}” — {", ".join(candidates[i][1])}'
        for i in ranked[:3]
    ] or ["I didn't find an answer in your local sources."]
    lines.append(f"Searched: {', '.join(searched) or 'none'}.")
    if unavailable:
        lines.append(f"Not searched or incomplete: {', '.join(unavailable)}.")
    # Quote source punctuation that the model-output sanitizer treats as control syntax.
    markers = r"</?\s*(?:think|redacted_thinking|tool_call)\s*>|<\|[^|]+\|>"
    reply = re.sub(markers, lambda m: "‹" + m[0][1:-1] + "›", "\n".join(lines), flags=re.I)
    reply = reply_sanitize._TOOL_JSON_NAME.sub(lambda m: "｛" + m[0][1:], reply)
    reply = reply_sanitize._SOURCE_MSG_ID_LEAK.sub(lambda m: m[0].replace(" ", "\u00a0"), reply)
    return reply_sanitize.sanitize_assistant_reply(reply)
