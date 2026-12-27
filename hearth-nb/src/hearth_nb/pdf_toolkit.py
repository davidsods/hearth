"""Merge, split, inspect and redact PDFs in the allowed folders, after a yes (HEA-533).

Code reads the request; no model is asked. A redaction covers exactly what the user named or asks back, because a wrong
guess would leave something private in a file they are about to share. The original files are never changed.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hearth_nb import file_read_turn
from hearth_nb.approvals import ImpactTag
from hearth_nb.approvals_store import PDF_TOOLKIT_ACTION
from hearth_nb.documents import pdf_tools
from hearth_nb.documents.files import safe_file_key
from hearth_nb.documents.pdf_tools import KINDS, Findings, PdfToolError, Targets
from hearth_nb.flags import flag_env_value
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.sheet_analysis import _OTHER_TASK, _named_files, _roots

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.turn.context import TurnContext

FLAG = "HEARTH_NB_PDF_TOOLKIT_ENABLED"
TOOL_NAME = "pdf_toolkit"
MAX_FILES = 20
_TIMEOUT_S = 180
_FILE = re.compile(r"[^\s\"'“”‘’<>|,;]+\.pdf\b", re.I)
_QUOTED_FILE = re.compile(r"[\"“']([^\"“”'\n]{1,200}\.pdf)[\"”']", re.I)
_OUTPUT = re.compile(
    r"[,;]?\s*(?:and\s+)?(?:(?:save|name|call)\s+(?:it|them|that|the\s+(?:new\s+)?(?:file|copy|result|pdf))\s+(?:as\s+|to\s+)?|\b(?:as|into|called|named)\s+)"
    r"(?:a\s+(?:new\s+)?(?:file|pdf)\s+(?:called|named)\s+)?[\"“']?(?P<name>[^\"“”'/\n]{1,120}?\.pdf)[\"”']?\s*[.!?]*\s*$", re.I)

_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth")
_COUNTS = {word: n for n, word in enumerate(("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"), 1)}
_PAGE_WORDS = rf"(?:(?:out|only|just|the|me|a\s+copy\s+of|and|last|\d+(?:st|nd|rd|th)?|{'|'.join((*_ORDINALS, *_COUNTS))})[\s,]+)*pages?\b"
_REDACT = re.compile(r"\b(?:redact(?:ed|ing|ion)?|black(?:ed)?[\s-]+out|blank\s+out|censor|cover\s+up|mask)\b", re.I)
_SCRUB = re.compile(r"\b(?:remove|delete|strip|scrub|hide|erase|get\s+rid\s+of|take(?=\b.*\bout\b))\b", re.I)
_MERGE = re.compile(r"\b(?:merge|combine|join|concatenate|stitch|append|put\b.*\btogether)\b", re.I)
_ADD_TO = re.compile(r"\b(?:append|add|insert)\b.*\.pdf\W+(?:in)?to\b.*\.pdf", re.I)
_SPLIT = re.compile(r"\b(?:split|break\s+up|break|separate|divide)\b", re.I)
_EXTRACT = re.compile(rf"\b(?:extract|pull(?:\s+out)?|save|copy|grab|keep|cut(?:\s+out)?|export)\s+{_PAGE_WORDS}", re.I)
_DROP = re.compile(rf"\b(?:remove|delete|drop)\s+{_PAGE_WORDS}", re.I)
_INSPECT = re.compile(
    r"\b(?:how\s+many\s+pages|page\s+count|number\s+of\s+pages|how\s+long\s+is|metadata|properties|who\s+(?:wrote|made|created|is\s+the\s+author)"
    r"|author\s+of|when\s+was\b.*\b(?:created|made|modified))\b", re.I)
_NOT_NOW = re.compile(r"\b(?:don['’]?t|do\s+not|never|without)\s+(?:\w+\s+){0,2}(?:merg|combin|join|split|redact|extract|remov|delet)", re.I)
_GENERAL_QUESTION = re.compile(r"(?:how|what|why|when|which|who|should|is|are|do|does)\b", re.I)
_WHY = re.compile(r"\s*\b(?:before|so(?:\s+that)?|because|since|when|if|as)\s+(?:i|we|you|it|they|he|she)\b.*$", re.I)
_LEFT_OUT = re.compile(r"\b(?:except|excluding|besides|other\s+than|apart\s+from|but\s+not|not|rest|odd|even|keep)\b|n['’]t\b", re.I)

_KIND_WORDS = {
    "ssn": r"(?:ssns?|socials?(?:\s+security)?)(?:\s+(?:numbers?|nos?\.?|#s?))?",
    "account": r"(?:(?:bank|checking|savings|credit|debit)\s+)*(?:accounts?|acct|cards?|routing|ibans?)(?:\s+(?:numbers?|nos?\.?|#s?))?",
    "email": r"e-?mails?(?:\s+address(?:es)?)?",
    "phone": r"(?:(?:tele)?phones?|cell(?:\s*phones?)?|mobiles?)(?:\s+(?:numbers?|nos?\.?|#s?))?",
}
_OWNER = re.compile(r"^(?:[\w-]+\s+){0,2}[\w-]+['’]s?\s+(?=\S)", re.I)
_FILLER = frozenset("""the a an all any every each my our your his her their its please of mentions mention instances instance occurrences occurrence word words
text phrase string name number out for me us from in on inside within both also then it that those these this copy version file pdf document
everywhere wherever appears appear shown entire whole save new make create can could you would i want need to with is are be and so""".split())
_JOINERS = {"of", "the", "and", "de", "la", "van", "von", "der", "&", "at", "for"}
_RANGE = r"\d+(?:\s*(?:-|–|—|to|through|thru)\s*(?:page\s+)?(?:\d+|the\s+end|end))?"
_PAGES = re.compile(
    rf"\bpages?\s+(?P<list>{_RANGE}(?:\s*(?:,\s*and|,|and|&)\s*(?:pages?\s+)?{_RANGE})*)(?P<on>\s+(?:onwards?|on\b(?!\s+\w)|and\s+(?:up|after)))?"
    rf"|\b(?P<edge>first|last)\s+(?P<count>\d+|{'|'.join(_COUNTS)})\s+pages\b"
    rf"|\b(?P<nth>{'|'.join(_ORDINALS)}|last|\d+(?:st|nd|rd|th))\s+(?:and\s+(?P<nth2>{'|'.join(_ORDINALS)}|last|\d+(?:st|nd|rd|th))\s+)?pages?\b", re.I)
_EACH = re.compile(rf"\bevery\s+(\d+|{'|'.join(_COUNTS)})\s+pages\b|\b(\d+|{'|'.join(_COUNTS)})(?:\s+pages\s+(?:each|per)|-page)\b", re.I)
_AFTER = re.compile(r"\b(after|at|from|before)\s+page\s+(\d+)\b", re.I)
_PARTS = re.compile(rf"\b(?:into|in)\s+(half|\d+|{'|'.join(_COUNTS)})\b(?!\s+pages?)(?:\s+(?:equal\s+)?(?:parts?|files?|pdfs?|pieces?|halves))?", re.I)

ASK_WHAT = ("I can redact Social Security numbers, account or card numbers, email addresses and phone numbers, or exact words you put in quotes. "
            'For example: redact SSNs and "Sample Name" from lease.pdf.')
ASK_PAGES = "Tell me the pages by number, like \"pages 2-4 and 7\"."


def enabled() -> bool:
    return flag_env_value(FLAG)


def _operation(text: str) -> str | None:
    if _NOT_NOW.search(text) or _OTHER_TASK.match(text):
        return None
    files = len(_FILE.findall(text))
    if not files and _GENERAL_QUESTION.match(text):
        return None
    if _REDACT.search(text):
        return "redact"
    if _DROP.search(text):
        return "drop"
    if _SCRUB.search(text) and files and (_kinds_named(text) or re.search(r"[\"“][^\"”]+[\"”]", _QUOTED_FILE.sub("", text))):
        return "redact"
    if (_MERGE.search(text) and (files != 1 or "pdfs" in text.casefold())) or _ADD_TO.search(text):
        return "merge"
    if _SPLIT.search(text):
        return "split"
    if _EXTRACT.search(text):
        return "extract"
    return "inspect" if files and _INSPECT.search(text) else None


def _kinds_named(text: str) -> bool:
    return any(re.search(rf"\b{words}(?!\w)", text, re.I) for words in _KIND_WORDS.values())


def should_run(ctx: TurnContext) -> bool:
    if not enabled() or not ctx.user_id or scheduled_run_active() or ctx.handler_notes.get("file_read_turn") is not None:
        return False
    text = ctx.user_text.strip()
    if len(text) > 600 or "\n" in text or "://" in text or not re.search(r"\bpdfs?\b", text, re.I):
        return False
    return _operation(text) is not None


async def handle_turn(ctx: TurnContext) -> str | None:
    text = ctx.user_text.strip()
    operation = _operation(text)
    if operation is None:
        return None
    try:
        plan = await asyncio.wait_for(asyncio.to_thread(_plan, ctx, text, operation), _TIMEOUT_S)
    except PdfToolError as exc:
        return str(exc)
    except TimeoutError:
        return "That took too long, so I stopped. Nothing was saved."
    except OSError:
        return "I couldn't open that file."
    # Asked for here, not in the thread: a plan that finishes after the time limit must not leave an approval waiting.
    return plan if isinstance(plan, str) else _propose(ctx, plan)


def _plan(ctx: TurnContext, text: str, operation: str) -> str | dict[str, Any]:
    """An answer, or what to ask approval for."""
    text, wanted = _output_name(text, operation)
    named = list(dict.fromkeys(_named_files(text, _FILE, _QUOTED_FILE)))
    named.sort(key=lambda name: at.start() if (at := re.search(rf"(?<!\w){re.escape(name)}", text, re.I)) else len(text))
    if not named:
        raise PdfToolError("Which PDF? Give me the file name. It has to be in a folder you've allowed me to read.")
    if len(named) > MAX_FILES:
        raise PdfToolError(f"I can work on up to {MAX_FILES} PDFs at a time.")
    paths = [_find(name) for name in named]
    if len(set(paths)) != len(paths):
        raise PdfToolError("Those are the same file. Name each PDF once.")
    rest = text
    for name in sorted(named, key=len, reverse=True):
        rest = re.sub(rf"[\"“']?{re.escape(name)}[\"”']?", " \x00 ", rest, flags=re.I)
    if operation == "merge":
        if len(paths) < 2:
            raise PdfToolError("Name at least two PDFs to merge, in the order you want them.")
        if re.search(r"\bpages?\b", rest, re.I):
            raise PdfToolError("I can merge whole files. To use only some pages, ask me to extract them first, then merge the new file.")
        if _ADD_TO.search(text) and len(paths) == 2 and not re.search(r"\b(?:front|beginning|start|top|before)\b", rest, re.I):
            paths.reverse()  # "append b.pdf to a.pdf"
    elif len(paths) > 1:
        raise PdfToolError("I can do that with one PDF at a time. Ask again with just one.")

    with _copies(ctx.settings.data_dir, paths) as copies:
        infos = [pdf_tools.inspect(copy) for copy in copies]
        if operation == "inspect":
            return _describe(copies[0], infos[0])
        payload: dict[str, Any] = {
            "operation": operation, "telegram": ctx.trace_channel == "telegram",
            "sources": [{"path": str(p), "sha256": _digest(c), "pages": i.pages} for p, c, i in zip(paths, copies, infos, strict=True)]}
        stem = paths[0].stem
        if operation == "merge":
            payload["outputs"] = [{"name": wanted or f"{stem}-merged.pdf", "pages": None}]
        elif operation == "redact":
            targets = _targets(rest)
            findings = pdf_tools.scan(copies[0], targets)
            if not findings.counts:
                return " ".join([f"I didn't find {_missing(targets, findings)} in {paths[0].name}, so I didn't make a new file.", *_blind_spots(findings)])
            hidden = any(pdf_tools._matches(pdf_tools.plain_text(n), targets) for n in (stem, wanted))
            name = "redacted.pdf" if hidden else wanted or f"{stem}-redacted.pdf"
            payload |= {"outputs": [{"name": name, "pages": None}], "kinds": list(targets.kinds), "terms": list(targets.terms),
                        "found": _found(targets, findings), "unchecked": _blind_spots(findings)}
            if payload["unchecked"]:
                payload["telegram"] = False  # it may still show something private: the user looks first, on this Mac
            if targets.kinds and re.search(r"\w['’]s?\s+\w", rest):
                payload["found"].append("That is every one in the file, not only one person's.")
        else:
            payload["outputs"] = _page_outputs(rest, operation, stem, infos[0].pages, wanted)
    return payload


def _output_name(text: str, operation: str) -> tuple[str, str]:
    """The new file's name, when the message ends with one, and the message without it."""
    match = _OUTPUT.search(text)
    if operation == "inspect" or match is None or (_ADD_TO.search(text) and re.match(r"\s*into\b", match[0], re.I)):
        return text, ""
    before = text[:match.start()]
    if not _FILE.search(before):
        return text, ""  # "split the file called lease.pdf"
    stem = re.sub(r"[^\w .()-]+", "-", Path(match["name"]).stem).strip(" .-")[:80]
    return before, f"{stem}.pdf" if stem else ""


