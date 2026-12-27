"""Purchases saved from a receipt: what it cost, until when it can go back, and how long it is covered (HEA-540).

Code reads the receipt and the request, so dates are exact and nothing depends on the model. Every save, change and delete
waits for a yes that shows each field. A receipt in an allowed folder stays where it is and only its path is kept. One sent in a
private chat is held until the next attachment or for a day, and a yes copies it into Hearth's own folder on this Mac.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import sqlite3
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from hearth_nb.approvals import ImpactTag
from hearth_nb.approvals_store import RECEIPT_VAULT_ACTION
from hearth_nb.bills_ledger import _END, _PLEASE, _PRICE_RE, _WINDOW, _CODES, _date, _refuse_secrets, _Say, _SYMBOLS, _window, money
from hearth_nb.documents.files import safe_file_key
from hearth_nb.documents.pdf_tools import PdfToolError
from hearth_nb.flags import flag_env_value
from hearth_nb.pdf_toolkit import _copies, _digest, _find, _write_new
from hearth_nb.receipt_text import _COVERED_UNTIL, _LENGTH, _RETURN_BY, _RETURN_DAYS, DATE, clean, cover, later, read
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.sheet_analysis import _named_files
from hearth_nb.store.db import get_hearth_db
from hearth_nb.upkeep_log import read_past

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.turn.context import TurnContext

FLAG = "HEARTH_NB_RECEIPT_VAULT_ENABLED"
TOOL_NAME = "receipt_vault"
_HOLD_HOURS = 24
_SOON = "in the next 90 days"
_SUFFIXES = (".pdf", ".jpg", ".jpeg", ".png", ".heic", ".webp")
_SCHEMA = """CREATE TABLE IF NOT EXISTS purchases (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, item TEXT NOT NULL, item_key TEXT NOT NULL, shop TEXT NOT NULL DEFAULT '', bought_on TEXT NOT NULL,
    price TEXT NOT NULL DEFAULT '', currency TEXT NOT NULL DEFAULT '', return_by TEXT NOT NULL DEFAULT '', covered_until TEXT NOT NULL DEFAULT '',
    receipt_path TEXT NOT NULL, receipt_sha TEXT NOT NULL, kept INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)"""

# ---------------------------------------------------------------- words

_RECEIPT = r"(?:receipts?|invoices?|proofs?\s+of\s+purchase|purchases?|warrant(?:y|ies))"
_FILE = re.compile(r"[^\s\"'“”‘’<>|,;]+\.(?:pdf|jpe?g|png|heic|webp)\b", re.I)
_QUOTED_FILE = re.compile(r"[\"“']([^\"“”'\n]{1,200}\.(?:pdf|jpe?g|png|heic|webp))[\"”']", re.I)
_VERB = r"(?:save|add|store|file|log|keep|record|remember)\s+"
_BETWEEN = r"(?:(?!(?:for|to|about|of|on|in|and|from|with|as)\b)[\w'’-]+\s+){0,4}?"
_AS_RECEIPT = rf"(?:as\s+(?:(?:a|my|the)\s+)?|(?:to|in|into|with)\s+my\s+(?:saved\s+)?){_RECEIPT}\b"
# The receipt has to be the thing being saved: "file my taxes with the receipt" isn't for this. "@" stands for a named file.
_SAVE = re.compile(
    _PLEASE + rf"{_VERB}(?:(?:this|that|the|my)\s+{_BETWEEN}(?:receipt|invoice|proof\s+of\s+purchase|warranty)\b(?!\s+(?:template|section|clause|number|page|scann\w+))|this\s+purchase\b|receipt\W*$"
    rf"|(?:this|that|it|the)(?:\s+(?:photo|picture|image|pdf|file|scan))?\s+{_AS_RECEIPT}|(?:the\s+)?(?:receipt|invoice)\s+(?:in\s+)?@|(?:the\s+(?:file|photo|picture|pdf)\s+)?@\s+{_AS_RECEIPT})", re.I)
_ELSEWHERE = re.compile(r"\b(?:to|in|into|on|as)\s+(?:(?:my|the|our|a)\s+)?(?:apple\s+|google\s+|icloud\s+)?(?:[\w-]+\s+list|notes?|calendar|drive|photos|folder|files|documents|reminders?|desktop|downloads|spreadsheet|sheet|bookmarks?|budget|expenses?)\b", re.I)
_TO_VAULT = re.compile(rf"\b(?:to|in|into|as)\s+(?:my\s+|the\s+|a\s+)?{_RECEIPT}(?:\s+(?:vault|list|folder|log))?\b", re.I)
_WHEN = re.compile(rf"[\s,;(]*(?:\band\s+)?(?:\bi\s+)?(?:\b(?:bought|purchased|ordered|got)(?:\s+(?:it|them|this))?\s+)?(?:\b(?:on|dated)\s+)?\b(?P<date>{DATE}|today|yesterday)\)?", re.I)
_SHOP = re.compile(r"[\s,;]*(?:\bbought\s+)?\b(?:from|at)\s+(?P<shop>[^\W_][^,;]{0,40}?)(?=\s*(?:[,;.]|$|\bfor\b|\bwith\b))", re.I)
_FOR = re.compile(r"\bfor\s+(?:(?:my|the|our|a|an|this)\s+)?(?:new\s+)?(?P<name>[^,;]{1,60})", re.I)
_MY = re.compile(rf"\b(?:my|the|this|our)\s+(?:new\s+)?(?P<name>[^,;]{{1,60}}?)\s+{_RECEIPT}\b", re.I)

_MINE = r"(?:my|the|our|this)\s+(?:new\s+)?"
_NAME = r"(?P<name>[^\s?.,!][^?,!]{0,60}?)"
_COVER = r"(?:warranty|guarantee)"
_WARRANTY = (
    re.compile(_PLEASE + rf"(?:is|are)\s+{_MINE}{_NAME}\s+(?:still\s+)?(?:under|in|out\s+of|covered\s+by|covered\s+under|within)\s+(?:the\s+|a\s+|its\s+)?{_COVER}(?:\s+still)?" + _END, re.I),
    re.compile(_PLEASE + rf"(?:is|are)\s+{_MINE}{_NAME}\s+(?:still\s+)?covered" + _END, re.I),
    re.compile(_PLEASE + rf"(?:does|do)\s+{_MINE}{_NAME}\s+(?:still\s+)?have\s+(?:a\s+|any\s+)?{_COVER}(?:\s+left)?" + _END, re.I),
    re.compile(_PLEASE + rf"do\s+(?:i|we)\s+(?:still\s+)?have\s+(?:a\s+|any\s+)?{_COVER}\s+(?:left\s+)?(?:on|for)\s+{_MINE}{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"(?:how\s+(?:much|long)\s+(?:{_COVER}\s+is\s+left|is\s+(?:left\s+on\s+)?the\s+{_COVER})|what(?:['’]s|\s+is)\s+the\s+{_COVER})\s+(?:on|for)\s+{_MINE}{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"is\s+the\s+{_COVER}\s+(?:on|for)\s+{_MINE}{_NAME}\s+(?:still\s+)?(?:good|active|valid|ok|over|up|expired)" + _END, re.I),
    re.compile(_PLEASE + rf"when\s+(?:does|will|is|did)\s+(?:the\s+)?{_COVER}\s+(?:on|for)\s+{_MINE}{_NAME}\s+(?:expires?|ends?|runs?\s+out|over|up)" + _END, re.I),
    re.compile(_PLEASE + rf"when\s+(?:does|will|is|did)\s+{_MINE}{_NAME}(?:['’]s?)?\s+{_COVER}\s+(?:expires?|ends?|runs?\s+out|over|up)" + _END, re.I),
    re.compile(_PLEASE + rf"how\s+long\s+(?:is|are)\s+{_MINE}{_NAME}\s+(?:still\s+)?(?:under|in|covered\s+by)\s+(?:the\s+)?{_COVER}(?:\s+for)?" + _END, re.I),
)
_RETURN = (
    re.compile(_PLEASE + rf"can\s+{_MINE}{_NAME}\s+still\s+(?:be\s+returned|go\s+back)" + _END, re.I),
    re.compile(_PLEASE + rf"(?:can|could)\s+(?:i|we)\s+still\s+(?:return|take\s+back|send\s+back)\s+{_MINE}{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"(?:when(?:['’]s|\s+is)|what(?:['’]s|\s+is))\s+the\s+(?:last\s+day|deadline|return\s+deadline)\s+(?:to\s+return|for\s+returning|for)\s+{_MINE}{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"when\s+(?:does|did)\s+the\s+return\s+window\s+(?:for|on)\s+{_MINE}{_NAME}\s+(?:close|end|expire)" + _END, re.I),
    re.compile(_PLEASE + rf"(?:by\s+when|until\s+when|how\s+long)\s+(?:do|can)\s+(?:i|we)\s+(?:have\s+to\s+)?return\s+{_MINE}{_NAME}" + _END, re.I),
)
_FIND = (
    re.compile(_PLEASE + rf"(?:find|show(?:\s+me)?|get(?:\s+me)?|open|pull\s+up|where(?:['’]s|\s+is|\s+did\s+i\s+(?:put|save)))\s+{_MINE}{_NAME}(?:['’]s?)?\s+(?:receipt|invoice|proof\s+of\s+purchase)" + _END, re.I),
    re.compile(_PLEASE + rf"(?:find|show(?:\s+me)?|get(?:\s+me)?|open|pull\s+up|where(?:['’]s|\s+is|\s+did\s+i\s+(?:put|save))|do\s+i\s+have)\s+(?:(?:my|the|a|our)\s+)?(?:receipt|invoice|proof\s+of\s+purchase)\s+(?:for|of)\s+(?:{_MINE})?{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"(?:when|where)\s+did\s+(?:i|we)\s+(?:buy|get|purchase)\s+{_MINE}{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"i\s+need\s+{_MINE}{_NAME}(?:['’]s?)?\s+(?:receipt|invoice|proof\s+of\s+purchase)" + _END, re.I),
    re.compile(_PLEASE + rf"how\s+much\s+(?:was|were)\s+{_MINE}{_NAME}" + _END, re.I),
    re.compile(_PLEASE + rf"how\s+much\s+(?:did\s+(?:i|we)\s+pay\s+for|did)\s+{_MINE}{_NAME}(?:\s+cost(?:\s+me)?)?" + _END, re.I),
)
_COVERED_LIST = re.compile(_PLEASE + rf"(?:what|which)\s+warranties\s+do\s+i\s+(?:still\s+)?have" + _END + rf"|" + _PLEASE + rf"(?:what|which\s+(?:of\s+my\s+)?(?:things|items|purchases))(?:['’]s|\s+is|\s+are|\s+do\s+i\s+have(?:\s+that(?:['’]s|\s+is))?)?\s+(?:still\s+)?(?:under|in)\s+{_COVER}" + _END, re.I)
_ENDING = re.compile(
    _PLEASE + rf"(?:(?:what|which)\s+(?:of\s+my\s+)?(?:warranties|warranty|guarantees)\s+(?:is\s+|are\s+)?(?:about\s+to\s+)?(?:expir(?:e|es|ing)|end(?:s|ing)?|run(?:s|ning)?\s+out)|(?:show(?:\s+me)?|list)\s+(?:my\s+|the\s+)?(?:expiring\s+warranties|warranties\s+expiring)"
    rf"|(?:are|do)\s+any\s+(?:of\s+my\s+)?warranties\s+(?:expir(?:e|ing)|end(?:ing)?))(?:\s+{_WINDOW})?" + _END, re.I)
_RETURNABLE = re.compile(_PLEASE + r"(?:what|which\s+(?:things|items|purchases))\s+can\s+i\s+still\s+(?:return|send\s+back|take\s+back)" + _END, re.I)
_SHOW = re.compile(_PLEASE + r"(?:show(?:\s+me)?|list|see|view|what(?:['’]s|\s+is|\s+are)\s+(?:in)?)\s*(?:all\s+)?(?:of\s+)?my\s+(?:saved\s+)?(?:receipts?|purchases|warranties|receipt\s+vault|receipts?\s+(?:and|&)\s+warranties)(?:\s+vault)?" + _END, re.I)
_FROM = re.compile(_PLEASE + rf"(?:what\s+did\s+(?:i|we)\s+(?:buy|get)|(?:show(?:\s+me)?|list|find)\s+(?:my\s+|the\s+)?(?:receipts|purchases))\s+(?:from|at)\s+{_NAME}" + _END, re.I)
_DELETE = (
    re.compile(_PLEASE + rf"(?:delete|remove)\s+(?:{_MINE})?{_NAME}(?:['’]s?)?\s+(?:receipt|purchase|warranty)" + _END, re.I),
    re.compile(_PLEASE + rf"(?:delete|remove)\s+(?:{_MINE})?{_NAME}\s+from\s+(?:my|the)\s+(?:receipts?|purchases?|warranties)(?:\s+vault)?" + _END, re.I),
)
_CHANGE = re.compile(
    _PLEASE + rf"(?:set|change|update|add)\s+(?:(?:the\s+)?(?P<what2>warranty|return\s+(?:date|window|deadline))\s+(?:on|for|of)\s+)?(?:{_MINE})?{_NAME}(?:['’]s?)?(?:\s+(?P<what>warranty|return\s+(?:date|window|deadline)))?\s+(?:to|until|as)\s+(?:until\s+)?(?P<value>[^?!]{{2,40}}?)" + _END, re.I)
_MIGHT = re.compile(r"\b(?:receipt|invoice|proof|purchase|warrant|guarantee|covered|return|buy|pay|cost|send\s+back|take\s+back|how\s+much)", re.I)
_VAGUE = frozenset("it this that them these those one thing stuff everything last latest me us later safekeeping record tax taxe".split())
_DROP = frozenset("the my our a an and of in on for to with new".split())

HOW = 'Send me a photo or PDF of the receipt, then say "save this receipt".'
EMPTY = f"You haven't saved any receipts yet. {HOW}"
NO_RECEIPT = f"I don't have a receipt from you to save. {HOW} You can also name a file, like \"save the receipt monitor.pdf\"."


@dataclass(frozen=True)
class Purchase:
    item: str
    shop: str
    bought_on: date
    price: Decimal | None
    currency: str
    return_by: date | None
    covered_until: date | None
    path: str
    sha: str
    kept: bool = False  # Hearth's own copy, so deleting the purchase deletes it too
    id: int = 0


def enabled() -> bool:
    return flag_env_value(FLAG)


def _today() -> date:
    return datetime.now(ZoneInfo(default_user_timezone())).date()


def _words(name: str) -> frozenset[str]:
    words = re.findall(r"[^\W_]+", re.sub(r"['’]s?\b", "", name).casefold())
    return frozenset(word[:-1] if word.endswith("s") and not word.endswith("ss") and len(word) > 3 else word for word in words if word not in _DROP)


class Vault:
    """One vault for each chat. The table is made on first use, so hearth.db is untouched while the flag is off."""

    def __init__(self, data_dir: Path, chat_id: str) -> None:
        self._db, self.chat_id = get_hearth_db(data_dir), str(chat_id)
        with self._db.lock, self._db.conn as conn:
            conn.execute(_SCHEMA)

    def all(self) -> list[Purchase]:
        """Newest purchase first."""
        def day(value: str) -> date | None:
            return date.fromisoformat(value) if value else None

        with self._db.lock:
            rows = self._db.conn.execute("SELECT * FROM purchases WHERE chat_id=? ORDER BY bought_on DESC, id DESC", (self.chat_id,)).fetchall()
        return [Purchase(row["item"], row["shop"], date.fromisoformat(row["bought_on"]), Decimal(row["price"]) if row["price"] else None, row["currency"], day(row["return_by"]),
                         day(row["covered_until"]), row["receipt_path"], row["receipt_sha"], bool(row["kept"]), row["id"]) for row in rows]

    def find(self, name: str) -> Purchase | None:
        """The purchase meant by these words. Raises when more than one fits."""
        wanted, bought = _words(name), self.all()
        if not wanted or wanted <= _VAGUE:
            return None
        found = [one for one in bought if _words(one.item) == wanted] or [one for one in bought if wanted <= _words(one.item)] or [one for one in bought if wanted <= _words(f"{one.item} {one.shop}")]
        if len(found) > 1:
            raise _Say(f"Which one do you mean: {' or '.join(f'{one.item} ({_date(one.bought_on)})' for one in found[:5])}?" + (
                " Say its full name." if len({_words(one.item) for one in found}) > 1 else " They have the same name, so ask me to show your receipts."))
        return found[0] if found else None

    def add(self, one: Purchase) -> None:
        with self._db.lock, self._db.conn as conn:
            conn.execute(
                "INSERT INTO purchases (chat_id, item, item_key, shop, bought_on, price, currency, return_by, covered_until, receipt_path, receipt_sha, kept, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.chat_id, one.item, " ".join(sorted(_words(one.item))), one.shop, one.bought_on.isoformat(), "" if one.price is None else str(one.price), one.currency,
                 one.return_by.isoformat() if one.return_by else "", one.covered_until.isoformat() if one.covered_until else "", one.path, one.sha, int(one.kept), datetime.now(timezone.utc).isoformat()))

    def change(self, one: Purchase) -> int:
        with self._db.lock, self._db.conn as conn:
            return conn.execute("UPDATE purchases SET return_by=?, covered_until=? WHERE id=? AND chat_id=?", (
                one.return_by.isoformat() if one.return_by else "", one.covered_until.isoformat() if one.covered_until else "", one.id, self.chat_id)).rowcount

    def delete(self, number: int) -> int:
        with self._db.lock, self._db.conn as conn:
            return conn.execute("DELETE FROM purchases WHERE id=? AND chat_id=?", (number, self.chat_id)).rowcount


# ---------------------------------------------------------------- a receipt sent in the chat


def _folder(data_dir: Path, chat_id: str) -> Path:
    return Path(data_dir) / "receipts" / safe_file_key(str(chat_id))


def _private(chat_id: str) -> bool:
    return not str(chat_id).startswith("-")  # Telegram gives groups negative numbers


def hold(data_dir: Path, chat_id: str, path: Path | None, text: str, name: str = "") -> bool:
    """Hold this attachment if it reads like a receipt, in place of any earlier one. Never saved without a yes."""
    if not enabled() or not _private(chat_id):
        return False
    held = _folder(data_dir, chat_id) / "held"
    try:
        shutil.rmtree(held, ignore_errors=True)
        found = read(text, _today())
        suffix = (path.suffix.lower() if path else "") or ".jpg"
        if path is None or suffix not in _SUFFIXES or not path.is_file() or not (found.items or found.total is not None):
            return False
        held.mkdir(parents=True, mode=0o700)
        for folder in (held, held.parent, held.parent.parent):
            folder.chmod(0o700)
        _write_new(held, f"receipt{suffix}", path.read_bytes())
        _write_new(held, "about.json", json.dumps({"text": text[:20_000], "at": datetime.now(timezone.utc).isoformat(), "file": f"receipt{suffix}", "name": clean(name or "photo")}).encode())
        return True
    except OSError:
        shutil.rmtree(held, ignore_errors=True)
        return False


def hold_document(settings: Any, chat_id: str, path: Path | None, filename: str) -> bool:
    if not enabled():
        return False
    text = _file_text(path, settings) if path is not None and filename.lower().endswith(".pdf") else ""
    return hold(settings.data_dir, chat_id, path, text, filename)


def caption_reply(caption: str, held: bool, chat_id: str) -> str | None:
    """What to say when a caption asks to save a receipt. A caption can't approve anything, so it has to be asked in a message."""
    caption = " ".join((caption or "").split())
    if not enabled() or not _is_save(caption):
        return None
    if not _private(chat_id):
        return "I only save receipts in our private chat. Nothing was saved."
    if not held:
        return "I couldn't read a price on that, so I can't save it as a receipt. Nothing was saved. A clearer photo may help."
    return f'I can read this receipt. To save it, send this as a message: "{clean(caption, 200)}". I\'ll show you the details first.'


