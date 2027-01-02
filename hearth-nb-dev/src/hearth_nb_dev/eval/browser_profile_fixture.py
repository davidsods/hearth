"""HEA-292 fixtures for the browser's profile lifecycle and output boundary."""

import io
import logging
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from nanobot.providers.base import LLMResponse, ToolCallRequest
from nanobot.utils import token_encoding

from hearth_nb import app, egress_logger, tracing
from hearth_nb.browser import backend, profile
from hearth_nb.scheduled_tasks.guard import scheduled_run
from hearth_nb.settings import get_settings, reload_settings
from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS
from hearth_nb.turn_policy import TurnRoute
from hearth_nb_dev.eval.browser_route_fixture import BrowserRouteFixture

URL = "https://browser.example/orders"
ORDER = "Synthetic order is ready for pickup."
PASSWORD = "hea292-fixture-passphrase-97XQ"
COOKIE = "hea292-fixture-cookie-38WJ"
TOKEN = "hea292-fixture-storage-62TK"
INLINE_SECRET = "hea292-fixture-inline-41KF"
HIDDEN_SECRET = "hea292-fixture-hidden-24DM"
SECRETS = (PASSWORD, COOKIE, TOKEN, INLINE_SECRET, HIDDEN_SECRET)
LOGIN = f'<form method="post"><input type="password" value="{PASSWORD}"></form>'
ORDERS_HTML = f'''<style>.private {{ display: none }}</style>
<main><h1>{ORDER}</h1>
<script id="page-data">const privateValue = "{INLINE_SECRET}";</script>
<div class="private"><span id="internal-note">{HIDDEN_SECRET}</span></div>
<p>Account help https://browser.example/help?token={TOKEN}</p></main>'''
EXTRACT_SELECTORS = ("script", "#page-data", "#internal-note", "main", "h1")


def fixture_environment(root: Path) -> dict[str, str]:
    return {
        "PATH": os.defpath,
        "PYTHONPATH": os.pathsep.join(entry for entry in sys.path if entry),
        "HOME": str(root),
        "HEARTH_DATA_DIR": str(root),
        "HEARTH_EGRESS_LOG": str(root / "egress.jsonl"),
        "HEARTH_TRACING": "1",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:1/v1",
        "HEARTH_NB_BROWSER_ENABLED": "1",
        "HEARTH_NB_BROWSER_ACTIONS_ENABLED": "1",
        "HEARTH_NB_BROWSER_SIGNED_IN_PROFILE_ENABLED": "1",
        "HEARTH_NB_URL_PREFETCH_ENABLED": "0",
    }


@contextmanager
def isolated_environment(root: Path):
    try:
        with (
            patch.dict(os.environ, fixture_environment(root), clear=True),
            patch.object(egress_logger, "_log_path", root / "egress.jsonl"),
        ):
            reload_settings()
            try:
                yield
            finally:
                tracing_runtime = tracing._RUNTIMES.pop(str(root / "traces.db"), None)
                if tracing_runtime is not None:
                    tracing_runtime.store.close()
    finally:
        reload_settings()


async def read_orders(url: str, *, selectors: tuple[str, ...] = ()) -> tuple[str, str]:
    history = []

    async def respond(self, messages, *args, **kwargs):
        history.extend(messages)
        result_count = sum(message["role"] == "tool" for message in messages)
        if not result_count:
            return LLMResponse(None, [ToolCallRequest("read-orders", "browser_open", {"url": url})])
        if result_count <= len(selectors):
            return LLMResponse(None, [ToolCallRequest(
                f"extract-{result_count}", "browser_extract", {"selector": selectors[result_count - 1]},
            )])
        return LLMResponse(ORDER)

    with (
        patch.object(app.HearthOllamaProvider, "chat", respond),
        patch.object(app.HearthOllamaProvider, "chat_stream", respond),
        patch.object(token_encoding, "_load_encoding", return_value=None),
    ):
        reply = await app.chat(
            f"Use your browser to open {url} and read my order status.",
            turn_route=TurnRoute(tool_profile="all", tool_allowlist=BROWSER_READ_INTENT_TOOLS),
        )
    return reply, repr(history)


