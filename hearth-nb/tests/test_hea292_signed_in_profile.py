"""Private profile lifecycle, synthetic sign-in, and restart coverage for HEA-292."""

import asyncio
import base64
import hashlib
import json
import shutil
import ssl
import os
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch as mock_patch
from urllib.parse import parse_qs

import pytest

from hearth_nb.browser import backend, profile, sign_in
from hearth_nb.browser.handoff import ACCOUNT_CHANGE
from hearth_nb.browser.route_policy import dispatch_browser_route
from hearth_nb.browser.scope import BrowserHostScope
from hearth_nb.tools.file_search import path_allowed_for_read
from hearth_nb_dev.eval.browser_profile_fixture import (
    COOKIE, EXTRACT_SELECTORS, ORDER, ORDERS_HTML, PASSWORD, SECRETS, TOKEN, isolated_environment,
    probe_signed_in_profile, probe_site_inventory, read_orders, write_cookie_store,
)

REAL_HOME = str(Path.home())
SIGNED_IN_FLAG = "HEARTH_NB_BROWSER_SIGNED_IN_PROFILE_ENABLED"
REQUIRED_FLAGS = ("HEARTH_NB_BROWSER_ENABLED", "HEARTH_NB_BROWSER_ACTIONS_ENABLED", SIGNED_IN_FLAG)
KEYCHAIN_OVERRIDES = {"--use-mock-keychain", "--password-store=basic"}


@pytest.fixture
def hearth_data(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(root))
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


@pytest.fixture
def site_inventory_enabled(hearth_data, monkeypatch):
    for flag in REQUIRED_FLAGS:
        monkeypatch.setenv(flag, "1")
    snapshot = Mock(return_value=f"{os.getpid()} python\n".encode())
    monkeypatch.setattr(profile, "_process_snapshot", snapshot)
    return snapshot


def test_site_inventory_eval_fixture():
    checks = probe_site_inventory()
    assert all(checks.values()), checks


def test_site_inventory_reads_chromium_v24_schema(site_inventory_enabled):
    import sqlite3
    from contextlib import closing

    # Use Chromium's v24 column order and unique index with synthetic data.
    with profile.lock_signed_in_profile() as path:
        store = path / "Default" / "Cookies"
        with closing(sqlite3.connect(store)) as db, db:
            db.executescript("""
                CREATE TABLE cookies (
                    creation_utc INTEGER NOT NULL, host_key TEXT NOT NULL,
                    top_frame_site_key TEXT NOT NULL, name TEXT NOT NULL,
                    value TEXT NOT NULL, encrypted_value BLOB NOT NULL,
                    path TEXT NOT NULL, expires_utc INTEGER NOT NULL,
                    is_secure INTEGER NOT NULL, is_httponly INTEGER NOT NULL,
                    last_access_utc INTEGER NOT NULL, has_expires INTEGER NOT NULL,
                    is_persistent INTEGER NOT NULL, priority INTEGER NOT NULL,
                    samesite INTEGER NOT NULL, source_scheme INTEGER NOT NULL,
                    source_port INTEGER NOT NULL, last_update_utc INTEGER NOT NULL,
                    source_type INTEGER NOT NULL, has_cross_site_ancestor INTEGER NOT NULL
                );
                CREATE UNIQUE INDEX cookies_unique_index ON cookies (
                    host_key, top_frame_site_key, has_cross_site_ancestor, name, path, source_scheme, source_port
                );
            """)
            db.execute("INSERT INTO cookies VALUES (1, '.SHOP.Example', '', 'session', '', ?, '/', ?, "
                       "1, 1, 1, 1, 1, 1, -1, 2, 443, 1, 0, 0)", (b"synthetic-cookie-value", 2**63 - 1))

    assert profile.list_signed_in_sites() == profile.SiteInventory("ok", ("shop.example",))


def test_site_inventory_opt_in_precedes_profile_access(site_inventory_enabled, monkeypatch):
    monkeypatch.delenv(SIGNED_IN_FLAG)
    assert profile.list_signed_in_sites() == profile.SiteInventory("disabled")
    site_inventory_enabled.assert_not_called()
    assert not profile.signed_in_profile_path().exists()


