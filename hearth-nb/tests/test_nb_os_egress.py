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
_POLICY_DOC = _REPO_ROOT / "docs" / "local-only-policy.md"


def _fake_resolve(host: str):
    from hearth_nb.egress_hosts import normalize_egress_host

    label = normalize_egress_host(host)
    if label == "api.telegram.org":
        return frozenset({"149.154.167.99"})
    if label:
        return frozenset({"203.0.113.10"})
    return frozenset()


def test_os_egress_flag_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_OS_EGRESS_ENFORCE", raising=False)
    from hearth_nb.os_egress import os_egress_enforce_enabled

    assert os_egress_enforce_enabled() is False


@pytest.mark.parametrize("value", ("1", "true", "YES", "on"))
def test_os_egress_flag_explicit_on(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("HEARTH_NB_OS_EGRESS_ENFORCE", value)
    from hearth_nb.os_egress import os_egress_enforce_enabled

    assert os_egress_enforce_enabled() is True


def test_render_sandbox_profile_proxy_loopback_no_per_ip() -> None:
    import re

    from hearth_nb.egress_policy import sbpl_loopback_port_allow_rule
    from hearth_nb.egress_policy import sbpl_wildcard_port_allow_rule
    from hearth_nb.os_egress import profile_disallows_broad_loopback
    from hearth_nb.os_egress import profile_excludes_wildcard_remote_ports
    from hearth_nb.os_egress import profile_remote_ip_rules_include_port
    from hearth_nb.os_egress import profile_includes_egress_proxy_loopback
    from hearth_nb.os_egress import profile_includes_ollama_loopback
    from hearth_nb.os_egress import profile_omits_per_ip_remote_rules
    from hearth_nb.os_egress import render_sandbox_profile

    text = render_sandbox_profile(
        allow_remote_hosts=True,
        ollama_port=11434,
        proxy_port=18443,
    )
    assert "(deny network-outbound)" in text
    assert profile_disallows_broad_loopback(text)
    assert profile_includes_ollama_loopback(text, 11434)
    assert profile_includes_egress_proxy_loopback(text, 18443)
    assert sbpl_loopback_port_allow_rule(11434) in text
    assert sbpl_loopback_port_allow_rule(18443) in text
    assert sbpl_wildcard_port_allow_rule(443) not in text
    assert sbpl_wildcard_port_allow_rule(80) not in text
    assert profile_omits_per_ip_remote_rules(text)
    assert profile_excludes_wildcard_remote_ports(text)
    assert profile_remote_ip_rules_include_port(text)
    assert re.search(r'remote ip "[0-9]', text) is None
    assert "/private/var/run/mDNSResponder" in text
    assert "api.openai.com" not in text


def test_render_sandbox_profile_local_only_omits_remote_ports() -> None:
    from hearth_nb.egress_policy import sbpl_wildcard_port_allow_rule
    from hearth_nb.os_egress import render_sandbox_profile

    text = render_sandbox_profile(allow_remote_hosts=False, ollama_port=11434)
    assert sbpl_wildcard_port_allow_rule(443) not in text
    assert sbpl_wildcard_port_allow_rule(80) not in text
    assert "mDNSResponder" not in text


def test_sbpl_remote_egress_port_rules_plain_http_optional() -> None:
    from hearth_nb.egress_policy import sbpl_remote_egress_port_rules
    from hearth_nb.egress_policy import sbpl_wildcard_port_allow_rule

    https_only = "\n".join(
        sbpl_remote_egress_port_rules(allow_https=True, allow_plain_http=False)
    )
    assert sbpl_wildcard_port_allow_rule(443) in https_only
    assert sbpl_wildcard_port_allow_rule(80) not in https_only

    with_http = "\n".join(
        sbpl_remote_egress_port_rules(allow_https=True, allow_plain_http=True)
    )
    assert sbpl_wildcard_port_allow_rule(80) in with_http


def test_wrap_script_bash_n_syntax_check() -> None:
    proc = subprocess.run(
        ["/bin/bash", "-n", str(_WRAP)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    text = _WRAP.read_text(encoding="utf-8")
    assert "${_enforce,,}" not in text


def test_telegram_command_installs_egress_hooks_after_imports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hearth_nb.__main__ as main_mod

    calls: list[str] = []

    def _fake_hooks() -> None:
        calls.append("hooks")
        assert "hearth_nb.channels.telegram" in sys.modules

    monkeypatch.setattr("hearth_nb.egress.maybe_install_egress_hooks", _fake_hooks)
    monkeypatch.setattr("hearth_nb.cutover.assert_nb_may_use_telegram_source", lambda: None)
    def _drain_asyncio_run(coro: object) -> None:
        if hasattr(coro, "close"):
            coro.close()  # type: ignore[union-attr]

    monkeypatch.setattr("asyncio.run", _drain_asyncio_run)
    monkeypatch.setenv("HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE", "1")
    monkeypatch.setattr("sys.argv", ["hearth_nb", "telegram"])
    main_mod.main()
    assert calls == ["hooks"]


def test_ollama_port_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.os_egress import ollama_loopback_port_from_env

    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11435/v1")
    assert ollama_loopback_port_from_env() == 11435


def test_baseline_hosts_include_telegram_and_search() -> None:
    from hearth_nb.os_egress import baseline_infrastructure_hosts

    hosts = baseline_infrastructure_hosts()
    assert "api.telegram.org" in hosts
    assert "duckduckgo.com" in hosts


def test_write_profile_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("hearth_nb.os_egress._resolve_host_ips", _fake_resolve)
    from hearth_nb.os_egress import profile_excludes_wildcard_remote_ports
    from hearth_nb.os_egress import profile_omits_per_ip_remote_rules
    from hearth_nb.os_egress import profile_remote_ip_rules_include_port
    from hearth_nb.os_egress import write_sandbox_profile

    path = write_sandbox_profile(tmp_path / "os-egress.sb")
    text = path.read_text(encoding="utf-8")
    assert "(version 1)" in text
    assert path.is_file()
    assert profile_omits_per_ip_remote_rules(text)
    assert profile_excludes_wildcard_remote_ports(text)
    assert profile_remote_ip_rules_include_port(text)


def test_write_profile_fails_when_critical_host_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "hearth_nb.os_egress._resolve_host_ips",
        lambda _host: frozenset(),
    )
    from hearth_nb.os_egress import SandboxProfileError, write_sandbox_profile

    with pytest.raises(SandboxProfileError, match="api.telegram.org"):
        write_sandbox_profile(tmp_path / "os-egress.sb")


def test_remove_sandbox_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    path = tmp_path / "os-egress.sb"
    path.write_text("(version 1)", encoding="utf-8")
    from hearth_nb.os_egress import remove_sandbox_profile

    assert remove_sandbox_profile(path) is True
    assert not path.exists()
    assert remove_sandbox_profile(path) is False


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


def test_wrap_script_configures_localhost_egress_proxy() -> None:
    text = _WRAP.read_text(encoding="utf-8")
    assert "hearth_nb.egress_proxy serve" in text
    assert "HEARTH_NB_EGRESS_PROXY_PORT" in text
    assert "HEARTH_NB_EGRESS_PERMIT_SOCKET" in text
    assert "unset HEARTH_NB_EGRESS_PROXY_TOKEN" in text
    assert "HTTP_PROXY=" in text
    assert 'NO_PROXY="127.0.0.1,localhost,::1"' in text
    assert "[::1]" not in text.split("NO_PROXY=")[1].split("\n")[0]
    assert "_strip_foreign_proxy_env" in text
    assert "trap _stop_proxy EXIT" in text
    assert "trap _stop_proxy EXIT INT TERM" not in text


def test_wrap_removes_profile_when_os_egress_disabled(tmp_path: Path) -> None:
    profile = tmp_path / "os-egress.sb"
    profile.write_text("(version 1)", encoding="utf-8")
    env = os.environ.copy()
    env["HEARTH_DATA_DIR"] = str(tmp_path)
    env.pop("HEARTH_NB_OS_EGRESS_ENFORCE", None)
    proc = subprocess.run(
        [str(_WRAP), sys.executable, "-c", "print('ok')"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert not profile.exists()


def test_main_refuses_without_sandbox_marker_when_os_enforce_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_OS_EGRESS_ENFORCE", "1")
    monkeypatch.delenv("HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE", raising=False)
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{_NB_SRC}{os.pathsep}{env.get('PYTHONPATH', '')}"
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb", "--version"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if sys.platform == "darwin":
        assert proc.returncode == 2
        assert "SANDBOX_ACTIVE" in proc.stderr
    else:
        assert proc.returncode == 2
        assert "macOS" in proc.stderr


def test_local_only_policy_documents_egress_proxy() -> None:
    text = _POLICY_DOC.read_text(encoding="utf-8")
    assert "Residual risks" in text
    assert "DNS rebinding" in text
    assert "egress proxy" in text.lower() or "CONNECT proxy" in text
    assert "HEARTH_NB_OS_EGRESS_SBPL_WILDCARD_PORTS" not in text


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS-only")
def test_wrap_sets_hearth_proxy_for_sandboxed_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hearth_nb.os_egress._resolve_host_ips", _fake_resolve)
    env = os.environ.copy()
    env["HEARTH_DATA_DIR"] = str(tmp_path)
    env["HEARTH_NB_OS_EGRESS_ENFORCE"] = "1"
    env["HEARTH_NB_EGRESS_PROXY_PORT"] = "18443"
    env["HTTP_PROXY"] = "http://127.0.0.1:9999/"
    env["PYTHONPATH"] = f"{_NB_SRC}{os.pathsep}{env.get('PYTHONPATH', '')}"
    proc = subprocess.run(
        [
            str(_WRAP),
            sys.executable,
            "-c",
            "import os; print(os.environ.get('HTTP_PROXY', '<unset>'))",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "http://127.0.0.1:18443"


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS-only")
def test_sandbox_blocks_subprocess_curl_to_unlisted_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "egress.jsonl"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_EGRESS_LOG", str(log))
    monkeypatch.setenv("HEARTH_NB_OS_EGRESS_ENFORCE", "1")
    monkeypatch.setenv("PYTHONPATH", str(_NB_SRC))
    monkeypatch.setattr("hearth_nb.os_egress._resolve_host_ips", _fake_resolve)

    from hearth_nb.os_egress import probe_connect, write_sandbox_profile
    from hearth_nb.os_egress import run_under_os_sandbox

    profile = write_sandbox_profile(tmp_path / "os-egress.sb")
    proc = run_under_os_sandbox(
        ["/usr/bin/curl", "-sS", "-m", "2", "http://93.184.216.34/"],
        profile,
    )
    assert proc.returncode != 0
    assert probe_connect("93.184.216.34", 80) is False
    payload = log.read_text(encoding="utf-8")
    assert "egress_blocked" in payload


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS-only")
def test_sandbox_blocks_other_loopback_ports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hearth_nb.os_egress._resolve_host_ips", _fake_resolve)
    from hearth_nb.os_egress import run_under_os_sandbox, write_sandbox_profile

    profile = write_sandbox_profile(tmp_path / "os-egress.sb")
    proc = run_under_os_sandbox(
        ["/usr/bin/nc", "-z", "-w", "1", "127.0.0.1", "18080"],
        profile,
    )
    assert proc.returncode != 0


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec is macOS-only")
def test_sandbox_allows_loopback_ollama_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(_NB_SRC))
    monkeypatch.setattr("hearth_nb.os_egress._resolve_host_ips", _fake_resolve)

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
    monkeypatch.setattr("hearth_nb.os_egress._resolve_host_ips", _fake_resolve)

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


def test_operator_runbook_documents_profile_refresh_command() -> None:
    text = _POLICY_DOC.read_text(encoding="utf-8")
    assert "write-profile" in text
    assert "launchctl kickstart" in text


def test_verify_os_egress_script_exists() -> None:
    script = _REPO_ROOT / "scripts" / "verify-os-egress.sh"
    assert script.is_file()
    assert script.stat().st_mode & 0o111


def test_sandbox_active_marker_constant_documented_in_wrap() -> None:
    assert "HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE" in _WRAP.read_text(encoding="utf-8")


def test_launch_sandbox_forwards_signals_to_child(monkeypatch: pytest.MonkeyPatch) -> None:
    import signal

    from hearth_nb.os_egress import _cli_launch_sandbox

    sent: list[int] = []

    class _FakeProc:
        def poll(self) -> None:
            return None

        def wait(self) -> int:
            return 0

        def send_signal(self, sig: int) -> None:
            sent.append(sig)

    registered: list[tuple[int, object]] = []

    def _record_signal(sig: int, handler: object) -> object:
        registered.append((sig, handler))
        return signal.SIG_DFL

    monkeypatch.setattr(signal, "signal", _record_signal)
    monkeypatch.setattr(
        "hearth_nb.os_egress.subprocess.Popen",
        lambda *args, **kwargs: _FakeProc(),
    )
    monkeypatch.setattr(
        "hearth_nb.os_egress.sandbox_exec_argv",
        lambda cmd, profile: ["true"],
    )
    monkeypatch.setattr(
        "hearth_nb.egress_proxy_client.dup_permit_socket_to_fd",
        lambda fd: None,
    )
    monkeypatch.setattr(
        "hearth_nb.egress_proxy_client.permit_ipc_handoff_on_fd",
        lambda fd, token: None,
    )
    monkeypatch.setattr(
        "hearth_nb.egress_proxy_handoff.read_launch_handoff_token",
        lambda: "tok",
    )
    monkeypatch.setattr(
        "hearth_nb.egress_proxy_handoff.consume_launch_handoff_token_file",
        lambda: None,
    )

    class _Args:
        profile = "/tmp/fake.sb"
        cmd = ["--", "true"]

    assert _cli_launch_sandbox(_Args()) == 0
    term_handlers = [handler for sig, handler in registered if sig == signal.SIGTERM]
    assert term_handlers
    term_handlers[0](signal.SIGTERM, None)
    assert signal.SIGTERM in sent