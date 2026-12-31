"""HEA-292 fixtures for the browser's profile lifecycle and output boundary."""

import io
import logging
import os
import stat
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from nanobot.providers.base import LLMResponse, ToolCallRequest
from nanobot.utils import token_encoding

from hearth_nb import app, egress_logger, tracing
from hearth_nb.browser import backend, profile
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
        # Synthetic process check: never list the host's real process arguments.
        with isolated_environment(root), patch.object(profile, "_profile_in_use", lambda _path: False):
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


SITE_COOKIE_VALUES = ("hea427-fixture-cookie-a-52QZ", "hea427-fixture-cookie-b-17LN", "hea427-fixture-expired-83RV")
SITE_ENCRYPTED_COOKIE = "hea427-fixture-encrypted-49PQ"
_CHROMIUM_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000


def write_cookie_store(path: Path, sites: dict[str, tuple[str, int]]) -> Path:
    """Write a Chromium-shaped cookie table; sites maps host_key to (value, seconds until expiry)."""
    now = int(time.time() * 1_000_000) + _CHROMIUM_EPOCH_OFFSET_US
    (path / "Default" / "Network").mkdir(parents=True, exist_ok=True)
    store = path / "Default" / "Network" / "Cookies"
    db = sqlite3.connect(store)
    try:
        db.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, "
                   "encrypted_value BLOB, expires_utc INTEGER)")
        db.executemany(
            "INSERT INTO cookies VALUES (?, 'session', ?, ?, ?)",
            [(host, value, SITE_ENCRYPTED_COOKIE.encode(), now + seconds * 1_000_000)
             for host, (value, seconds) in sites.items()],
        )
        db.commit()
    finally:
        db.close()
    return store


async def probe_site_inventory() -> dict[str, bool]:
    with TemporaryDirectory(prefix="hea427-eval-") as folder:
        root = Path(folder).resolve()
        with isolated_environment(root):
            logs = io.StringIO()
            handler = logging.StreamHandler(logs)
            logger = logging.getLogger()
            previous_level = logger.level
            logger.addHandler(handler)
            logger.setLevel(logging.DEBUG)
            # Synthetic process table: never scan this host's real processes.
            no_browser = patch.object(profile, "_profile_in_use", lambda _path: False)
            no_browser.start()
            try:
                with tracing.turn_trace(
                    get_settings(), source="eval", channel="eval", chat_id="hea427",
                    user_message="List domains with stored site sessions.",
                ) as turn:
                    with profile.lock_signed_in_profile() as path:
                        busy = profile.list_signed_in_sites()
                        write_cookie_store(path, {
                            ".Shop.Example.": (SITE_COOKIE_VALUES[0], 3600),
                            ".MAIL.Example.": (SITE_COOKIE_VALUES[1], 3600),
                            "shop.example": (SITE_COOKIE_VALUES[1], 7200),
                            "old.example": (SITE_COOKIE_VALUES[2], -3600),
                        })
                    found = profile.list_signed_in_sites()
                    tracing.trace_event("site_inventory_finished", status=found.status)
                trace = turn.runtime.store.full_trace(turn.trace_id) if turn.runtime is not None else None
                trace_recorded = trace is not None and any(
                    event["name"] == "site_inventory_finished" for event in trace["events"]
                )
                egress_path = root / "egress.jsonl"
                egress = egress_path.read_text() if egress_path.exists() else ""
                shown = repr(found) + repr(busy) + logs.getvalue() + egress
                sentinels = (*SITE_COOKIE_VALUES, SITE_ENCRYPTED_COOKIE)
                return {
                    "both_sites_listed": found.status == "ok" and found.domains == ("mail.example", "shop.example"),
                    "expired_site_omitted": "old.example" not in found.domains,
                    "busy_profile_generic": busy == profile.SiteInventory("busy"),
                    "sentinels_out_of_results_and_logs": all(value not in shown for value in sentinels),
                    "inventory_trace_recorded": trace_recorded,
                    "sentinels_out_of_traces": trace_recorded and all(value not in repr(trace) for value in sentinels),
                }
            finally:
                no_browser.stop()
                logger.setLevel(previous_level)
                logger.removeHandler(handler)