def _find(name: str) -> Path:
    if not flag_env_value("HEARTH_NB_FILE_READ"):
        raise PdfToolError(f"I can't open {name}, because reading files on this Mac is turned off.")
    located = file_read_turn._locate(name, True, drafting=True)
    if isinstance(located, tuple):
        return located[0]
    if isinstance(located, list):
        raise PdfToolError(f"I found more than one file called {name}. Ask again with the full path of one:\n" + "\n".join(f"- {p}" for p in located))
    raise PdfToolError(located or f"I couldn't find a file called {name} in the folders you allowed.")


@contextmanager
def _copies(data_dir: Path, paths: list[Path]) -> Iterator[list[Path]]:
    """Private copies to work on. The allowed folders are checked here, so also again after the yes."""
    root = Path(data_dir) / "inbound-tmp"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    roots = _roots()
    with tempfile.TemporaryDirectory(dir=root, prefix=".pdf-", ignore_cleanup_errors=True) as folder:
        copies = []
        for index, path in enumerate(paths):
            if file_read_turn.file_search.path_allowed_for_read(path, roots) is None:
                raise PdfToolError(file_read_turn.OUTSIDE)
            (Path(folder) / str(index)).mkdir()
            copies.append(Path(folder) / str(index) / path.name)
            if failure := file_read_turn._copy_local_file(path, copies[-1], roots, pdf_tools.MAX_FILE_BYTES):
                raise PdfToolError(failure)
        yield copies


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def _describe(path: Path, info: pdf_tools.PdfInfo) -> str:
    size = path.stat().st_size
    shown = f"{size / 1024 / 1024:.1f} MB" if size >= 1024 * 1024 else f"{max(1, round(size / 1024))} KB"
    lines = [f"{path.name} has {_count(info.pages, 'page')}.",
             f"- Size: {shown}, first page {info.size[0] / 72:.1f} x {info.size[1] / 72:.1f} in"]
    for key, label in (("Title", "Title"), ("Author", "Author"), ("Creator", "Made with"), ("CreationDate", "Created"), ("ModDate", "Last changed")):
        if value := info.metadata.get(key):
            if date := re.match(r"D:(\d{4})(\d{2})(\d{2})", value):
                value = "-".join(date.groups())
            lines.append(f"- {label}: {value}")
    if not any(info.metadata.get(key) for key in ("Author", "Creator", "CreationDate")):
        lines.append("- The file doesn't say who made it or when.")
    return "\n".join(lines)


