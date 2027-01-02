"""Model-free stdio MCP proof with synthetic listeners and a real child."""

from __future__ import annotations

import asyncio
import faulthandler
import json
import os
import select
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

_SERVE_PERMITS = """
import sys
from hearth_nb.egress_proxy import _start_permit_server

server = _start_permit_server()
try:
    print("ready", flush=True)
    sys.stdin.read()
finally:
    server.close()
"""


async def _check_connection(config: Path, prompt: str, marker: Path, expect_read: bool) -> None:
    from hearth_nb.mcp.client import connect_allowlisted_mcp_tools
    from hearth_nb.mcp.config import load_mcp_config
    from hearth_nb.os_egress import require_os_egress_sandbox_when_enforced

    require_os_egress_sandbox_when_enforced()
    if os.environ.get("HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE"):
        os.fstat(int(os.environ["HEARTH_NB_EGRESS_PERMIT_FD"]))
    parsed = load_mcp_config(config)
    if expect_read:
        # This driver starts with a clean environment. Check the default before enabling MCP.
        async with await connect_allowlisted_mcp_tools(parsed) as session:
            assert not marker.exists(), "The configured server started with MCP disabled"
            assert not session.inventory and not session.registry.tool_names
        os.environ["HEARTH_MCP_ENABLED"] = "1"
    async with await connect_allowlisted_mcp_tools(parsed) as session:
        if not expect_read:
            assert not marker.exists(), "The configured server started without confinement"
            assert not session.inventory and not session.registry.tool_names
            return
        assert marker.exists(), "The confined server did not start"
        assert any(item.name == "echo" and item.status == "available" for item in session.inventory)
        result = await session.registry.execute("mcp_hearthtest_echo", {"message": prompt})
        assert not result.is_error and f"echo:{prompt}" in result


def run_mcp_stdio_egress_fixture(directory: Path, prompt: str) -> str:
    import hearth_nb

    driver = Path(__file__).resolve()
    fixture = driver.parent / "fixtures/mcp_test_server.py"
    config = directory / "mcp.json"
    marker = directory / "child-started"
    env = {
        "HOME": str(directory),
        "XDG_CONFIG_HOME": str(directory),
        "PATH": os.defpath,
        "PYTHONPATH": str(Path(hearth_nb.__file__).resolve().parents[1]),
    }
    command = [
        sys.executable, str(driver),
        str(config), prompt, str(marker),
    ]

    def run(argv: list[str], mode: str, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        try:
            completed = subprocess.run(
                [*argv, mode], env=environment, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=40 if mode == "read" else 25,
            )
        except subprocess.TimeoutExpired as exc:
            stderr = (exc.stderr or b"").decode(errors="replace")
            raise AssertionError(f"MCP {mode} timed out (server started: {marker.exists()})\n{stderr}") from exc
        assert completed.returncode == 0, f"MCP {mode} failed:\n{completed.stderr}"
        return completed

    with ExitStack() as listeners:
        ports: list[str] = []
        for kind in (socket.SOCK_STREAM, socket.SOCK_STREAM, socket.SOCK_DGRAM):
            listener = listeners.enter_context(socket.socket(socket.AF_INET, kind))
            listener.bind(("127.0.0.1", 0))
            if kind == socket.SOCK_STREAM:
                listener.listen()
            ports.append(str(listener.getsockname()[1]))

        config.write_text(json.dumps({"servers": [{
            "name": "hearthtest",
            "command": sys.executable,
            "args": [str(fixture), *ports],
            "env": {
                "HEARTH_MCP_TEST_START_MARKER": str(marker),
                "HTTPS_PROXY": f"http://127.0.0.1:{ports[1]}",
            },
            "allowed_tools": ["echo"],
            "timeout_seconds": 15,
        }]}), encoding="utf-8")

        run(command, "read", env)
        enabled = {**env, "HEARTH_MCP_ENABLED": "1"}
        try:
            os.kill(int(marker.read_text()), 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("The MCP server survived session shutdown")
        marker.unlink()

        if sys.platform == "darwin":
            from hearth_nb.os_egress import render_sandbox_profile

            # Use a short path for macOS's Unix-domain socket length limit.
            with TemporaryDirectory(prefix="hea836-", dir="/tmp") as permit_dir:
                permit_socket = str(Path(permit_dir) / "permit.sock")
                launched = {
                    **enabled,
                    "HEARTH_DATA_DIR": permit_dir,
                    "HEARTH_NB_EGRESS_PERMIT_SOCKET": permit_socket,
                    "HEARTH_NB_OS_EGRESS_ENFORCE": "1",
                    "HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE": "1",
                }
                with subprocess.Popen(
                    [sys.executable, "-c", _SERVE_PERMITS], env=launched,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                ) as permits:
                    try:
                        assert select.select([permits.stdout], [], [], 15)[0], "Permit server did not start"
                        assert permits.stdout.readline() == b"ready\n"
                        token_path = Path(permit_dir) / "egress-permit-handoff.token"
                        launched["HEARTH_NB_EGRESS_PERMIT_HANDOFF_TOKEN"] = token_path.read_text()
                        profile = directory / "os-egress.sb"
                        profile.write_text(render_sandbox_profile(
                            ollama_port=int(ports[0]), proxy_port=int(ports[1]),
                            permit_socket_path=permit_socket,
                        ), encoding="utf-8")
                        launcher = [
                            sys.executable, "-m", "hearth_nb.os_egress", "launch-sandbox",
                            "--profile", str(profile), "--", *command,
                        ]
                        failure = run(launcher, "sandbox-failed", launched)
                        assert "sandbox_apply" in failure.stderr and "failed discovery" in failure.stderr

                        # Hide sandbox-exec from the already-sandboxed process.
                        with profile.open("a", encoding="utf-8") as stream:
                            stream.write('(deny file-read-metadata (literal "/usr/bin/sandbox-exec"))\n')
                        unavailable = run(launcher, "sandbox-unavailable", launched)
                        assert "FileNotFoundError" in unavailable.stderr
                    finally:
                        permits.stdin.close()
                        try:
                            permits.wait(5)
                        except subprocess.TimeoutExpired:
                            permits.kill()
                            permits.wait()
    return "Discovered echo and read synthetic stdio data with direct, proxy and DNS blocked."


def test_mcp_stdio_read_requires_os_egress_confinement(tmp_path):
    assert run_mcp_stdio_egress_fixture(tmp_path, "synthetic stdio read") == (
        "Discovered echo and read synthetic stdio data with direct, proxy and DNS blocked."
    )


if __name__ == "__main__":
    if sys.argv[1] == "exercise":
        print(run_mcp_stdio_egress_fixture(Path(sys.argv[2]), sys.argv[3]))
    else:
        config_path, message, marker_path, mode = sys.argv[1:]
        faulthandler.dump_traceback_later(30 if mode == "read" else 20)
        try:
            asyncio.run(_check_connection(Path(config_path), message, Path(marker_path), mode == "read"))
        finally:
            faulthandler.cancel_dump_traceback_later()
