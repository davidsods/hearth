"""HEA-240: typed settings redaction and flag registry parity."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hearth_nb.flags import FLAG_REGISTRY, default_on_flags, flag_env_value
from hearth_nb.settings import get_settings, reload_settings

_HISTORY_FLAG = "HEARTH_NB_HISTORY_ENABLED"
_LEGACY_THREAD_HISTORY_FLAG = "HEARTH_NB_THREAD_HISTORY_ENABLED"


def test_settings_redacts_secrets_in_dump_and_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_API_KEY", "super-secret-key")
    monkeypatch.setenv("HEARTH_TAVILY_API_KEY", "tvly-secret")
    monkeypatch.setenv("HEARTH_TELEGRAM_BOT_TOKEN", "tg-secret")
    reload_settings()
    settings = get_settings()
    dumped = settings.safe_dict()
    text = repr(settings) + str(dumped)
    assert "super-secret-key" not in text
    assert "tvly-secret" not in text
    assert "tg-secret" not in text
    assert "ollama_api_key" not in dumped
    assert "tavily_api_key" not in dumped
    assert "telegram_bot_token" not in dumped


def test_reload_settings_picks_up_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", "/tmp/hea240-data-test")
    reload_settings()
    assert get_settings().data_dir == Path("/tmp/hea240-data-test")


@pytest.mark.parametrize(
    "name,expected",
    [
        ("HEARTH_NB_PREFERENCE_TURN_ENABLED", True),
        ("HEARTH_NB_URL_PREFETCH_ENABLED", True),
        ("HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED", True),
        ("HEARTH_NB_MESSAGE_BATCHING_ENABLED", True),
        ("HEARTH_NB_LISTS_ENABLED", True),
        ("HEARTH_NB_REMINDERS_ENABLED", False),
        ("HEARTH_NB_SEARCH_READS_PAGE_ENABLED", False),
        ("HEARTH_NB_REWRITE_ENABLED", False),
    ],
)
def test_flag_default_when_unset(
    name: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(name, raising=False)
    assert flag_env_value(name) is expected
    monkeypatch.setenv(name, "0")
    assert flag_env_value(name) is False


def test_registry_lists_all_default_on_nb_flags() -> None:
    names = {spec.name for spec in default_on_flags() if spec.name.startswith("HEARTH_NB_")}
    assert names >= {
        "HEARTH_NB_PREFERENCE_TURN_ENABLED",
        "HEARTH_NB_URL_PREFETCH_ENABLED",
        "HEARTH_NB_WEB_REPLY_FINALIZER_ENABLED",
        "HEARTH_NB_MESSAGE_BATCHING_ENABLED",
        "HEARTH_NB_LISTS_ENABLED",
    }
    assert len(FLAG_REGISTRY) >= 40


def test_thread_history_flag_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_HISTORY_FLAG, raising=False)
    monkeypatch.delenv(_LEGACY_THREAD_HISTORY_FLAG, raising=False)
    assert flag_env_value(_HISTORY_FLAG) is False
    assert flag_env_value(_LEGACY_THREAD_HISTORY_FLAG) is False
    assert (
        flag_env_value(_HISTORY_FLAG) or flag_env_value(_LEGACY_THREAD_HISTORY_FLAG)
    ) is False


def test_thread_history_legacy_env_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_HISTORY_FLAG, raising=False)
    monkeypatch.setenv(_LEGACY_THREAD_HISTORY_FLAG, "1")
    assert flag_env_value(_LEGACY_THREAD_HISTORY_FLAG) is True
    assert (
        flag_env_value(_HISTORY_FLAG) or flag_env_value(_LEGACY_THREAD_HISTORY_FLAG)
    ) is True


def test_send_flag_in_registry() -> None:
    assert "HEARTH_NB_SEND_ENABLED" in FLAG_REGISTRY


@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="macOS Swift SDK required"
)
def test_side_by_side_engine_environment(tmp_path: Path) -> None:
    launcher = Path(__file__).resolve().parents[2] / "HearthApp/Hearth/HearthApp.swift"
    policy = launcher.read_text().split("private enum SideBySideTest {", 1)[1]
    policy = policy.split("    static func rewritePrompt(", 1)[0]
    harness = tmp_path / "main.swift"
    harness.write_text(
        "import Foundation\nprivate enum SideBySideTest {" + policy + "}\n" + """
        let rewrite = "HEARTH_NB_REWRITE_ENABLED"
        let parent = [
            "HEARTH_NB_SEARCH_READS_PAGE_ENABLED": "1",
            "HEARTH_NB_SEND_ENABLED": "1",
            "HEARTH_NB_REMINDERS_ENABLED": "1",
            "HEARTH_OLLAMA_API_KEY": "synthetic",
            "PYTHONPATH": "/synthetic/untrusted",
        ]
        func launch(bundle: String = "com.hearth.app.sidebyside-test",
                    marker: String? = "hearth-side-by-side-isolated-launcher-v1",
                    isolated: Bool = true, override: String? = nil) -> [String: String]? {
            var environment = parent
            environment[rewrite] = override
            return SideBySideTest.engineEnvironment(
                bundleID: bundle, launcherMarker: marker, storageIsolated: isolated, parent: environment
            )
        }
        let cases = [
            "isolated": launch(),
            "wrongBundle": launch(bundle: "com.hearth.other", override: "1"),
            "noMarker": launch(marker: nil, override: "1"),
            "wrongMarker": launch(marker: "other"),
            "noSandbox": launch(isolated: false, override: "1"),
            "normal": launch(bundle: "com.hearth.app", marker: nil, isolated: false),
            "explicitZero": launch(override: "0"),
            "explicitFalse": launch(override: "false"),
            "explicitEmpty": launch(override: ""),
        ]
        print(String(decoding: try JSONEncoder().encode(cases), as: UTF8.self))
        """
    )
    exe = tmp_path / "launch-environment"
    subprocess.run(
        ["swiftc", "-swift-version", "5", "-module-cache-path", str(tmp_path / "modules"),
         str(harness), "-o", str(exe)],
        check=True, capture_output=True, text=True, timeout=90,
    )
    result = subprocess.run([str(exe)], check=True, capture_output=True, text=True, timeout=10)
    rewrite = "HEARTH_NB_REWRITE_ENABLED"
    assert json.loads(result.stdout) == {
        "isolated": {rewrite: "1"},
        "wrongBundle": None,
        "noMarker": None,
        "wrongMarker": None,
        "noSandbox": None,
        "normal": None,
        "explicitZero": {rewrite: "0"},
        "explicitFalse": {rewrite: "false"},
        "explicitEmpty": {rewrite: ""},
    }
