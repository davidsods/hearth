"""Private profile lifecycle, synthetic sign-in, and restart coverage for HEA-292."""

import asyncio
import base64
import hashlib
import json
import logging
import shutil
import ssl
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import ExitStack, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch as mock_patch
from urllib.parse import parse_qs

import pytest

from hearth_nb import tracing
from hearth_nb.browser import backend, profile, sign_in
from hearth_nb.browser.handoff import ACCOUNT_CHANGE
from hearth_nb.browser.route_policy import dispatch_browser_route
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.tools.file_search import path_allowed_for_read
from hearth_nb_dev.eval.browser_profile_fixture import (
    COOKIE, EXTRACT_SELECTORS, ORDER, ORDERS_HTML, PASSWORD, SECRETS, TOKEN, isolated_environment,
    SITE_COOKIE_VALUES, probe_signed_in_profile, probe_site_inventory, read_orders, write_cookie_store,
)

REAL_HOME = str(Path.home())
SIGNED_IN_FLAG = "HEARTH_NB_BROWSER_SIGNED_IN_PROFILE_ENABLED"
REQUIRED_FLAGS = ("HEARTH_NB_BROWSER_ENABLED", "HEARTH_NB_BROWSER_ACTIONS_ENABLED", SIGNED_IN_FLAG)
KEYCHAIN_OVERRIDES = {"--use-mock-keychain", "--password-store=basic"}
REAL_PROFILE_IN_USE = profile._profile_in_use


@pytest.fixture
def hearth_data(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(root))
    # Synthetic process table by default; tests of the process check restore the real one.
    monkeypatch.setattr(profile, "_profile_in_use", lambda path: False)
    return root


def test_profile_is_private_exclusive_and_protected_from_file_tools(hearth_data, monkeypatch):
    monkeypatch.setattr(profile.tempfile, "tempdir", str(hearth_data))
    with profile.lock_signed_in_profile() as path:
        assert path == hearth_data / ".hearth-browser-profile"
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
        with pytest.raises(BlockingIOError), profile.lock_signed_in_profile():
            pytest.fail("The sign-in and daemon browsers opened the same profile concurrently")
        protected = path / "storage.json"
        protected.write_text("synthetic storage")
        alias = hearth_data / "alias.json"
        alias.symlink_to(protected)
        assert path_allowed_for_read(protected, [hearth_data]) is None
        assert path_allowed_for_read(alias, [hearth_data]) is None
    profile.cleanup_stale_browser_profiles()
    with profile.lock_signed_in_profile() as reopened:
        assert reopened == path and protected.is_file()


@pytest.mark.parametrize("location", ["profile", "data", "default"])
def test_symlinks_are_refused(hearth_data, monkeypatch, location):
    target = hearth_data / "unrelated"
    target.mkdir()
    if location == "data":
        link = hearth_data / "redirected-data"
        monkeypatch.setenv("HEARTH_DATA_DIR", str(link))
    else:
        link = profile.signed_in_profile_path()
        if location == "default":
            link.mkdir(mode=0o700)
            link /= "Default"
    link.symlink_to(target)
    with pytest.raises(OSError), profile.lock_signed_in_profile():
        pytest.fail("Followed a symlink in the browser profile path")
    assert link.is_symlink() and not list(target.iterdir())


def test_visible_launcher_holds_lock_without_automation_or_secret_environment(hearth_data, monkeypatch):
    monkeypatch.setattr(sign_in, "chromium_executable", lambda: "/synthetic/Chromium")
    monkeypatch.setenv("HEARTH_OLLAMA_API_KEY", "synthetic-api-key")

    def run(argv, *, env, stdout, stderr, check):
        assert argv[0] == "/synthetic/Chromium" and argv[-1] == "about:blank"
        assert f"--user-data-dir={profile.signed_in_profile_path()}" in argv
        assert not any("remote-debugging" in arg or "headless" in arg for arg in argv)
        assert KEYCHAIN_OVERRIDES.isdisjoint(argv)
        assert "HEARTH_OLLAMA_API_KEY" not in env
        assert stdout == stderr == subprocess.DEVNULL and check
        with pytest.raises(BlockingIOError), profile.lock_signed_in_profile():
            pytest.fail("The window was launched without the profile lock")
        prefs = json.loads((profile.signed_in_profile_path() / "Default" / "Preferences").read_text())
        assert prefs["credentials_enable_service"] is False
        assert prefs["profile"]["password_manager_enabled"] is False
        assert prefs["session"]["restore_on_startup"] == 5

    monkeypatch.setattr(sign_in.subprocess, "run", run)
    sign_in.open_sign_in_window()
    with profile.lock_signed_in_profile():
        pass


@pytest.mark.parametrize("missing_flag", [*REQUIRED_FLAGS, None])
def test_both_launch_paths_require_the_signed_in_profile_opt_in(monkeypatch, missing_flag):
    for flag in REQUIRED_FLAGS:
        monkeypatch.setenv(flag, "1")
    if missing_flag:
        monkeypatch.setenv(missing_flag, "0")
    monkeypatch.setattr(sign_in, "sys", SimpleNamespace(platform="darwin", stderr=sys.stderr))
    open_window = Mock()
    monkeypatch.setattr(sign_in, "open_sign_in_window", open_window)

    enabled = missing_flag is None
    assert asyncio.run(backend.get_browser_backend()).signed_in_profile is enabled
    assert sign_in.main() == (0 if enabled else 1)
    assert open_window.call_count == int(enabled)


