"""Read-only Contacts search (CNContactStore via PyObjC MIT). Lazy imports on darwin only."""

from __future__ import annotations

import logging
import re
import sys
import time
from dataclasses import dataclass
from typing import Literal, Protocol

from hearth_nb import connection_scopes
from hearth_nb.documents.sanitize import sanitize_document_text

logger = logging.getLogger(__name__)

HEARTH_NB_CONTACTS_ENABLED_ENV = "HEARTH_NB_CONTACTS_ENABLED"
FIND_CONTACT_TOOL_NAME = "find_contact"
CONTACT_FIELDS = frozenset({"phone", "email", "birthday", "address"})
ContactField = Literal["phone", "email", "birthday", "address"]
PermissionState = Literal["granted", "denied", "not_determined", "unavailable"]

MSG_CONNECT = "Connect Contacts in Connections, then ask again."
MSG_DENIED = (
    "Contacts access isn't granted yet. Open System Settings → Privacy & Security → "
    "Contacts and allow Hearth, then ask again."
)


def _contacts_denied_copy() -> str:
    from hearth_nb.permission_check.messages import tool_denied_message

    return tool_denied_message("contacts", legacy=MSG_DENIED)
MSG_NO_MATCH = "I didn't find anyone in Contacts matching that."
MSG_AMBIGUOUS = (
    "I found more than one match in Contacts. Tell me which person you mean "
    "(full name or company)."
)

CONTACT_LOOKUP_TOOL_NAMES = frozenset({FIND_CONTACT_TOOL_NAME})

_POSSESSIVE = r"(?:['\u2019]s)"
_PHONE_KIND = r"(?:phone|cell|mobile|telephone)\s+"
_PHONE_WITH_KIND_PHRASE = re.compile(
    rf"(?:what(?:'s|s| is)\s+)?"
    rf"(?P<name>[\w][\w\s.'-]{{0,80}}?){_POSSESSIVE}\s+{_PHONE_KIND}number\b",
    re.IGNORECASE,
)
_PHONE_BARE_NUMBER_PHRASE = re.compile(
    rf"(?:what(?:'s|s| is)\s+)?"
    rf"(?P<name>[\w][\w\s.'-]{{0,80}}?){_POSSESSIVE}\s+number(?:\s*\?|\s+for\b|\s*$)",
    re.IGNORECASE,
)
_ORDINAL_AFTER_NUMBER = re.compile(
    r"\bnumber\s+(?:one|two|three|four|five|six|seven|eight|nine|ten|\d+)\b",
    re.IGNORECASE,
)
_BIRTHDAY_PHRASE = re.compile(
    rf"when\s+is\s+(?P<name>[\w][\w\s.'-]{{0,80}}?){_POSSESSIVE}\s+birthday\b",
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
_CONTACT_NAME = r"[\w][\w\s.'-]{0,80}?"
_GENERIC_CONTACT_PATTERNS = (
    re.compile(
        rf"(?P<name>{_CONTACT_NAME}){_POSSESSIVE}\s+"
        rf"(?:phone|cell|mobile|telephone|birthday|email|e-mail|address)\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:phone|cell|mobile|telephone|number|birthday|email|e-mail|address)\s+for\s+"
        rf"(?P<name>{_CONTACT_NAME})",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bcontact\s+(?:card|info|details)\s+for\s+(?P<name>{_CONTACT_NAME})",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\blook\s+up\s+(?P<name>{_CONTACT_NAME})\s+in\s+(?:my\s+)?contacts\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bsearch\s+(?:my\s+)?contacts\s+for\s+(?P<name>{_CONTACT_NAME})",
        re.IGNORECASE,
    ),
)
_CONTACT_QUERY_BLOCKLIST = frozenset(
    {
        "a",
        "an",
        "the",
        "us",
        "u.s",
        "u.s.",
        "any",
        "this",
        "that",
        "my",
        "your",
        "his",
        "her",
        "their",
        "our",
        "its",
        "some",
        "each",
        "every",
        "no",
        "another",
        "which",
        "what",
        "how",
        "many",
        "much",
        "number",
        "phone",
    }
)


def nb_contacts_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_CONTACTS_ENABLED_ENV)


