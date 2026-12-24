"""Save a review-only return draft for a uniquely matched original receipt."""

import re
from datetime import datetime, timedelta, timezone
from email.parser import HeaderParser
from email.utils import parseaddr
from typing import NamedTuple

from hearth_nb import flags
from hearth_nb.mail import runtime
from hearth_nb.mail.draft_jxa import FIND_ORDER_RECEIPTS_JXA
from hearth_nb.mail.drafts import DRAFT_TOOL_NAME, _run_jxa, save_verified_reply
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.orders import _ID, _MAIL_LIMIT, _ORDER, _carrier_domain, _normalize_request

_ACTION = re.compile(
    rf"(?:(?P<missing>(?:my|the) order (?:never arrived|didn't arrive|hasn't arrived))[, .]+)?"
    rf"(?:draft|write|prepare) (?:me )?(?:an? )?(?P<kind>return|refund)"
    rf"(?: (?:request|email))?(?: for (?:{_ORDER}|(?:my|the|this) order))?"
    rf"(?: because (?P<reason>(?:it|my order|the order) (?:never arrived|didn't arrive|hasn't arrived)))?",
    re.I | re.ASCII,
)
_RECEIPT_TITLE = r"(?:(?:your )?(?:order confirmation|receipt)|thank you for your order)"
_ORDER_CONFIRMATION = r"(?:confirmation|(?:is |has been )?(?:confirmed|placed|received))"
_EXPLICIT_SUBJECT = rf"(?:{_RECEIPT_TITLE}[ :#]+({_ID})|(?:your )?order[ :#]+({_ID}) {_ORDER_CONFIRMATION})"
_RECEIPT_TOPIC = rf"\b(?:{_RECEIPT_TITLE}|(?:your )?order {_ORDER_CONFIRMATION})\b"
_RECEIPT_SUBJECT = re.compile(
    rf"(?:{_EXPLICIT_SUBJECT}|{_RECEIPT_TOPIC})[.!]?",
    re.I | re.ASCII,
)
_REPLY_SUBJECT = re.compile(r"^(?:(?:re|fw|fwd)\s*:\s*)+", re.I)
_FORWARD_SUBJECT = re.compile(r"^fwd?\s*:", re.I)
_SHIPPING_SUBJECT = re.compile(
    rf"(?:your )?order[ :#]+{_ID} (?:shipped|delivered|is in transit)[.!]?", re.I | re.ASCII,
)
_BODY_ORDER_ID = re.compile(rf"order(?: (?:id|number|#))?[ :#]+({_ID})[.!]?", re.I | re.ASCII)
_PAID_TOTAL = re.compile(
    r"(?:order total|grand total|total(?: paid)?|amount paid)[ \t]*:[ \t]*"
    r"(?:[$€£][ \t]*|[A-Z]{3} )[0-9][0-9.,]*(?:\s+(?:[A-Z]{3}|\([A-Z]{3}\)))?",
    re.I,
)
_HISTORY = re.compile(
    r"^[ \t]*(?:(?:[-_=*—–]+[ \t]*)?(?:(?:begin )?forwarded\b|original (?:message|e-?mail)\b)"
    r"|>|<blockquote\b|on [^\n]+ wrote:"
    r"|from *:[^\n]*(?:\n[ \t]*(?:\n[ \t]*)*(?:sent|date|to|cc|subject) *:[^\n]*){2})",
    re.I | re.M,
)
_FORWARD_HEADER = re.compile(
    r"^[ \t]*(?:begin forwarded message:|-{2,}[ \t]*forwarded message[ \t]*-{2,})[ \t]*\n(?:[ \t]*\n)*",
    re.I | re.M,
)
_SAMPLE = re.compile(
    r"\b(?:example|sample|template)\s+(?:of\s+)?(?:an?\s+|the\s+)?(?:order|receipt|confirmation|subject|e-?mail)\b"
    r"|\b(?:receipt|confirmation)\s+(?:looks\s+like|would\s+look\s+like|example|sample|template)\b"
    r"|\b(?:sample\s+values|for\s+illustration\s+only)\b",
    re.I,
)
_NON_RECEIPT = re.compile(
    rf"^[ \t]*(?:[\"“‘]|[qa] *:)|{_SAMPLE.pattern}"
    r"|\b(?:newsletter|digest|frequently\s+asked\s+questions|faq|unsubscribe|view in (?:your )?browser)\b",
    re.I | re.M,
)
_QUOTED_TEXT = re.compile(r'''"([^"]+)"|“([^”]+)”|‘([^’]+)’|(?<!\w)'([^']+)'(?!\w)''')
_UNCONFIRMED = "I couldn't confirm a unique original receipt in Mail. No draft was saved."
_SUBJECT_LIMIT = 30
_RECENT_DAYS = 30


