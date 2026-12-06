#!/usr/bin/env python3
"""CI privacy egress gate (HEA-123): hearth-nb loopback chat + mock eval under HEA-129 logger."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class _ReuseHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


class _FakeOllama(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/api/tags"):
            payload = json.dumps({"models": [{"name": "llama3.2"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        _ = json.loads(raw)
        chunk = {
            "id": "chatcmpl-ci",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "llama3.2",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}],
        }
        done = {
            "id": "chatcmpl-ci",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "llama3.2",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        payload = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


def _start_fake_ollama() -> tuple[ThreadingHTTPServer, str]:
    # Egress gate allows only loopback :11434 (HEA-129).
    server = _ReuseHTTPServer(("127.0.0.1", 11434), _FakeOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://127.0.0.1:11434/v1"


def _run_hearth_nb_chat(base_url: str, work_dir: Path) -> None:
    sys.path.insert(0, str(REPO_ROOT / "hearth-nb" / "src"))
    from hearth_nb.app import chat

    cache = os.environ.get("TIKTOKEN_CACHE_DIR", "").strip()
    if cache:
        os.environ["TIKTOKEN_CACHE_DIR"] = cache
    os.environ.setdefault("HOME", str(work_dir / "home"))
    (work_dir / "home").mkdir(parents=True, exist_ok=True)
    os.environ["HEARTH_DATA_DIR"] = str(work_dir / "data")
    os.environ["HEARTH_OLLAMA_BASE_URL"] = base_url
    os.environ["HEARTH_OLLAMA_MODEL"] = "llama3.2"
    os.environ.pop("HEARTH_OLLAMA_NUM_CTX", None)
    asyncio.run(chat("privacy egress gate ping"))


def _run_nb_eval_web_case(base_url: str, work_dir: Path) -> None:
    """One hermetic nb-engine web case under egress eval mode (HEA-172)."""
    env = os.environ.copy()
    env["PYTHONPATH"] = (
        f"{REPO_ROOT / 'hearth-nb' / 'src'}{os.pathsep}{REPO_ROOT / 'src'}"
        f"{os.pathsep}{env.get('PYTHONPATH', '')}"
    )
    home = work_dir / "home-nb-eval"
    home.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home)
    env["HEARTH_DATA_DIR"] = str(work_dir / "data-nb-eval")
    env["HEARTH_OLLAMA_BASE_URL"] = base_url
    env["HEARTH_OLLAMA_MODEL"] = "llama3.2"
    env.pop("HEARTH_OLLAMA_NUM_CTX", None)
    env.setdefault("HEARTH_INTENT_ROUTER", "deterministic")
    # Full nb engine turn (no TestModel): real SearchWebTool / ResearchWebPageTool
    # with hermetic fixtures via hearth_nb.eval.agent_entry (not daemon --mock).
    cmd = [
        sys.executable,
        "-m",
        "hearth_nb.eval",
        "--engine",
        "nb",
        "--dataset",
        str(REPO_ROOT / "evals" / "default.yaml"),
        "--case",
        "web-search-with-sources",
        "--repeat",
        "1",
    ]
    subprocess.run(cmd, cwd=REPO_ROOT, env=env, check=False, timeout=180)


def _run_mock_eval() -> None:
    env = os.environ.copy()
    env.pop("HEARTH_OLLAMA_BASE_URL", None)
    cache = os.environ.get("TIKTOKEN_CACHE_DIR", "").strip()
    if cache:
        env["TIKTOKEN_CACHE_DIR"] = cache
    env["PYTHONPATH"] = f"{REPO_ROOT / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}"
    cmd = [
        sys.executable,
        "-m",
        "hearth_nb.egress_scope",
        "wrap",
        sys.executable,
        "-m",
        "hearth_daemon.eval",
        "--mock",
        "--dataset",
        str(REPO_ROOT / "evals" / "default.yaml"),
        "--case",
        "exact-reply",
        "--repeat",
        "1",
    ]
    env["PYTHONPATH"] = (
        f"{REPO_ROOT / 'hearth-nb' / 'src'}{os.pathsep}{REPO_ROOT / 'src'}"
        f"{os.pathsep}{env.get('PYTHONPATH', '')}"
    )
    # Pass/fail of evaluators is irrelevant; this step only exercises the agent loop.
    subprocess.run(cmd, cwd=REPO_ROOT, env=env, check=False, timeout=120)


def _warm_tiktoken_before_audit() -> None:
    """Fetch cl100k_base once before egress auditing (CI warms this in a prior step)."""
    cache = os.environ.get("TIKTOKEN_CACHE_DIR", "").strip()
    if not cache:
        cache_path = Path(tempfile.mkdtemp(prefix="hearth-tiktoken-cache-"))
        os.environ["TIKTOKEN_CACHE_DIR"] = str(cache_path)
    import tiktoken

    tiktoken.get_encoding("cl100k_base")


def main() -> int:
    _warm_tiktoken_before_audit()
    work_dir = Path(tempfile.mkdtemp(prefix="hearth-nb-egress-"))

    log_env = os.environ.get("HEARTH_EGRESS_LOG")
    if log_env:
        log_path = Path(log_env)
    else:
        fd, log_name = tempfile.mkstemp(prefix="hearth-egress-", suffix=".jsonl")
        os.close(fd)
        log_path = Path(log_name)
    log_path.write_text("")
    os.environ["HEARTH_EGRESS_LOG"] = str(log_path)

    sys.path.insert(0, str(REPO_ROOT / "hearth-nb" / "src"))
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from hearth_nb.egress import maybe_install_egress_logger, stop_egress_sampler

    maybe_install_egress_logger()

    if os.environ.get("HEARTH_EGRESS_PROOF_BREACH") == "1":
        import socket

        socket.create_connection(("example.com", 80), timeout=10)

    server, base_url = _start_fake_ollama()
    try:
        _run_hearth_nb_chat(base_url, work_dir)
        from nanobot.utils import token_encoding as nb_tokens

        if nb_tokens._warmup_thread is not None:
            nb_tokens._warmup_thread.join(timeout=120)
        _run_mock_eval()
        _run_nb_eval_web_case(base_url, work_dir)
    finally:
        server.shutdown()
        stop_egress_sampler()

    summarize_env = os.environ.copy()
    summarize_env["HEARTH_EGRESS_EVAL_MODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "hearth_nb.egress", "summarize", str(log_path)],
        cwd=REPO_ROOT,
        env=summarize_env,
        check=False,
    )
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())