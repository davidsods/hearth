"""Read-only Contacts search (CNContactStore via PyObjC MIT). Lazy imports on darwin only."""

from __future__ import annotations

import logging
import re
import sys
import time
from dataclasses import dataclass
from typing import Literal, Protocol

logger = logging.getLogger(__name__)

HEARTH_NB_CONTACTS_ENABLED_ENV = "HEARTH_NB_CONTACTS_ENABLED"
FIND_CONTACT_TOOL_NAME = "find_contact"
CONTACT_FIELDS = frozenset({"phone", "email", "birthday", "address"})
ContactField = Literal["phone", "email", "birthday", "address"]
PermissionState = Literal["granted", "denied", "not_determined", "unavailable"]

MSG_DENIED = (
    "Contacts access isn't granted yet. Open System Settings → Privacy & Security → "
    "Contacts and allow Hearth, then ask again."
)
MSG_NO_MATCH = "I didn't find anyone in Contacts matching that."
MSG_AMBIGUOUS = (
    "I found more than one match in Contacts. Tell me which person you mean "
    "(full name or company)."
)

CONTACT_LOOKUP_TOOL_NAMES = frozenset({FIND_CONTACT_TOOL_NAME})

_APO = r"['\u2019]?"
_PHONE_PHRASE = re.compile(
    rf"(?:what(?:'s|s| is)\s+)?(.+?){_APO}s\s+(?:phone\s+)?number\b",
    re.IGNORECASE,
)
_BIRTHDAY_PHRASE = re.compile(
    rf"when\s+is\s+(.+?){_APO}s\s+birthday\b",
    re.IGNORECASE,
)
_ADDRESS_PHRASE = re.compile(
    r"(?:what(?:'s|s| is)\s+)?(?:the\s+)?address\s+for\s+(.+?)\??\s*$",
    re.IGNORECASE,
)
_EMAIL_PHRASE = re.compile(
    r"(?:what(?:'s|s| is)\s+)?(?:the\s+)?(?:email|e-mail)\s+for\s+(.+?)\??\s*$",
    re.IGNORECASE,
)
_GENERIC_CONTACT = re.compile(
    r"\b(?:contact|contacts|phone\s+number|birthday|address\s+for|email\s+for)\b",
    re.IGNORECASE,
)


