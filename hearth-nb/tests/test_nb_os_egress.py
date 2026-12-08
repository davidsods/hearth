"""HEA-242 OS-level egress enforcement (hermetic + macOS live probes)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_NB_SRC = _REPO_ROOT / "hearth-nb" / "src"
_WRAP = _REPO_ROOT / "scripts" / "hearth-nb-os-egress-wrap.sh"


def test_os_egress_flag_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_OS_EGRESS_ENFORCE", raising=False)
    from hearth_nb.os_egress import os_egress_enforce_enabled

    assert os_egress_enforce_enabled() is False


@pytest.mark.parametrize("value", ("1", "true", "YES", "on"))
def test_os_egress_flag_explicit_on(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HEARTH_NB_OS_EGRESS_ENFORCE", value)
    from hearth_nb.os_egress import os_egress_enforce_enabled

    assert os_egress_enforce_enabled() is True


def test_render_sandbox_profile_denies_unknown_remote() -> None:
    from hearth_nb.os_egress import render_sandbox_profile

    text = render_sandbox_profile(frozenset({"203.0.113.10"}))
    assert "(deny network-outbound)" in text
    assert '(allow network-outbound (local ip "*"))' in text
    assert '(allow network-outbound (remote ip "203.0.113.10"))' in text
    assert "api.openai.com" not in text


def test_baseline_hosts_include_telegram_and_search() -> None:
    from hearth_nb.os_egress import baseline_infrastructure_hosts

    hosts = baseline_infrastructure_hosts()
    assert "api.telegram.org" in hosts
    assert "duckduckgo.com" in hosts


def test_write_profile_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    from hearth_nb.os_egress import write_sandbox_profile

    path = write_sandbox_profile(tmp_path / "os-egress.sb")
    text = path.read_text(encoding="utf-8")
    assert "(version 1)" in text
    assert path.is_file()


def test_egress_blocked_rows_skipped_by_summarize(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    log = tmp_path / "egress.jsonl"
    log.write_text(
        json.dumps(
            {
                "kind": "egress_blocked",
                "ts": "2026-12-08T00:00:00Z",
                "host": "evil.example",
                "port": 443,
                "layer": "os",
                "source": "os-egress",
                "engine": "nb",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    from hearth_nb.egress_policy import summarize

    assert summarize(str(log)) == 0
    out = capsys.readouterr().out
    assert "LOGGED" in out
    assert "EGRESS_FAIL" not in out


def test_enforce_refusal_appends_egress_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.setenv("HEARTH_NB_EGRESS_ENFORCE_ENABLED", "1")

    from hearth_nb.egress import maybe_install_egress_hooks
    from hearth_nb.egress_enforce import EgressRefusedError, uninstall_egress_enforce_for_tests

    maybe_install_egress_hooks()
    uninstall_egress_enforce_for_tests()
    maybe_install_egress_hooks()
    with pytest.raises(EgressRefusedError):
        import socket

        socket.create_connection(("api.openai.com", 443), timeout=0.1)
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert any(row.get("kind") == "egress_blocked" for row in rows)


def test_nb_test_plist_enables_os_egress_wrap() -> None:
    plist = (_REPO_ROOT / "scripts/com.hearth.nb-test.plist.template").read_text(
        encoding="utf-8"
    )
    assert "hearth-nb-os-egress-wrap.sh" in plist
    assert "HEARTH_NB_OS_EGRESS_ENFORCE" in plist
    assert "HEARTH_EGRESS_LOG" in plist


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS-only")
def test_sandbox_blocks_subprocess_curl_to_unlisted_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.setenv("HEARTH_NB_OS_EGRESS_ENFORCE", "1")
    monkeypatch.setenv("PYTHONPATH", str(_NB_SRC))

    from hearth_nb.os_egress import probe_connect, write_sandbox_profile
    from hearth_nb.os_egress import run_under_os_sandbox

    profile = write_sandbox_profile(tmp_path / "os-egress.sb")
    # 93.184.216.34 is example.com — not on the hearth baseline allowlist.
    proc = run_under_os_sandbox(
        ["/usr/bin/curl", "-sS", "-m", "2", "http://93.184.216.34/"],
        profile,
    )
    assert proc.returncode != 0
    assert probe_connect("93.184.216.34", 80) is False
    payload = log.read_text(encoding="utf-8")
    assert "egress_blocked" in payload


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS-only")
def test_sandbox_allows_loopback_ollama_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(_NB_SRC))

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 11434), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        from hearth_nb.os_egress import run_under_os_sandbox, write_sandbox_profile

        profile = write_sandbox_profile(tmp_path / "os-egress.sb")
        proc = run_under_os_sandbox(
            ["/usr/bin/curl", "-sS", "-m", "2", "-o", "/dev/null", "http://127.0.0.1:11434/"],
            profile,
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS-only")
def test_non_python_nc_blocked_and_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.setenv("PYTHONPATH", str(_NB_SRC))

    from hearth_nb.os_egress import probe_connect, run_under_os_sandbox, write_sandbox_profile

    profile = write_sandbox_profile(tmp_path / "os-egress.sb")
    proc = run_under_os_sandbox(
        ["/usr/bin/nc", "-z", "-w", "2", "93.184.216.34", "80"],
        profile,
    )
    assert proc.returncode != 0
    assert probe_connect("93.184.216.34", 80) is False
    assert "egress_blocked" in log.read_text(encoding="utf-8")


def test_wrap_script_passthrough_when_flag_off(tmp_path: Path) -> None:
    env = os.environ.copy()
    env.pop("HEARTH_NB_OS_EGRESS_ENFORCE", None)
    proc = subprocess.run(
        [str(_WRAP), sys.executable, "-c", "print('ok')"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "ok"