# ---------------------------------------------------------------- pages


def _number(word: str) -> int:
    word = word.casefold()
    return _COUNTS.get(word) or int(re.sub(r"\D", "", word))


def _page_groups(rest: str, total: int) -> list[list[int]]:
    """Pages the user named, one group per range, counted from 0. Any number left over means the request wasn't understood."""
    groups: list[list[int]] = []

    def take(first: int, last: int) -> None:
        if not 1 <= first <= last or last > total:
            raise PdfToolError(f"That PDF has {_count(total, 'page')}, so I can't use {'page' if first == last else 'pages'} "
                               f"{first if first == last else f'{first}-{last}'}. {ASK_PAGES}")
        groups.append(list(range(first - 1, last)))

    def nth(word: str) -> int:
        word = word.casefold()
        return total if word == "last" else _ORDINALS.index(word) + 1 if word in _ORDINALS else _number(word)

    for match in _PAGES.finditer(rest):
        if match["list"]:
            ranges = [re.findall(r"\d+|end", part, re.I) for part in re.findall(_RANGE, match["list"], re.I)]
            for index, part in enumerate(ranges):
                last = total if part[-1].casefold() == "end" or (match["on"] and index == len(ranges) - 1) else int(part[-1])
                take(int(part[0]), last)
        elif match["edge"]:
            count = _number(match["count"])
            take(*((1, count) if match["edge"].casefold() == "first" else (total - count + 1, total)))
        else:
            for word in filter(None, (match["nth"], match["nth2"])):
                take(nth(word), nth(word))
    if not groups or re.search(r"\d", _PAGES.sub(" ", rest)) or _LEFT_OUT.search(re.sub(r"\bkeep\b", "", rest, flags=re.I)):
        raise PdfToolError(f"I wasn't sure which pages you mean. {ASK_PAGES}")
    return groups