class OrderDraftRequest(NamedTuple):
    kind: str
    order_id: str | None
    missing: bool = False


def order_draft_request(text: str) -> OrderDraftRequest | None:
    if match := _ACTION.fullmatch(_normalize_request(text)):
        order_id = match["id"]
        return OrderDraftRequest(
            match["kind"].lower(), order_id.upper() if order_id else None, bool(match["missing"] or match["reason"]),
        )
    return None


def _candidates(order_id: str | None) -> tuple[runtime.MailMessageRow, ...] | None:
    backend = runtime._backend()
    if not isinstance(backend, runtime.OsascriptMailBackend):
        candidates = getattr(backend, "order_draft_candidates", None)
        rows = candidates(limit=_MAIL_LIMIT) if candidates else None
        return rows if rows is not None and len(rows) < _MAIL_LIMIT else None
    cutoff = datetime.now(timezone.utc) - timedelta(days=_RECENT_DAYS)
    result = _run_jxa(FIND_ORDER_RECEIPTS_JXA, {
        "limit": _MAIL_LIMIT, "body_limit": runtime.MAIL_BODY_CHAR_CAP,
        "subject_limit": _SUBJECT_LIMIT, "order_id": order_id or "", "recent_after": cutoff.isoformat(),
    })
    messages = result.get("messages")
    if result.get("error") or not isinstance(messages, list) or len(messages) >= _MAIL_LIMIT + _SUBJECT_LIMIT:
        return None
    rows = []
    for message in messages:
        if not isinstance(message, dict) or not all(
            isinstance(message.get(field), str) for field in ("message_id", "sender", "subject", "body")
        ):
            return None
        rows.append(runtime.MailMessageRow(
            message["message_id"], message["sender"], message["subject"], "", body=message["body"],
        ))
    return tuple(rows)


def _forwarded_body(body: str, title: str) -> str:
    """Recognize the forwarded header block without using it as a reply address."""
    headers, separator, receipt = body.partition("\n\n")
    if not separator:
        return ""
    parsed = HeaderParser().parsestr(headers)
    subjects = parsed.get_all("Subject", [])
    senders = parsed.get_all("From", [])
    if parsed.defects or len(subjects) != 1 or len(senders) != 1 or not parseaddr(senders[0])[1]:
        return ""
    subject = _REPLY_SUBJECT.sub("", " ".join(subjects[0].split()))
    return receipt if subject.casefold() == title.casefold() else ""


