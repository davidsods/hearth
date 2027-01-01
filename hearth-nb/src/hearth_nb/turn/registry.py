"""Ordered handler registry for one chat turn."""

from __future__ import annotations

from hearth_nb.photos.save import PhotoSaveHandler
from hearth_nb.turn.handlers.briefing_setup import BriefingSetupHandler
from hearth_nb.turn.handlers.browser_table_csv import BrowserTableCsvHandler
from hearth_nb.turn.handlers.calendar_early import CalendarReadEarlyHandler
from hearth_nb.turn.handlers.calendar_write_early import CalendarWriteEarlyHandler
from hearth_nb.turn.handlers.directions import DirectionsHandler
from hearth_nb.turn.handlers.apple_reminders import AppleRemindersEarlyHandler
from hearth_nb.turn.handlers.shortcuts import ShortcutsRunHandler
from hearth_nb.turn.handlers.agent_loop import AgentLoopHandler
from hearth_nb.turn.handlers.event_triggers import EventTriggersHandler
from hearth_nb.turn.handlers.everyday import EverydayHandler
from hearth_nb.turn.handlers.google_connect import GoogleConnectHandler
from hearth_nb.turn.handlers.google_mail import GoogleMailHandler
from hearth_nb.turn.handlers.greeting import GreetingHandler
from hearth_nb.turn.handlers.help import HelpHandler
from hearth_nb.turn.handlers.permission_check import PermissionCheckHandler
from hearth_nb.turn.handlers.list_add import ListAddHandler
from hearth_nb.turn.handlers.list_read import ListReadHandler
from hearth_nb.turn.handlers.reminder_early import ReminderEarlyHandler
from hearth_nb.turn.handlers.mail_draft import MailDraftHandler
from hearth_nb.turn.handlers.mail_write_refusal import MailWriteRefusalHandler
from hearth_nb.turn.handlers.meal import MealHandler
from hearth_nb.turn.handlers.meeting_prep import MeetingPrepHandler
from hearth_nb.turn.handlers.organize_files import OrganizeFilesHandler
from hearth_nb.turn.handlers.orders import OrdersHandler
from hearth_nb.turn.handlers.money_admin import MoneyAdminHandler
from hearth_nb.turn.handlers.page_save import PageSaveHandler
from hearth_nb.turn.handlers.package_tracking import PackageTrackingHandler
from hearth_nb.turn.handlers.spending_totals import SpendingTotalsHandler
from hearth_nb.turn.handlers.mail_questions import MailQuestionsHandler
from hearth_nb.turn.handlers.newsletters import NewslettersHandler
from hearth_nb.turn.handlers.notebook import NotebookHandler
from hearth_nb.turn.handlers.pdf_form import PdfFormHandler
from hearth_nb.turn.handlers.preference import PreferenceEarlyHandler, PreferenceSetupHandler
from hearth_nb.turn.handlers.quiet_hours import QuietHoursHandler
from hearth_nb.turn.handlers.nudges import NudgesHandler
from hearth_nb.turn.handlers.recall import RecallHandler
from hearth_nb.turn.handlers.relationship_context import RelationshipContextHandler
from hearth_nb.turn.handlers.research import ResearchHandler
from hearth_nb.turn.handlers.rewrite import RewriteSetupHandler
from hearth_nb.turn.handlers.routine_manager import RoutineManagerHandler
from hearth_nb.turn.handlers.routine_offers import RoutineOffersHandler
from hearth_nb.turn.handlers.starter_routines import StarterRoutinesHandler
from hearth_nb.turn.handlers.scheduled_tasks import ScheduledTasksHandler
from hearth_nb.turn.handlers.meeting_notes import MeetingNotesHandler
from hearth_nb.turn.handlers.saved_articles import SavedArticlesHandler
from hearth_nb.turn.handlers.bills_ledger import BillsLedgerHandler
from hearth_nb.turn.handlers.upkeep_log import UpkeepLogHandler
from hearth_nb.turn.handlers.receipt_vault import ReceiptVaultHandler
from hearth_nb.turn.handlers.clipboard import ClipboardHandler
from hearth_nb.turn.handlers.data_export import DataExportHandler
from hearth_nb.turn.handlers.image_toolkit import ImageToolkitHandler
from hearth_nb.turn.handlers.pdf_toolkit import PdfToolkitHandler
from hearth_nb.turn.handlers.sheet_analysis import SheetAnalysisHandler
from hearth_nb.turn.handlers.skill import SkillEarlyHandler
from hearth_nb.turn.handlers.send import SendHandler
from hearth_nb.turn.handlers.spreadsheet import SpreadsheetHandler
from hearth_nb.turn.handlers.spreadsheet_make import SpreadsheetMakeHandler
from hearth_nb.turn.handlers.watch import WatchHandler
from hearth_nb.turn.handlers.weather import WeatherHandler
from hearth_nb.turn.protocol import Handler

_HANDLERS: tuple[Handler, ...] = (
    BriefingSetupHandler(),
    HelpHandler(),
    PermissionCheckHandler(),
    GreetingHandler(),
    NudgesHandler(),
    StarterRoutinesHandler(),
    RoutineOffersHandler(),
    RoutineManagerHandler(),
    QuietHoursHandler(),
    ScheduledTasksHandler(),
    EventTriggersHandler(),
    WatchHandler(),
    OrdersHandler(),
    MealHandler(),
    ListAddHandler(),
    ListReadHandler(),
    ReminderEarlyHandler(),
    MailDraftHandler(),
    MeetingPrepHandler(),
    PackageTrackingHandler(),
    SpendingTotalsHandler(),
    MoneyAdminHandler(),
    SavedArticlesHandler(),
    MeetingNotesHandler(),
    PageSaveHandler(),
    SheetAnalysisHandler(),
    PdfToolkitHandler(),
    ImageToolkitHandler(),
    DataExportHandler(),
    BillsLedgerHandler(),
    UpkeepLogHandler(),
    ReceiptVaultHandler(),
    ClipboardHandler(),
    RelationshipContextHandler(),
    NewslettersHandler(),
    MailQuestionsHandler(),
    PhotoSaveHandler(),
    GoogleConnectHandler(),
    GoogleMailHandler(),
    CalendarWriteEarlyHandler(),
    CalendarReadEarlyHandler(),
    OrganizeFilesHandler(),
    DirectionsHandler(),
    AppleRemindersEarlyHandler(),
    ShortcutsRunHandler(),
    RecallHandler(),
    NotebookHandler(),
    WeatherHandler(),
    BrowserTableCsvHandler(),
    ResearchHandler(),
    PreferenceSetupHandler(),
    EverydayHandler(),
    PdfFormHandler(),
    SpreadsheetMakeHandler(),
    SpreadsheetHandler(),
    SendHandler(),
    MailWriteRefusalHandler(),
    PreferenceEarlyHandler(),
    RewriteSetupHandler(),
    SkillEarlyHandler(),
    AgentLoopHandler(),
)

HANDLER_ORDER: tuple[str, ...] = tuple(h.name for h in _HANDLERS)


def registered_handlers() -> tuple[Handler, ...]:
    return _HANDLERS