def _held(data_dir: Path, chat_id: str) -> tuple[Path, str] | None:
    held = _folder(data_dir, chat_id) / "held"
    try:
        about = json.loads((held / "about.json").read_text())
        if datetime.now(timezone.utc) - datetime.fromisoformat(about["at"]) > timedelta(hours=_HOLD_HOURS):
            shutil.rmtree(held, ignore_errors=True)
            return None
        path = held / Path(about["file"]).name
        return (path, about["text"]) if path.is_file() else None
    except (OSError, ValueError, KeyError):
        return None


def _file_text(path: Path, settings: Any) -> str:
    from hearth_nb.documents.extract import extract_local_document

    found = extract_local_document(path, filename=path.name, mime_type=None, declared_bytes=None, max_bytes=settings.document_max_bytes, max_pages=20, max_stored_chars=40_000)
    return "\n".join(found.segments) if found.ok else ""


async def _picture_text(path: Path) -> str:
    from hearth_nb.documents.sanitize import sanitize_document_text
    from hearth_nb.photos.limits import OCR_SETUP_REPLY
    from hearth_nb.photos.ocr import OcrError, resolve_photo_ocr_backend
    from hearth_nb.photos.probe import image_probe_reject_reason

    if reason := image_probe_reject_reason(path):
        raise _Say(reason)
    if (engine := resolve_photo_ocr_backend()) is None:
        raise _Say(OCR_SETUP_REPLY)
    try:
        return sanitize_document_text((await engine.recognize_image(path)).text)
    except OcrError:
        raise _Say(f"I couldn't read any text in {path.name}. Nothing was saved.") from None


