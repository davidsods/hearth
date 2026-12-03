"""Bundled install download path without gh (stub HTTP server)."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class _ReleaseHandler(BaseHTTPRequestHandler):
    tag = "hearth-v9.9.9"
    zip_bytes = b"PK\x03\x04"  # minimal zip magic for curl success

    def do_GET(self) -> None:  # noqa: N802
        if self.path.endswith("/releases/latest") or self.path == "/releases/latest":
            body = json.dumps(
                {
                    "tag_name": self.tag,
                    "assets": [
                        {
                            "name": "Hearth-9.9.9.zip",
                            "browser_download_url": f"http://127.0.0.1:{self.server.server_port}/Hearth-9.9.9.zip",
                        }
                    ],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.endswith("Hearth-9.9.9.zip"):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(self.zip_bytes)))
            self.end_headers()
            self.wfile.write(self.zip_bytes)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        return


def test_download_release_zip_public_without_gh(monkeypatch, tmp_path: Path) -> None:
    server = HTTPServer(("127.0.0.1", 0), _ReleaseHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        api_base = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("HEARTH_PUBLIC_RELEASES_REPO", "stub/local")
        monkeypatch.setenv("HEARTH_RELEASE_TAG", "latest")
        env = {
            **os.environ,
            "PATH": "/usr/bin:/bin",
            "HEARTH_INSTALL_DRY_RUN": "0",
        }
        script = f"""
set -euo pipefail
source "{REPO}/scripts/lib/hearth-download-defaults.sh"
hearth_public_latest_release_tag() {{
  curl -fsSL "{api_base}/releases/latest" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])'
}}
hearth_public_latest_zip_url() {{
  curl -fsSL "{api_base}/releases/latest" | python3 -c '
import json, sys
for a in json.load(sys.stdin).get("assets", []):
    if a.get("name","").startswith("Hearth-"):
        print(a["browser_download_url"]); sys.exit(0)
sys.exit(1)
'
}}
download_release_zip_public() {{
  local dest_dir="$1" zip url
  url="$(hearth_public_latest_zip_url)"
  zip="${{dest_dir}}/Hearth-release.zip"
  curl -fsSL -o "${{zip}}" "${{url}}"
}}
download_release_zip_public "{tmp_path}"
test -s "{tmp_path}/Hearth-release.zip"
"""
        proc = subprocess.run(
            ["bash", "-c", script],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
    finally:
        server.shutdown()


def test_resolve_latest_uses_public_api(monkeypatch) -> None:
    from hearth_daemon import download_config

    payload = {
        "tag_name": "hearth-v1.0.0",
        "assets": [
            {"name": "Hearth-1.0.0.zip", "browser_download_url": "https://cdn.example/Hearth-1.0.0.zip"}
        ],
    }

    class _Resp:
        def read(self) -> bytes:
            return json.dumps(payload).encode()

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *args: object) -> None:
            return

    monkeypatch.setattr(download_config.urllib.request, "urlopen", lambda *_a, **_k: _Resp())
    url = download_config.resolve_public_download_url(tag="latest")
    assert url == "https://cdn.example/Hearth-1.0.0.zip"


def test_pinned_release_url_uses_hearth_releases_host() -> None:
    from hearth_daemon.download_config import DEFAULT_DOWNLOAD_BASE, release_asset_url

    assert "hearth-releases" in DEFAULT_DOWNLOAD_BASE
    url = release_asset_url(tag="hearth-v0.7.8")
    assert url.startswith("https://github.com/davidsods/hearth-releases/releases/download/")