def _page_outputs(rest: str, operation: str, stem: str, total: int, wanted: str) -> list[dict[str, Any]]:
    if operation in ("extract", "drop"):
        pages = list(dict.fromkeys(page for group in _page_groups(rest, total) for page in group))
        if operation == "drop":
            pages = [page for page in range(total) if page not in pages]
            if not pages:
                raise PdfToolError("That would leave no pages, so there's nothing to save.")
        suffix = f"-pages-{_ranges(pages).replace(', ', '_')}" if operation == "extract" and len(_ranges(pages)) <= 30 else "-pages"
        return [{"name": wanted or f"{stem}{suffix}.pdf", "pages": pages}]
    groups = _split_groups(rest, total)
    if len(groups) < 2:
        raise PdfToolError(f"That PDF has {_count(total, 'page')}, so there's nothing to split.")
    if len(groups) > MAX_FILES:
        raise PdfToolError(f"That would make {len(groups):,} files. I can make up to {MAX_FILES}, so use bigger parts, like \"every 10 pages\".")
    base = Path(wanted).stem if wanted else stem
    return [{"name": f"{base}-pages-{_ranges(group)}.pdf" if len(group) > 1 else f"{base}-page-{group[0] + 1}.pdf", "pages": group} for group in groups]


def _split_groups(rest: str, total: int) -> list[list[int]]:
    every = list(range(total))
    if match := _EACH.search(rest):
        size = _number(match[1] or match[2])
        if size:
            return [every[i:i + size] for i in range(0, total, size)]
    if match := _AFTER.search(rest):
        cut = int(match[2]) - (0 if match[1].casefold() == "after" else 1)
        if not 0 < cut < total or re.search(r"\d", _AFTER.sub(" ", rest)):
            raise PdfToolError(f"I can't split there. That PDF has {_count(total, 'page')}. Ask again with one page number.")
        return [every[:cut], every[cut:]]
    if match := _PARTS.search(rest):
        parts = 2 if match[1].casefold() == "half" else _number(match[1])
        if not 1 < parts <= total:
            raise PdfToolError(f"I can't make {_count(parts, 'part')} from {_count(total, 'page')}.")
        edges = [round(i * total / parts) for i in range(parts + 1)]
        return [every[a:b] for a, b in zip(edges, edges[1:], strict=False)]
    if re.search(r"\d", rest) or _PAGES.search(rest):
        return _page_groups(rest, total)
    if _LEFT_OUT.search(rest):
        raise PdfToolError(f"I wasn't sure how to split it. {ASK_PAGES}")
    return [[page] for page in every]


