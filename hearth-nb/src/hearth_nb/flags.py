"""Central registry for hearth-nb feature flags (HEA-240).

Every ``HEARTH_NB_*`` feature flag is declared once with its default, owner
ticket, and optional Product approval reference for default-on flags. Env reads
for flags happen only in this module.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from typing import Final

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


class FlagKind(Enum):
    """How an env string maps to a boolean (must match legacy parsers)."""

    OPT_IN_STRICT = "opt_in_strict"
    OPT_OUT_UNSET = "opt_out_unset"
    OPT_IN_EMPTY_STRIP = "opt_in_empty_strip"
    OPT_IN_NOT_OFF = "opt_in_not_off"
    FETCH_RELEVANCE = "fetch_relevance"
    FILE_SEARCH = "file_search"
    WHY = "why"
    OPT_OUT_NEGATION = "opt_out_negation"


@dataclass(frozen=True)
class FlagSpec:
    name: str
    kind: FlagKind
    default: bool
    owner: str
    default_on_approval: str | None = None
    description: str = ""


def _raw_env(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    stripped = str(raw).strip()
    return stripped if stripped else None


def _evaluate_kind(kind: FlagKind, name: str, *, default: bool) -> bool:
    raw = _raw_env(name)
    if kind is FlagKind.OPT_IN_STRICT:
        if raw is None:
            return default
        return raw.lower() in _TRUTHY

    if kind is FlagKind.OPT_OUT_UNSET:
        unset = os.environ.get(name)
        if unset is None or not str(unset).strip():
            return True
        val = str(unset).strip().lower()
        if val in _FALSY:
            return False
        return val in _TRUTHY

    if kind is FlagKind.OPT_IN_EMPTY_STRIP:
        val = (os.environ.get(name) or "").strip().lower()
        return val in _TRUTHY

    if kind is FlagKind.OPT_IN_NOT_OFF:
        if raw is None:
            return default
        return raw.lower() not in _FALSY

    if kind is FlagKind.FETCH_RELEVANCE:
        if raw is None:
            return False
        val = raw.lower()
        if val in _FALSY:
            return False
        return val in _TRUTHY

    if kind is FlagKind.FILE_SEARCH:
        val = (os.environ.get(name) or "").strip().lower()
        if not val:
            return False
        return val not in _FALSY

    if kind is FlagKind.WHY:
        unset = os.environ.get(name)
        return bool(unset and str(unset).strip().lower() in _TRUTHY)

    if kind is FlagKind.OPT_OUT_NEGATION:
        unset = os.environ.get(name)
        if unset is None or not str(unset).strip():
            return True
        return str(unset).strip().lower() not in _FALSY

    raise ValueError(f"unknown FlagKind: {kind}")


_FLAG_SPECS: tuple[FlagSpec, ...] = (
    FlagSpec("HEARTH_FILE_COMPARE", FlagKind.OPT_IN_STRICT, False, "HEA-532"),
    FlagSpec("HEARTH_NB_APPLE_NOTES_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-112"),
    FlagSpec("HEARTH_NB_APPLE_NOTES_WRITE_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-415"),
    FlagSpec("HEARTH_NB_BACKUP_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-105"),
    FlagSpec("HEARTH_NB_BILLS_LEDGER_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-542"),
    FlagSpec("HEARTH_NB_BRIEFING_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-61"),
    FlagSpec(
        "HEARTH_NB_BROWSER_ACTIONS_ENABLED",
        FlagKind.OPT_OUT_UNSET,
        True,
        "HEA-289",
        default_on_approval="HEA-416 (Architecture review delegated by David Sotir, Dec 27, 2026)",
    ),
    FlagSpec(
        "HEARTH_NB_BROWSER_ENABLED",
        FlagKind.OPT_OUT_UNSET,
        True,
        "HEA-227",
        default_on_approval="HEA-416 (Architecture review delegated by David Sotir, Dec 27, 2026)",
    ),
    FlagSpec("HEARTH_NB_BROWSER_CLICK_BY_NAME_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-658"),
    FlagSpec("HEARTH_NB_BROWSER_CONFIRM_HANDOFF_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-420"),
    FlagSpec("HEARTH_NB_BROWSER_FORM_CONTROLS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-426"),
    FlagSpec("HEARTH_NB_BROWSER_TRY_NAMED_PAGE_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-655"),
    FlagSpec(
        "HEARTH_NB_BROWSER_QWEN_ENTRY_ENABLED",
        FlagKind.OPT_OUT_UNSET,
        True,
        "HEA-524",
        default_on_approval="HEA-416 (Architecture review delegated by David Sotir, Dec 27, 2026)",
    ),
    FlagSpec("HEARTH_NB_BROWSER_SAME_ORIGIN_DATA_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-622"),
    FlagSpec("HEARTH_NB_BROWSER_SIGNED_IN_PROFILE_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-292"),
    FlagSpec("HEARTH_NB_BROWSER_SITE_LINKS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-576"),
    FlagSpec("HEARTH_NB_BROWSER_RESUME_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-423"),
    FlagSpec("HEARTH_NB_BROWSER_TAKEOVER_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-424"),
    FlagSpec("HEARTH_NB_CALENDAR_FREE_SLOT_BOOKING_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-459"),
    FlagSpec("HEARTH_NB_CALENDAR_FREE_TIME_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-434"),
    FlagSpec("HEARTH_NB_CALENDAR_READ_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-91"),
    FlagSpec("HEARTH_NB_CALENDAR_WHOLE_READ_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-807"),
    FlagSpec("HEARTH_NB_CALENDAR_WRITE_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-97"),
    FlagSpec(
        "HEARTH_NB_CONNECTION_SCOPES",
        FlagKind.OPT_IN_STRICT,
        True,
        "HEA-508",
        default_on_approval="HEA-714",
    ),
    FlagSpec("HEARTH_NB_CLIPBOARD_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-538"),
    FlagSpec(
        "HEARTH_NB_CONTACT_MESSAGE_DRAFT_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-444",
    ),
    FlagSpec("HEARTH_NB_CONTACTS_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-92"),
    FlagSpec("HEARTH_NB_DATA_EXPORT_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-543"),
    FlagSpec("HEARTH_NB_DAY_ONE_IDEAS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-500"),
    FlagSpec("HEARTH_NB_DECISION_MATRIX_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-547"),
    FlagSpec("HEARTH_NB_DIRECTIONS_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-93"),
    FlagSpec("HEARTH_NB_IDLE_BACKGROUND_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-501"),
    FlagSpec("HEARTH_NB_IMPORTANT_DATES_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-234"),
    FlagSpec("HEARTH_NB_KEYCHAIN_DATA_PROTECTION", FlagKind.OPT_IN_STRICT, False, "HEA-353"),
    FlagSpec(
        "HEARTH_NB_DENIED_REPLY_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-162",
    ),
    FlagSpec(
        "HEARTH_NB_DOC_FOLLOWUP_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-170",
    ),
    FlagSpec(
        "HEARTH_NB_DOC_GROUNDING_EMPTY_CLAIMS_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-252",
    ),
    FlagSpec(
        "HEARTH_NB_DOCUMENT_QA_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-125",
    ),
    FlagSpec(
        "HEARTH_NB_EGRESS_ENFORCE_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-176",
    ),
    FlagSpec(
        "HEARTH_NB_OUTBOUND_REQUEST_LOG_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-725",
        description="Record page-fetch request metadata in the configured local egress log.",
    ),
    FlagSpec(
        "HEARTH_NB_EVERYDAY_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-144",
    ),
    FlagSpec(
        "HEARTH_NB_FETCH_RELEVANCE_ENABLED",
        FlagKind.FETCH_RELEVANCE,
        False,
        "HEA-178",
    ),
    FlagSpec("HEARTH_NB_FILE_READ", FlagKind.OPT_IN_STRICT, False, "HEA-52"),
    FlagSpec(
        "HEARTH_NB_FILE_SEARCH_ENABLED",
        FlagKind.FILE_SEARCH,
        False,
        "HEA-83",
    ),
    FlagSpec(
        "HEARTH_NB_ORGANIZE_FILES_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-91",
    ),
    FlagSpec(
        "HEARTH_NB_GATED_SEND_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-224",
    ),
    FlagSpec("HEARTH_NB_GOALS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-54"),
    FlagSpec(
        "HEARTH_NB_HISTORY_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-48",
    ),
    FlagSpec("HEARTH_NB_LIST_DEADLINES_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-439"),
    FlagSpec(
        "HEARTH_NB_LISTS_ENABLED",
        FlagKind.OPT_OUT_UNSET,
        True,
        "HEA-220",
        default_on_approval="PR #239 (Product: David Sotir)",
    ),
    FlagSpec(
        "HEARTH_NB_MAIL_DRAFT_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-99",
    ),
    FlagSpec(
        "HEARTH_NB_MAIL_READ_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-58",
    ),
    FlagSpec("HEARTH_NB_MAKE_SPREADSHEET_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-113"),
    FlagSpec("HEARTH_NB_PDF_FORMS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-236"),
    FlagSpec(
        "HEARTH_NB_MONEY_ADMIN_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-232",
    ),
    FlagSpec("HEARTH_NB_MEAL_PLANNING_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-235"),
    FlagSpec(
        "HEARTH_NB_MEETING_PREP_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-233",
    ),
    FlagSpec("HEARTH_NB_MEETING_NOTES_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-534"),
    FlagSpec("HEARTH_NB_SAVED_ARTICLES_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-535"),
    FlagSpec("HEARTH_NB_MEETING_CHOICE_DELIVERY_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-475"),
    FlagSpec("HEARTH_NB_MEMORY_BOOTSTRAP_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-498"),
    FlagSpec("HEARTH_NB_KNOWLEDGE_CRAWL_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-502"),
    FlagSpec(
        "HEARTH_NB_GOOGLE_CONNECT_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-258",
    ),
    FlagSpec(
        "HEARTH_NB_MODEL_BAKEOFF_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-46",
    ),
    FlagSpec(
        "HEARTH_NB_BAKEOFF_EXTENDED_CANDIDATES_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-46",
    ),
    FlagSpec("HEARTH_NB_MAC_MEMORY_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-748"),
    FlagSpec(
        "HEARTH_NB_MEMORY_LEARN_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-430",
    ),
    FlagSpec(
        "HEARTH_NB_AUTOMATIC_MEMORY_SAVE_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-749",
    ),
    FlagSpec(
        "HEARTH_NB_MESSAGE_BATCHING_ENABLED",
        FlagKind.OPT_OUT_UNSET,
        True,
        "HEA-55",
        default_on_approval="PR #239 (Product: David Sotir)",
    ),
    FlagSpec(
        "HEARTH_NB_NOTES_ENABLED",
        FlagKind.OPT_IN_NOT_OFF,
        False,
        "HEA-149",
    ),
    FlagSpec(
        "HEARTH_NB_OS_EGRESS_ENFORCE",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-176",
    ),
    FlagSpec(
        "HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-176",
    ),
    FlagSpec("HEARTH_NB_ORDERS_RETURNS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-237"),
    FlagSpec("HEARTH_NB_PACKAGE_TRACKING_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-100"),
    FlagSpec(
        "HEARTH_NB_PERMISSION_CHECK_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-255",
    ),
    FlagSpec(
        "HEARTH_NB_PERSISTED_APPROVALS_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-239",
    ),
    FlagSpec(
        "HEARTH_NB_PHOTOS_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-87",
    ),
    FlagSpec(
        "HEARTH_NB_PHOTO_OCR_PERSIST",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-243",
    ),
    FlagSpec(
        "HEARTH_NB_PREFERENCE_TURN_ENABLED",
        FlagKind.OPT_OUT_UNSET,
        True,
        "HEA-173",
        default_on_approval="HEA-203",
    ),
    FlagSpec("HEARTH_NB_CURRENT_QUESTION_SEARCH_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-660"),
    FlagSpec("HEARTH_NB_SEMANTIC_PREFERENCE_ROUTING_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-482"),
    FlagSpec(
        "HEARTH_NB_PROGRESS_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-54",
    ),
    FlagSpec(
        "HEARTH_NB_REMINDER_PREFERENCE_RESOLUTION_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-483",
    ),
    FlagSpec(
        "HEARTH_NB_REMINDERS_ENABLED",
        FlagKind.OPT_IN_NOT_OFF,
        False,
        "HEA-60",
    ),
    FlagSpec(
        "HEARTH_NB_APPLE_REMINDERS_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-256",
    ),
    FlagSpec(
        "HEARTH_NB_CONFIRM_BUTTONS_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-103",
    ),
    FlagSpec(
        "HEARTH_NB_RESEARCH_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-98",
    ),
    FlagSpec(
        "HEARTH_NB_REWRITE_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-171",
    ),
    FlagSpec("HEARTH_NB_QUIET_HOURS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-493"),
    FlagSpec("HEARTH_NB_ROUTINE_MANAGER_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-495"),
    FlagSpec("HEARTH_NB_ROUTINES_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-56"),
    FlagSpec("HEARTH_NB_SCHEDULED_TASKS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-336"),
    FlagSpec(
        "HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-610",
    ),
    FlagSpec("HEARTH_NB_SCHEDULED_PAGE_WATCH_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-414"),
    FlagSpec("HEARTH_NB_TELEGRAM_PAIRING", FlagKind.OPT_IN_STRICT, False, "HEA-511"),
    FlagSpec("HEARTH_NB_MAC_CHECKS_ENABLED", FlagKind.OPT_IN_STRICT, True, "HEA-509",
             default_on_approval="HEA-775"),
    FlagSpec("HEARTH_NB_EVENT_TRIGGERS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-492"),
    FlagSpec("HEARTH_NB_PAGE_SAVE_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-428"),
    FlagSpec("HEARTH_NB_IMAGE_TOOLKIT_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-545"),
    FlagSpec("HEARTH_NB_PDF_TOOLKIT_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-533"),
    FlagSpec("HEARTH_NB_SHEET_ANALYSIS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-531"),
    FlagSpec("HEARTH_NB_STARTER_ROUTINES_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-499"),
    FlagSpec("HEARTH_NB_NEWSLETTER_DIGEST_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-536"),
    FlagSpec("HEARTH_NB_NUDGES_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-497"),
    FlagSpec("HEARTH_NB_OPPORTUNITIES_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-503"),
    FlagSpec("HEARTH_NB_ROUTINE_OFFERS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-496"),
    FlagSpec("HEARTH_NB_EXPLICIT_WEB_SEARCH_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-515"),
    FlagSpec(
        "HEARTH_NB_WEB_TURN_HINT_ENABLED",
        FlagKind.OPT_OUT_UNSET,
        True,
        "HEA-517",
        default_on_approval="PR #725 (Product: David Sotir)",
    ),
    FlagSpec("HEARTH_NB_SEARCH_READS_PAGE_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-191"),
    FlagSpec(
        "HEARTH_NB_SEND_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-53",
    ),
    FlagSpec(
        "HEARTH_NB_SHORTCUTS_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-86",
    ),
    FlagSpec(
        "HEARTH_NB_SPENDING_TOTALS_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-257",
    ),
    FlagSpec("HEARTH_NB_SEARCH_MY_FILES", FlagKind.OPT_IN_STRICT, False, "HEA-96"),
    FlagSpec(
        "HEARTH_NB_SHEETS_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-89",
    ),
    FlagSpec(
        "HEARTH_NB_SKILL_TURN_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-169",
    ),
    FlagSpec(
        "HEARTH_NB_SKILLS_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-168",
    ),
    FlagSpec(
        "HEARTH_NB_TAVILY_ENABLED",
        FlagKind.FETCH_RELEVANCE,
        False,
        "HEA-179",
    ),
    FlagSpec(
        "HEARTH_NB_THREAD_HISTORY_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-48",
    ),
    FlagSpec("HEARTH_NB_TRIP_PLANNING_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-229"),
    FlagSpec(
        "HEARTH_NB_UNDO_ENABLED",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-104",
    ),
    FlagSpec(
        "HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-528",
    ),
    FlagSpec("HEARTH_NB_RECEIPT_VAULT_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-540"),
    FlagSpec("HEARTH_NB_RELATIONSHIP_CONTEXT_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-544"),
    FlagSpec("HEARTH_NB_UPKEEP_LOG_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-546"),
    FlagSpec(
        "HEARTH_NB_URL_PREFETCH_ENABLED",
        FlagKind.OPT_OUT_UNSET,
        True,
        "HEA-174",
        default_on_approval="HEA-203",
    ),
    FlagSpec(
        "HEARTH_NB_VOICE_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-57",
    ),
    FlagSpec("HEARTH_NB_TELEGRAM_VOICE_ACTIONS_ENABLED", FlagKind.OPT_IN_STRICT, False, "HEA-530"),
    FlagSpec("HEARTH_NB_PLAIN_WATCH_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-494"),
    FlagSpec("HEARTH_NB_WATCH_PAGE_ENABLED", FlagKind.OPT_IN_EMPTY_STRIP, False, "HEA-88"),
    FlagSpec(
        "HEARTH_NB_WEATHER_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-145",
    ),
    FlagSpec(
        "HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED",
        FlagKind.OPT_OUT_UNSET,
        True,
        "HEA-175",
        default_on_approval="HEA-203",
    ),
    FlagSpec("HEARTH_NB_WHY_ENABLED", FlagKind.WHY, False, "HEA-177"),
    FlagSpec(
        "HEARTH_WEB_RESEARCH_ENABLED",
        FlagKind.OPT_OUT_NEGATION,
        True,
        "HEA-38",
        default_on_approval="Legacy Hearth web research default (daemon parity)",
    ),
    FlagSpec(
        "HEARTH_MCP_ENABLED",
        FlagKind.OPT_IN_STRICT,
        False,
        "HEA-140",
    ),
    FlagSpec(
        "HEARTH_EGRESS_EVAL_MODE",
        FlagKind.OPT_IN_EMPTY_STRIP,
        False,
        "HEA-176",
    ),
)

FLAG_REGISTRY: Final[dict[str, FlagSpec]] = {spec.name: spec for spec in _FLAG_SPECS}


def clear_flag_value_cache() -> None:
    """No-op placeholder; kept for ``reload_settings`` compatibility."""


def is_flag_enabled(name: str) -> bool:
    """Return the effective value for a registered flag."""
    return flag_env_value(name)


def keychain_data_protection_enabled() -> bool:
    return flag_env_value("HEARTH_NB_KEYCHAIN_DATA_PROTECTION")


def goals_enabled() -> bool:
    """Whether HEA-54 goal turns and check-ins are enabled."""
    return flag_env_value("HEARTH_NB_GOALS_ENABLED")


def nb_browser_enabled() -> bool:
    """On by default (HEA-416), but turning web research off also keeps the browser off unless it was turned on by name."""
    name = "HEARTH_NB_BROWSER_ENABLED"
    return flag_env_value(name) and (_raw_env(name) is not None or flag_env_value("HEARTH_WEB_RESEARCH_ENABLED"))


def nb_browser_actions_enabled() -> bool:
    return nb_browser_enabled() and flag_env_value("HEARTH_NB_BROWSER_ACTIONS_ENABLED")


def nb_browser_confirm_handoff_enabled() -> bool:
    return nb_browser_enabled() and flag_env_value("HEARTH_NB_BROWSER_CONFIRM_HANDOFF_ENABLED")


def nb_browser_signed_in_profile_enabled() -> bool:
    return nb_browser_actions_enabled() and flag_env_value("HEARTH_NB_BROWSER_SIGNED_IN_PROFILE_ENABLED")


def nb_browser_form_controls_enabled() -> bool:
    return nb_browser_actions_enabled() and flag_env_value("HEARTH_NB_BROWSER_FORM_CONTROLS_ENABLED")


def nb_browser_click_by_name_enabled() -> bool:
    return nb_browser_actions_enabled() and flag_env_value("HEARTH_NB_BROWSER_CLICK_BY_NAME_ENABLED")


def nb_browser_site_links_enabled() -> bool:
    return nb_browser_actions_enabled() and flag_env_value("HEARTH_NB_BROWSER_SITE_LINKS_ENABLED")


def nb_browser_takeover_enabled() -> bool:
    return nb_browser_resume_enabled() or (
        nb_browser_signed_in_profile_enabled() and flag_env_value("HEARTH_NB_BROWSER_TAKEOVER_ENABLED")
    )


def nb_browser_resume_enabled() -> bool:
    return (
        nb_browser_actions_enabled() and not nb_browser_signed_in_profile_enabled()
        and flag_env_value("HEARTH_NB_BROWSER_RESUME_ENABLED")
    )


def nb_scheduled_browser_plain_refusal_enabled() -> bool:
    return flag_env_value("HEARTH_NB_SCHEDULED_BROWSER_PLAIN_REFUSAL_ENABLED")


def nb_semantic_preference_routing_enabled() -> bool:
    return flag_env_value("HEARTH_NB_SEMANTIC_PREFERENCE_ROUTING_ENABLED")


def flag_env_value(name: str) -> bool:
    """Evaluate a registered flag from the current process environment."""
    spec = FLAG_REGISTRY.get(name)
    if spec is None:
        raise KeyError(f"unknown feature flag: {name}")
    if name not in os.environ:
        return spec.default
    return _evaluate_kind(spec.kind, name, default=spec.default)


def default_on_flags() -> tuple[FlagSpec, ...]:
    """Flags whose registry default is True when unset."""
    return tuple(spec for spec in _FLAG_SPECS if spec.default)
