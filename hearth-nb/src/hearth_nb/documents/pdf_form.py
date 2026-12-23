"""Local PDF form filling from saved details (HEA-236, library slice).

Code decides every value; the model never writes into the PDF. A filled *copy* is saved,
the original is never modified, nothing is submitted or signed, and sensitive identifiers
(SSN, passport, tax id, ...) are only filled from values the person gave for that form,
never from saved details. Library: ``pypdf`` (BSD-3, already pinned).
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import BooleanObject, NameObject

MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_FIELDS = 200
MAX_VALUE_CHARS = 200

# Detail key aliases: a saved key matches a field when both normalize into the same group.
_ALIAS_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"name", "fullname", "legalname", "yourname", "applicantname"}),
    frozenset({"firstname", "givenname", "forename"}),
    frozenset({"lastname", "surname", "familyname"}),
    frozenset({"address", "streetaddress", "address1", "street", "homeaddress", "mailingaddress"}),
    frozenset({"city", "town"}),
    frozenset({"state", "province"}),
    frozenset({"zip", "zipcode", "postalcode", "postcode"}),
    frozenset({"phone", "phonenumber", "telephone", "mobile", "cell", "cellphone"}),
    frozenset({"email", "emailaddress"}),
    frozenset({"dateofbirth", "dob", "birthdate", "birthday"}),
)
_SENSITIVE_TOKENS = (
    "ssn", "socialsecurity", "passport", "taxid", "tin", "driverlicense", "driverslicense",
    "licensenumber", "accountnumber", "cardnumber", "routing", "creditcard",
)
_UNFILLABLE_TYPES = {"/Sig", "/Btn"}  # signatures and buttons/checkboxes are the person's call


class PdfFormError(Exception):
    """The PDF cannot be used as a form; the message is safe to show the person."""


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).casefold()
    return re.sub(r"[^a-z0-9]", "", text)


@dataclass(frozen=True)
class FormField:
    name: str
    kind: str  # "text", "choice", "signature", "button"
    value: str
    read_only: bool
    sensitive: bool


@dataclass(frozen=True)
class Fill:
    field: FormField
    value: str
    source: str  # saved-detail key, or "given for this form"


@dataclass
class FillPlan:
    filled: list[Fill] = field(default_factory=list)
    skipped: list[tuple[FormField, str]] = field(default_factory=list)


def _kind(raw: object) -> str:
    return {"/Tx": "text", "/Ch": "choice", "/Sig": "signature", "/Btn": "button"}.get(str(raw), "other")


def _read(path: Path) -> PdfReader:
    try:
        if path.stat().st_size > MAX_PDF_BYTES:
            raise PdfFormError("That PDF is too large to fill (10 MB limit).")
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            raise PdfFormError("That PDF is encrypted, so I can't fill it.")
        return reader
    except PdfFormError:
        raise
    except Exception as exc:  # pypdf raises many types for damaged files
        raise PdfFormError("I couldn't read that PDF.") from exc


def read_form_fields(path: Path) -> list[FormField]:
    """Fillable fields of ``path`` in document order; empty when it is not a form."""
    reader = _read(path)
    try:
        raw = reader.get_fields() or {}
    except Exception as exc:
        raise PdfFormError("I couldn't read that PDF's form fields.") from exc
    if len(raw) > MAX_FIELDS:
        raise PdfFormError(f"That form has more than {MAX_FIELDS} fields, which is too many to fill.")
    fields: list[FormField] = []
    for name, data in raw.items():
        key = _norm(str(name))
        flags = int(data.get("/Ff", 0) or 0)
        fields.append(
            FormField(
                name=str(name),
                kind=_kind(data.get("/FT", "")),
                value="" if data.get("/V") is None else str(data.get("/V")),
                read_only=bool(flags & 1),
                sensitive=any(token in key for token in _SENSITIVE_TOKENS),
            )
        )
    return fields


def _clean(value: str) -> str:
    value = "".join(ch for ch in value if ch == " " or unicodedata.category(ch)[0] != "C")
    return value.strip()[:MAX_VALUE_CHARS]


def _detail_for(name: str, details: Mapping[str, str]) -> tuple[str, str] | None:
    wanted = _norm(name)
    for key, value in details.items():
        if _norm(key) == wanted and _clean(value):
            return key, _clean(value)
    for group in _ALIAS_GROUPS:
        if wanted in group:
            for key, value in details.items():
                if _norm(key) in group and _clean(value):
                    return key, _clean(value)
    return None


def plan_fill(
    fields: list[FormField],
    details: Mapping[str, str],
    *,
    given_for_this_form: Mapping[str, str] | None = None,
) -> FillPlan:
    """Decide values field by field. Saved details never fill sensitive fields."""
    given = {_norm(k): _clean(v) for k, v in (given_for_this_form or {}).items()}
    plan = FillPlan()
    for item in fields:
        if item.read_only:
            plan.skipped.append((item, "read-only"))
        elif item.kind in ("signature", "button") or item.kind == "other":
            plan.skipped.append((item, "left for you (signature, checkbox or button)"))
        elif item.value.strip():
            plan.skipped.append((item, "already has a value"))
        elif item.sensitive:
            value = given.get(_norm(item.name), "")
            if value:
                plan.filled.append(Fill(item, value, "given for this form"))
            else:
                plan.skipped.append((item, "sensitive: tell me the value for this form"))
        else:
            match = _detail_for(item.name, details)
            if match is None:
                plan.skipped.append((item, "no saved detail for this"))
            else:
                plan.filled.append(Fill(item, match[1], match[0]))
    return plan


def fill_pdf_copy(source: Path, dest: Path, plan: FillPlan) -> None:
    """Write a filled copy to ``dest`` (must not exist). The source is never modified."""
    if source.resolve() == dest.resolve():
        raise PdfFormError("The filled copy must be a new file.")
    reader = _read(source)
    writer = PdfWriter(clone_from=reader)
    values = {fill.field.name: fill.value for fill in plan.filled}
    for page in writer.pages:
        writer.update_page_form_field_values(page, values, auto_regenerate=False)
    writer.set_need_appearances_writer(True)
    # A form must never act on its own: drop open actions, additional actions and scripts.
    root = writer._root_object
    for key in ("/OpenAction", "/AA"):
        root.pop(NameObject(key), None)
    names = root.get("/Names")
    if names is not None and "/JavaScript" in names.get_object():
        del names.get_object()["/JavaScript"]
    acro = root.get("/AcroForm")
    if acro is not None:
        acro.get_object()[NameObject("/NeedAppearances")] = BooleanObject(True)
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        writer.write(handle)


def mask(value: str) -> str:
    """Show only the last four characters of a sensitive value."""
    return "•" * max(len(value) - 4, 0) + value[-4:]


def summarize(plan: FillPlan) -> str:
    """Review text listing every filled field; sensitive values are masked."""
    lines = []
    for fill in plan.filled:
        shown = mask(fill.value) if fill.field.sensitive else fill.value
        lines.append(f"- {fill.field.name}: {shown} (from {fill.source})")
    if not lines:
        lines.append("- (no fields could be filled)")
    out = ["Filled fields:", *lines]
    if plan.skipped:
        out.append("Not filled:")
        out.extend(f"- {item.name}: {reason}" for item, reason in plan.skipped)
    out.append("This is a filled copy for you to review. I haven't signed or submitted anything.")
    return "\n".join(out)