def _ranges(pages: list[int]) -> str:
    """Counted from 0 in, "1-3, 5" out, in the order given."""
    spans: list[list[int]] = []
    for page in pages:
        if spans and page == spans[-1][1] + 1:
            spans[-1][1] = page
        else:
            spans.append([page, page])
    return ", ".join(f"{a + 1}" if a == b else f"{a + 1}-{b + 1}" for a, b in spans)


# ---------------------------------------------------------------- what to redact


def _targets(rest: str) -> Targets:
    """Only what the user clearly named. One part that isn't clear means asking, not redacting the others."""
    if re.search(r"\bpages?\b", re.sub(r"[\"“][^\"”]*[\"”]", "", rest), re.I):
        raise PdfToolError("I redact the whole PDF, not single pages. Ask again without the page number.")
    quoted = [term.strip() for term in re.findall(r"[\"“]([^\"“”]+)[\"”]", rest)]
    rest = re.sub(r"[\"“][^\"“”]+[\"”]", " , ", rest)
    if _LEFT_OUT.search(rest):
        raise PdfToolError(f"I wasn't sure what to leave in and what to take out. {ASK_WHAT}")
    verb = _REDACT.search(rest) or _SCRUB.search(rest)
    kinds, terms = [], list(quoted)
    for chunk in re.split(r"[,;:\x00]|\s(?:and|or|plus|as\s+well\s+as)\s|\s[&+]\s", rest[verb.end():] if verb else rest):
        words = _WHY.sub("", chunk).strip(" .!?()").split()
        while words and words[0].casefold() in _FILLER:
            words.pop(0)
        if kind := _kind(" ".join(words)):
            kinds.append(kind)
            continue
        while words and re.sub(r"['’]s$", "", words[-1]).casefold() in _FILLER:
            words.pop()
        if not words:
            continue
        said = " ".join(words)
        if kind := _kind(said):
            kinds.append(kind)
            continue
        for pattern in _KIND_WORDS.values():  # "SSN 123-45-6789" and "email jane@sample.com" name one value
            said = re.sub(rf"^{pattern}\s+(?:is\s+)?(?=\S*[\d@])", "", said, flags=re.I)
        said = re.sub(r"['’]s$", "", said)
        proper = all(re.search(r"[\d@]", w) or w[:1].isupper() or w.casefold() in _JOINERS for w in said.split())
        if not proper or _kinds_named(said):
            raise PdfToolError(f"I wasn't sure what to redact for \"{said[:80]}\". {ASK_WHAT}")
        terms.append(said)
    terms = [t for t in dict.fromkeys(terms) if len(pdf_tools.plain_text(t).strip()) > 1]
    if not kinds and not terms:
        raise PdfToolError(f"What should I redact? {ASK_WHAT}")
    if len(terms) > 20:
        raise PdfToolError("I can redact up to 20 words or phrases at a time.")
    return Targets(tuple(dict.fromkeys(kinds)), tuple(terms))


