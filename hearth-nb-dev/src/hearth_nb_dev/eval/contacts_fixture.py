"""Hermetic Contacts data for shared eval cases (HEA-92)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hearth_nb.contacts.fixture_data import FIXTURE_CONTACTS
from hearth_nb.contacts.runtime import (
    ContactCard,
    FakeContactsBackend,
    reset_contacts_backend_for_tests,
    set_contacts_backend_for_tests,
)


def _parse_card(item: Mapping[str, Any]) -> ContactCard:
    relations = tuple(
        (str(pair[0]), str(pair[1]))
        for pair in (item.get("relations") or ())
        if isinstance(pair, (list, tuple)) and len(pair) >= 2
    )
    return ContactCard(
        str(item.get("contact_id") or item.get("display_name") or "contact"),
        str(item.get("display_name") or "Contact"),
        nickname=(str(item["nickname"]).strip() or None) if item.get("nickname") else None,
        company=(str(item["company"]).strip() or None) if item.get("company") else None,
        relations=relations,
        phones=tuple(str(p) for p in (item.get("phones") or ())),
        emails=tuple(str(e) for e in (item.get("emails") or ())),
        birthday=(str(item["birthday"]).strip() or None) if item.get("birthday") else None,
        addresses=tuple(str(a) for a in (item.get("addresses") or ())),
    )


def apply_contacts_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    """Install a fake Contacts backend when metadata requests it."""
    if not meta:
        return False
    if not meta.get("contacts_eval_fixture") and not meta.get("contacts_eval_cards"):
        return False
    raw = meta.get("contacts_eval_cards")
    if raw:
        cards = tuple(_parse_card(item) for item in raw if isinstance(item, dict))
    else:
        cards = FIXTURE_CONTACTS
    set_contacts_backend_for_tests(FakeContactsBackend(cards))
    return True


def clear_contacts_eval_fixture() -> None:
    reset_contacts_backend_for_tests()