@pytest.mark.parametrize("page_size,value_size,wal", [(4096, 32, False), (512, 620, True), (4096, 8300, False)])
def test_site_inventory_never_reads_cookie_value_ranges(site_inventory_enabled, monkeypatch, page_size, value_size, wal):
    import re
    import sqlite3
    from contextlib import closing

    expires = 14_000_000_000_000_000
    monkeypatch.setattr(profile.time, "time_ns", lambda: (expires - 11_644_473_600_000_000) * 1000)
    raw_rows = [(".SHOP.Example", "~" * value_size, b"\xfe" * value_size, expires + 1),
                ("shop.example", "~" * value_size, b"\xfe" * value_size, expires + 1),
                ("mail.example", "~" * value_size, b"\xfe" * value_size, expires + 1),
                ("expired.example", "~" * value_size, b"\xfe" * value_size, expires),
                ("session.example", "~" * value_size, b"\xfe" * value_size, 0)]
    with profile.lock_signed_in_profile() as path:
        store = write_cookie_store(path, raw_rows, page_size=page_size)
        if wal:
            with closing(sqlite3.connect(store)) as db:
                assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        assert profile.list_signed_in_sites() == profile.SiteInventory("busy")
    before = store.read_bytes()
    prefs = path / "Default" / "Preferences"
    preferences = prefs.stat()
    secret_ranges = [match.span() for match in re.finditer(rb"~{4,}|\xfe{4,}", before)]
    assert len(secret_ranges) >= 10
    real_pread = os.pread
    reads = []

    def observed_read(fd, count, offset):
        assert os.fstat(fd).st_ino == store.stat().st_ino
        reads.append((offset, offset + count))
        return real_pread(fd, count, offset)

    monkeypatch.setattr(profile.os, "pread", observed_read)
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok", ("mail.example", "shop.example"))
    assert reads and all(end <= lo or start >= hi for start, end in reads for lo, hi in secret_ranges)
    assert store.read_bytes() == before
    assert prefs.stat().st_mtime_ns == preferences.st_mtime_ns


@pytest.mark.parametrize("hazard", ["SingletonLock", "Cookies-wal", "symlink", "hardlink", "malformed"])
def test_site_inventory_refuses_unsafe_store(site_inventory_enabled, monkeypatch, hazard):
    with profile.lock_signed_in_profile() as path:
        store = write_cookie_store(path, [])
        if hazard == "SingletonLock":
            (path / hazard).symlink_to("synthetic-dead-pid")
        elif hazard == "Cookies-wal":
            store.with_name(hazard).touch()
        elif hazard in ("symlink", "hardlink"):
            moved = store.rename(store.with_name("other"))
            if hazard == "symlink":
                store.symlink_to(moved)
            else:
                os.link(moved, store)
        else:
            store.write_bytes(b"not sqlite")
    read = Mock(wraps=os.pread)
    monkeypatch.setattr(profile.os, "pread", read)
    expected = "busy" if hazard == "SingletonLock" else "unavailable"
    assert profile.list_signed_in_sites() == profile.SiteInventory(expected)
    if hazard != "malformed":
        read.assert_not_called()


def test_inventory_recovers_after_ordinary_sign_in_failure(site_inventory_enabled, monkeypatch):
    def missing_executable():
        raise FileNotFoundError("synthetic Chromium")

    monkeypatch.setattr(sign_in, "chromium_executable", missing_executable)
    with pytest.raises(FileNotFoundError):
        sign_in.open_sign_in_window()
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok")


def test_inventory_rejects_cookie_store_replacement(site_inventory_enabled, monkeypatch):
    with profile.lock_signed_in_profile() as path:
        store = write_cookie_store(path, [])
    previous_inode = store.stat().st_ino
    real_pread = os.pread

    def replace_then_read(fd, count, offset):
        assert os.fstat(fd).st_ino == previous_inode
        if offset == 0:
            store.rename(store.with_name("old-store"))
            store.write_bytes(b"synthetic replacement")
        return real_pread(fd, count, offset)

    monkeypatch.setattr(profile.os, "pread", replace_then_read)
    assert profile.list_signed_in_sites() == profile.SiteInventory("unavailable")


def test_macos_process_snapshot_uses_kernel_names(monkeypatch):
    monkeypatch.setattr(profile, "sys", SimpleNamespace(platform="darwin"))
    run = Mock(return_value=SimpleNamespace(stdout=b"42 Chromium\n"))
    monkeypatch.setattr(profile.subprocess, "run", run)
    assert profile._process_snapshot() == b"42 Chromium\n"
    assert run.call_args.args[0][-4:] == ["-o", "pid=", "-o", "ucomm="]


@pytest.mark.parametrize("process", [b"Chromium", b"(Chromium)", b"node", b""])
def test_inventory_refuses_after_failed_driver_teardown(site_inventory_enabled, hearth_data, monkeypatch, process):
    root = hearth_data / "synthetic-\u00e9"
    root.mkdir()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(root))
    session = backend.PlaywrightBrowserBackend(signed_in=True)
    session._profile_lock.enter_context(profile.lock_signed_in_profile())
    session._playwright = SimpleNamespace(stop=AsyncMock(side_effect=RuntimeError("synthetic teardown failure")))
    with pytest.raises(RuntimeError, match="Could not close the signed-in Hearth browser securely"):
        asyncio.run(session.close())
    if process:
        site_inventory_enabled.return_value += b"84 " + process + b"\n"
    else:
        site_inventory_enabled.return_value = b""
    monkeypatch.setattr(profile, "_process_executable", lambda pid: b"/synthetic/playwright/driver/node")
    assert profile.list_signed_in_sites() == profile.SiteInventory("busy")
    site_inventory_enabled.return_value = f"{os.getpid()} python\n".encode()
    assert profile.list_signed_in_sites() == profile.SiteInventory("ok")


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