def _kind(said: str) -> str | None:
    """ "the tenant's phone number" means every phone number: the file doesn't say whose is whose. The confirm message says so."""
    said = _OWNER.sub("", said)
    return next((k for k, pattern in _KIND_WORDS.items() if re.fullmatch(pattern, said, re.I)), None)


def _label(target: str, plural: bool = True) -> str:
    """Numbers the user typed are not repeated in full."""
    if target in KINDS:
        return KINDS[target] + ("" if not plural else "es" if target == "email" else "s")
    digits = re.sub(r"\D", "", target)
    return f"the number ending in {digits[-4:]}" if len(digits) >= 7 else f'"{target}"'


def _missing(targets: Targets, findings: Findings) -> str:
    names = [_label(t) for t in (*targets.kinds, *targets.terms) if t not in findings.seen]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" or {names[-1]}" if names else ""


def _found(targets: Targets, findings: Findings) -> list[str]:
    lines = []
    for target, count in findings.counts.items():
        lines.append(f"{count} {_label(target, count != 1)}" if target in KINDS else f"{_label(target)}, {_count(count, 'time')}")
    lines = [f"- {line}" for line in lines]
    pages = _ranges([page - 1 for page in findings.on_pages])
    lines.append(f"On {'page' if len(findings.on_pages) == 1 else 'pages'} {pages} of {findings.pages}.")
    if missing := _missing(targets, findings):
        lines.append(f"I didn't find {missing}.")
    return lines + _blind_spots(findings)


def _blind_spots(findings: Findings) -> list[str]:
    said = []
    for pages, what in ((findings.unreadable, "has little or no text I can read, like a scan"), (findings.pictures, "has pictures, and I can't read words inside them")):
        if pages:
            shown = _ranges([page - 1 for page in pages])
            said.append(f"Page {shown} {what}. Check it yourself." if len(pages) == 1 else
                        f"Pages {shown} {what.replace('has', 'have', 1)}. Check them yourself.")
    return said


# ---------------------------------------------------------------- approval


def _propose(ctx: TurnContext, payload: dict[str, Any]) -> str:
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    ctx.approval_gate = gate = ctx.approval_gate or approval_gate_for(ctx.settings)
    register_pdf_executor(gate, ctx.settings.data_dir)
    return gate.request(str(ctx.chat_id), action_type=PDF_TOOLKIT_ACTION, impact=ImpactTag.OUTBOUND, summary="", user_id=ctx.user_id, payload=payload)