def read_me_relations():
    """Read only the Me card's relationships. Callers must check authorization first."""
    if not connection_scopes.has_saved_connection("contacts"):
        connection_scopes.denied(MSG_CONNECT)
        return None
    import Contacts

    store = Contacts.CNContactStore.alloc().init()
    me, error = store.unifiedMeContactWithKeysToFetch_error_([Contacts.CNContactRelationsKey], None)
    if error is not None:
        return None
    return me.contactRelations() if me is not None else ()


def normalize_contact_query(text: str) -> str:
    return " ".join(text.strip().split())


def _contact_name_from_match(match: re.Match[str]) -> str | None:
    raw = match.groupdict().get("name") or match.group(1)
    query = normalize_contact_query(raw)
    if not query:
        return None
    tokens = [t.strip(".'-") for t in query.casefold().split()]
    if not tokens or all(t in _CONTACT_QUERY_BLOCKLIST for t in tokens):
        return None
    if tokens[0] in _CONTACT_QUERY_BLOCKLIST and len(tokens) == 1:
        return None
    return query


def _match_phone_lookup_phrase(stripped: str) -> re.Match[str] | None:
    if _ORDINAL_AFTER_NUMBER.search(stripped):
        return None
    for pattern in (_PHONE_WITH_KIND_PHRASE, _PHONE_BARE_NUMBER_PHRASE):
        match = pattern.search(stripped)
        if match:
            return match
    return None


def parse_contact_lookup_request(text: str) -> tuple[str, tuple[ContactField, ...]] | None:
    """Map common phrasings to query + fields (fixed path for routing/tests)."""
    stripped = text.strip()
    if not stripped:
        return None
    phone_match = _match_phone_lookup_phrase(stripped)
    if phone_match is not None:
        query = _contact_name_from_match(phone_match)
        if query:
            return query, ("phone",)
    for pattern, fields in (
        (_BIRTHDAY_PHRASE, ("birthday",)),
        (_ADDRESS_PHRASE, ("address",)),
        (_EMAIL_PHRASE, ("email",)),
    ):
        match = pattern.search(stripped)
        if match:
            query = _contact_name_from_match(match)
            if query:
                return query, fields
    return None


def user_message_requests_contact_lookup(text: str) -> bool:
    if not nb_contacts_enabled():
        return False
    if parse_contact_lookup_request(text) is not None:
        return True
    return any(pattern.search(text) for pattern in _GENERIC_CONTACT_PATTERNS)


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

    def list_contacts(self) -> ContactLookupResult: ...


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
            return ContactLookupResult((), "denied", _contacts_denied_copy())
        if self.permission == "unavailable":
            return ContactLookupResult((), "unavailable", "Contacts read requires macOS.")
        matches = tuple(c for c in self._contacts if _card_matches_query(c, query))
        return ContactLookupResult(matches, "granted")

    def list_contacts(self) -> ContactLookupResult:
        return self.find_contacts("")  # every name contains the empty string


class CNContactStoreBackend:
    """Darwin + PyObjC only; imported inside methods."""

    def find_contacts(self, query: str) -> ContactLookupResult:
        if not connection_scopes.has_saved_connection("contacts"):
            return ContactLookupResult((), "denied", connection_scopes.denied(MSG_CONNECT))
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
            if int(status) not in {3, 4}:
                return ContactLookupResult((), "denied", _contacts_denied_copy())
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

    def list_contacts(self) -> ContactLookupResult:
        if not connection_scopes.has_saved_connection("contacts"):
            return ContactLookupResult((), "denied", connection_scopes.denied(MSG_CONNECT))
        if sys.platform != "darwin":
            return ContactLookupResult((), "unavailable", "Contacts read requires macOS.")
        try:
            import Contacts  # type: ignore[import-not-found]

            store = Contacts.CNContactStore.alloc().init()
            if int(Contacts.CNContactStore.authorizationStatusForEntityType_(Contacts.CNEntityTypeContacts)) not in {3, 4}:
                return ContactLookupResult((), "denied", _contacts_denied_copy())
            return ContactLookupResult(tuple(self._scan_contacts(store, Contacts, self._keys_to_fetch(Contacts), "")), "granted")
        except Exception as exc:
            logger.warning("list_contacts status=%s", type(exc).__name__)
            return ContactLookupResult((), "unavailable", "I couldn't read Contacts just now.")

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


