"""Save a review-only return draft for a uniquely matched original receipt."""

import re
from email.utils import parseaddr
from typing import NamedTuple

from hearth_nb import flags
from hearth_nb.mail import runtime
from hearth_nb.mail.draft_jxa import FIND_ORDER_RECEIPTS_JXA
from hearth_nb.mail.drafts import DRAFT_TOOL_NAME, _run_jxa, save_verified_reply
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.orders import _ID, _MAIL_LIMIT, _ORDER, _carrier_domain, _normalize_request

_ACTION = re.compile(
    rf"(?:(?:my|the) order (?:never arrived|didn't arrive|hasn't arrived)[, ]+)?"
    rf"(?:draft|write|prepare) (?:me )?(?:an? )?(?P<kind>return|refund)"
    rf"(?: (?:request|email))?(?: for (?:{_ORDER}|(?:my|the|this) order))?"
    rf"(?: because (?:it|my order|the order) (?:never arrived|didn't arrive|hasn't arrived))?",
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
_REPLY_SUBJECT = re.compile(r"^(?:re|fw|fwd)\s*:", re.I)
_SHIPPING_SUBJECT = re.compile(
    rf"(?:your )?order[ :#]+{_ID} (?:shipped|delivered|is in transit)[.!]?", re.I | re.ASCII,
)
_BODY_ORDER_ID = re.compile(rf"order(?: (?:id|number|#))?[ :#]+({_ID})[.!]?", re.I | re.ASCII)
_PAID_TOTAL = re.compile(
    r"(?:order total|grand total|total(?: paid)?|amount paid)[ \t]*:[ \t]*"
    r"(?:[$€£][ \t]*|[A-Z]{3} )[0-9][0-9.,]*",
    re.I,
)
_FORWARD_MARKER = re.compile(
    r"(?:[-_=*—–]+[ \t]*)?(?:(?:begin )?forwarded\b|original (?:message|e-?mail)\b)", re.I,
)
_NON_RECEIPT = re.compile(
    rf"^[ \t]*(?:{_FORWARD_MARKER.pattern}|[>\"“‘]|<blockquote\b|on [^\n]+ wrote:"
    r"|from *:[^\n]*(?:\n[ \t]*(?:\n[ \t]*)*(?:sent|date|to|cc|subject) *:[^\n]*){2}"
    r"|[qa] *:)"
    r"|\b(?:newsletter|digest|frequently asked questions|faq|unsubscribe|view in (?:your )?browser)\b"
    r"|\b(?:example|sample|template)\s+(?:of\s+)?(?:an?\s+|the\s+)?(?:order|receipt|confirmation|subject|e-?mail)\b"
    r"|\b(?:receipt|confirmation) (?:looks like|would look like|example|sample|template)\b",
    re.I | re.M,
)
_QUOTED_TEXT = re.compile(r'''"([^"]+)"|“([^”]+)”|‘([^’]+)’|(?<!\w)'([^']+)'(?!\w)''')
_UNCONFIRMED = "I couldn't confirm a unique original receipt in Mail. No draft was saved."


class OrderDraftRequest(NamedTuple):
    kind: str
    order_id: str | None


def order_draft_request(text: str) -> OrderDraftRequest | None:
    if match := _ACTION.fullmatch(_normalize_request(text)):
        return OrderDraftRequest(match["kind"].lower(), match["id"].upper() if match["id"] else None)
    return None


def _candidates() -> tuple[runtime.MailMessageRow, ...] | None:
    backend = runtime._backend()
    if not isinstance(backend, runtime.OsascriptMailBackend):
        candidates = getattr(backend, "order_draft_candidates", None)
        return candidates(limit=_MAIL_LIMIT) if candidates else None
    result = _run_jxa(FIND_ORDER_RECEIPTS_JXA, {
        "limit": _MAIL_LIMIT, "body_limit": runtime.MAIL_BODY_CHAR_CAP,
    })
    messages = result.get("messages")
    if result.get("error") or not isinstance(messages, list) or len(messages) >= _MAIL_LIMIT:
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


def _receipt_evidence(row: runtime.MailMessageRow, order_id: str, mention: re.Pattern[str]) -> bool | None:
    """Return None for unrelated mail, False for an unverified possible match."""
    title = row.subject.strip()
    subject = _RECEIPT_SUBJECT.fullmatch(title)
    if _REPLY_SUBJECT.match(title):
        return None
    subject_id = (subject[1] or subject[2] or "").upper() if subject else ""
    if not (mention.search(title) or mention.search(row.body)):
        return None
    lines = [line.strip() for line in row.body.splitlines() if line.strip()]
    if _FORWARD_MARKER.match(lines[0]):
        return None
    if _NON_RECEIPT.search("\n".join((title, row.sender, *lines))) or any(
        _RECEIPT_SUBJECT.fullmatch(line) or _BODY_ORDER_ID.fullmatch(line) or _PAID_TOTAL.fullmatch(line)
        for quote in _QUOTED_TEXT.findall(row.body)
        for line in map(str.strip, "".join(quote).splitlines())
    ):
        return False
    body_ids = {match[1].upper() for line in lines if (match := _BODY_ORDER_ID.fullmatch(line))}
    paid_total = any(_PAID_TOTAL.fullmatch(line) for line in lines)
    if not paid_total and order_id not in body_ids and _SHIPPING_SUBJECT.fullmatch(title):
        return None
    # Receipt fields embedded in an introduction or an example cannot verify a reply target.
    if heading := _RECEIPT_SUBJECT.fullmatch(lines[0]):
        if (heading[1] or heading[2]) and not mention.search(lines[0]):
            return False
        lines = lines[1:]
    return (
        subject is not None
        and subject_id in {"", order_id}
        and body_ids == {order_id}
        and paid_total
        and bool(lines and _BODY_ORDER_ID.fullmatch(lines[0]))
    )


def handle_order_draft(request: OrderDraftRequest, *, tools: list[str]) -> str:
    if not flags.flag_env_value("HEARTH_NB_ORDERS_RETURNS_ENABLED"):
        return "Order return drafts are turned off. No draft was saved."
    order_id = request.order_id
    if not order_id:
        return "Please include the order ID. No draft was saved."
    if request.kind != "return":
        return "I can save a return request for a named order. No refund draft was saved."
    if not nb_mail_read_enabled():
        return "Mail reading is turned off, so I couldn't confirm the order. No draft was saved."
    if len(order_id) > 48:
        return _UNCONFIRMED

    tools.append("mail_search")
    rows = _candidates()
    if rows is None or len(rows) >= _MAIL_LIMIT:
        return _UNCONFIRMED
    tools.append("mail_read")
    mention = re.compile(rf"(?<![\w-]){re.escape(order_id)}(?![\w-])", re.I | re.ASCII)
    receipts = []
    for row in rows:
        if not row.message_id or not row.body.strip() or len(row.body) > runtime.MAIL_BODY_CHAR_CAP:
            return _UNCONFIRMED
        evidence = _receipt_evidence(row, order_id, mention)
        if evidence is False:
            return _UNCONFIRMED
        if evidence is True:
            receipts.append(row)
    if len(receipts) != 1:
        return _UNCONFIRMED
    receipt = receipts[0]
    recipient = parseaddr(receipt.sender)[1].lower()
    if not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+", recipient) or _carrier_domain(recipient):
        return _UNCONFIRMED

    body = f"Hi,\n\nI'd like to request a return for order {order_id}. Could you confirm the next steps? Thank you."
    tools.append(DRAFT_TOOL_NAME)
    return save_verified_reply(receipt, recipient, body)
