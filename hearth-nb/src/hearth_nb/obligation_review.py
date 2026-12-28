"""Review supplied list deadlines and pending reminders through today's end."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Sequence

from hearth_nb.documents.sanitize import sanitize_document_text


@dataclass(frozen=True)
class ListDeadline:
    chat_id: str
    id: int
    list_label: str
    item_text: str
    due: date | datetime | None
    checked: bool = False


@dataclass(frozen=True)
class Alert:
    chat_id: str
    id: str
    text: str
    due: datetime
    status: str
    list_item_id: int | None = None


def _label(value: str) -> str:
    return " ".join(sanitize_document_text(value).split()) or "[hidden]"


def review_obligations(
    chat_id: str, now: datetime, items: Sequence[ListDeadline] | None,
    reminders: Sequence[Alert] | None, *, since: date | None = None,
) -> str:
    """None denotes an unavailable source. Supply one current row per stable ID.

    The clock defines the display zone. Pass local Monday as since for this week.
    A linked alert never overrides the list deadline or proves completion.
    """
    if not chat_id.strip() or now.utcoffset() is None:
        raise ValueError("An owner and a zoned clock are required")
    today = now.date()
    if since and since > today:
        raise ValueError("Review start is after today")
    coverage = [f"{name} {'unavailable' if rows is None else 'checked'}"
                for name, rows in (("lists", items), ("reminders", reminders))]
    groups = {"Overdue": [], "Due today": []}

    def add(due: date | datetime, title: str) -> None:
        if isinstance(due, datetime):
            if due.utcoffset() is None:
                raise ValueError("Timed deadlines require an offset")
            local = due.astimezone(now.tzinfo)
            day = local.date()
            late = due.astimezone(UTC) < now.astimezone(UTC)
            stamp = local.strftime("%Y-%m-%d %H:%M %Z")
        else:
            day, late, stamp = due, due < today, due.isoformat()
        if (since or date.min) <= day <= today:
            groups["Overdue" if late else "Due today"].append((stamp, title))

    scoped = {item.id: item for item in items or () if item.chat_id == chat_id}
    for item in scoped.values():
        if not item.checked and item.due is not None:
            add(item.due, f"{_label(item.item_text)} ({_label(item.list_label)})")

    alerts = {a.id: a for a in reminders or () if a.chat_id == chat_id}
    unresolved = False
    for alert in alerts.values():
        if alert.status != "pending":
            continue
        if alert.list_item_id is None:
            add(alert.due, f"{_label(alert.text)} (reminder)")
        elif alert.list_item_id not in scoped:
            unresolved = True
    if unresolved:
        coverage.append("some linked deadlines unverified")
    lines = [f"{heading}\n" + "\n".join(f"- {stamp} · {title}" for stamp, title in sorted(rows))
             for heading, rows in groups.items() if rows]
    if not lines:
        lines.append("No matching deadlines or pending reminders in the supplied rows.")
    lines.append("Coverage — " + ", ".join(coverage) + ".")
    return "\n".join(lines)
