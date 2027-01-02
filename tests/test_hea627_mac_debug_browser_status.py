"""The Mac Debug runtime view reports installation from a fresh browser check."""

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_hea506_mac_workspace import (  # noqa: F401 # shared Mac app fixtures
    ROOT,
    requires_swift,
    workspace_guards,
    workspace_host,
)


# A cold workspace_host build can take longer than the default pytest timeout.
pytestmark = pytest.mark.timeout(240)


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


@requires_swift
@pytest.mark.parametrize("bundled", [False, True], ids=["development", "bundled"])
def test_hea672_connections_installs_browser_only_on_click_and_can_retry(workspace_host, tmp_path, bundled):
    _, binary, guards = workspace_host
    support = tmp_path / "support"
    support.mkdir()
    cache = tmp_path / "browser cache"
    cache.mkdir()
    dataset = ROOT / "evals/features/hea716-mac-browser-install-size-verify.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    metadata = case["metadata"]
    arch = platform.machine()
    app = tmp_path / "Hearth.app"
    bundle = app / "Contents/Resources/hearth-nb"
    if bundled:
        venv = bundle / f"python-{arch}"
        bundle.mkdir(parents=True)
        (bundle / "manifest.json").write_text("{}")
    else:
        app.mkdir()
        venv = support / "venv-nb"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=30)
    python = venv / ("bin/python3" if bundled else "bin/python")
    site = Path(subprocess.check_output(
        [python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True, timeout=10,
    ).strip())
    # Match the release packager's on-disk package layout without a wheelhouse or daemon.
    shutil.copytree(ROOT / "hearth-nb/src/hearth_nb", site / "hearth_nb", ignore=shutil.ignore_patterns("__pycache__"))
    playwright = site / "playwright"
    playwright.mkdir()
    (playwright / "__init__.py").touch()
    (playwright / "__main__.py").write_text(
        """import errno, os, socket, sys
from pathlib import Path

cache = Path(os.environ['PLAYWRIGHT_BROWSERS_PATH'])
parts = ('chromium', 'chromium_headless_shell', 'ffmpeg')
if sys.argv[1:] == ['install', '--dry-run', 'chromium']:
    with socket.socket() as probe:
        denied = probe.connect_ex(('127.0.0.1', 9)) in (errno.EPERM, errno.EACCES)
    if denied:
        (cache / 'offline-check').touch()
    for name in parts:
        print('  Install location: ' + str(cache / name))
elif sys.argv[1:] == ['install', 'chromium']:
    attempts = cache / 'attempts'
    with attempts.open('a') as log:
        log.write('download\\n')
    if len(attempts.read_text().splitlines()) == 1:
        raise SystemExit('Synthetic download failure')
    for name in parts:
        (cache / name).mkdir()
        (cache / name / 'INSTALLATION_COMPLETE').touch()
else:
    raise SystemExit(2)
"""
    )
    env = {
        "HOME": str(tmp_path),
        "CFFIXED_USER_HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "PLAYWRIGHT_BROWSERS_PATH": str(cache),
    }
    result = subprocess.run(
        [binary, "browser-install", support, cache, guards, python,
         case["inputs"]["prompt"], metadata["workspace_reply"],
         str(metadata["download_mb"][arch]), app],
        env=env, text=True, capture_output=True, timeout=90,
    )
    assert result.returncode == 0, f"Connections browser journey failed: {result.stderr}"
    assert (cache / "attempts").read_text().splitlines() == ["download", "download"]
    assert {p.parent.name for p in cache.glob("*/INSTALLATION_COMPLETE")} == {
        "chromium", "chromium_headless_shell", "ffmpeg",
    }


def test_hea672_browser_size_estimates_match_the_playwright_pin():
    lock = (ROOT / "hearth-nb/requirements.hashes.lock").read_text()
    pins = [line.split(";", 1)[0].strip() for line in lock.splitlines() if line.startswith("playwright==")]
    assert pins == ["playwright==1.49.1"], "Recheck the compressed Chromium, headless shell, and FFmpeg sizes."
