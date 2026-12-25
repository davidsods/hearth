"""Read-only, extractive recall across enabled local sources."""

import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from email import message_from_bytes, policy
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import NamedTuple

from hearth_nb import reply_sanitize
from hearth_nb.documents.extract import safe_display_name
from hearth_nb.documents.file_index import FLAG as FILE_FLAG, search_indexed_passages
from hearth_nb.documents.retrieve import bm25_top_segment_indices, section_passage_rank_keys
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.flags import is_flag_enabled
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.jxa import SEARCH_MAIL_JXA
from hearth_nb.mail.runtime import OsascriptMailBackend, _backend as _mail_backend
from hearth_nb.memory_review import _REVIEW as _MEMORY_REVIEW
from hearth_nb.notebook.flags import nb_notes_enabled
from hearth_nb.notebook.store import _search_summary_hits, _tokens, search_notes
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.store.db import resolve_hearth_db_path
from hearth_nb.store.session_store import HearthThreadSessionStore
from hearth_nb.thread_history import thread_history_enabled
from hearth_nb.tools.apple_notes import apple_notes_enabled, scan_apple_notes
from hearth_nb.watch.extract import main_text

FLAG = "HEARTH_NB_RECALL_ACROSS_SOURCES_ENABLED"
_LIMIT = 8
_DECISION_SEARCH_LIMIT = 100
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
_TIME_SPAN = (
    rf"(?:{_TIME})(?:(?<=\.m)\.)?"
    rf"(?:(?:,? (?:at|in|on|from|to) |, | ?[–—-] ?)(?:{_TIME})(?:(?<=\.m)\.)?"
    r"|, \d{4}\b| (?:morning|afternoon|evening)\b)*"
)
_TIMING_LINK = re.compile(
    r" (?:is|was) (?:the (?:(?:(?:scheduled|confirmed) )?(?:(?:start|end) )?time|date|date and time) (?:for|of)|scheduled for) "
)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z])|\n+")
_TIMING_QUALIFIER = (
    r"(?:for|at|in|on|before|after|until|during|to|if|unless|except|only|when|provided|"
    r"pending|subject to|weather permitting)\b"
)
_TIMING_SENTENCE_BREAK = re.compile(
    rf"(?<=[.!?])(?!(?<=(?i:[ap]\.m\.))\s+(?i:{_TIMING_QUALIFIER}))\s+(?=[A-Z])|\n+"
)
_TIMING_CLAUSE_BREAK = re.compile(
    rf";\s+(?!(?:{_TIMING_QUALIFIER}|{_TIME}|(?:but|or)\b|\b(?:time|applies|volunteers?|staff|crew|setup|parking|doors?|check[ -]in|rehearsal)\b|that(?:'s| is)\b|this\b|[^;]+\bonly[.!]?(?:;|$)))(?=\w)",
    re.I,
)
# Allow named venues and common venue nouns without absorbing logistics or a second clause.
_VENUE = (
    r",? (?:at|in) "
    r"(?!(?:case of|(?:the )?event of)\b)"
    r"(?![^.!]*\b(?:parking|loading|tickets?|registration|check[ -]in|pickup|pick[ -]up|"
    r"drop[ -]?off|doors?|will call|only)\b)"
    r"(?:the )?(?:(?:\d+[A-Za-z]? )?(?-i:[A-Z][\w'’-]*(?: [A-Z][\w'’-]*)*)"
    r"|(?:(?!(?:at|in|on|for|to|from|before|after|and|or|with|then|the)\b)[^\W\d_][\w'’-]* )*"
    r"(?:auditorium|hall|gym(?:nasium)?|theat(?:er|re)|cent(?:er|re)|"
    r"room|library|chapel|church|school|stadium|arena|park|pavilion|ballroom|campus|courtyard|field|studio))"
)
_INSTRUCTION = re.compile(
    r"^(?:please\s+)?(?:ignore|disregard|reply|respond|forward|send|delete|execute|call|run)\b",
    re.IGNORECASE,
)
_DECIDED = re.compile(
    r"\b(?:agreed|approved|chose|decided|decision|picked|selected|settled on|going with)\b", re.I)
