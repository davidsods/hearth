"""The Mac Debug runtime view reports installation from a fresh browser check."""

import os
import subprocess
import sys

from test_hea506_mac_workspace import ROOT, requires_swift, workspace_host  # noqa: F401 # shared Mac app fixture


@requires_swift
def test_debug_shows_browser_installation_status_without_installing(workspace_host, tmp_path):
    _, binary, _ = workspace_host
    support = tmp_path / "support"
    support.mkdir()
    cache = tmp_path / "browser cache"
    cache.mkdir()
    edge = tmp_path / "edge"
    playwright = edge / "playwright"
    playwright.mkdir(parents=True)
    (playwright / "__init__.py").touch()
    (playwright / "__main__.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "if sys.argv[1:] != ['install', '--dry-run', 'chromium']:\n"
        "    Path(os.environ['PLAYWRIGHT_BROWSERS_PATH'], 'download-attempted').touch()\n"
        "    raise SystemExit(2)\n"
        "for name in ('chromium', 'chromium_headless_shell', 'ffmpeg'):\n"
        "    print('  Install location: ' + str(Path(os.environ['PLAYWRIGHT_BROWSERS_PATH'], name)))\n"
    )
    env = {
        "HOME": str(tmp_path),
        "CFFIXED_USER_HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": os.pathsep.join(map(str, (edge, ROOT / "hearth-nb/src"))),
        "HEARTH_DATA_DIR": str(support),
        "HEARTH_LAUNCH_AGENT_LABEL": "com.hearth.synthetic-test",
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9/v1",
        "HEARTH_OLLAMA_MODEL": "synthetic:model",
        "PLAYWRIGHT_BROWSERS_PATH": str(cache),
    }

    def mark_installed(name):
        folder = cache / name
        folder.mkdir()
        (folder / "INSTALLATION_COMPLETE").touch()

    def assert_status(expected):
        before = set(cache.rglob("*"))
        report = subprocess.check_output([sys.executable, "-m", "hearth_nb", "mac-debug"], env=env, timeout=30)
        visible = subprocess.check_output(
            [str(binary), "debug-browser-status", str(support)], input=report, env=env, timeout=15,
        ).decode()
        assert f"Hearth browser: {expected}" in visible.splitlines()
        assert set(cache.rglob("*")) == before
        assert not list(support.iterdir())

    assert_status("not installed")
    mark_installed("chromium")
    mark_installed("ffmpeg")
    assert_status("not installed")
    mark_installed("chromium_headless_shell")
    assert_status("installed")