# ---------------------------------------------------------------- reading a request


def _is_save(text: str) -> bool:
    bare = _FILE.sub("@", _QUOTED_FILE.sub("@", text))
    return bool(_SAVE.match(bare)) and not _ELSEWHERE.search(_TO_VAULT.sub(" ", bare))


def _asked(text: str, files: list[str], today: date) -> dict[str, Any]:
    """What the person said about the purchase. Their words win over the receipt's."""
    for name in sorted(files, key=len, reverse=True):
        text = re.sub(rf"[\"“']?{re.escape(name)}[\"”']?", " ", text, flags=re.I)
    said: dict[str, Any] = cover(text, day_first=False, today=today)
    if said["unclear"]:
        raise _Say("I can save one warranty and one return date. Which should I use?")
    for pattern in (_COVERED_UNTIL, *_LENGTH, _RETURN_BY, *_RETURN_DAYS):
        text = pattern.sub(" , ", text)
    if when := _WHEN.search(text):
        said["bought_on"] = read_past(when["date"], today)
        text = f"{text[: when.start()]} , {text[when.end():]}"
    prices = [match for match in _PRICE_RE.finditer(text) if match["symbol"] or match["code"]]
    if len(prices) > 1:
        raise _Say("I can save one price for each purchase. Which one should I use?")
    if prices:
        [match] = prices
        said["price"] = Decimal(match["number"].replace(",", ""))
        said["currency"] = _CODES.get((match["code"] or "").casefold()) or _SYMBOLS.get((match["symbol"] or "").upper(), "")
        text = f"{re.sub(r'(?:for|at|cost|costs|paid)[ ]*$', ' , ', text[: match.start()], flags=re.I)} , {text[match.end():]}"
    if shop := _SHOP.search(text):
        said["shop"] = clean(re.sub(r"^(?:the|my)\s+", "", shop["shop"], flags=re.I), 40)
        text = f"{text[: shop.start()]} {text[shop.end():]}"
    text = _TO_VAULT.sub(" ", text)
    if match := _FOR.search(text) or _MY.search(text):
        name = clean(re.sub(r"(?:\s+(?:and|with|which|that|it|has|a|an|please|thanks))+\s*$", "", match["name"].strip(), flags=re.I))
        if _words(name) - _VAGUE:
            said["item"] = name[0].upper() + name[1:]
    return said