def list_contacts() -> ContactLookupResult:
    """Every card, for lookups by city or email address and for telling people with the same first name apart."""
    backend: ContactsReadBackend = _TEST_BACKEND or CNContactStoreBackend()
    return backend.list_contacts()


def _sanitize_contact_field(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = sanitize_document_text(text)
    return cleaned or None


def _sanitize_contact_card(card: ContactCard) -> ContactCard:
    phones = tuple(
        part for raw in card.phones if (part := _sanitize_contact_field(raw))
    )
    emails = tuple(
        part for raw in card.emails if (part := _sanitize_contact_field(raw))
    )
    addresses = tuple(
        part for raw in card.addresses if (part := _sanitize_contact_field(raw))
    )
    rel_out: list[tuple[str, str]] = []
    for label, name in card.relations:
        cleaned_name = _sanitize_contact_field(name)
        if not cleaned_name:
            continue
        cleaned_label = _sanitize_contact_field(label) or label.strip() or ""
        rel_out.append((cleaned_label, cleaned_name))
    display = _sanitize_contact_field(card.display_name) or "[contact]"
    return ContactCard(
        contact_id=card.contact_id,
        display_name=display,
        nickname=_sanitize_contact_field(card.nickname),
        company=_sanitize_contact_field(card.company),
        relations=tuple(rel_out),
        phones=phones,
        emails=emails,
        birthday=_sanitize_contact_field(card.birthday),
        addresses=addresses,
    )


def format_contact_field_lines(card: ContactCard, fields: tuple[ContactField, ...]) -> list[str]:
    safe = _sanitize_contact_card(card)
    lines: list[str] = []
    for field in fields:
        if field == "phone":
            if safe.phones:
                lines.append("phone: " + ", ".join(safe.phones))
            else:
                lines.append("phone: (not in Contacts)")
        elif field == "email":
            if safe.emails:
                lines.append("email: " + ", ".join(safe.emails))
            else:
                lines.append("email: (not in Contacts)")
        elif field == "birthday":
            if safe.birthday:
                lines.append(f"birthday: {safe.birthday}")
            else:
                lines.append("birthday: (not in Contacts)")
        elif field == "address":
            if safe.addresses:
                lines.append("address: " + "; ".join(safe.addresses))
            else:
                lines.append("address: (not in Contacts)")
    return lines


def format_contact_lookup_reply(
    result: ContactLookupResult,
    fields: tuple[ContactField, ...],
) -> str:
    if result.permission == "denied":
        return result.detail or _contacts_denied_copy()
    if result.permission == "unavailable":
        return result.detail or "I can't read Contacts on this machine."
    if not result.matches:
        return MSG_NO_MATCH
    if len(result.matches) > 1:
        lines = [MSG_AMBIGUOUS, "Matches:"]
        for card in result.matches:
            safe = _sanitize_contact_card(card)
            bits = [safe.display_name]
            if safe.company:
                bits.append(f"({safe.company})")
            lines.append("- " + " ".join(bits))
        return "\n".join(lines)
    card = _sanitize_contact_card(result.matches[0])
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


def wrap_contact_lookup_tool_body(body: str) -> str:
    """Fence Contacts-derived tool text as untrusted (macOS address-book fields)."""
    from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

    text = (body or "").strip()
    if not text:
        return body
    if text.startswith("TOOL_ERROR:"):
        return body
    if text in {MSG_DENIED, MSG_NO_MATCH}:
        return body
    if text.startswith("Contacts lookup is disabled"):
        return body
    if "System Settings" in text and "Contacts" in text:
        return body
    lowered = text.casefold()
    if "contacts read requires macos" in lowered or "contacts bindings missing" in lowered:
        return body
    if text.startswith(("I couldn't read Contacts", "I can't read Contacts")):
        return body
    return adopt_research_page_for_tool("macos-contacts", text)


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
