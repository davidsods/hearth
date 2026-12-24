"""Resolve a named reference for a draft using read-only source lookups."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple

from hearth_nb import file_read_turn
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.draft import source_drafting_enabled
from hearth_nb.documents.extract import extract_local_document
from hearth_nb.documents.limits import COULD_NOT_READ, DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT, TIMEOUT_REPLY
from hearth_nb.flags import flag_env_value

_LEAD = r"^(?:(?:please|can you|could you|would you)\s+)*"
_DRAFT_HEAD = _LEAD + r"((?:write|draft|compose|create|prepare|make)\s+.+?)"
_DRAFT = re.compile(_DRAFT_HEAD + r"\s+(?:using|based on|from)\s+(.+)$", re.I)
_TURN = re.compile(_LEAD + r"turn\s+(.+?)\s+into\s+(.+)$", re.I)
_CHOICE_BULLET = re.compile(r"^[-•][^\S\r\n]+")
_STYLE_START = re.compile(r"(?:,\s*|\s+)(?=using\s+\S)", re.I)
# Recognize common adverbs while keeping title-cased names like Italy out of the -ly heuristic.
_TARGET_PREPOSITION = re.compile(
    r"\b(?:to|for|on|about)(?:\s+(?:(?-i:[a-z]{2,}ly|[A-Z]{2,}LY)"
    r"|almost|also|always|even|just|less|more|most|much|never|not|often|only|quite|rather|still|too|very|well)){0,3}$",
    re.I,
)
_FORMATS = {"pdf": "pdf", "docx": "docx", "word": "docx", "md": "md", "markdown": "md"}
_OUTPUT = re.compile(r"\b(pdf|docx|word document|md|markdown)\b", re.I)
_TRAILING_OUTPUT = re.compile(
    r"\s+(?:as|in)\s+(?:a\s+)?\.?(pdf|docx|word document|md|markdown)(?:\s+file)?$", re.I
)
_PARENTHESIZED_OUTPUT = re.compile(rf"\s*(\({_OUTPUT.pattern}\))$", re.I)
_SOURCE_PREFIX = re.compile(
    r"^(?P<kind>apple notes?|hearth notes?|local file|(?:sent|uploaded) (?:file|document)|file|document|note)"
    r"\s+(?:(?:called|named|about)\s+)?(?P<name>.+)$", re.I
)
_FILENAME = re.compile(r"\.[a-z][a-z0-9]{0,11}$", re.I)
_QUOTED = r'("(?:[^"\\]|\\.)*")'
_APPLE_REF = re.compile(rf'{_QUOTED} in {_QUOTED}(?: \([^()]* #([a-f0-9]{{12}})\))?')
_CHOICE = re.compile(_DRAFT_HEAD + rf" using the (local file {_QUOTED}|sent document {_QUOTED} \(upload \d+, [^()]+\)"
                     rf"|apple note {_APPLE_REF.pattern}|hearth note \d+)$", re.I)
_QUOTES = "\"'“”‘’`"


class NamedSource(NamedTuple):
    name: str
    kind: str
    format: str
    request: str
    style: str = ""


class SourceResult(NamedTuple):
    text: str = ""
    reply: str = ""


def _split_style(output: str) -> tuple[str, str]:
    for modifier in reversed(list(_STYLE_START.finditer(output))):
        target = output[:modifier.start()].rstrip()
        # In "a guide to safely using the portal", the preposition introduces the topic.
        if modifier[0].startswith(",") or not _TARGET_PREPOSITION.search(target):
            style = output[modifier.end():]
            if suffix := _TRAILING_OUTPUT.search(style) or _PARENTHESIZED_OUTPUT.search(style):
                target += " " + suffix[1]
                style = style[:suffix.start()]
            return target, style
    return output, ""


def named_source_request(text: str) -> NamedSource | None:
    if not source_drafting_enabled():
        return None
    text = _CHOICE_BULLET.sub("", text.strip()).rstrip(".?!").strip()
    style = ""
    if turn := _TURN.fullmatch(text):
        source, output = turn[1], "Draft " + turn[2]
    elif choice := _CHOICE.fullmatch(text):
        output, source = choice[1], choice[2]
    elif draft := _DRAFT.fullmatch(text):
        output, source = draft[1], draft[2]
    else:
        return None
    if turn or choice:
        output, style = _split_style(output)
    if suffix := _TRAILING_OUTPUT.search(source):
        output += " " + suffix[1]
        source = source[:suffix.start()]
    source = re.sub(r"^(?:(?:the\s+)?(?:notes|text|contents)\s+in\s+)?(?:(?:my|the)\s+)?", "", source, flags=re.I)
    kind = "file"
    if sent := re.search(r"\s+(?:I sent|I uploaded)(?: earlier)?$", source, re.I):
        source, kind = source[:sent.start()], "sent document"
    if match := _SOURCE_PREFIX.fullmatch(source):
        kind = match["kind"].lower() if kind != "sent document" else kind
        source = match["name"]
    elif match := re.fullmatch(r"(.+?)\s+(?:(apple|hearth)\s+)?notes?", source, re.I):
        source, notebook = match.groups()
        kind = f"{notebook.lower()} note" if notebook else "note"
    elif kind == "file" and not ("/" in source or _FILENAME.search(source.rstrip(_QUOTES))):
        return None
    name = source.strip()
    if name and name[0] in _QUOTES and name[-1] in _QUOTES and not _APPLE_REF.fullmatch(name):
        try:
            name = json.loads(name)
        except ValueError:
            name = name[1:-1]
    if not name or len(name) > 512 or "\n" in name or "://" in name:
        return None
    fmt = _OUTPUT.search(output)
    return NamedSource(name, kind, _FORMATS[fmt[1].lower().split()[0]] if fmt else "text", output, style)


def _ambiguous(source: NamedSource, choices: list[str]) -> SourceResult:
    request = f"{source.request} {source.style}" if source.style else source.request
    requests = "\n".join(f"- {request} using the {choice}" for choice in choices[:5])
    return SourceResult(reply=f'I found more than one source named "{source.name}". Which one should I use?\n'
                              f"Copy one of these requests:\n{requests}")


def _note_source(settings, source: NamedSource, missing: SourceResult) -> SourceResult:
    from hearth_nb.notebook.flags import nb_notes_enabled
    from hearth_nb.notebook.runtime import notebook_backend_from_env
    from hearth_nb.notebook.store import list_active_notes
    from hearth_nb.tools.apple_notes import apple_notes_enabled, read_apple_note_text, scan_apple_notes

    name = source.name
    wanted = " ".join(name.casefold().split())
    local = []
    if not source.kind.startswith("apple") and nb_notes_enabled():
        for note in list_active_notes(notebook_backend_from_env(settings.data_dir)):
            heading = note.body.partition("\n")[0].strip("# ").casefold()
            if wanted in (heading, heading.partition(":")[0].strip()) or str(note.id) == name:
                local.append(note)
    apple = {}
    if not source.kind.startswith("hearth") and apple_notes_enabled():
        match = _APPLE_REF.fullmatch(name)
        title, folder = (json.loads(match[1]), json.loads(match[2])) if match else (name, "")
        result = scan_apple_notes(title, limit=5, title_only=True, folder=folder)
        if result.get("error") and source.kind.startswith("apple"):
            return SourceResult(reply=result["error"])
        for row in result["rows"]:
            ref = sha256(row["id"].encode()).hexdigest()[:12]
            if match and match[3] and match[3] != ref:
                continue
            modified = row["modified_date"][:16].replace("T", " ")
            title, folder = (json.dumps(row[key], ensure_ascii=False) for key in ("title", "folder"))
            apple[f"Apple note {title} in {folder} ({modified} #{ref})"] = row["id"]
    if len(local) + len(apple) > 1:
        return _ambiguous(source, [f"Hearth note {note.id}" for note in local[:5]] + list(apple))
    if local:
        return SourceResult(text=local[0].body)
    if apple:
        result = read_apple_note_text(next(iter(apple.values())))
        return SourceResult(text=result.get("text", ""), reply=result.get("error", ""))
    return missing


def _extract_allowed(path, roots, settings, root) -> SourceResult:
    try:
        with tempfile.TemporaryDirectory(dir=root, prefix=".draft-source-") as temporary:
            copy = Path(temporary) / path.name
            if failure := file_read_turn._copy_local_file(path, copy, roots, settings.document_max_bytes):
                return SourceResult(reply=failure)
            result = extract_local_document(
                copy, filename=path.name, mime_type=None, declared_bytes=None,
                max_bytes=settings.document_max_bytes, max_pages=settings.document_max_pages,
                max_stored_chars=settings.document_max_stored_chars,
            )
    except OSError:
        return SourceResult(reply=COULD_NOT_READ)
    return SourceResult(text="\n".join(result.segments), reply=result.user_message)


async def resolve_named_source(settings, chat: str, source: NamedSource, root: Path) -> SourceResult:
    name = source.name
    missing = SourceResult(reply=f'I couldn\'t find "{name}".')
    if "note" in source.kind:
        return await asyncio.to_thread(_note_source, settings, source, missing)
    uploads = []
    if settings.document_qa_enabled and source.kind != "local file" and "/" not in name:
        uploads = document_memory_store(settings.data_dir).find_draft_uploads(chat, name)
    located = None
    if (settings.document_qa_enabled and flag_env_value("HEARTH_NB_FILE_READ")
            and not source.kind.startswith(("sent", "uploaded"))):
        located = await asyncio.to_thread(file_read_turn._locate, name, not uploads, drafting=True)
    if isinstance(located, str):
        return SourceResult(reply=located)
    paths = [located[0]] if isinstance(located, tuple) else located or []
    if len(paths) + len(uploads) > 1:
        return _ambiguous(source, [f"local file {json.dumps(str(path), ensure_ascii=False)}" for path in paths]
                          + [f"sent document {label}" for label, _ in uploads])
    if isinstance(located, tuple):
        path, roots = located
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_extract_allowed, path, roots, settings, root),
                settings.document_extract_timeout_sec or DOCUMENT_EXTRACT_TIMEOUT_SEC_DEFAULT,
            )
        except TimeoutError:
            return SourceResult(reply=TIMEOUT_REPLY)
    return SourceResult(text=uploads[0][1]) if uploads else missing