class _ProfileReplay(BrowserRouteFixture):
    """Replays the browser side of cookie persistence using a file inside user_data_dir."""

    def __init__(self):
        super().__init__({})
        self.signed_in_profile = True
        self._fixture_page.on = Mock()
        self._fixture_page.evaluate = AsyncMock(side_effect=self.render_fixture_text)
        self._fixture_context.pages = []
        self._fixture_context.new_page = AsyncMock(return_value=self._fixture_page)
        self._fixture_context.on = Mock()

    async def launch(self, *, user_data_dir, **kwargs):
        fixture_cookie = Path(user_data_dir) / "fixture-cookie"
        signed_in = fixture_cookie.exists() and fixture_cookie.read_text() == COOKIE
        self._pages[URL] = ORDERS_HTML if signed_in else LOGIN
        return self._fixture_context

    def render_fixture_text(self, _expression, args):
        selector, _limit = args
        if self._html == ORDERS_HTML:
            if selector in {"body", "main"}:
                return f"{ORDER}\nAccount help https://browser.example/help?token={TOKEN}"
            if selector == "h1":
                return ORDER
        return ""

    async def _ensure(self):
        driver = SimpleNamespace(
            chromium=SimpleNamespace(launch_persistent_context=self.launch), stop=AsyncMock(),
        )
        playwright = SimpleNamespace(async_playwright=lambda: SimpleNamespace(start=AsyncMock(return_value=driver)))
        with patch.object(backend, "sys", SimpleNamespace(platform="darwin")), patch.dict(
            sys.modules, {"playwright.async_api": playwright}
        ):
            return await backend.PlaywrightBrowserBackend._ensure(self)


async def probe_signed_in_profile() -> dict[str, bool]:
    with TemporaryDirectory(prefix="hea292-eval-") as folder:
        root = Path(folder).resolve()
        with isolated_environment(root):
            fixed = root / profile.SIGNED_IN_PROFILE_NAME
            linked = root / "symlink-target"
            linked.mkdir()
            fixed.symlink_to(linked)
            refused_symlink = False
            try:
                with profile.lock_signed_in_profile():
                    pass
            except OSError:
                refused_symlink = fixed.is_symlink() and not list(linked.iterdir())
            fixed.unlink()

            logs = io.StringIO()
            handler = logging.StreamHandler(logs)
            logging.getLogger().addHandler(handler)
            try:
                with patch.object(backend, "_TEST_BACKEND", _ProfileReplay()):
                    unsigned_reply, unsigned_messages = await read_orders(URL)
                with profile.lock_signed_in_profile() as path:
                    valid_path = path == fixed and stat.S_IMODE(path.stat().st_mode) == 0o700
                    (path / "fixture-cookie").write_text(COOKIE)
                # A fresh backend and driver for each later task models daemon teardown and restart.
                with patch.object(backend, "_TEST_BACKEND", _ProfileReplay()):
                    first_reply, first_messages = await read_orders(URL, selectors=EXTRACT_SELECTORS)
                reload_settings()
                with patch.object(backend, "_TEST_BACKEND", _ProfileReplay()):
                    later_reply, later_messages = await read_orders(URL)
                context = "\n".join((unsigned_messages, first_messages, later_messages))
                egress = (root / "egress.jsonl").read_text()
                trace = (root / "traces.db").read_bytes() + (root / "traces.db-wal").read_bytes()
                return {
                    "private_fixed_profile": valid_path and refused_symlink,
                    "login_handoff": "hearth_nb.browser.sign_in" in unsigned_reply,
                    "session_survives_restart": first_reply == later_reply == ORDER and ORDER in first_messages
                    and ORDER in later_messages and ORDER.encode() in trace,
                    "browser_egress_recorded": "browser_request" in egress,
                    "visible_extraction_only": all(f"extract-{i}" in first_messages for i in range(1, 6))
                    and "browser_extract found no matching text" in first_messages,
                    "model_context_clean": all(value not in context for value in SECRETS),
                    "replies_clean": all(value not in unsigned_reply + first_reply + later_reply for value in SECRETS),
                    "logs_clean": all(value not in logs.getvalue() + egress for value in SECRETS),
                    "traces_clean": all(value.encode() not in trace for value in SECRETS),
                }
            finally:
                logging.getLogger().removeHandler(handler)


SITE_SENTINELS = ("hea427-plaintext-a-73MP", "hea427-plaintext-b-82QP", "hea427-encrypted-16WR")


def write_cookie_store(path: Path, rows: list[tuple[str, str, bytes, int]], *, page_size: int = 4096) -> Path:
    store = path / "Default" / "Network" / "Cookies"
    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute(f"PRAGMA page_size = {page_size}")
        db.execute("CREATE TABLE cookies (creation_utc INTEGER, host_key TEXT, top_frame_site_key TEXT, "
                   "name TEXT, value TEXT, encrypted_value BLOB DEFAULT '', path TEXT, expires_utc INTEGER, "
                   "source_port INTEGER NOT NULL DEFAULT -1, UNIQUE (top_frame_site_key, host_key, name, path))")
        db.executemany("INSERT INTO cookies VALUES (1, ?, '', 'session', ?, ?, '/', ?, -1)", rows)
    return store