def approval_summary(payload: dict[str, Any]) -> str:
    sources, outputs = payload["sources"], payload["outputs"]
    names = [Path(source["path"]).name for source in sources]
    where = "in Hearth's files folder and send it here" if payload["telegram"] else "in Hearth's files folder"
    if payload["operation"] == "merge":
        lines = [f"Merge {len(sources)} PDFs in this order and save {outputs[0]['name']} {where}:",
                 *(f"{i}. {name} ({_count(source['pages'], 'page')})" for i, (name, source) in enumerate(zip(names, sources, strict=True), 1))]
    elif payload["operation"] == "redact":
        lines = [f"Black out this text from {names[0]} and save {outputs[0]['name']} {where}:", *payload["found"],
                 *(["I won't send it here, because I couldn't check all of it. It stays on this Mac for you to look at."] if payload["unchecked"] else []),
                 "Every page of the new PDF will be a picture, so nothing hidden is left in it. Its text can't be selected or searched."]
    elif payload["operation"] == "split":
        lines = [f"Split {names[0]} into {len(outputs)} PDFs, saved {where.replace('send it', 'sent')}:",
                 *(f"- {out['name']} ({_count(len(out['pages']), 'page')})" for out in outputs)]
    else:
        pages = outputs[0]["pages"]
        lines = [f"Save {'page' if len(pages) == 1 else 'pages'} {_ranges(pages)} of {names[0]} as {outputs[0]['name']} {where}.",
                 f"The new PDF will have {_count(len(pages), 'page')}."]
    return "\n".join([*lines, "Your original stays as it is." if len(sources) == 1 else "Your originals stay as they are."])


def _make(data_dir: Path, folder: Path, payload: dict[str, Any]) -> list[Path]:
    with _copies(data_dir, [Path(source["path"]) for source in payload["sources"]]) as copies:
        for copy, source in zip(copies, payload["sources"], strict=True):
            if _digest(copy) != source["sha256"]:
                raise PdfToolError(f"{copy.name} changed since you asked. Ask me again.")
        if payload["operation"] == "redact":
            made = [pdf_tools.redact(copies[0], Targets(tuple(payload["kinds"]), tuple(payload["terms"])))[0]]
        else:
            made = [pdf_tools.assemble([(copy, out["pages"]) for copy in copies]) for out in payload["outputs"]]
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    written: list[Path] = []
    try:
        for out, data in zip(payload["outputs"], made, strict=True):
            written.append(_write_new(folder, out["name"], data))
    except OSError:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return written


def _write_new(folder: Path, name: str, data: bytes) -> Path:
    """Write a new private file; never replace one."""
    stem, suffix, version = Path(name).stem, Path(name).suffix, 1
    while True:
        path = folder / (f"{stem}{suffix}" if version == 1 else f"{stem}-{version}{suffix}")
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            version += 1
            continue
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path


def register_pdf_executor(gate: ApprovalGate, data_dir: Path) -> None:
    from hearth_nb.tools.gated import run_async_approval

    async def execute(payload: dict[str, Any]) -> str:
        if not enabled() or scheduled_run_active():
            return "PDF tools are turned off. I didn't save anything."
        chat_id = str(payload["_hearth_chat_id"])
        folder = Path(data_dir) / "files" / safe_file_key(chat_id)
        try:
            paths = await asyncio.to_thread(_make, Path(data_dir), folder, payload)
        except PdfToolError as exc:
            return f"{exc} Nothing was saved."
        except OSError:
            return "I couldn't save the PDF. Nothing was sent."
        names = paths[0].name if len(paths) == 1 else f"{len(paths)} PDFs ({paths[0].name} to {paths[-1].name})"
        after = " Look it over before you share it." if payload["operation"] == "redact" else ""
        if payload.get("unchecked"):
            after = " It may still show something private, so I didn't send it. " + " ".join(payload["unchecked"])
        if not payload["telegram"]:
            return f"Saved {names} in {folder}.{after}"
        from hearth_nb.file_delivery import send_telegram_file

        failed = [path.name for path in paths if not await send_telegram_file(chat_id, path)]
        if failed:
            return f"I saved {names} in {folder}, but sending {', '.join(failed)} in Telegram failed.{after}"
        return f"Saved and sent {names}.{after}"

    gate.register_executor(PDF_TOOLKIT_ACTION, lambda payload: run_async_approval(execute(payload)))