async def _purchase(ctx: TurnContext, text: str, today: date) -> dict[str, Any]:
    data_dir = Path(ctx.settings.data_dir)
    files = await asyncio.to_thread(_named_files, text, _FILE, _QUOTED_FILE)
    if len(files) > 1:
        raise _Say("I can save one receipt at a time. Which file should I start with?")
    said = _asked(text, files, today)
    if files:
        path = await asyncio.to_thread(_find, files[0])

        def copy_and_read() -> tuple[str, str]:
            with _copies(data_dir, [path]) as [copy]:
                return _digest(copy), _file_text(copy, ctx.settings) if copy.suffix.lower() == ".pdf" else ""

        sha, words = await asyncio.to_thread(copy_and_read)
        if path.suffix.lower() != ".pdf":
            words = await _picture_text(path)
        elif not words:
            raise _Say(f"I couldn't read any text in {path.name}. If it's a scan, send me a photo of the receipt instead. Nothing was saved.")
    else:
        if not _private(str(ctx.chat_id)):
            raise _Say("I only save receipts in our private chat. Nothing was saved.")
        if (held := _held(data_dir, str(ctx.chat_id))) is None:
            raise _Say(NO_RECEIPT)
        path, words = held
        sha = await asyncio.to_thread(_digest, path)
    found = read(words, today)

    item, lines = said.get("item", ""), found.items
    matching = [line for line in lines if item and (_words(item) <= _words(line[0]) or _words(line[0]) <= _words(item))]
    if not item:
        if len(lines) != 1:
            seen = f" I see {', '.join(name for name, _price in lines[:5])}." if lines else ""
            raise _Say(f'What did you buy?{seen} Say it like "save this receipt for my monitor".' if not files else f'What did you buy?{seen} Say it like "save the receipt {files[0]} for my monitor".')
        item, matching = lines[0][0], lines
    price, whole = said.get("price"), False
    if price is None:
        price, whole = (matching[0][1], False) if len(matching) == 1 else (lines[0][1], False) if len(lines) == 1 else (found.total, found.total is not None)
    if (bought_on := said.get("bought_on") or found.bought_on) is None:
        raise _Say('I can\'t tell which day this was bought. Ask again with the day, like "save this receipt, bought on May 3".')
    until = said.get("covered_until") or (later(bought_on, *said["warranty"]) if said.get("warranty") else found.covered_until or (later(bought_on, *found.warranty) if found.warranty else None))
    back = said.get("return_by") or (later(bought_on, *said["return_days"]) if said.get("return_days") else found.return_by or (later(bought_on, *found.return_days) if found.return_days else None))
    for label, day in (("warranty", until), ("return", back)):
        if day and day < bought_on:
            raise _Say(f"The {label} date, {_date(day)}, is before the day it was bought, {_date(bought_on)}. Please tell me the right one.")
    one = Purchase(item, said.get("shop") or found.shop, bought_on, price, said.get("currency") or found.currency, back, until, str(path), sha, kept=not files)
    _refuse_secrets(one.item, one.shop)
    vault = Vault(data_dir, str(ctx.chat_id))
    if any(old.sha == sha and _words(old.item) == _words(item) for old in vault.all()):
        raise _Say(f"I've already saved this receipt for {item}.")
    unclear = [line for line in found.unclear if ("warranty" in line and until is None) or ("return" in line and back is None)]
    return {"kind": "save", "purchase": _pack(one), "whole": whole, "unclear": unclear}