def seed_pinned_tab(url):
    with profile.lock_signed_in_profile() as path:
        preferences = path / "Default" / "Preferences"
        prefs = json.loads(preferences.read_text())
        prefs["pinned_tabs"] = [{"url": url}]
        prefs["session"]["restore_on_startup"] = 1
        preferences.write_text(json.dumps(prefs))


def test_daemon_disables_tab_restore_before_chromium_launch(hearth_data, monkeypatch):
    seed_pinned_tab("https://browser.example/pinned")
    for flag in REQUIRED_FLAGS:
        monkeypatch.setenv(flag, "1")
    monkeypatch.setattr(backend, "sys", SimpleNamespace(platform="darwin"))
    for key in ("DEBUG", "DEBUGP", "PWDEBUG", "NODE_DEBUG"):
        monkeypatch.delenv(key, raising=False)
    context = Mock(pages=[], route=AsyncMock(), route_web_socket=AsyncMock(), close=AsyncMock())

    async def new_page():
        context.route.assert_awaited_once()
        context.route_web_socket.assert_awaited_once()
        return Mock()

    async def launch(*, user_data_dir, channel, chromium_sandbox, ignore_default_args, **kwargs):
        assert Path(user_data_dir) == profile.signed_in_profile_path()
        assert channel == "chromium" and chromium_sandbox
        assert set(ignore_default_args) == KEYCHAIN_OVERRIDES
        assert kwargs["service_workers"] == "block"
        assert not kwargs["java_script_enabled"] and not kwargs["accept_downloads"]
        prefs = json.loads((Path(user_data_dir) / "Default" / "Preferences").read_text())
        assert prefs["session"]["restore_on_startup"] == 5
        assert not prefs.get("pinned_tabs")
        return context

    context.new_page = AsyncMock(side_effect=new_page)
    driver = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch), stop=AsyncMock())
    playwright = SimpleNamespace(async_playwright=lambda: SimpleNamespace(start=AsyncMock(return_value=driver)))
    monkeypatch.setitem(sys.modules, "playwright.async_api", playwright)

    async def start_and_close():
        session = await backend.get_browser_backend()
        try:
            assert await session._ensure() is None
        finally:
            await session.close()

    asyncio.run(start_and_close())


def test_profile_fixture_survives_restart_without_disclosing_secrets():
    checks = asyncio.run(probe_signed_in_profile())
    assert all(checks.values()), checks


def test_signed_in_site_inventory_lists_unexpired_domains_without_cookie_values():
    checks = asyncio.run(probe_site_inventory())
    assert all(checks.values()), checks


def test_site_inventory_fixture_detects_leaks_in_its_active_trace_and_logs(monkeypatch):
    inventory = profile.list_signed_in_sites

    def leaking_inventory():
        tracing.trace_event("fixture_leak", data=SITE_COOKIE_VALUES[0])
        logging.getLogger(__name__).debug("fixture leak %s", SITE_COOKIE_VALUES[1])
        return inventory()

    monkeypatch.setattr(profile, "list_signed_in_sites", leaking_inventory)
    checks = asyncio.run(probe_site_inventory())
    assert checks["inventory_trace_recorded"]
    assert not checks["sentinels_out_of_traces"]
    assert not checks["sentinels_out_of_results_and_logs"]


def _profile_snapshot(path):
    snapshot = {}
    for item in (path, *path.rglob("*")):
        info = item.stat()
        snapshot[item.relative_to(path)] = (
            info.st_mode, info.st_ino, info.st_mtime_ns,
            item.read_bytes() if item.is_file() else None,
        )
    return snapshot


@pytest.mark.parametrize("state", ["missing", "empty", "preferences", "cookies"])
def test_site_inventory_does_not_change_profile(hearth_data, monkeypatch, state):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    path = profile.signed_in_profile_path()
    if state != "missing":
        path.mkdir(mode=0o750)
    if state in {"preferences", "cookies"}:
        (path / "Default").mkdir()
        (path / "Default" / "Preferences").write_text('{"pinned_tabs": [{"url": "https://site.example"}]}')
    if state == "cookies":
        write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
    before = _profile_snapshot(hearth_data)
    expected = ("site.example",) if state == "cookies" else ()
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok", expected)
    assert _profile_snapshot(hearth_data) == before


