"""Local order history and return requests from Mail.app receipts."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from email.utils import parseaddr
from pathlib import Path

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.mail import runtime
from hearth_nb.mail.drafts import DRAFT_TOOL_NAME, save_thread_reply
from hearth_nb.mail.flags import nb_mail_draft_enabled, nb_mail_read_enabled
from hearth_nb.mail.sanitize import scrub_forged_email_markers
from hearth_nb.package_tracking import package_tracking_enabled, parse_request as parse_tracking_request, tracking_link
from hearth_nb.secret_redaction import redact_credentials

_ID = r"(?=[A-Z0-9-]*[0-9])[A-Z0-9]+(?:-[A-Z0-9]+)*"
_ORDER = rf"(?:my |the )?order(?: (?:id|number))?[ :]+#?(?P<id>{_ID})"
_ACTION = re.compile(
    rf"(?P<verb>draft|write|prepare|send|submit) (?:me )?(?:an? )?(?P<kind>return|refund)"
    rf"(?: (?:request|email))?(?: for {_ORDER})?", re.I | re.ASCII,
)
_LOOKUP = re.compile(
    rf"(?:(?:(?:show|list|find|look up)(?: me)? |what(?:'s| is) )?(?:my )?(?:recent )?(?:orders|order history)"
    rf"|(?:what(?:'s| is) )?(?:my |the )?(?:return deadline|return window|order status)"
    rf"|(?:(?:what(?:'s| is) (?:the )?)?(?:status|return deadline|return window) (?:for|of) "
    rf"|where(?:'s| is) |(?:show|find|look up|check)(?: me)? |when (?:can|should|do) i (?:need to )?return )"
    rf"{_ORDER})", re.I | re.ASCII,
)
_ORDER_ID = re.compile(
    rf"\b(?:order(?: +(?:id|number|confirmation))?|receipt(?= *#))[ :#]+({_ID})(?![\w-])", re.I | re.ASCII,
)
_ORDER_RECEIPT = re.compile(
    rf"\b(?:order (?:#{_ID} )?(?:confirmation|confirmed|placed|received)|thank you for your order|receipt)\b",
    re.I,
)
_STATUSES = (
    "refund issued", "refunded", "return received", "returned", "canceled", "cancelled",
    "delivered", "out for delivery", "in transit", "shipped", "processing", "confirmed",
)
_STATUS = re.compile(r"(?<!not )(?<!n't )(?<!not yet )\b(" + "|".join(_STATUSES) + r")\b", re.I)
_WINDOW = re.compile(r"(?:within )?(\d{1,3}) days?(?:(?: of| after| from) (purchase|order|delivery))?", re.I)
_SEARCH_TERMS = ("order", "receipt", "ship", "deliver", "return", "refund")


@dataclass(frozen=True)
class OrderRequest:
    action: str
    order_id: str | None


def order_request(text: str) -> OrderRequest | None:
    text = " ".join(text.replace("’", "'").split()).rstrip(".!?")
    text = re.sub(r"^(?:please[, ]+)?(?:(?:can|could|would) you (?:please )?)?", "", text, flags=re.I)
    if match := _ACTION.fullmatch(text):
        action = "send" if match["verb"].lower() in {"send", "submit"} else match["kind"].lower()
        return OrderRequest(action, match["id"])
    if match := _LOOKUP.fullmatch(text):
        if package_tracking_enabled() and (tracking := parse_tracking_request(text)) and tracking[1]:
            return None
        return OrderRequest("lookup", match["id"])
    return None


def _clean(text: str) -> str:
    return redact_credentials(sanitize_document_text(scrub_forged_email_markers(text)))


def _fields(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in _clean(body[:runtime.MAIL_BODY_CHAR_CAP]).splitlines():
        label, _, value = line.partition(":")
        if value.strip():
            fields.setdefault(label.strip().lower(), value.strip())
        elif line.lower().startswith("return by "):
            fields.setdefault("return by", line[len("return by "):].strip(" ."))
        elif match := _ORDER_ID.match(line):
            if match.end() == len(line):
                fields.setdefault("order id", match[1])
    return fields


def _date(value: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


@dataclass
class Order:
    order_id: str
    merchant: str
    status: str = "unknown"
    deadline: date | None = None
    window: tuple[int, str] | None = None
    purchased: date | None = None
    delivered: date | None = None
    link: str | None = None
    receipt: runtime.MailMessageRow | None = None
    receipt_merchant: str | None = None
    conflicting_receipts: bool = False

    def describe(self) -> str:
        merchant = self.receipt_merchant or self.merchant
        line = f"{merchant} · order {self.order_id} · {self.status}"
        deadline = self.deadline
        if self.window:
            days, basis = self.window
            anchor = self.delivered if basis == "delivery" else self.purchased if basis else None
            if deadline is None and anchor and days <= (date.max - anchor).days:
                deadline = anchor + timedelta(days=days)
            line += f" · return window {days} days" + (f" from {basis}" if basis else "")
        line += f" · return deadline {deadline or 'not shown in Mail'}"
        return f"{line}\n  Track package: {self.link}" if self.link else line


@dataclass(frozen=True)
class _OrderMessage:
    row: runtime.MailMessageRow
    order_id: str
    address: str
    merchant: str
    fields: dict[str, str]
    state: str | None
    receipt: bool
    subject_id: bool


def _order_message(row: runtime.MailMessageRow) -> _OrderMessage | None:
    subject = _clean(row.subject)
    fields = _fields(row.body)
    match = _ORDER_ID.search(subject)
    field_id = next((fields[key] for key in ("order id", "order number", "order #", "order") if key in fields), "")
    order_id = match[1] if match else field_id.lstrip("# ")
    if len(order_id) > 48 or not re.fullmatch(_ID, order_id, re.I | re.ASCII):
        return None
    display, address = parseaddr(row.sender)
    address = address.casefold()
    _, _, domain = address.rpartition("@")
    if not domain:
        return None
    merchant = _clean(fields.get("merchant") or display or domain)
    if not re.fullmatch(r"[\w][\w .&'’,-]{0,59}", merchant):
        merchant = domain
    receipt = not subject.lower().startswith(("re:", "fw:", "fwd:")) and bool(_ORDER_RECEIPT.search(subject))
    status = next((fields[key] for key in ("order status", "shipping status", "delivery status", "status") if key in fields), "")
    status_match = _STATUS.fullmatch(status) if status else _STATUS.search(subject)
    state = status_match[1].lower() if status_match else "confirmed" if receipt else None
    return _OrderMessage(row, order_id, address, merchant, fields, state, receipt, bool(match))


def _add_message(orders: dict[tuple[str, str], Order], msg: _OrderMessage, senders: set[str]) -> None:
    order_id, address, merchant, fields, state = msg.order_id, msg.address, msg.merchant, msg.fields, msg.state
    if not msg.receipt and address not in senders:
        domain = address.rpartition("@")[2]
        same_domain = {sender for sender in senders if sender.rpartition("@")[2] == domain}
        # Carrier notices can supply a body order ID without using the merchant's domain.
        shipping_notice = not msg.subject_id and state in {"shipped", "in transit", "out for delivery", "delivered"}
        candidates = same_domain or (senders if shipping_notice else set())
        if len(candidates) == 1:
            address = next(iter(candidates))
        elif candidates and shipping_notice:
            return
    order = orders.setdefault((order_id.upper(), address), Order(order_id, merchant))
    order.conflicting_receipts = len(senders) > 1
    if order.status in {"unknown", "confirmed"} and state:
        order.status = state
    if msg.receipt and order.receipt_merchant is None:
        order.receipt_merchant = merchant
    # A body-only receipt counts toward conflicts without becoming a reply target.
    if msg.receipt and msg.subject_id and order.receipt is None:
        order.receipt = replace(msg.row, body="", snippet="")
        order.order_id, order.receipt_merchant = order_id, merchant
    order.deadline = order.deadline or _date(fields.get("return by") or fields.get("return deadline", ""))
    if order.window is None and (window := _WINDOW.fullmatch(fields.get("return window", ""))):
        order.window = int(window[1]), (window[2] or "").lower()
    order.purchased = order.purchased or _date(fields.get("order date") or fields.get("purchase date", ""))
    delivered_on = fields.get("delivered on") or (fields.get("delivery date", "") if state == "delivered" else "")
    order.delivered = order.delivered or _date(delivered_on)
    if order.link is None:
        number = fields.get("tracking number") or fields.get("tracking #") or fields.get("tracking", "")
        order.link = tracking_link(number)


def _read_orders(request: OrderRequest, tools: list[str]) -> list[Order] | str:
    headers: dict[str, runtime.MailMessageRow] = {}
    tools.append("mail_search")
    terms = (request.order_id, *_SEARCH_TERMS) if request.order_id else _SEARCH_TERMS
    for term in terms:
        result = runtime.search_mail(subject=term, limit=30)
        if result.permission != "granted":
            return runtime.format_list_result(runtime.MailListResult((), result.permission))
        headers.update((row.message_id, row) for row in result.messages if row.message_id)
    order_id = (request.order_id or "").upper()
    candidates = sorted(
        headers.values(), key=lambda row: (bool(order_id and order_id in row.subject.upper()), row.date),
        reverse=True,
    )[:30]
    messages: list[_OrderMessage] = []
    receipt_senders: dict[str, set[str]] = {}
    if candidates:
        tools.append("mail_read")
    for header in sorted(candidates, key=lambda row: row.date, reverse=True):
        result = runtime.read_mail_message(message_id=header.message_id)
        if result.permission != "granted":
            return runtime.format_list_result(runtime.MailListResult((), result.permission))
        if result.messages and (msg := _order_message(result.messages[0])):
            key = msg.order_id.upper()
            if not order_id or key == order_id:
                messages.append(msg)
                if msg.receipt:
                    receipt_senders.setdefault(key, set()).add(msg.address)
    orders: dict[tuple[str, str], Order] = {}
    for msg in messages:
        _add_message(orders, msg, receipt_senders.get(msg.order_id.upper(), set()))
    return list(orders.values())


def handle_order_request(
    request: OrderRequest, *, chat_id: str, data_dir: Path, tools: list[str],
) -> str:
    if request.action == "send":
        return "I can save a return or refund request in Mail Drafts for you to review. Nothing was sent."
    if not nb_mail_read_enabled():
        return "Mail reading is turned off, so I can't look up orders in Mail."
    if request.action != "lookup" and not nb_mail_draft_enabled():
        return "Mail drafts are turned off. No draft was saved."
    orders = _read_orders(request, tools)
    if isinstance(orders, str):
        return orders
    if not orders:
        return "I couldn't find a matching order in the Mail messages I checked."
    summary = "\n".join(f"- {order.describe()}" for order in orders[:10])
    if request.action == "lookup":
        return summary
    if len({order.order_id.upper() for order in orders}) == 1 and orders[0].conflicting_receipts:
        return "I found receipts from different senders for that order ID. No draft was saved."
    if len(orders) != 1:
        return f"More than one order matches. Which order should I use?\n{summary}"
    order = orders[0]
    if order.receipt is None:
        return "I found an order update but couldn't find the merchant's receipt in Mail. No draft was saved."
    message = (
        f"I'd like to request a {request.action} for order {order.order_id}. "
        "Could you confirm the next steps? Thank you."
    )
    tools.append(DRAFT_TOOL_NAME)
    return save_thread_reply(order.receipt, message, chat_id=chat_id, data_dir=data_dir)
