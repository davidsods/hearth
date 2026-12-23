"""Opt-in macOS login-Keychain checks and hermetic launcher cleanup tests."""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TypeVar

import pytest

from hearth_nb.keychain import (
    GOOGLE_OAUTH_SERVICE,
    delete_secret,
    get_secret,
    set_backend_for_tests,
    set_secret,
)

_ACCOUNT = os.environ.get("HEARTH_KEYCHAIN_PROBE_ACCOUNT", "")
_ACCOUNT_PATTERN = r"synthetic-hea260-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_PROBE_SCRIPT = Path(__file__).resolve().parents[2] / "scripts/hearth-nb-keychain-live-probe.sh"
_Result = TypeVar("_Result")


def _run_backend(operation: Callable[..., _Result], *args: str) -> _Result:
    try:
        return operation(*args)
    except BaseException as error:
        interrupted = isinstance(error, KeyboardInterrupt)
    # Report from a frame without the secret or the backend exception, even with --full-trace.
    if interrupted:
        raise KeyboardInterrupt
    pytest.fail("Synthetic Keychain backend operation failed", pytrace=False)


def _roundtrip_matches(prefix: str) -> bool:
    value = f"{prefix}-{uuid.uuid4().hex}"
    try:
        set_secret(GOOGLE_OAUTH_SERVICE, _ACCOUNT, value)
        return get_secret(GOOGLE_OAUTH_SERVICE, _ACCOUNT) == value
    finally:
        delete_secret(GOOGLE_OAUTH_SERVICE, _ACCOUNT)


@pytest.mark.skipif(
    sys.platform != "darwin"
    or os.environ.get("HEARTH_KEYCHAIN_LIVE") != "1"
    or not re.fullmatch(_ACCOUNT_PATTERN, _ACCOUNT),
    reason="requires macOS and the opt-in hearth-nb-keychain-live-probe.sh launcher",
)
class TestLiveKeychain:
    def test_security_framework_roundtrip(self) -> None:
        set_backend_for_tests(None)
        if not _run_backend(_roundtrip_matches, "synthetic"):
            pytest.fail("Synthetic Keychain round trip returned an unexpected value", pytrace=False)
        if _run_backend(get_secret, GOOGLE_OAUTH_SERVICE, _ACCOUNT) is not None:
            pytest.fail("Synthetic Keychain item remained after deletion", pytrace=False)

    def test_security_framework_get_missing_returns_none(self) -> None:
        set_backend_for_tests(None)
        if _run_backend(get_secret, GOOGLE_OAUTH_SERVICE, f"{_ACCOUNT}-missing") is not None:
            pytest.fail("Missing synthetic Keychain item returned a value", pytrace=False)

    def test_launchagent_style_read_uses_same_interpreter_path(self) -> None:
        """Use the same trusted interpreter to store and read the synthetic item."""
        set_backend_for_tests(None)
        if not _run_backend(_roundtrip_matches, "synthetic-launchd"):
            pytest.fail("Trusted interpreter read returned an unexpected Keychain value", pytrace=False)


@pytest.fixture
def probe_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uname = bin_dir / "uname"
    uname.write_text("#!/bin/sh\nprintf 'Darwin\\n'\n", encoding="utf-8")
    uname.chmod(0o700)
    return {
        "PATH": os.pathsep.join((str(bin_dir), os.defpath)),
        "HOME": str(tmp_path / "home"),
        "HEARTH_KEYCHAIN_LIVE": "1",
        "HEARTH_NB_PYTHON": sys.executable,
    }


@pytest.fixture
def launchagent_plist(probe_env: dict[str, str]) -> Path:
    plist = Path(probe_env["HOME"]) / "Library/LaunchAgents/com.hearth.nb.plist"
    plist.parent.mkdir(parents=True)
    return plist


@pytest.fixture
def mktemp_called(tmp_path: Path, probe_env: dict[str, str]) -> Path:
    marker = tmp_path / "mktemp-called"
    mktemp = tmp_path / "bin" / "mktemp"
    mktemp.write_text('#!/bin/sh\n: > "$PROBE_TEST_MKTEMP_CALLED"\nexit 1\n', encoding="utf-8")
    mktemp.chmod(0o700)
    probe_env["PROBE_TEST_MKTEMP_CALLED"] = str(marker)
    return marker