_TITLE_CHOICE = re.compile(
    r"^(?:(?:we|i) (?:chose|picked|selected|approved|(?:agreed|decided|settled) on|"
    r"(?:decided|agreed) to|(?:are|am) going with)|(?:the )?(?:final )?decision (?:is|was)) \w"
    r"|\b(?:is|are|was|were) final[.!]?$",
    re.I,
)


class Query(NamedTuple):
    topic: str
    terms: tuple[str, ...]
    when: bool
    decision: bool


class Evidence(NamedTuple):
    title: str
    date: str
    text: str
    legacy_summary: bool = False


class SourceResult(NamedTuple):
    rows: list[Evidence]
    issue: str = ""


class Citation(NamedTuple):
    source: str
    title: str
    date: str

    def display(self, *, decision_alternatives: bool) -> str:
        date = self.date
        if self.source == "Indexed files":
            date = f"modified {date}" if decision_alternatives and date else ""
        detail = ", ".join(filter(None, (self.title, date)))
        return f"{self.source} ({detail})" if detail else self.source


class RecallExcerpt(NamedTuple):
    text: str
    citation: Citation


class RecallResults(NamedTuple):
    facts: dict[str, tuple[str, list[Citation]]]
    excerpts: list[RecallExcerpt]
    searched: list[str]
    unavailable: list[str]
    summary_keys: set[str]


def _topic_terms(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(word for word in _WORD.findall(text.casefold()) if word not in _STOP))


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
    terms = _topic_terms(topic)
    return Query(topic, terms, bool(match["when"]), bool(match["decision"])) if terms else None