def probe_site_inventory() -> dict[str, bool]:
    logger = logging.getLogger()
    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    idle = patch.object(profile, "_process_snapshot", return_value=f"{os.getpid()} eval\n".encode())
    with TemporaryDirectory(prefix="hea427-eval-") as folder, isolated_environment(Path(folder).resolve()), idle:
        _seed_site_inventory()
        previous_level = logger.level
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        try:
            with tracing.turn_trace(get_settings(), source="eval", channel="eval", chat_id="synthetic",
                                    user_message="List domains with stored site sessions.") as turn:
                inventory = profile.list_signed_in_sites()
                turn.final_reply = repr(inventory)
            trace = turn.runtime.store.full_trace(turn.trace_id) if turn.runtime else None
            egress = Path(folder) / "egress.jsonl"
            written_logs = logs.getvalue() + (egress.read_text() if egress.exists() else "")
            return {
                "both_sites_listed": inventory == profile.SiteInventory("ok", ("mail.example", "shop.example")),
                "results_clean": all(secret not in repr(inventory) for secret in SITE_SENTINELS),
                "logs_clean": all(secret not in written_logs for secret in SITE_SENTINELS),
                "traces_clean": bool(trace) and all(secret not in repr(trace) for secret in SITE_SENTINELS),
            }
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)


def _seed_site_inventory() -> None:
    expiry = 2**63 - 1
    first, second, encrypted = SITE_SENTINELS
    with profile.lock_signed_in_profile() as path:
        write_cookie_store(path, [(".Shop.Example", first, encrypted.encode(), expiry),
                                  ("mail.example", second, encrypted.encode(), expiry)])


_SITE_CHAT_FLAG = "HEARTH_NB_BROWSER_SITE_SESSIONS_CHAT_ENABLED"


async def probe_site_inventory_chat(prompt: str) -> dict[str, bool]:
    """Query a real synthetic cookie store through chat as the owner and as denied callers."""
    logger = logging.getLogger()
    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    model_messages = []

    async def respond(self, messages, *args, **kwargs):
        model_messages.extend(messages)
        return LLMResponse("Fixture model reply.")

    run = subprocess.run

    def idle_process_table(args, *positional, **kwargs):
        if args[0] == "/bin/ps":
            return subprocess.CompletedProcess(args, 0, stdout=f"{os.getpid()} eval\n".encode())
        return run(args, *positional, **kwargs)

    async def chat(chat_id="101", user_id="101", *, first_hand=True):
        return await app.chat(prompt, trace_channel="telegram", chat_id=chat_id, user_id=user_id,
                              prefetch_eligible=first_hand)

    with TemporaryDirectory(prefix="hea794-eval-") as folder:
        root = Path(folder).resolve()
        with (
            isolated_environment(root),
            patch.dict(os.environ, {"HEARTH_TELEGRAM_ALLOWED_CHAT_IDS": "101,-102,103",
                                    "HEARTH_NB_URL_PREFETCH_ENABLED": "1"}),
            patch("subprocess.run", side_effect=idle_process_table),
            patch("tiktoken.get_encoding", side_effect=ValueError("Tokenizer download disabled in fixture")),
            patch.object(app.HearthOllamaProvider, "chat", respond),
            patch.object(app.HearthOllamaProvider, "chat_stream", respond),
        ):
            reload_settings()
            _seed_site_inventory()
            previous_level = logger.level
            logger.setLevel(logging.DEBUG)
            logger.addHandler(handler)
            try:
                refused = await chat()
                with patch.dict(os.environ, {_SITE_CHAT_FLAG: "1"}):
                    denials = [
                        await chat("-102", "101"),
                        await chat("103", "103"),
                        await chat(first_hand=False),
                    ]
                    with scheduled_run():
                        scheduled = await chat()
                    with profile.lock_signed_in_profile():
                        busy = await chat()
                    model_messages_before_owner = len(model_messages)
                    owner_reply = await chat()
                egress = root / "egress.jsonl"
                traces = list(root.glob("traces.db*"))
                return {
                    "exact_site_lines": owner_reply == "mail.example\nshop.example",
                    "owner_bypassed_model": len(model_messages) == model_messages_before_owner,
                    "off_by_default": refused == "Browser sign-in lists are turned off.",
                    "private_first_hand_owner_only": all(
                        reply == "Ask from a typed message in your private chat to see browser sign-ins."
                        for reply in denials
                    ),
                    "scheduled_refused": scheduled == "Browser sign-ins are unavailable in scheduled turns.",
                    "busy_refused": busy == "Close the Hearth browser and ask again to see its sign-ins.",
                    "cookie_values_private": all(
                        secret not in repr((refused, denials, scheduled, busy, owner_reply, model_messages))
                        and secret not in (logs.getvalue() + (egress.read_text() if egress.exists() else ""))
                        and all(secret.encode() not in trace.read_bytes() for trace in traces)
                        for secret in SITE_SENTINELS
                    ),
                    "chat_trace_written": bool(traces),
                }
            finally:
                logger.removeHandler(handler)
                logger.setLevel(previous_level)