@pytest.mark.parametrize("root", ["default", "data-dir", "app-support", "launchagent"])
@pytest.mark.parametrize("temp_alias", ["direct", "symlink", "case"])
def test_probe_rejects_production_temp_parent_before_mktemp(
    tmp_path: Path, probe_env: dict[str, str], launchagent_plist: Path, mktemp_called: Path,
    root: str, temp_alias: str,
) -> None:
    default_data = Path(probe_env["HOME"]) / "Library/Application Support/Hearth/data"
    app_support = tmp_path / "configured-support"
    configured_data = app_support / "data" if root == "app-support" else tmp_path / "configured-data"
    default_data.mkdir(parents=True)
    configured_data.mkdir(parents=True)
    prod_data = default_data if root == "default" else configured_data
    overrides = {}
    if root == "data-dir":
        overrides["HEARTH_DATA_DIR"] = configured_data.name
    if root == "app-support":
        support_link = tmp_path / "support-link"
        support_link.symlink_to(app_support, target_is_directory=True)
        overrides["HEARTH_APP_SUPPORT"] = support_link.name
    if root == "launchagent":
        saved_data = configured_data
        plist_format = plistlib.FMT_XML
        if temp_alias == "symlink":
            saved_data = tmp_path / "saved-data-link"
            saved_data.symlink_to(configured_data, target_is_directory=True)
            plist_format = plistlib.FMT_BINARY
        launchagent_plist.write_bytes(plistlib.dumps(
            {"EnvironmentVariables": {"HEARTH_DATA_DIR": str(saved_data)}}, fmt=plist_format,
        ))
    temp_parent = prod_data
    if temp_alias == "symlink":
        nested = prod_data / "nested"
        nested.mkdir()
        temp_parent = tmp_path / "temp-link"
        temp_parent.symlink_to(nested, target_is_directory=True)
    if temp_alias == "case":
        temp_parent = prod_data.with_name(prod_data.name.upper())
        temp_parent.mkdir(exist_ok=True)

    result = subprocess.run(
        ["/bin/bash", str(_PROBE_SCRIPT)],
        cwd=tmp_path,
        env={
            **probe_env,
            **overrides,
            "TMPDIR": str(temp_parent.relative_to(tmp_path)),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "TMPDIR is inside a production Hearth data directory" in result.stderr
    assert not mktemp_called.exists()


@pytest.mark.parametrize("invalid_plist", ["malformed", "fifo", "symlink", "relative-data-dir"])
def test_probe_fails_closed_if_launchagent_plist_is_unsafe(
    tmp_path: Path, probe_env: dict[str, str], launchagent_plist: Path, mktemp_called: Path, invalid_plist: str,
) -> None:
    if invalid_plist == "malformed":
        launchagent_plist.write_bytes(b'<?xml version="1.0"?><plist>')
    elif invalid_plist == "fifo":
        os.mkfifo(launchagent_plist)
    elif invalid_plist == "symlink":
        launchagent_plist.symlink_to(tmp_path / "absent.plist")
    else:
        launchagent_plist.write_bytes(plistlib.dumps({"EnvironmentVariables": {"HEARTH_DATA_DIR": "relative"}}))

    result = subprocess.run(
        ["/bin/bash", str(_PROBE_SCRIPT)],
        cwd=tmp_path,
        env={**probe_env, "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "cannot safely read the LaunchAgent data directory" in result.stderr
    assert not mktemp_called.exists()


@pytest.mark.parametrize("use_plutil", [
    pytest.param(True, id="plutil", marks=pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS plutil")),
    pytest.param(False, id="python"),
])
def test_probe_rejects_launchagent_plist_with_two_top_level_dicts(
    tmp_path: Path, probe_env: dict[str, str], launchagent_plist: Path, mktemp_called: Path, use_plutil: bool,
) -> None:
    saved_data = tmp_path / "saved-data"
    temp_parent = saved_data / "tmp"
    temp_parent.mkdir(parents=True)
    payload = plistlib.dumps({"EnvironmentVariables": {"HEARTH_DATA_DIR": str(saved_data)}})
    launchagent_plist.write_bytes(payload.replace(b"</plist>", b"<dict/>\n</plist>"))

    bin_dir = tmp_path / "bin"
    dirname = shutil.which("dirname", path=probe_env["PATH"])
    assert dirname is not None
    (bin_dir / "dirname").symlink_to(dirname)
    if use_plutil:
        (bin_dir / "plutil").symlink_to("/usr/bin/plutil")

    result = subprocess.run(
        ["/bin/bash", str(_PROBE_SCRIPT)],
        cwd=tmp_path,
        env={**probe_env, "PATH": str(bin_dir), "TMPDIR": str(temp_parent)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert not mktemp_called.exists()
    assert "cannot safely read the LaunchAgent data directory" in result.stderr


@pytest.mark.parametrize("interrupt", [signal.SIGINT, signal.SIGTERM], ids=["INT", "TERM"])
def test_probe_cleans_up_when_mktemp_is_interrupted(
    tmp_path: Path, probe_env: dict[str, str], interrupt: signal.Signals,
) -> None:
    probe_parent = tmp_path / "temp"
    probe_parent.mkdir()
    mktemp = tmp_path / "bin" / "mktemp"
    mktemp.write_text(
        '#!/bin/sh\n'
        'dir="${2%XXXXXX}stub"\n'
        'mkdir "$dir" || exit 1\n'
        'kill -s "$PROBE_TEST_SIGNAL" 0\n'
        'printf "%s\\n" "$dir"\n',
        encoding="utf-8",
    )
    mktemp.chmod(0o700)
    stub = tmp_path / "bin" / "python"
    stub.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = -I ]; then exec "$PROBE_TEST_PYTHON" "$@"; fi\n'
        'echo "Unexpected probe interpreter invocation" >&2\nexit 1\n',
        encoding="utf-8",
    )
    stub.chmod(0o700)
    result = subprocess.run(
        ["/bin/bash", str(_PROBE_SCRIPT)],
        cwd=tmp_path,
        env={
            **probe_env,
            "TMPDIR": str(probe_parent),
            "HEARTH_NB_PYTHON": str(stub),
            "PROBE_TEST_PYTHON": sys.executable,
            "PROBE_TEST_SIGNAL": interrupt.name.removeprefix("SIG"),
        },
        start_new_session=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 128 + interrupt, (result.stdout, result.stderr)
    assert "Unexpected probe interpreter invocation" not in result.stderr
    assert not list(probe_parent.iterdir())


@pytest.mark.parametrize(("trace_args", "error_type", "exit_code"), [
    (("--showlocals",), "RuntimeError", 1),
    (("--showlocals", "--full-trace"), "RuntimeError", 1),
    (("--showlocals", "--full-trace"), "KeyboardInterrupt", 2),
], ids=["showlocals", "showlocals-full-trace", "interrupt-full-trace"])
@pytest.mark.parametrize("probe_method", [
    "test_security_framework_roundtrip", "test_launchagent_style_read_uses_same_interpreter_path",
])
def test_probe_backend_error_redacts_secret(
    tmp_path: Path, trace_args: tuple[str, ...], error_type: str, exit_code: int, probe_method: str,
) -> None:
    test_file = tmp_path / "test_backend_error.py"
    test_file.write_text(
        f"""
import runpy

from hearth_nb.keychain.memory import MemoryKeychainBackend


class FailingBackend(MemoryKeychainBackend):
    def set(self, service, account, value):
        raise {error_type}(value)


def test_backend_error(monkeypatch):
    probe = getattr(runpy.run_path({__file__!r})["TestLiveKeychain"](), {probe_method!r})
    monkeypatch.setitem(probe.__globals__, "_ACCOUNT", "synthetic-probe-account")
    install_backend = probe.__globals__["set_backend_for_tests"]
    monkeypatch.setitem(probe.__globals__, "set_backend_for_tests", lambda _: install_backend(FailingBackend()))
    probe()
""",
        encoding="utf-8",
    )
    source = _PROBE_SCRIPT.parents[1] / "hearth-nb/src"
    result = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", *trace_args, str(test_file)],
        cwd=tmp_path,
        env={"PATH": os.defpath, "HOME": str(tmp_path), "PYTHONPATH": str(source)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    output = result.stdout + result.stderr
    if re.search(r"synthetic-(?:launchd-)?[0-9a-f]{32}", output):
        pytest.fail("Pytest exposed the synthetic Keychain value", pytrace=False)
    assert result.returncode == exit_code, output
    if exit_code == 1:
        assert "Synthetic Keychain backend operation failed" in output


@pytest.mark.parametrize(
    "interrupt", [signal.SIGINT, signal.SIGTERM, signal.SIGKILL], ids=["INT", "TERM", "pytest-killed"],
)
def test_interrupted_probe_cleans_up_without_touching_production(
    tmp_path: Path, probe_env: dict[str, str], interrupt: signal.Signals,
) -> None:
    home = Path(probe_env["HOME"])
    prod_data = home / "Library/Application Support/Hearth/data"
    prod_data.mkdir(parents=True)
    existing_file = prod_data / "existing.txt"
    existing_file.write_text("synthetic production sentinel", encoding="utf-8")
    probe_parent = tmp_path / "temp"
    probe_parent.mkdir()

    stub = tmp_path / "bin" / "python"
    stub.write_text('#!/bin/sh\nexec "$PROBE_TEST_PYTHON" "$PROBE_TEST_DRIVER" "$@"\n', encoding="utf-8")
    stub.chmod(0o700)
    driver = tmp_path / "driver.py"
    driver.write_text(
        """
import os
import signal
import sys
from pathlib import Path
from types import ModuleType

state = Path(os.environ["PROBE_TEST_STATE"])
if "-m" in sys.argv:
    data = Path(os.environ["HEARTH_DATA_DIR"])
    assert data != Path(os.environ["HOME"]) / "Library/Application Support/Hearth/data"
    assert data == Path.cwd() / "data"
    assert "HEARTH_HEARTH_DB" not in os.environ
    assert "HEARTH_NB_KEYCHAIN_DATA_PROTECTION" not in os.environ

    (data / ".keychain-probe").touch()
    (state / os.environ["HEARTH_KEYCHAIN_PROBE_ACCOUNT"]).touch()
    (state / "pid").write_text(str(os.getpid()), encoding="utf-8")
    (state / "ready").touch()
    while True:
        signal.pause()
else:
    keychain = ModuleType("hearth_nb.keychain")
    keychain.GOOGLE_OAUTH_SERVICE = "hearth-google-oauth"

    def delete_secret(service, account):
        assert service == "hearth-google-oauth"
        try:
            os.kill(int((state / "pid").read_text(encoding="utf-8")), 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("cleanup ran while pytest was still alive")
        (state / account).unlink()

    keychain.delete_secret = delete_secret
    sys.modules[keychain.__name__] = keychain
    exec(sys.argv[sys.argv.index("-c") + 1])
""",
        encoding="utf-8",
    )
    state = tmp_path / "fake-keychain"
    state.mkdir()

    with subprocess.Popen(
        ["/bin/bash", str(_PROBE_SCRIPT)],
        cwd=tmp_path,
        env={
            **probe_env,
            "TMPDIR": probe_parent.name,
            "HEARTH_DATA_DIR": str(prod_data),
            "HEARTH_HEARTH_DB": str(prod_data / "hearth.db"),
            "HEARTH_NB_KEYCHAIN_DATA_PROTECTION": "1",
            "HEARTH_NB_PYTHON": str(stub),
            "PROBE_TEST_PYTHON": sys.executable,
            "PROBE_TEST_DRIVER": str(driver),
            "PROBE_TEST_STATE": str(state),
        },
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            deadline = time.monotonic() + 10
            while not (state / "ready").exists() and proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (state / "ready").is_file()
            [marker] = probe_parent.glob("hearth-keychain-probe.*/data/.keychain-probe")
            [item] = state.glob("synthetic-*")
            assert re.fullmatch(_ACCOUNT_PATTERN, item.name)

            if interrupt == signal.SIGKILL:
                os.kill(int((state / "pid").read_text(encoding="utf-8")), interrupt)
            else:
                proc.send_signal(interrupt)
            stdout, stderr = proc.communicate(timeout=10)
            assert proc.returncode == 128 + interrupt, (stdout, stderr)
            assert "cleanup failed" not in stderr
        finally:
            # The fake writer can still hold the pipes open after the launcher exits.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)

    assert list(prod_data.iterdir()) == [existing_file]
    assert existing_file.read_text(encoding="utf-8") == "synthetic production sentinel"
    assert not marker.exists()
    assert not list(probe_parent.iterdir())
    assert not item.exists()