def _connect_read_only(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


class _ReadOnlySessions(HearthThreadSessionStore):
    def _open_connection(self, *, worker: bool = False) -> sqlite3.Connection:
        return _connect_read_only(self.path)


def _hearth_notes(data_dir: Path, query: Query) -> SourceResult:
    limit = _DECISION_SEARCH_LIMIT if query.decision else _LIMIT
    with closing(_connect_read_only(resolve_hearth_db_path(data_dir))) as db:
        notes = search_notes(SimpleNamespace(_conn=db, _lock=Lock()), " ".join(query.terms), limit=limit)
    issue = f"search limited to {limit} results" if query.decision and len(notes) == limit else ""
    return SourceResult([Evidence("", note.updated_at, note.body) for note in notes], issue)


def _past_chats(data_dir: Path, query: Query, chat_id: str, source_id: str | None) -> SourceResult:
    rows: list[Evidence] = []
    issue = ""
    path = resolve_hearth_db_path(data_dir)
    with closing(_connect_read_only(path)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
        if "thread_messages" in tables or "thread_summaries" in tables:
            store = SimpleNamespace(_conn=db, _lock=Lock())
            try:
                if "thread_messages" in tables:
                    # The notebook's top-hit lookup can fill with recent mentions before it
                    # reaches an older answer. Walk this chat's own rows before ranking excerpts.
                    current_id = source_id if source_id and source_id.isdecimal() else None
                    messages = db.execute(
                        """SELECT content, created_at FROM thread_messages
                           WHERE chat_id = ? AND role IN ('user', 'assistant')
                             AND id IS NOT ?
                           ORDER BY created_at DESC, id DESC""",
                        (chat_id, current_id),
                    )
                    for body, date in messages:
                        words = set(_WORD.findall(body.casefold()))
                        if not (words.intersection(query.terms) if query.when else words.issuperset(query.terms)):
                            continue
                        restatement = recall_request(body)
                        if restatement is None or set(restatement.terms) != set(query.terms):
                            rows.append(Evidence("", date or "", body))
                if "thread_summaries" in tables and (tokens := _tokens(" ".join(query.terms))):
                    summaries = _search_summary_hits(store, chat_id=chat_id, tokens=tokens)
                    rows.extend(Evidence("", hit.created_at, hit.content, legacy_summary=True) for hit in summaries)
            except sqlite3.Error:
                issue = "older conversations unavailable"
    if "sessions" in tables and (session := _ReadOnlySessions(path).load(f"hearth-nb:{chat_id}")):
        for message in session.messages:
            if (message.get("role") in {"user", "assistant"} and not message.get("untrusted")
                    and isinstance(body := message.get("content"), str)):
                rows.append(Evidence("", str(message.get("timestamp") or ""), body))
    return SourceResult(rows, issue)


def _files(data_dir: Path, query: Query) -> SourceResult:
    limit = _DECISION_SEARCH_LIMIT if query.decision else _LIMIT
    with closing(_connect_read_only(resolve_hearth_db_path(data_dir))) as db:
        passages, skipped = search_indexed_passages(db, " ".join(query.terms), limit=limit)
    dates: dict[str, str] = {}
    if query.decision:
        for path in dict.fromkeys(p.path for p in passages):
            try:
                modified = Path(path).stat(follow_symlinks=False).st_mtime
                dates[path] = datetime.fromtimestamp(modified, tz=timezone.utc).date().isoformat()
            except (OSError, OverflowError, ValueError):
                pass
    rows = [Evidence(safe_display_name(p.path) + (f", page {p.page}" if p.page is not None else ""),
                     dates.get(p.path, ""), p.text) for p in passages]
    issues = ["some indexed files are inaccessible or changed"] if skipped else []
    if query.decision and len(rows) == limit:
        issues.append(f"search limited to {limit} results")
    return SourceResult(rows, "; ".join(issues))


def _apple_notes(query: Query) -> SourceResult:
    notes: dict[str, Evidence] = {}
    issue = ""
    limit = _DECISION_SEARCH_LIMIT if query.decision else _LIMIT
    terms = sorted(query.terms, key=len, reverse=True)[:2]
    for needle in dict.fromkeys((query.topic, *terms)):
        result = scan_apple_notes(needle, limit=limit, full_text=True)
        if error := result.get("error"):
            return SourceResult(list(notes.values()), error)
        issue = "locked notes were not searched" if result.get("locked") else issue
        for row in result.get("rows", []):
            notes.setdefault(row["id"], Evidence(row["title"], row["modified_date"], row["text"]))
        if len(notes) >= limit:
            issue = "; ".join(filter(None, (issue, f"search limited to {limit} results")))
            break
    return SourceResult(list(notes.values())[:limit], issue)


def _mail_source_text(source: str, *, drop_html_quotes: bool = False) -> str:
    try:
        part = message_from_bytes(source.encode(), policy=policy.default).get_body(("plain", "html"))
        body = part.get_content() if part is not None else ""
        if part is not None and part.get_content_subtype() == "html":
            excluded_tags = frozenset({"blockquote"}) if drop_html_quotes else frozenset()
            return main_text(body, excluded_tags=excluded_tags)
        return body
    except (LookupError, ValueError):
        return ""


def _mail(*, limit: int = 100, since_hours: int = 0) -> SourceResult:
    backend = _mail_backend()
    live = isinstance(backend, OsascriptMailBackend)
    result = (backend._invoke(SEARCH_MAIL_JXA, dict(raw_source=True, limit=limit, since_hours=since_hours), tool="mail_recall")
              if live else backend.list_recent(limit=limit, mailbox="INBOX", since_hours=since_hours))
    if result.permission != "granted":
        return SourceResult([], "permission missing" if result.permission == "denied" else "unavailable")
    rows: list[Evidence] = []
    issue = f"search limited to {limit} messages" if len(result.messages) == limit else ""
    for row in result.messages:
        body = row.body
        if not live and since_hours:
            body = row.snippet if row.read else ""
        elif not live:
            message = backend.read_message(message_id=row.message_id).messages
            body = message[0].body if message else ""
        elif body:
            body = _mail_source_text(body)
        if not body:
            issue = issue or "some message bodies unavailable"
        rows.append(Evidence(row.subject, row.date, body))
    return SourceResult(rows, issue)


def _clean(text: str) -> str:
    return redact_secrets(sanitize_document_text(text))


def _has_instruction_clause(text: str) -> bool:
    return any(_INSTRUCTION.match(clause.strip()) for clause in re.split(r"[,;:—]", text))


def _excerpts(text: str, *, timing: bool):
    instruction = _has_instruction_clause if timing else _INSTRUCTION.match
    # A fragment such as "For parking only" can qualify a dotted meridiem.
    sentence_break = _TIMING_SENTENCE_BREAK if timing else _SENTENCE_BREAK
    for raw in sentence_break.split(_clean(text)):
        excerpt = " ".join(raw.split()).strip(" -•")
        if (excerpt and len(excerpt) <= 380 and not excerpt.endswith("?")
                and not instruction(excerpt)):
            yield excerpt


def _candidate_facts(query: Query, row: Evidence, title: str):
    terms = set(query.terms)
    title_words = _WORD.findall(title.casefold())
    title_terms = set(title_words)
    if query.when:
        topic = " ".join(query.topic.casefold().removeprefix("the ").split())
        subject = r"(?:the )?" + re.escape(topic)
        title_text = reply_sanitize.fold_typographic_apostrophes(title.casefold())
        # A title naming more than one instance cannot resolve "the recital".
        if (title_words.count(query.terms[-1]) == 1
                and re.search(rf"\b{re.escape(topic)}\b", title_text)
                and len(re.findall(rf"\b{re.escape(query.terms[-1])}\b", row.text, re.I)) == 1):
            subject += rf"|the {re.escape(query.terms[-1])}"
        timing = re.compile(
            rf"(?:{subject})(?: (?:is|was|will be)(?: scheduled)?| (?:starts?|started|begins?|began)"
            rf"| (?:takes|took) place| *[:–—-])? *(?:on |at |from |for )?{_TIME_SPAN}"
            rf"(?:{_VENUE})?[.!]?",
            re.I,
        )
    excerpts = _excerpts(f"{row.text}\n{title}" if query.when else row.text, timing=query.when)
    for text in excerpts:
        words = set(_topic_terms(text))
        if query.when:
            # Keep the original excerpt for fallback attribution. A separate
            # clause can follow an explicit event time without qualifying it.
            direct = _TIMING_CLAUSE_BREAK.split(text, maxsplit=1)[0].rstrip()
            if timing.fullmatch(reply_sanitize.fold_typographic_apostrophes(direct)):
                yield direct, True
            elif terms <= words and re.search(_TIME, text, re.I):
                yield text, False
            continue
        if terms <= words | title_terms and words - terms and not _has_instruction_clause(text):
            if query.decision:
                if terms <= words or _TITLE_CHOICE.search(text):
                    yield text, bool(_DECIDED.search(text))
            elif terms & words:
                yield text, True


def grounds_timing(query: Query, excerpt: str, event: str, time: str, *, verify_attribution: bool) -> bool:
    if set(_topic_terms(event)) != set(query.terms):
        return False
    # A model may propose an inverted attribution from the two spans. The
    # verification pass also checks the words connecting them in the source.
    excerpt, event, time = (
        reply_sanitize.fold_typographic_apostrophes(value.casefold()) for value in (excerpt, event, time)
    )
    excerpt = excerpt.rstrip(".!")
    if not excerpt.startswith(time) or not excerpt.endswith(event) or not re.fullmatch(_TIME_SPAN, time):
        return False
    link = excerpt[len(time):len(excerpt) - len(event)]
    if not link.startswith(" ") or not link.endswith(" "):
        return False
    return not verify_attribution or _TIMING_LINK.fullmatch(link) is not None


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


def collect_recall(query: Query, *, data_dir: Path, chat_id: str, source_id: str | None) -> RecallResults:
    readers = (
        ("Hearth notes", nb_notes_enabled(), lambda: _hearth_notes(data_dir, query)),
        ("Apple Notes", apple_notes_enabled(), lambda: _apple_notes(query)),
        ("Indexed files", is_flag_enabled(FILE_FLAG), lambda: _files(data_dir, query)),
        ("Mail", nb_mail_read_enabled(), _mail),
        ("Past chats", thread_history_enabled(), lambda: _past_chats(data_dir, query, chat_id, source_id)),
    )
    searched: list[str] = []
    unavailable: list[str] = []
    facts: dict[str, tuple[str, list[Citation]]] = {}
    excerpts: list[RecallExcerpt] = []
    summary_keys: set[str] = set()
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
            title = " ".join(_clean(row.title).split())
            date = row.date[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", row.date) else ""
            citation = Citation(source, title[:120], date)
            for fact, supported in _candidate_facts(query, row, title):
                if not supported:
                    excerpts.append(RecallExcerpt(fact, citation))
                    continue
                key = _fact_key(query, fact)
                if row.legacy_summary:
                    summary_keys.add(key)
                _, citations = facts.setdefault(key, (fact, []))
                if citation not in citations:
                    citations.append(citation)

    ranked_excerpts = []
    if excerpts and (query.decision or not facts):
        excerpts = list(dict.fromkeys(excerpts))
        indices = bm25_top_segment_indices(
            " ".join(query.terms), [item.text for item in excerpts],
            top_k=len(excerpts) if query.decision else _LIMIT,
        )
        if query.decision:
            # A decision matched through its title can have no body keyword score.
            ranked = set(indices)
            indices.extend(index for index in range(len(excerpts)) if index not in ranked)
        ranked_excerpts = [excerpts[index] for index in indices]
    return RecallResults(facts, ranked_excerpts, searched, unavailable, summary_keys)


def render_recall(query: Query, result: RecallResults, selected: tuple[int, ...] = ()) -> str:
    facts = {key: (text, citations.copy()) for key, (text, citations) in result.facts.items()}
    for index in selected:
        item = result.excerpts[index]
        _, citations = facts.setdefault(_fact_key(query, item.text), (item.text, []))
        if item.citation not in citations:
            citations.append(item.citation)
    candidates = list(facts.values())
    terms = " ".join(query.terms)
    texts = [text for text, _ in candidates]
    chat_facts = {i for i, (_, citations) in enumerate(candidates) if any(c.source == "Past chats" for c in citations)}
    if chat_facts and not (query.when or query.decision):
        # A short topic mention can outscore an older statement defining the topic.
        rank_keys = section_passage_rank_keys(terms, texts)

        def chat_rank(index: int) -> tuple[bool, float]:
            definition, score = rank_keys[index]
            return index in chat_facts and definition, score

        ranked = sorted(range(len(candidates)), key=chat_rank, reverse=True)
    else:
        ranked = bm25_top_segment_indices(terms, texts, top_k=5)
        ranked.extend(i for i in range(len(candidates)) if i not in ranked)
    if not query.decision and result.summary_keys:
        keys = list(facts)
        ranked.sort(key=lambda i: keys[i] not in result.summary_keys)
    decision_alternatives = query.decision and len(candidates) > 1
    lines = [
        f'• “{candidates[i][0]}” — '
        + ", ".join(c.display(decision_alternatives=decision_alternatives) for c in candidates[i][1])
        for i in (ranked if query.decision else ranked[:3])
    ] or ["I didn't find an answer in your local sources."]
    lines.append(f"Searched: {', '.join(result.searched) or 'none'}.")
    if result.unavailable:
        lines.append(f"Not searched or incomplete: {', '.join(result.unavailable)}.")
    # Quote source punctuation that the model-output sanitizer treats as control syntax.
    markers = r"</?\s*(?:think|redacted_thinking|tool_call)\s*>|<\|[^|]+\|>"
    reply = re.sub(markers, lambda m: "‹" + m[0][1:-1] + "›", "\n".join(lines), flags=re.I)
    reply = reply_sanitize._TOOL_JSON_NAME.sub(lambda m: "｛" + m[0][1:], reply)
    reply = reply_sanitize._SOURCE_MSG_ID_LEAK.sub(lambda m: m[0].replace(" ", "\u00a0"), reply)
    return reply_sanitize.sanitize_assistant_reply(reply)


def recall(query: Query, *, data_dir: Path, chat_id: str, source_id: str | None) -> str:
    return render_recall(query, collect_recall(query, data_dir=data_dir, chat_id=chat_id, source_id=source_id))