def _changed(match: re.Match[str], one: Purchase, today: date) -> Purchase:
    what = (match["what"] or match["what2"]).casefold()
    label = "warranty" if what == "warranty" else "return"
    value = match["value"].strip()
    said = cover(f"{value} warranty" if re.fullmatch(r"[\w-]+[\s-]+(?:years?|yrs?|months?|mo|days?)", value, re.I) else f"warranty until {value}", day_first=False, today=today)
    day = said.get("covered_until") or (later(one.bought_on, *said["warranty"]) if said.get("warranty") else None)  # type: ignore[misc]
    if not isinstance(day, date) or day < one.bought_on:
        raise _Say(f"I couldn't use “{clean(value)}”. Say it like “set the {one.item} warranty to 2 years” or “… to March 3, 2030”.")
    return replace(one, **{"covered_until" if label == "warranty" else "return_by": day})


# ---------------------------------------------------------------- answers


def _money(one: Purchase) -> str:
    return "" if one.price is None else money(one.price, one.currency) if one.currency else f"{one.price:,.2f}"


def _until(day: date | None, today: date, good: str, over: str) -> str:
    return "" if day is None else f"{good} {_date(day)}" if day >= today else f"{over} {_date(day)}"


def _where(one: Purchase) -> str:
    return f"Receipt: {one.path}" + ("" if Path(one.path).is_file() else " (I can't find it there any more. It may have been moved or deleted.)")


