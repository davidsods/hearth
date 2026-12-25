"""Read-only order, return, and tracking lookups from Mail.app."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parseaddr
from itertools import islice, zip_longest
from typing import NamedTuple

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.mail import runtime
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.sanitize import scrub_forged_email_markers
from hearth_nb.package_tracking import (
    explicit_tracking_id,
    package_tracking_enabled,
    parse_request as parse_tracking_request,
    tracking_link,
)
from hearth_nb.secret_redaction import redact_credentials

_ID = r"(?=[A-Z0-9-]*[0-9])[A-Z0-9]+(?:-[A-Z0-9]+)*"
_ORDER = rf"(?:my |the |this )?order(?: (?:id|number))?[ ,:#]+(?P<id>{_ID})"
_LOOKUP = re.compile(
    rf"(?:(?:(?:show|list|find|look up)(?: me)? |what(?:'s| is) )?(?:my )?(?:recent )?(?:orders|order history)"
    rf"|(?:what(?:'s| is) )?(?:my |the )?(?:return (?:deadline|window|status)|order status)"
    rf"|(?:where(?:'s| is)|(?:what(?:'s| is) (?:the )?)?(?:(?:order )?status|return (?:deadline|window|status)) (?:for|of)"
    rf"|(?:check|show|find|look up|track)(?: me)?|when (?:can|should|do) i (?:need to )?return) {_ORDER}"
    rf"(?: (?:with|using) (?P<tracking>tracking\b.*))?)",
    re.I | re.ASCII,
)
_ORDER_ID = re.compile(
    rf"\b(?:order(?: +(?:id|number|confirmation))?|receipt(?= *#))[ :#]+({_ID})(?![\w-])",
    re.I | re.ASCII,
)
_ORDER_RECEIPT = re.compile(
    rf"\b(?:order (?:#{_ID} )?(?:confirmation|confirmed|placed|received)|thank you for your order|receipt)\b",
    re.I,
)
_STATUS = re.compile(
    r"(?<!not )(?<!n't )(?<!not yet )\b(refund issued|refund pending|refunded|return approved|return received"
    r"|returned|cancell?ed|delivered|out for delivery|in transit|shipped|processing|confirmed)\b", re.I,
)
_WINDOW = re.compile(r"(?:within )?(\d{1,3}) days?(?:(?: of| after| from) (purchase|order|delivery))?", re.I)
_SEARCH_TERMS = ("order", "receipt", "ship", "deliver", "return", "refund")
_SHIPPING_STATES = {"shipped", "in transit", "out for delivery", "delivered"}
_RETURN_STATES = {"refund issued", "refund pending", "refunded", "return approved", "return received", "returned"}
_MAIL_LIMIT = 30
_CARRIER_LIMIT = 100
_CARRIER_DOMAINS = ("ups.com", "usps.com", "fedex.com", "dhl.com")


class OrderRequest(NamedTuple):
    order_id: str | None = None
    tracking_id: str | None = None
    prefer_return_status: bool = False


def _normalize_request(text: str) -> str:
    normalized = " ".join(text.replace("’", "'").split()).rstrip(".!?")
    return re.sub(r"^(?:please[, ]+)?(?:(?:can|could|would) you (?:please )?)?", "", normalized, flags=re.I)


def order_request(text: str) -> OrderRequest | None:
    normalized = _normalize_request(text)
    match = _LOOKUP.fullmatch(normalized)
    request = None
    if match:
        return_lookup = re.match(r"(?:what(?:'s| is) )?(?:my |the )?return status\b", normalized, re.I)
        request = OrderRequest(order_id=match["id"], prefer_return_status=bool(return_lookup))
        if not match["tracking"]:
            return request
    tracking_id = explicit_tracking_id(match["tracking"] if match else normalized)
    if tracking_id is None or (package_tracking_enabled() and parse_tracking_request(text) is not None):
        return None
    return request or OrderRequest(tracking_id=tracking_id)


def _clean(text: str) -> str:
    return redact_credentials(sanitize_document_text(scrub_forged_email_markers(text)))


def _date(value: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _mail_timestamp(row: runtime.MailMessageRow) -> datetime:
    try:
        received = datetime.fromisoformat(row.date)
    except ValueError:
        received = datetime.min
    return received if received.tzinfo else received.replace(tzinfo=timezone.utc)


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
    return_status: str | None = None
    _processing_from_return_update: bool = False

    @property
    def return_by(self) -> date | None:
        if self.deadline is None and self.window:
            days, basis = self.window
            anchor = self.delivered if basis == "delivery" else self.purchased if basis else None
            if anchor and days <= (date.max - anchor).days:
                return anchor + timedelta(days=days)
        return self.deadline

    def describe(self, *, prefer_return_status: bool = False) -> str:
        status = self.status
        if self.return_status:
            status = self.return_status if prefer_return_status or status == "unknown" else f"{status} · {self.return_status}"
        line = f"{self.merchant} · order {self.order_id} · {status}"
        if self.window:
            days, basis = self.window
            line += f" · return window {days} days" + (f" from {basis}" if basis else "")
        line += f" · return deadline {self.return_by or 'not shown in Mail'}"
        return f"{line}\n  Track package: {self.link}" if self.link else line


class _OrderMessage(NamedTuple):
    order_id: str
    address: str
    merchant: str
    fields: dict[str, str]
    state: str | None
    return_status: str | None
    receipt: bool
    subject_id: bool


def _order_message(row: runtime.MailMessageRow) -> _OrderMessage | None:
    subject = _clean(row.subject)
    fields: dict[str, str] = {}
    for line in _clean(row.body[:runtime.MAIL_BODY_CHAR_CAP]).splitlines():
        label, _, value = line.partition(":")
        if value.strip():
            fields.setdefault(label.strip().lower(), value.strip())
        elif line.lower().startswith("return by "):
            fields.setdefault("return by", line[len("return by "):].strip(" ."))
        elif match := _ORDER_ID.fullmatch(line):
            fields.setdefault("order id", match[1])
    match = _ORDER_ID.search(subject)
    field_id = next((fields[key] for key in ("order id", "order number", "order #", "order") if key in fields), "")
    order_id = match[1] if match else field_id.lstrip("# ")
    if len(order_id) > 48 or not re.fullmatch(_ID, order_id, re.I | re.ASCII):
        return None
    display, address = parseaddr(row.sender)
    address = address.casefold()
    _, at, domain = address.rpartition("@")
    if not at or not domain:
        return None
    merchant = _clean(fields.get("merchant") or display or domain)
    merchant = merchant if re.fullmatch(r"[\w][\w .&'’,-]{0,59}", merchant) else domain
    receipt = not subject.lower().startswith(("re:", "fw:", "fwd:")) and bool(_ORDER_RECEIPT.search(subject))
    status_labels = ("return status", "refund status", "shipping status", "delivery status", "order status", "status")
    statuses = [(key, fields[key]) for key in status_labels if key in fields]
    status_matches = (
        [(label, _STATUS.fullmatch(status.rstrip(".!?…").rstrip())) for label, status in statuses]
        if statuses else [("status", _STATUS.search(subject))]
    )
    state = "confirmed" if receipt else None
    return_status = None
    for label, status_match in status_matches:
        if status_match:
            status = status_match[1].lower()
            if label in {"return status", "refund status"} or status in _RETURN_STATES:
                return_status = return_status or status
            elif state in {None, "confirmed"}:
                state = status
    return _OrderMessage(order_id, address, merchant, fields, state, return_status, receipt, bool(match))


def _carrier_domain(address: str) -> str | None:
    domain = address.rpartition("@")[2].casefold()
    return next((host for host in _CARRIER_DOMAINS if domain == host or domain.endswith(f".{host}")), None)


def _add_message(
    orders: dict[tuple[str, str], Order], msg: _OrderMessage, receipts: dict[str, tuple[str, str]],
) -> None:
    order_id, address, merchant, fields, state = msg.order_id, msg.address, msg.merchant, msg.fields, msg.state
    if not msg.receipt and address not in receipts:
        domain = address.rpartition("@")[2]
        candidates = {sender for sender in receipts if sender.rpartition("@")[2] == domain}
        shipping_notice = not msg.subject_id and state in _SHIPPING_STATES
        if not candidates and shipping_notice and _carrier_domain(address):
            candidates = set(receipts)
        if len(candidates) == 1:
            address = next(iter(candidates))
        elif candidates and shipping_notice:
            return
    identity = receipts.get(address, (order_id, merchant))
    order = orders.setdefault((order_id.upper(), address), Order(*identity))
    if address == msg.address or not _carrier_domain(msg.address):
        order.return_status = order.return_status or msg.return_status
        order.deadline = order.deadline or _date(fields.get("return by") or fields.get("return deadline", ""))
        if order.window is None and (window := _WINDOW.fullmatch(fields.get("return window", ""))):
            order.window = int(window[1]), (window[2] or "").lower()
        order.purchased = order.purchased or _date(fields.get("order date") or fields.get("purchase date", ""))
    # Messages arrive newest first. Generic processing on a return update yields to the latest shipping event.
    if state and (
        order.status in {"unknown", "confirmed"} or (state in _SHIPPING_STATES and order._processing_from_return_update)
    ):
        order.status = state
        order._processing_from_return_update = (
            state == "processing" and msg.return_status is not None
            and "shipping status" not in fields and "delivery status" not in fields
        )
    if state == "delivered" and order.delivered is None:
        order.delivered = _date(fields.get("delivered on") or fields.get("delivery date", ""))
    if order.link is None:
        number = fields.get("tracking number") or fields.get("tracking #") or fields.get("tracking", "")
        order.link = tracking_link(number)


def _read_orders(request: OrderRequest, tools: list[str]) -> list[Order] | str:
    headers: dict[str, runtime.MailMessageRow] = {}
    carrier_headers: dict[str, dict[str, runtime.MailMessageRow]] = {domain: {} for domain in _CARRIER_DOMAINS}
    tools.append("mail_search")
    lookup_id = (request.order_id or request.tracking_id or "").upper()
    terms = (lookup_id, *_SEARCH_TERMS) if lookup_id else _SEARCH_TERMS
    searches = [("subject", term) for term in terms] + [("sender", domain) for domain in _CARRIER_DOMAINS]
    for field, term in searches:
        limit = _CARRIER_LIMIT if field == "sender" else _MAIL_LIMIT
        result = runtime.search_mail(limit=limit, **{field: term})
        if result.permission != "granted":
            return runtime.format_list_result(runtime.MailListResult((), result.permission))
        for row in result.messages:
            if not row.message_id:
                continue
            if field == "subject":
                headers[row.message_id] = row
            elif _carrier_domain(parseaddr(row.sender)[1]) == term:
                carrier_headers[term][row.message_id] = row
    candidates = sorted(
        headers.values(), key=lambda row: (lookup_id in row.subject.upper(), _mail_timestamp(row)), reverse=True,
    )
    candidates = candidates[:_MAIL_LIMIT]
    # Reserve subject matches, then alternate between carriers within the shared budget.
    subject_ids = {row.message_id for row in candidates}
    by_carrier = [
        sorted((row for key, row in rows.items() if key not in subject_ids), key=_mail_timestamp, reverse=True)
        for rows in carrier_headers.values()
    ]
    carrier_candidates = (row for group in zip_longest(*by_carrier) for row in group if row is not None)
    candidates.extend(islice(carrier_candidates, _CARRIER_LIMIT))
    messages: list[_OrderMessage] = []
    receipts: dict[str, dict[str, tuple[str, str]]] = {}
    order_id = (request.order_id or "").upper()
    if candidates:
        tools.append("mail_read")
    for header in sorted(candidates, key=_mail_timestamp, reverse=True):
        result = runtime.read_mail_message(message_id=header.message_id)
        if result.permission != "granted":
            return runtime.format_list_result(runtime.MailListResult((), result.permission))
        if result.messages and (msg := _order_message(result.messages[0])):
            key = msg.order_id.upper()
            if not order_id or key == order_id:
                messages.append(msg)
                if msg.receipt:
                    receipts.setdefault(key, {}).setdefault(msg.address, (msg.order_id, msg.merchant))
    orders: dict[tuple[str, str], Order] = {}
    for msg in messages:
        _add_message(orders, msg, receipts.get(msg.order_id.upper(), {}))
    if request.tracking_id:
        link = tracking_link(request.tracking_id)
        return [order for (key, _), order in orders.items() if key == lookup_id or (link and order.link == link)]
    return list(orders.values())


def handle_order_request(request: OrderRequest, *, tools: list[str]) -> str:
    if not nb_mail_read_enabled():
        return "Mail reading is turned off, so I can't look up orders in Mail."
    if isinstance(orders := _read_orders(request, tools), str):
        return orders
    if not orders:
        return "I couldn't find a matching order in the Mail messages I checked."
    return "\n".join(f"- {order.describe(prefer_return_status=request.prefer_return_status)}" for order in orders[:10])