def nb_contacts_enabled() -> bool:
    import os

    raw = (os.environ.get(HEARTH_NB_CONTACTS_ENABLED_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def normalize_contact_query(text: str) -> str:
    return " ".join(text.strip().split())


def parse_contact_lookup_request(text: str) -> tuple[str, tuple[ContactField, ...]] | None:
    """Map common phrasings to query + fields (fixed path for routing/tests)."""
    stripped = text.strip()
    if not stripped:
        return None
    for pattern, fields in (
        (_PHONE_PHRASE, ("phone",)),
        (_BIRTHDAY_PHRASE, ("birthday",)),
        (_ADDRESS_PHRASE, ("address",)),
        (_EMAIL_PHRASE, ("email",)),
    ):
        match = pattern.search(stripped)
        if match:
            query = normalize_contact_query(match.group(1))
            if query:
                return query, fields
    return None


def user_message_requests_contact_lookup(text: str) -> bool:
    if not nb_contacts_enabled():
        return False
    if parse_contact_lookup_request(text) is not None:
        return True
    return bool(_GENERIC_CONTACT.search(text))


@dataclass(frozen=True)
class ContactCard:
    contact_id: str
    display_name: str
    nickname: str | None = None
    company: str | None = None
    relations: tuple[tuple[str, str], ...] = ()
    phones: tuple[str, ...] = ()
    emails: tuple[str, ...] = ()
    birthday: str | None = None
    addresses: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContactLookupResult:
    matches: tuple[ContactCard, ...]
    permission: PermissionState
    detail: str | None = None


def validate_find_contact_args(query: str, fields: list[str] | tuple[str, ...]) -> tuple[str, tuple[ContactField, ...]]:
    cleaned = normalize_contact_query(query)
    if not cleaned:
        raise ValueError("query is required")
    if not fields:
        raise ValueError("fields must include at least one of phone, email, birthday, address")
    out: list[ContactField] = []
    for raw in fields:
        key = str(raw).strip().lower()
        if key not in CONTACT_FIELDS:
            raise ValueError(f"unsupported field {raw!r}")
        if key not in out:
            out.append(key)  # type: ignore[arg-type]
    return cleaned, tuple(out)


class ContactsReadBackend(Protocol):
    def find_contacts(self, query: str) -> ContactLookupResult: ...


def _card_matches_query(card: ContactCard, query: str) -> bool:
    needle = query.casefold()
    haystacks = [
        card.display_name,
        card.nickname or "",
        card.company or "",
    ]
    haystacks.extend(name for _, name in card.relations)
    return any(needle in (h or "").casefold() for h in haystacks if h)


class FakeContactsBackend:
    def __init__(
        self,
        contacts: tuple[ContactCard, ...] | None = None,
        *,
        permission: PermissionState = "granted",
    ) -> None:
        if contacts is None:
            from hearth_nb.contacts.fixture_data import FIXTURE_CONTACTS as _fixture

            contacts = _fixture
        self._contacts = contacts
        self.permission = permission

    def find_contacts(self, query: str) -> ContactLookupResult:
        if self.permission == "denied":
            return ContactLookupResult((), "denied", MSG_DENIED)
        if self.permission == "unavailable":
            return ContactLookupResult((), "unavailable", "Contacts read requires macOS.")
        matches = tuple(c for c in self._contacts if _card_matches_query(c, query))
        return ContactLookupResult(matches, "granted")


class CNContactStoreBackend:
    """Darwin + PyObjC only; imported inside methods."""

    def find_contacts(self, query: str) -> ContactLookupResult:
        if sys.platform != "darwin":
            return ContactLookupResult((), "unavailable", "Contacts read requires macOS.")
        try:
            import Contacts  # type: ignore[import-not-found]
        except ImportError:
            return ContactLookupResult(
                (),
                "unavailable",
                "Contacts bindings missing (pyobjc-framework-Contacts, MIT).",
            )
        try:
            store = Contacts.CNContactStore.alloc().init()
            entity = Contacts.CNEntityTypeContacts
            status = int(Contacts.CNContactStore.authorizationStatusForEntityType_(entity))
            if status == 0:
                granted = self._request_access(store, entity)
                if not granted:
                    return ContactLookupResult((), "denied", MSG_DENIED)
            elif status in {1, 2}:
                return ContactLookupResult((), "denied", MSG_DENIED)
            keys = self._keys_to_fetch(Contacts)
            predicate = Contacts.CNContact.predicateForContactsMatchingName_(query)
            error = None
            raw, err = store.unifiedContactsMatchingPredicate_keysToFetch_error_(predicate, keys, error)
            if err is not None:
                logger.warning("find_contact status=store_error")
                return ContactLookupResult((), "unavailable", "I couldn't read Contacts just now.")
            cards = [self._card_from_cn(c, Contacts) for c in (raw or [])]
            matches = [c for c in cards if _card_matches_query(c, query)]
            if not matches:
                matches = self._scan_contacts(store, Contacts, keys, query)
            return ContactLookupResult(tuple(matches), "granted")
        except Exception:
            logger.exception("find_contact status=exception")
            return ContactLookupResult((), "unavailable", "I couldn't read Contacts just now.")

    @staticmethod
    def _request_access(store: object, entity: int) -> bool:
        import threading

        result: list[bool] = []

        def _handler(granted: bool, _err: object) -> None:
            result.append(bool(granted))

        store.requestAccessForEntityType_completionHandler_(entity, _handler)  # type: ignore[attr-defined]
        deadline = time.monotonic() + 30.0
        while not result and time.monotonic() < deadline:
            time.sleep(0.05)
        return bool(result and result[0])

    @staticmethod
    def _scan_contacts(store: object, Contacts: object, keys: list[object], query: str) -> list[ContactCard]:
        found: list[ContactCard] = []

        def _block(contact: object, stop: object) -> None:
            card = CNContactStoreBackend._card_from_cn(contact, Contacts)
            if _card_matches_query(card, query):
                found.append(card)

        fetch = Contacts.CNContactFetchRequest.alloc().initWithKeysToFetch_(keys)
        store.enumerateContactsWithFetchRequest_error_usingBlock_(fetch, None, _block)
        return found

    @staticmethod
    def _keys_to_fetch(Contacts: object) -> list[object]:
        return [
            Contacts.CNContactIdentifierKey,
            Contacts.CNContactGivenNameKey,
            Contacts.CNContactFamilyNameKey,
            Contacts.CNContactNicknameKey,
            Contacts.CNContactOrganizationNameKey,
            Contacts.CNContactPhoneNumbersKey,
            Contacts.CNContactEmailAddressesKey,
            Contacts.CNContactPostalAddressesKey,
            Contacts.CNContactBirthdayKey,
            Contacts.CNContactRelationsKey,
        ]

    @staticmethod
    def _card_from_cn(contact: object, Contacts: object) -> ContactCard:
        given = str(contact.givenName() or "").strip()
        family = str(contact.familyName() or "").strip()
        display = " ".join(p for p in (given, family) if p).strip() or str(
            contact.nickname() or contact.organizationName() or "Contact"
        )
        phones: list[str] = []
        for labeled in contact.phoneNumbers() or []:
            value = str(labeled.value().stringValue() or "").strip()
            if value:
                phones.append(value)
        emails: list[str] = []
        for labeled in contact.emailAddresses() or []:
            value = str(labeled.value() or "").strip()
            if value:
                emails.append(value)
        addresses: list[str] = []
        for labeled in contact.postalAddresses() or []:
            addr = labeled.value()
            parts = [
                str(addr.street() or "").strip(),
                str(addr.city() or "").strip(),
                str(addr.state() or "").strip(),
                str(addr.postalCode() or "").strip(),
            ]
            line = ", ".join(p for p in parts if p)
            if line:
                addresses.append(line)
        birthday: str | None = None
        comp = contact.birthday()
        if comp is not None:
            month = int(comp.month())
            day = int(comp.day())
            if month and day:
                birthday = f"{month:02d}-{day:02d}"
        relations: list[tuple[str, str]] = []
        for labeled in contact.relations() or []:
            label = str(labeled.label() or "").strip()
            name = str(labeled.value().name() or "").strip()
            if name:
                relations.append((label, name))
        return ContactCard(
            contact_id=str(contact.identifier() or display),
            display_name=display,
            nickname=(str(contact.nickname() or "").strip() or None),
            company=(str(contact.organizationName() or "").strip() or None),
            relations=tuple(relations),
            phones=tuple(phones),
            emails=tuple(emails),
            birthday=birthday,
            addresses=tuple(addresses),
        )


_TEST_BACKEND: ContactsReadBackend | None = None


def set_contacts_backend_for_tests(backend: ContactsReadBackend | None) -> None:
    global _TEST_BACKEND
    _TEST_BACKEND = backend


def reset_contacts_backend_for_tests() -> None:
    set_contacts_backend_for_tests(None)


def find_contacts(query: str) -> ContactLookupResult:
    backend: ContactsReadBackend = _TEST_BACKEND or CNContactStoreBackend()
    return backend.find_contacts(query)


def format_contact_field_lines(card: ContactCard, fields: tuple[ContactField, ...]) -> list[str]:
    lines: list[str] = []
    for field in fields:
        if field == "phone":
            if card.phones:
                lines.append("phone: " + ", ".join(card.phones))
            else:
                lines.append("phone: (not in Contacts)")
        elif field == "email":
            if card.emails:
                lines.append("email: " + ", ".join(card.emails))
            else:
                lines.append("email: (not in Contacts)")
        elif field == "birthday":
            if card.birthday:
                lines.append(f"birthday: {card.birthday}")
            else:
                lines.append("birthday: (not in Contacts)")
        elif field == "address":
            if card.addresses:
                lines.append("address: " + "; ".join(card.addresses))
            else:
                lines.append("address: (not in Contacts)")
    return lines


def format_contact_lookup_reply(
    result: ContactLookupResult,
    fields: tuple[ContactField, ...],
) -> str:
    if result.permission == "denied":
        return result.detail or MSG_DENIED
    if result.permission == "unavailable":
        return result.detail or "I can't read Contacts on this machine."
    if not result.matches:
        return MSG_NO_MATCH
    if len(result.matches) > 1:
        lines = [MSG_AMBIGUOUS, "Matches:"]
        for card in result.matches:
            bits = [card.display_name]
            if card.company:
                bits.append(f"({card.company})")
            lines.append("- " + " ".join(bits))
        return "\n".join(lines)
    card = result.matches[0]
    head = card.display_name
    body = format_contact_field_lines(card, fields)
    return head + ":\n" + "\n".join(body)


def run_find_contact(query: str, fields: tuple[ContactField, ...]) -> str:
    start = time.monotonic()
    result = find_contacts(query)
    count = len(result.matches)
    if result.permission == "denied":
        status = "denied"
    elif result.permission == "unavailable":
        status = "unavailable"
    elif count == 0:
        status = "no_match"
    elif count > 1:
        status = "ambiguous"
    else:
        status = "ok"
    duration_ms = (time.monotonic() - start) * 1000.0
    logger.info(
        "find_contact tool=%s duration_ms=%.1f result_count=%d status=%s",
        FIND_CONTACT_TOOL_NAME,
        duration_ms,
        count,
        status,
    )
    return format_contact_lookup_reply(result, fields)


def module_exposes_no_write_paths() -> bool:
    """True when this package never references Contacts mutation APIs."""
    from pathlib import Path

    text = Path(__file__).read_text(encoding="utf-8").split(
        "def module_exposes_no_write_paths", 1
    )[0]
    return not any(
        fragment in text
        for fragment in ("CNSaveRequest", "executeSaveRequest", "CNMutableContact")
    )