def _bought(one: Purchase) -> str:
    return f"{one.item}: bought {_date(one.bought_on)}" + (f" from {one.shop}" if one.shop else "") + (f" for {_money(one)}" if one.price is not None else "")


def _full(one: Purchase, today: date) -> str:
    return "\n".join(filter(None, [f"{_bought(one)}.", _until(one.covered_until, today, "- Under warranty until", "- The warranty ended on"),
                                   _until(one.return_by, today, "- Can be returned until", "- The return window closed on"), f"- {_where(one)}"]))


def _listed(title: str, bought: list[Purchase], end: str = "") -> str:
    more = [f"And {len(bought) - 30} more."] if len(bought) > 30 else []
    return "\n".join([title, *(f"- {one.item}: {_date(day)}" if (day := getattr(one, end, None)) else f"- {_bought(one)}" for one in bought[:30]), *more])


def _answer(vault: Vault, text: str, today: date) -> str | None:
    if (match := _ENDING.match(text)) or _COVERED_LIST.match(text) or _RETURNABLE.match(text) or _SHOW.match(text):
        if not (bought := vault.all()):
            return EMPTY
        covered = sorted((one for one in bought if one.covered_until and one.covered_until >= today), key=lambda one: one.covered_until or today)
        if match:
            words = " ".join((match["window"] or "soon").casefold().split())
            start, end, said = _window(_SOON if words == "soon" else words, today)
            ending = [one for one in covered if one.covered_until and start <= one.covered_until <= end]
            return _listed(f"Warranties ending {said}:", ending, "covered_until") if ending else f"None of your saved warranties end {said}."
        if _COVERED_LIST.match(text):
            return _listed("Still under warranty, until:", covered, "covered_until") if covered else "Nothing you've saved is still under warranty."
        if _RETURNABLE.match(text):
            back = sorted((one for one in bought if one.return_by and one.return_by >= today), key=lambda one: one.return_by or today)
            return _listed("You can still return, until:", back, "return_by") if back else "Nothing you've saved can still be returned, as far as the receipts say."
        return _listed("Your saved receipts:", bought)
    if match := _FROM.match(text):
        bought = [one for one in vault.all() if _words(match["name"]) and _words(match["name"]) <= _words(one.shop)]
        return _listed(f"From {bought[0].shop}:", bought) if bought else None
    if match := next(filter(None, (pattern.match(text) for pattern in _WARRANTY)), None):
        if (one := vault.find(match["name"])) is None:
            return None if _words(match["name"]) <= _VAGUE or not re.search(_COVER, text, re.I) else f"I don't have a saved receipt for {clean(match['name'])}, so I can't tell. {HOW}"
        if one.covered_until is None:
            return f"I don't know. The receipt I saved for {one.item} doesn't give a warranty. If you know it, say “set the {one.item} warranty to 2 years”.\n{_where(one)}"
        left = (one.covered_until - today).days
        days = "today is the last day" if not left else f"{left:,} day{'' if left == 1 else 's'} left"
        return (f"{one.item} is under warranty until {_date(one.covered_until)} ({days})." if left >= 0 else f"The warranty on {one.item} ended on {_date(one.covered_until)}.") + f"\n{_bought(one)}.\n{_where(one)}"
    if match := next(filter(None, (pattern.match(text) for pattern in _RETURN)), None):
        if (one := vault.find(match["name"])) is None:
            return None
        if one.return_by is None:
            return f"I don't know. The receipt I saved for {one.item} doesn't give a return date.\n{_where(one)}"
        return (f"You can return {one.item} until {_date(one.return_by)}." if one.return_by >= today else f"The return window for {one.item} closed on {_date(one.return_by)}.") + f"\n{_bought(one)}.\n{_where(one)}"
    if (match := next(filter(None, (pattern.match(text) for pattern in _FIND)), None)) and (one := vault.find(match["name"])):
        return _full(one, today)
    return None


