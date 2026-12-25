"""Finds deadlines and loose ends for nudges, read-only (HEA-497).

Orders and open items come from the code that already answers questions about them.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time as day_time, timedelta
from typing import Any

from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.mail.flags import nb_mail_read_enabled

logger = logging.getLogger(__name__)
LEAD_DAYS = 3
_ITEM_OPEN_S = 3 * 86_400
_CLOSED_ORDER = re.compile(r"cancel|refund|return", re.I)


def day_start(day: date, now: datetime) -> float:
    return datetime.combine(day, day_time(), tzinfo=now.tzinfo).timestamp()


def _dated(kind: str, key: str, day: date, now: datetime, **data: str) -> tuple[str, str, dict, float, float]:
    """(key, kind, data, raise from, raise until)"""
    return (f"{kind}:{key}:{day}".casefold(), kind, {**data, "day": day.isoformat()},
            day_start(day - timedelta(days=LEAD_DAYS), now), day_start(day + timedelta(days=1), now))


async def gather(settings: Any, store: Any, chat: str, now: datetime) -> tuple[list[tuple], set[str]]:
    """Everything open right now, and the kinds that could be checked. A source that fails is not counted as empty."""
    checks: dict[str, Any] = {"promise": _open_items}
    if nb_mail_read_enabled() and flag_env_value("HEARTH_NB_ORDERS_RETURNS_ENABLED"):
        checks["return"] = _returns
    found, checked = [], set()
    for kind, check in checks.items():
        try:
            rows = await check(settings, store, chat, now)
        except Exception as exc:  # noqa: BLE001 — one failed source must not stop the others
            logger.warning("nudge source not checked: %s %s", kind, type(exc).__name__)
            continue
        if rows is not None:
            found += rows
            checked.add(kind)
    return found, checked


async def _returns(settings: Any, store: Any, chat: str, now: datetime) -> list[tuple] | None:
    from hearth_nb.mail.orders import OrderRequest, _read_orders

    orders = await to_thread_with_context(_read_orders, OrderRequest(), [])
    if isinstance(orders, str):
        return None
    return [_dated("return", f"{o.merchant}:{o.order_id}", o.return_by, now, name=o.merchant, order_id=o.order_id)
            for o in orders if o.return_by and not o.return_status and not _CLOSED_ORDER.search(o.status)]


async def _open_items(settings: Any, store: Any, chat: str, now: datetime) -> list[tuple] | None:
    """Open items without a reminder time. An item with one gets its next step in that reminder."""
    from hearth_nb import follow_through

    if not follow_through.enabled():
        return None
    with follow_through._store(settings.data_dir) as conn:
        rows = conn.execute("SELECT id, title, snoozed_until FROM follow_through_items WHERE chat=? AND closed=0 AND remind_at IS NULL", (chat,)).fetchall()
    first = store.first_seen({f"promise:{row['id']}" for row in rows}, now.timestamp())
    return [(key, "promise", {"name": row["title"]}, max(first[key] + _ITEM_OPEN_S, (row["snoozed_until"] or 0) / 1000), first[key] + 60 * 86_400)
            for row in rows for key in [f"promise:{row['id']}"]]