def test_site_inventory_refuses_chromium_lock_without_hearth_owner(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
    singleton = path / "SingletonLock"
    singleton.symlink_to("synthetic-host-1234")
    with mock_patch.object(profile, "_read_host_keys") as connect:
        assert profile.list_signed_in_sites() == profile.SiteInventory("busy")
        connect.assert_not_called()
    assert singleton.is_symlink()
    singleton.unlink()
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok", ("site.example",))


@pytest.mark.parametrize("replace_directory", [False, True])
def test_site_inventory_reads_validated_store_after_path_replacement(hearth_data, monkeypatch, replace_directory):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        store = write_cookie_store(path, {"original.example": (SITE_COOKIE_VALUES[0], 60)})
    replacement = write_cookie_store(hearth_data / "replacement", {"substitute.example": (SITE_COOKIE_VALUES[1], 60)})
    read = profile._read_host_keys

    def replace_before_sqlite_open(*args, **kwargs):
        if replace_directory:
            store.parent.rename(store.parent.with_name("old-network"))
            replacement.parent.rename(store.parent)
        else:
            replacement.replace(store)
        return read(*args, **kwargs)

    monkeypatch.setattr(profile, "_read_host_keys", replace_before_sqlite_open)
    # Linux resolves /dev/fd to a pathname, so a replaced file may be refused;
    # either way the substitute store is never read.
    result = profile.list_signed_in_sites()
    assert result in (profile.SiteInventory("ok", ("original.example",)), profile.SiteInventory("unavailable"))
    if replace_directory:
        assert result.status == "ok"


def test_site_inventory_refuses_interrupted_launch_before_chromium_lock(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
    subprocess.run([sys.executable, "-c", """
import os
import sys
sys.path.insert(0, sys.argv[1])
from hearth_nb.browser.profile import lock_signed_in_profile
with lock_signed_in_profile():
    os._exit(0)
""", str(Path(profile.__file__).resolve().parents[2])], check=True)
    assert not (path / "SingletonLock").is_symlink()
    monkeypatch.setattr(profile, "_profile_in_use", lambda path: True)  # Chromium may still run.
    with profile.lock_signed_in_profile():
        pass  # Closing a later session does not prove that the first one exited.
    with mock_patch.object(profile, "_read_host_keys") as connect:
        assert profile.list_signed_in_sites() == profile.SiteInventory("busy")
        connect.assert_not_called()


def test_site_inventory_recovers_after_confirmed_launch_failure(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with pytest.raises(subprocess.CalledProcessError), profile.lock_signed_in_profile() as path:
        write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
        raise subprocess.CalledProcessError(1, "chromium")
    with pytest.raises(OSError), profile.lock_signed_in_profile():
        raise FileNotFoundError("no chromium")
    assert not (path / profile._LAUNCH_MARKER).exists()
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok", ("site.example",))


def test_site_inventory_never_loads_cookie_pages_into_hearth_process(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
    with mock_patch.object(profile.os, "fdopen") as fdopen, \
            mock_patch("sqlite3.connect") as connect:
        assert profile.list_signed_in_sites() == profile.SiteInventory("ok", ("site.example",))
        fdopen.assert_not_called()
        connect.assert_not_called()  # SQLite runs only in the child process.


def test_unconfirmed_teardown_keeps_launch_marker(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    # A normal exit while a process still names the profile (failed Playwright
    # teardown) must not release ownership to the inventory.
    monkeypatch.setattr(profile, "_profile_in_use", lambda path: True)
    with profile.lock_signed_in_profile() as path:
        write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
    assert (path / profile._LAUNCH_MARKER).is_dir()
    assert profile.list_signed_in_sites() == profile.SiteInventory("busy")


def _fake_ps(monkeypatch, listing: bytes):
    class Ps:
        returncode = 0

        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def communicate(self, timeout=None):
            return listing, b""

    monkeypatch.setattr(profile, "_profile_in_use", REAL_PROFILE_IN_USE)
    monkeypatch.setattr(profile.subprocess, "Popen", Ps)


def test_non_ascii_profile_path_is_released_after_clean_shutdown(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    monkeypatch.setattr(profile, "signed_in_profile_path", lambda: hearth_data / "profilé")
    _fake_ps(monkeypatch, b"/bin/ps -axwwo args=\n/usr/bin/other\n")
    with profile.lock_signed_in_profile() as path:
        pass
    assert not (path / profile._LAUNCH_MARKER).exists()
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok")


def test_non_ascii_profile_path_in_use_keeps_launch_marker(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    monkeypatch.setattr(profile, "signed_in_profile_path", lambda: hearth_data / "profilé")
    escaped = str(hearth_data / "profil").encode() + b"\\303\\251"
    _fake_ps(monkeypatch, b"chromium --user-data-dir=" + escaped + b"\n")
    with profile.lock_signed_in_profile() as path:
        pass
    assert (path / profile._LAUNCH_MARKER).is_dir()


def test_unreadable_process_arguments_keep_launch_marker(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    _fake_ps(monkeypatch, b"(Chromium)\n")
    with profile.lock_signed_in_profile() as path:
        pass
    assert (path / profile._LAUNCH_MARKER).is_dir()


def test_exception_with_live_browser_keeps_launch_marker(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    monkeypatch.setattr(profile, "_profile_in_use", lambda path: True)
    with pytest.raises(RuntimeError), profile.lock_signed_in_profile() as path:
        raise RuntimeError("caller failed while Chromium starts")
    assert (path / profile._LAUNCH_MARKER).is_dir()
    assert profile.list_signed_in_sites() == profile.SiteInventory("busy")


def test_stuck_marker_is_released_once_browser_is_gone(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with monkeypatch.context() as ambiguous:
        ambiguous.setattr(profile, "_profile_in_use", lambda path: True)
        with profile.lock_signed_in_profile() as path:
            write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
    assert (path / profile._LAUNCH_MARKER).is_dir()
    monkeypatch.setattr(profile, "_profile_in_use", lambda path: False)  # The process exited.
    before = _profile_snapshot(path)
    # Inventory is read-only: a stale marker stays until the next browser session.
    assert profile.list_signed_in_sites() == profile.SiteInventory("busy")
    assert _profile_snapshot(path) == before
    with profile.lock_signed_in_profile():
        pass
    assert not (path / profile._LAUNCH_MARKER).exists()
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok", ("site.example",))


def test_site_inventory_is_busy_when_process_check_reports_use_without_markers(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
    monkeypatch.setattr(profile, "_profile_in_use", lambda path: True)
    with mock_patch.object(profile, "_read_host_keys") as read:
        assert profile.list_signed_in_sites() == profile.SiteInventory("busy")
        read.assert_not_called()


def test_strvis_rendering_of_control_bytes_keeps_launch_marker(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    monkeypatch.setattr(profile, "signed_in_profile_path", lambda: hearth_data / "pro\x01file")
    _fake_ps(monkeypatch, b"chromium --user-data-dir=" + str(hearth_data).encode() + b"/pro^Afile\n")
    with profile.lock_signed_in_profile() as path:
        pass
    assert (path / profile._LAUNCH_MARKER).is_dir()


def test_missing_reader_executable_is_unavailable(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
    monkeypatch.setattr(profile.sys, "executable", str(hearth_data / "missing-python"))
    assert profile.list_signed_in_sites() == profile.SiteInventory("unavailable")


def test_unverifiable_process_list_keeps_launch_marker(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")

    def no_ps(*args, **kwargs):
        raise FileNotFoundError("ps")

    monkeypatch.setattr(profile, "_profile_in_use", REAL_PROFILE_IN_USE)
    monkeypatch.setattr(profile.subprocess, "Popen", no_ps)
    with profile.lock_signed_in_profile() as path:
        pass
    assert (path / profile._LAUNCH_MARKER).is_dir()


@pytest.mark.parametrize("substitution", ["view", "virtual column", "stored generated column"])
def test_site_inventory_refuses_derived_cookie_metadata(hearth_data, monkeypatch, substitution):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        store = write_cookie_store(path, {"site.example": ("secret.example", 60)})
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("ALTER TABLE cookies RENAME TO stored_cookies")
        if substitution == "view":
            db.execute("CREATE VIEW cookies AS SELECT value AS host_key, expires_utc FROM stored_cookies")
        else:
            storage = "STORED" if substitution == "stored generated column" else "VIRTUAL"
            db.execute("CREATE TABLE cookies (value TEXT, expires_utc INTEGER, "
                       f"host_key TEXT GENERATED ALWAYS AS (value) {storage})")
            db.execute("INSERT INTO cookies (value, expires_utc) SELECT value, expires_utc FROM stored_cookies")
    assert profile.list_signed_in_sites() == profile.SiteInventory("unavailable")


def test_site_inventory_skips_noninteger_expirations(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        store = write_cookie_store(path, {"valid.example": (SITE_COOKIE_VALUES[0], 60)})
    with closing(sqlite3.connect(store)) as db, db:
        db.executemany("INSERT INTO cookies (host_key, expires_utc) VALUES (?, ?)", (
            ("text.example", "unreadable"),
            ("blob.example", b"unreadable"),
            ("real.example", 1e20),
            ("null.example", None),
        ))
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok", ("valid.example",))


def test_site_inventory_handles_wal_without_rewriting_profile(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        store = write_cookie_store(path, {"site.example": (SITE_COOKIE_VALUES[0], 60)})
    with closing(sqlite3.connect(store)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("UPDATE cookies SET host_key = 'committed.example'")
        db.commit()
        assert store.with_name("Cookies-wal").exists()
        before = _profile_snapshot(path)
        assert profile.list_signed_in_sites() == profile.SiteInventory("unavailable")
        assert _profile_snapshot(path) == before
    before = _profile_snapshot(path)
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok", ("committed.example",))
    assert _profile_snapshot(path) == before


def test_site_inventory_refuses_interrupted_rollback_transaction(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        store = write_cookie_store(path, {"committed.example": (SITE_COOKIE_VALUES[0], 60)})
    # Force dirty pages into the main file, then exit before SQLite can roll them back.
    subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=DELETE")
db.execute("PRAGMA cache_size=2")
db.execute("UPDATE cookies SET host_key = 'uncommitted.example'")
db.execute("CREATE TABLE spill (data BLOB)")
db.execute("INSERT INTO spill VALUES (zeroblob(131072))")
os._exit(0)
""", str(store)], check=True)
    assert store.with_name("Cookies-journal").exists()
    with closing(sqlite3.connect(f"{store.as_uri()}?immutable=1", uri=True)) as db:
        assert db.execute("SELECT host_key FROM cookies").fetchall() == [("uncommitted.example",)]
    before = _profile_snapshot(path)
    assert profile.list_signed_in_sites() == profile.SiteInventory("unavailable")
    assert _profile_snapshot(path) == before


def test_site_inventory_requires_flag_and_returns_generic_status_for_unreadable_data(hearth_data, monkeypatch):
    monkeypatch.setenv(SIGNED_IN_FLAG, "0")
    assert profile.list_signed_in_sites() == profile.SiteInventory("disabled")
    monkeypatch.setenv(SIGNED_IN_FLAG, "1")
    with profile.lock_signed_in_profile() as path:
        write_cookie_store(path, {".a.example": (SITE_COOKIE_VALUES[0], 60)})
        (path / "Default" / "Network" / "Cookies").write_bytes(b"not a database " + SITE_COOKIE_VALUES[0].encode())
    result = profile.list_signed_in_sites()
    assert result == profile.SiteInventory("unavailable")
    assert SITE_COOKIE_VALUES[0] not in repr(result)


@pytest.mark.parametrize(
    ("resource_type", "target", "redirect"),
    [
        ("document", "/sign_out", False),
        ("image", "/session/%6cogout", False),
        ("script", "/settings?action=delete", False),
        ("image", "/settings?action=delete", True),
    ],
)
def test_signed_in_route_blocks_mutations_before_fetch(monkeypatch, resource_type, target, redirect):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    origin = "https://browser.example"
    mutation = origin + target
    url = origin + "/account-image" if redirect else mutation
    scope = BrowserHostScope(user_turn_text=f"open {url}")
    assert scope.note_open(url) is None
    primary_frame = SimpleNamespace(parent_frame=None)
    request = SimpleNamespace(
        method="GET", url=url, resource_type=resource_type, headers={"Cookie": f"session={COOKIE}"},
        frame=primary_frame, is_navigation_request=lambda: resource_type == "document",
    )
    hits = Counter()

    async def fetch(*, url=url, **_options):
        hits[url] += 1
        return SimpleNamespace(
            status=302 if redirect and url != mutation else 200,
            headers={"location": target} if redirect and url != mutation else {}, dispose=AsyncMock(),
        )

    route = SimpleNamespace(fetch=fetch, abort=AsyncMock(), fulfill=AsyncMock())
    asyncio.run(dispatch_browser_route(
        route, request, scope=scope, tool="browser_open", navigation_frame=primary_frame,
        primary_frame=primary_frame, record_redirect=Mock(), signed_in_profile=True,
    ))
    route.abort.assert_awaited_once_with("blockedbyclient")
    route.fulfill.assert_not_called()
    assert hits[mutation] == 0
    if redirect:
        assert hits[url] == 1
    if resource_type == "document":
        assert ACCOUNT_CHANGE in scope.handoff
    else:
        assert not scope.handoff


@pytest.fixture
def synthetic_site(hearth_data):
    hits = Counter()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits["GET", self.path] += 1
            signed_in = f"session={COOKIE}" in self.headers.get("Cookie", "").split("; ")
            if self.path == "/redirect-image":
                self.send_response(302)
                self.send_header("Location", "/settings?action=delete")
                self.end_headers()
                return
            if self.path == "/pinned":
                body = "<h1>Pinned startup tab</h1>"
            elif self.path == "/orders" and signed_in:
                body = ORDERS_HTML + '<img src="/sign_out"><img src="/redirect-image">'
            elif self.path in {"/sign_out", "/settings?action=delete"}:
                self.send_response(200)
                if signed_in:
                    self.send_header("Set-Cookie", "session=; Max-Age=0; Path=/")
                self.end_headers()
                return
            else:
                body = '''<form action="/enter" method="post">
                  <input id="account" name="account" autocomplete="username">
                  <input id="password" name="password" type="password" autocomplete="current-password">
                  <button type="submit">Enter</button></form>'''
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_POST(self):
            hits["POST", self.path] += 1
            if self.path != "/enter" or parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()) != {
                "account": ["fixture-user"], "password": [PASSWORD],
            }:
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Set-Cookie", f"session={COOKIE}; Secure; HttpOnly; Path=/; SameSite=Lax; Max-Age=3600")
            self.end_headers()
            self.wfile.write(f"<script>localStorage.setItem('sample', '{TOKEN}')</script><h1>Signed in</h1>".encode())

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Loopback TLS with a throwaway certificate; only the test browsers trust this one key.
        cert, key = hearth_data / "fixture-cert.pem", hearth_data / "fixture-key.pem"
        subprocess.run([
            shutil.which("openssl") or "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
            "-addext", "basicConstraints=critical,CA:TRUE", "-keyout", str(key), "-out", str(cert),
        ], check=True, capture_output=True)
        public_key = subprocess.run(
            [shutil.which("openssl") or "openssl", "x509", "-in", str(cert), "-pubkey", "-noout"],
            check=True, capture_output=True,
        ).stdout
        der = base64.b64decode("".join(public_key.decode().splitlines()[1:-1]))  # SubjectPublicKeyInfo
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    except PermissionError:
        if os.environ.get("HEARTH_REQUIRE_CHROMIUM") == "1":
            raise
        pytest.skip("macOS execution sandbox disallows binding the synthetic loopback site")
    with ExitStack() as stack:
        stack.callback(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        spki = base64.b64encode(hashlib.sha256(der).digest()).decode()
        yield f"https://127.0.0.1:{server.server_port}", hits, f"--ignore-certificate-errors-spki-list={spki}"


@pytest.mark.skipif(sys.platform != "darwin", reason="Live Hearth browser requires macOS")
def test_live_synthetic_login_and_daemon_restart(hearth_data, synthetic_site, monkeypatch, caplog):
    origin, hits, trust_fixture_cert = synthetic_site
    orders = f"{origin}/orders"
    require_chromium = os.environ.get("HEARTH_REQUIRE_CHROMIUM") == "1"
    if require_chromium:
        from playwright.sync_api import sync_playwright
    else:
        sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    browsers = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / "Library/Caches/ms-playwright"))

    def fill_synthetic_login(argv, *, env, stdout, stderr, check):
        if not require_chromium and not Path(argv[0]).is_file():
            pytest.skip("Bundled Chromium is missing")
        # Use the real visible launcher with a temporary loopback CDP endpoint for the fixture only.
        port_file = profile.signed_in_profile_path() / "DevToolsActivePort"
        window_args = [*argv[:-1], "--remote-debugging-port=0", trust_fixture_cert, argv[-1]]
        with subprocess.Popen(window_args, env=env, stdout=stdout, stderr=stderr) as process:
            try:
                deadline = monotonic() + 15
                while not port_file.exists() and process.poll() is None and monotonic() < deadline:
                    sleep(0.05)
                assert port_file.is_file(), "The sign-in Chromium window did not start"
                port = int(port_file.read_text().splitlines()[0])
                with sync_playwright() as driver:
                    window = driver.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=10_000)
                    page = window.contexts[0].pages[0]
                    page.set_default_timeout(15_000)
                    page.goto(orders, timeout=15_000)
                    page.fill("#account", "fixture-user")
                    page.fill("#password", PASSWORD)
                    page.get_by_role("button", name="Enter").click()
                    page.get_by_role("heading", name="Signed in").wait_for()
                    window.new_browser_cdp_session().send("Browser.close")
                assert process.wait(timeout=15) == 0
            finally:
                if process.poll() is None:
                    process.kill()

    def trust_fixture_cert_in_daemon_browser():
        # Test-only trust for the fixture key; production certificate verification is unchanged.
        from playwright.async_api import BrowserType

        launch = BrowserType.launch_persistent_context

        async def launch_with_fixture_trust(self, **kwargs):
            kwargs["args"] = [*kwargs.get("args", []), trust_fixture_cert]
            return await launch(self, **kwargs)

        return mock_patch.object(BrowserType, "launch_persistent_context", launch_with_fixture_trust)

    async def start_daemon_browser():
        session = await backend.get_browser_backend()
        try:
            assert await session._ensure() is None
            assert [page.url for page in session._context.pages] == ["about:blank"]
        finally:
            await session.close()

    with isolated_environment(hearth_data):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = browsers
        os.environ["HOME"] = REAL_HOME  # Chromium stalls at launch when HOME is the isolated fixture dir.
        # Test-only trust: Playwright's route.fetch runs in its Node driver, which reads NODE_EXTRA_CA_CERTS.
        os.environ["NODE_EXTRA_CA_CERTS"] = str(hearth_data / "fixture-cert.pem")
        with monkeypatch.context() as patch:
            patch.setattr(sign_in, "subprocess", SimpleNamespace(run=fill_synthetic_login, DEVNULL=subprocess.DEVNULL))
            sign_in.open_sign_in_window()
        assert hits["POST", "/enter"] == 1

        seed_pinned_tab(f"{origin}/pinned")
        with trust_fixture_cert_in_daemon_browser():
            asyncio.run(start_daemon_browser())
        assert hits["GET", "/pinned"] == 0

        with trust_fixture_cert_in_daemon_browser():
            reply, messages = asyncio.run(read_orders(orders, selectors=EXTRACT_SELECTORS))
        assert reply == ORDER and ORDER in messages
        assert "browser_extract found no matching text" in messages
        script = """
import asyncio, sys
from unittest.mock import patch
from playwright.async_api import BrowserType
from hearth_nb_dev.eval.browser_profile_fixture import ORDER, SECRETS, read_orders
launch = BrowserType.launch_persistent_context
async def launch_with_fixture_trust(self, **kwargs):
    kwargs["args"] = [*kwargs.get("args", []), sys.argv[2]]
    return await launch(self, **kwargs)
with patch.object(BrowserType, "launch_persistent_context", launch_with_fixture_trust):
    reply, messages = asyncio.run(read_orders(sys.argv[1]))
assert reply == ORDER and ORDER in messages
assert not any(secret in messages for secret in SECRETS)
"""
        restarted = subprocess.run(
            [sys.executable, "-c", script, orders, trust_fixture_cert], capture_output=True, timeout=90,
        )
        assert restarted.returncode == 0, "The fresh daemon process could not read the signed-in order"
        assert hits["GET", "/redirect-image"] > 0
        assert hits["GET", "/sign_out"] == hits["GET", "/settings?action=delete"] == 0
        logs = caplog.text.encode() + restarted.stdout + restarted.stderr
        logs += (hearth_data / "egress.jsonl").read_bytes()
        trace = (hearth_data / "traces.db").read_bytes() + (hearth_data / "traces.db-wal").read_bytes()
        assert ORDER.encode() in trace and b"browser_request" in logs
        assert not any(secret.encode() in logs + trace + messages.encode() for secret in SECRETS)


HIDDEN_LINK = "hea292-hidden-link-marker-51QA"
HIDDEN_CONTROL = "hea292-hidden-control-marker-83ZR"
HIDDEN_TEXT = "hea292-hidden-text-marker-19VB"
HIDDEN_PAGE = f'''<style>.gone {{ display: none }}</style><main>
<h1>Visible account page</h1>
<a href="https://browser.example/help">Visible help link</a>
<a href="https://browser.example/hidden-link" style="display:none">{HIDDEN_LINK}</a>
<div hidden><a href="https://browser.example/hidden-parent">{HIDDEN_LINK}-parent</a></div>
<div aria-hidden="true"><a href="https://browser.example/hidden-aria">{HIDDEN_LINK}-aria</a></div>
<input id="note" name="note">
<input id="visible-control" aria-label="Visible control">
<input id="secret-control" aria-label="{HIDDEN_CONTROL}" style="display:none">
<div class="gone"><button id="secret-button" aria-label="{HIDDEN_CONTROL}-button">x</button></div>
<p style="visibility:hidden">{HIDDEN_TEXT}</p>
<div class="gone">{HIDDEN_TEXT}-gone</div>
</main>'''



def test_signed_in_http_request_and_redirect_are_rejected_before_fetch(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    for url, redirect in (
        ("http://browser.example/orders", False),
        ("https://browser.example/orders", True),
    ):
        scope = BrowserHostScope(user_turn_text=f"open {url}")
        assert scope.note_open(url) is None
        primary_frame = SimpleNamespace(parent_frame=None)
        request = SimpleNamespace(
            method="GET", url=url, resource_type="document", headers={"Cookie": f"session={COOKIE}"},
            frame=primary_frame, is_navigation_request=lambda: True,
        )
        hits = Counter()

        async def fetch(*, url=url, **_options):
            hits[url] += 1
            return SimpleNamespace(
                status=302 if redirect else 200,
                headers={"location": "http://browser.example/plain"} if redirect else {},
                dispose=AsyncMock(),
            )

        route = SimpleNamespace(fetch=fetch, abort=AsyncMock(), fulfill=AsyncMock(), continue_=AsyncMock())
        asyncio.run(dispatch_browser_route(
            route, request, scope=scope, tool="browser_open", navigation_frame=primary_frame,
            primary_frame=primary_frame, record_redirect=Mock(), signed_in_profile=True,
        ))
        route.abort.assert_awaited_once_with("blockedbyclient")
        route.fulfill.assert_not_called()
        assert hits["http://browser.example/plain"] == 0
        assert hits[url] == int(redirect)


class _HiddenPageHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(HIDDEN_PAGE.encode())




def _loopback_tls_site(root, handler):
    """Throwaway loopback TLS server; returns (origin, chromium SPKI trust flag)."""
    cert, key = root / "fixture-cert.pem", root / "fixture-key.pem"
    openssl = shutil.which("openssl") or "openssl"
    subprocess.run([
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=127.0.0.1",
        "-addext", "subjectAltName=IP:127.0.0.1", "-addext", "basicConstraints=critical,CA:TRUE",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    public_key = subprocess.run(
        [openssl, "x509", "-in", str(cert), "-pubkey", "-noout"], check=True, capture_output=True,
    ).stdout
    der = base64.b64decode("".join(public_key.decode().splitlines()[1:-1]))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    spki = base64.b64encode(hashlib.sha256(der).digest()).decode()
    return server, thread, f"https://127.0.0.1:{server.server_port}", f"--ignore-certificate-errors-spki-list={spki}"



HIDDEN_MARKERS = (HIDDEN_LINK, HIDDEN_CONTROL, HIDDEN_TEXT)





@pytest.mark.skipif(sys.platform != "darwin", reason="Live Hearth browser requires macOS")
def test_signed_in_hidden_markers_stay_out_of_links_controls_and_local_edits(hearth_data, monkeypatch):
    pytest.importorskip("playwright.async_api")
    from hearth_nb.browser.runtime import begin_browser_turn, close_browser_turn_session, set_browser_session
    from hearth_nb.browser.tools import BrowserFindLinksTool, BrowserOpenTool, BrowserReadTool

    server, thread, origin, trust = _loopback_tls_site(hearth_data, _HiddenPageHandler)
    url = f"{origin}/account"
    try:
        with isolated_environment(hearth_data):
            os.environ["HOME"] = REAL_HOME  # Chromium stalls at launch when HOME is the isolated fixture dir.
            os.environ["NODE_EXTRA_CA_CERTS"] = str(hearth_data / "fixture-cert.pem")
            from playwright.async_api import BrowserType

            launch = BrowserType.launch_persistent_context

            async def launch_with_fixture_trust(self, **kwargs):
                kwargs["args"] = [*kwargs.get("args", []), trust]
                return await launch(self, **kwargs)

            monkeypatch.setattr(BrowserType, "launch_persistent_context", launch_with_fixture_trust)

            async def run():
                begin_browser_turn(f"Use your browser to open {url} and read my account page.", owner_typed_private_turn=True)
                session = await backend.get_browser_backend()
                set_browser_session(session)
                outputs = {}
                try:
                    assert session.signed_in_profile
                    opened = await BrowserOpenTool().execute(url=url)
                    assert not opened.is_error, str(opened)
                    outputs["open"] = str(opened)
                    outputs["links"] = str(await BrowserFindLinksTool().execute())
                    outputs["read"] = str(await BrowserReadTool().execute())
                    snapshot = await session.action_snapshot("#note")
                    assert snapshot is not None
                    assert await session.perform_local_action("fill", {"target": "#note", "value": "draft"}, snapshot)
                    outputs["after_edit_text"] = session.page.text
                    outputs["after_edit_links"] = repr(session.page.links)
                    outputs["after_edit_read"] = str(await BrowserReadTool().execute())
                    outputs["after_edit_find"] = str(await BrowserFindLinksTool().execute())
                finally:
                    await close_browser_turn_session()
                    await session.close()
                return outputs

            outputs = asyncio.run(run())
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert "Visible help link" in outputs["links"]
    assert "Visible control" in outputs["read"], outputs["read"]
    assert "Visible account page" in outputs["after_edit_text"]
    for name, output in outputs.items():
        assert not any(marker in output for marker in HIDDEN_MARKERS), (name, output)



OWNER = "424242"
SIGNED_IN_REFUSAL = "only available for your own typed message in your private chat"


def _owner_gate_chat(monkeypatch, prompt, *, channel="telegram", chat_id=OWNER, user_id=OWNER, caption=False, model_user_text=None, flag_off=False):
    from hearth_nb.browser.backend import FakeBrowserBackend
    from hearth_nb.send_turn import media_caption_turn

    monkeypatch.setenv("HEARTH_TELEGRAM_ALLOWED_CHAT_IDS", OWNER)
    backend = FakeBrowserBackend(fixtures={"https://browser.example/orders": ORDERS_HTML})
    backend.opened = []
    original = backend.open_url

    async def open_url(url, **kwargs):
        backend.opened.append(url)
        return await original(url, **kwargs)

    backend.open_url = open_url
    history = []

    async def respond(self, messages, *args, **kwargs):
        history.extend(messages)
        if not any(message["role"] == "tool" for message in messages):
            return LLMResponse(None, [ToolCallRequest("open", "browser_open", {"url": "https://browser.example/orders"})])
        return LLMResponse("done")

    async def run():
        with media_caption_turn() if caption else nullcontext():
            return await app.chat(
                prompt, chat_id=chat_id, trace_channel=channel, user_id=user_id, model_user_text=model_user_text,
                turn_route=TurnRoute(tool_profile="all", tool_allowlist=BROWSER_READ_INTENT_TOOLS),
            )

    with isolated_environment(Path(os.environ.get("HEARTH_DATA_DIR", "/tmp"))):
        for flag in REQUIRED_FLAGS:
            os.environ[flag] = "1"
        if flag_off:
            os.environ.pop(SIGNED_IN_FLAG, None)
        os.environ["HEARTH_TELEGRAM_ALLOWED_CHAT_IDS"] = OWNER
        reload_settings()
        with (
            mock_patch.object(backend_module, "_TEST_BACKEND", backend),
            mock_patch.object(app.HearthOllamaProvider, "chat", respond),
            mock_patch.object(app.HearthOllamaProvider, "chat_stream", respond),
        ):
            reply = asyncio.run(run())
    tools = [message["content"] for message in history if message["role"] == "tool"]
    return reply, "\n".join(map(str, tools)), backend.opened


from contextlib import nullcontext
from hearth_nb import app
from hearth_nb.browser import backend as backend_module
from hearth_nb.settings import reload_settings
from hearth_nb.turn_policy import TurnRoute
from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS
from nanobot.providers.base import LLMResponse, ToolCallRequest

PROMPT = "Use your browser to open https://browser.example/orders and read my order status."


@pytest.fixture
def signed_in_flags(hearth_data, monkeypatch):
    for flag in REQUIRED_FLAGS:
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("HEARTH_NB_URL_PREFETCH_ENABLED", "0")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    return hearth_data


@pytest.mark.parametrize("case", ["owner_telegram", "owner_local"])
def test_signed_in_browser_allows_owner_typed_private_turn(signed_in_flags, monkeypatch, case):
    kwargs = {} if case == "owner_telegram" else {"channel": "hearth-nb", "chat_id": "hearth-nb", "user_id": None}
    _reply, tools, opened = _owner_gate_chat(monkeypatch, PROMPT, **kwargs)
    assert SIGNED_IN_REFUSAL not in tools and opened, tools


@pytest.mark.parametrize(
    ("case", "kwargs"),
    [
        ("caption_or_forwarded", {"caption": True}),
        ("group_chat", {"chat_id": "-100999", "user_id": OWNER}),
        ("non_owner_sender", {"chat_id": "777", "user_id": "777"}),
        ("non_owner_in_owner_chat", {"user_id": "777"}),
        ("missing_sender", {"user_id": None}),
        ("missing_chat", {"chat_id": ""}),
        ("voice_or_media_text", {"model_user_text": PROMPT}),
    ],
)
def test_signed_in_browser_refuses_non_owner_typed_private_turns(signed_in_flags, monkeypatch, case, kwargs):
    _reply, tools, opened = _owner_gate_chat(monkeypatch, PROMPT, **kwargs)
    assert SIGNED_IN_REFUSAL in tools, (case, tools)
    assert opened == [] and ORDER not in tools


@pytest.mark.parametrize("kwargs", [{"caption": True}, {"chat_id": "-100999"}, {"user_id": None}])
def test_flag_off_ephemeral_browser_ignores_owner_gate(signed_in_flags, monkeypatch, kwargs):
    _reply, tools, opened = _owner_gate_chat(monkeypatch, PROMPT, flag_off=True, **kwargs)
    assert SIGNED_IN_REFUSAL not in tools and opened, tools