# ---------------------------------------------------------------- the turn and the yes


def should_run(ctx: TurnContext) -> bool:
    from hearth_nb.send_turn import in_media_caption_turn

    text = ctx.user_text.strip()
    return bool(enabled() and ctx.user_id and not scheduled_run_active() and ctx.model_user_text is None and not in_media_caption_turn()
                and len(text) <= 400 and "\n" not in text and "://" not in text and _MIGHT.search(text))


async def _proposal(ctx: TurnContext, vault: Vault, text: str, today: date) -> dict[str, Any] | None:
    if _is_save(text):
        return await _purchase(ctx, text, today)
    if (match := next(filter(None, (pattern.match(text) for pattern in _DELETE)), None)) and (one := vault.find(match["name"])):
        return {"kind": "delete", "purchase": _pack(one)}
    if (match := _CHANGE.match(text)) and (match["what"] or match["what2"]) and (one := vault.find(match["name"])):
        return {"kind": "change", "purchase": _pack(_changed(match, one, today))}
    return None


async def handle_turn(ctx: TurnContext) -> str | None:
    """The reply, or None when the message is about something else."""
    text, today = " ".join(ctx.user_text.split()), _today()
    try:
        vault = Vault(Path(ctx.settings.data_dir), str(ctx.chat_id))
        payload = await _proposal(ctx, vault, text, today)
        if payload is None:
            return _answer(vault, text, today)
    except (_Say, PdfToolError) as reply:
        return str(reply)
    except sqlite3.Error:
        return "I couldn't open your saved receipts just now. Nothing was changed."
    except OSError:
        return "I couldn't open that receipt. Nothing was saved."
    from hearth_nb.channels.telegram_approvals import approval_gate_for

    ctx.approval_gate = gate = ctx.approval_gate or approval_gate_for(ctx.settings)
    register_receipt_executor(gate, Path(ctx.settings.data_dir))
    return gate.request(str(ctx.chat_id), action_type=RECEIPT_VAULT_ACTION, impact=ImpactTag.DESTRUCTIVE if payload["kind"] == "delete" else ImpactTag.OUTBOUND, summary="", user_id=ctx.user_id, payload=payload)