def _receipt_evidence(
    row: runtime.MailMessageRow, order_id: str | None, mention: re.Pattern[str] | None,
) -> tuple[set[str], str | None]:
    """Find plausible order IDs and verify a receipt using only its own content."""
    subject_text = row.subject.strip()
    title = _REPLY_SUBJECT.sub("", subject_text)
    if title != subject_text and _NON_RECEIPT.search(title):
        return set(), None
    if _SAMPLE.search(title):
        return set(), None
    body = row.body.replace("\r\n", "\n").replace("\r", "\n")
    # Example labels can appear after a quoted line, beyond the receipt fields.
    disclaimer_text = re.sub(r"^[ \t]*(?:>[ \t]*)+", "", body, flags=re.M)
    non_receipt = _SAMPLE.search(disclaimer_text) or _NON_RECEIPT.search(
        "\n".join((title, row.sender, *map(str.strip, body.splitlines())))
    )
    history = _HISTORY.search(body)
    if history and _FORWARD_SUBJECT.match(subject_text):
        if wrapper := _FORWARD_HEADER.match(body, history.start()):
            body = _forwarded_body(body[wrapper.end():], title)
            if not body:
                return set(), None
            history = _HISTORY.search(body)
    if history:
        body = body[:history.start()]
    subject = _RECEIPT_SUBJECT.fullmatch(title)
    subject_id = (subject[1] or subject[2] or "").upper() if subject else ""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    body_ids = {match[1].upper() for line in lines if (match := _BODY_ORDER_ID.fullmatch(line))}
    paid_total = any(_PAID_TOTAL.fullmatch(line) for line in lines)
    if (history and not (body_ids and paid_total)) or _SAMPLE.search(body):
        return set(), None
    quoted_fields = any(
        _RECEIPT_SUBJECT.fullmatch(line) or _BODY_ORDER_ID.fullmatch(line) or _PAID_TOTAL.fullmatch(line)
        for quote in _QUOTED_TEXT.findall(body)
        for line in map(str.strip, "".join(quote).splitlines())
    )
    if quoted_fields and not any(
        _BODY_ORDER_ID.fullmatch(line.strip()) for line in _QUOTED_TEXT.sub("", body).splitlines()
    ):
        return set(), None
    if not paid_total and _SHIPPING_SUBJECT.fullmatch(title) and (not order_id or order_id not in body_ids):
        return set(), None
    if order_id is not None and mention is not None:
        if not (mention.search(title) or mention.search(body)):
            return set(), None
        possible = {order_id}
    else:
        # An unnumbered receipt subject still leaves the order selection uncertain.
        possible = body_ids | ({subject_id} if subject else set())
    if not lines or quoted_fields or non_receipt:
        return possible, None
    # Receipt fields embedded in an introduction or an example cannot verify a reply target.
    heading_id = ""
    if heading := _RECEIPT_SUBJECT.fullmatch(lines[0]):
        heading_id = (heading[1] or heading[2] or "").upper()
        lines = lines[1:]
    if subject and paid_total and len(body_ids) == 1 and lines and _BODY_ORDER_ID.fullmatch(lines[0]):
        verified = next(iter(body_ids))
        if len(verified) <= 48 and verified in possible and {subject_id, heading_id} <= {"", verified}:
            return {verified}, verified
    return possible, None


def handle_order_draft(request: OrderDraftRequest, *, tools: list[str]) -> str:
    if not flags.flag_env_value("HEARTH_NB_ORDERS_RETURNS_ENABLED"):
        return "Order return drafts are turned off. No draft was saved."
    order_id = request.order_id
    if request.kind == "return" and not order_id:
        return "Please include the order ID. No draft was saved."
    if request.kind == "refund" and order_id:
        return "I can save a return request for a named order. No refund draft was saved."
    if not nb_mail_read_enabled():
        return "Mail reading is turned off, so I couldn't confirm the order. No draft was saved."
    if order_id and len(order_id) > 48:
        return _UNCONFIRMED

    tools.append("mail_search")
    rows = _candidates(order_id)
    if rows is None:
        return _UNCONFIRMED
    tools.append("mail_read")
    mention = re.compile(rf"(?<![\w-]){re.escape(order_id)}(?![\w-])", re.I | re.ASCII) if order_id else None
    receipts = []
    possible_orders = set()
    unverified = False
    for row in rows:
        if not row.message_id or not row.body.strip() or len(row.body) > runtime.MAIL_BODY_CHAR_CAP:
            return _UNCONFIRMED
        possible, verified = _receipt_evidence(row, order_id, mention)
        possible_orders.update(possible)
        if verified:
            receipts.append((verified, row))
        elif possible:
            unverified = True
    if not order_id and len(possible_orders - {""}) > 1:
        return "I found several possible orders in Mail. Which order should I use? No draft was saved."
    if not order_id and not receipts:
        return "I couldn't find a matching original receipt in Mail. No draft was saved."
    if unverified or len(receipts) != 1:
        return _UNCONFIRMED
    order_id, receipt = receipts[0]
    recipient = parseaddr(receipt.sender)[1].lower()
    if not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+", recipient) or _carrier_domain(recipient):
        return _UNCONFIRMED

    reason = " The order never arrived." if request.missing else ""
    body = (f"Hi,\n\nI'd like to request a {request.kind} for order {order_id}.{reason}"
            " Could you confirm the next steps? Thank you.")
    tools.append(DRAFT_TOOL_NAME)
    return save_verified_reply(receipt, recipient, body)