def _pack(one: Purchase) -> dict[str, Any]:
    return {key: value.isoformat() if isinstance(value, date) else str(value) if isinstance(value, Decimal) else value for key, value in one.__dict__.items()}


def _unpack(data: dict[str, Any]) -> Purchase:
    days = {key: date.fromisoformat(data[key]) if data[key] else None for key in ("bought_on", "return_by", "covered_until")}
    return Purchase(**{**data, **days, "price": None if data["price"] is None else Decimal(data["price"])})


def approval_summary(payload: dict[str, Any]) -> str:
    one, today = _unpack(payload["purchase"]), _today()
    if payload["kind"] == "delete":
        return f"Delete this saved receipt: {_bought(one)}. " + ("Hearth's own copy of the receipt is deleted too." if one.kept else f"The file {one.path} stays where it is.")
    covered = _until(one.covered_until, today, "under warranty until", "the warranty ended on")
    back = _until(one.return_by, today, "can be returned until", "the return window closed on")
    if payload["kind"] == "change":
        return f"Update {one.item}: {'; '.join(filter(None, [covered, back]))}."
    price = f"{_money(one)}{' (the whole receipt)' if payload['whole'] else ''}" if one.price is not None else "not found on the receipt"
    return "\n".join([
        "Save this purchase:", f"- Item: {one.item}", f"- Bought: {_date(one.bought_on)}" + (f", from {one.shop}" if one.shop else ""), f"- Price: {price}",
        f"- Warranty: {covered or 'not found on the receipt'}", f"- Returns: {back or 'not found on the receipt'}", *(f"- {line}" for line in payload["unclear"]),
        "- Receipt: " + ("a copy goes in Hearth's own folder on this Mac" if one.kept else f"stays at {one.path}")])


def register_receipt_executor(gate: ApprovalGate, data_dir: Path) -> None:
    def save(vault: Vault, one: Purchase) -> str:
        source, made = Path(one.path), None
        if one.kept:
            data = source.read_bytes()
        else:
            with _copies(data_dir, [source]) as [copy]:
                data = copy.read_bytes()
        if hashlib.sha256(data).hexdigest() != one.sha:
            return "That receipt changed after I asked, so I didn't save it. Ask me again."
        if one.kept:
            folder = _folder(data_dir, vault.chat_id)
            made = _write_new(folder, f"{one.bought_on.isoformat()}-{re.sub(r'[^a-z0-9]+', '-', one.item.casefold()).strip('-')[:50] or 'receipt'}{source.suffix}", data)
            one = replace(one, path=str(made))
        try:
            vault.add(one)
        except sqlite3.Error:
            if made:
                made.unlink(missing_ok=True)
            raise
        return f"Saved the receipt for {one.item}.\n{_where(one)}"

    def delete(vault: Vault, one: Purchase) -> str:
        if not vault.delete(one.id):
            return "That receipt was already gone."
        path = Path(one.path)
        # Only a file this feature made, in its own folder.
        if one.kept and path.parent == _folder(data_dir, vault.chat_id):
            path.unlink(missing_ok=True)
            if (held := _held(data_dir, vault.chat_id)) and _digest(held[0]) == one.sha:
                shutil.rmtree(held[0].parent, ignore_errors=True)
        return f"Deleted the saved receipt for {one.item}."

    def execute(payload: dict[str, Any]) -> str:
        if not enabled() or scheduled_run_active():
            return "Saving receipts is turned off. I didn't change anything."
        vault, one = Vault(data_dir, payload["_hearth_chat_id"]), _unpack(payload["purchase"])
        try:
            if payload["kind"] == "delete":
                return delete(vault, one)
            if payload["kind"] == "change":
                return f"Updated {one.item}.\n{_full(one, _today())}" if vault.change(one) else "That receipt is gone, so I didn't change anything."
            return save(vault, one)
        except PdfToolError as exc:
            return f"{exc} Nothing was saved."
        except FileNotFoundError:
            return "That receipt isn't there any more, so I didn't save anything. Send it again."
        except (OSError, sqlite3.Error):
            return "I couldn't do that just now. Nothing was saved."

    gate.register_executor(RECEIPT_VAULT_ACTION, execute)
