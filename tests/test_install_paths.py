"""Audit paths install / app / daemon touch (documentation test)."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Paths written or managed by install-dev.sh / uninstall-dev.sh / Hearth.app onboarding.
INSTALLER_PATHS = [
    "~/Library/Application Support/Hearth",
    "~/Library/Application Support/Hearth/install-receipt.json",
    "~/Library/Application Support/Hearth/install-state.json",
    "~/Library/Application Support/Hearth/.python-for-venv",
    "~/Library/Application Support/Hearth/.env",
    "~/Library/Application Support/Hearth/secrets/telegram-bot-token",
    "~/Library/Application Support/Hearth/venv",
    "~/Library/Application Support/Hearth/data",
    "~/Library/Application Support/Hearth/logs",
    "~/Library/LaunchAgents/com.hearth.daemon.plist",
    "~/Library/Preferences/com.hearth.app.plist",
    "~/Library/Caches/com.hearth.app",
    "/Applications/Hearth.app",
    "~/hearth",
    "~/hearth/.hearth-installer-managed",
]

SCRIPT_FILES = [
    "scripts/install-dev.sh",
    "scripts/uninstall-dev.sh",
    "scripts/lib/install-receipt.sh",
    "scripts/lib/hearth-script-bootstrap.sh",
    "scripts/lib/hearth-uninstall-lib.sh",
    "scripts/hearth-daemon-bootstrap.sh",
]


def test_installer_scripts_exist():
    for rel in SCRIPT_FILES:
        assert (REPO_ROOT / rel).is_file(), rel


def test_uninstall_references_receipt_field_names():
    text = (REPO_ROOT / "scripts/uninstall-dev.sh").read_text(encoding="utf-8")
    for field in (
        "ollama_installed_by_hearth",
        "ollama_model_pulled_by_hearth",
        "clone_managed_by_hearth",
        "brew_python_installed_by_hearth",
    ):
        assert field in text


def test_install_writes_receipt_keys():
    text = (REPO_ROOT / "scripts/install-dev.sh").read_text(encoding="utf-8")
    assert "sync_install_receipt" in text
    assert "hearth_write_receipt" in text
    assert "telegram-only" in text
    assert "hearth.devTestInstall" in text


def test_install_ollama_brew_without_mid_install_receipt():
    text = (REPO_ROOT / "scripts/install-dev.sh").read_text(encoding="utf-8")
    assert "hearth_brew_install ollama" in text
    assert "brew services start ollama" in text
    assert "/api/version" in text
    ollama_block = text.split("install_ollama()")[1].split("ollama_api_ready()")[0]
    assert "sync_install_receipt" not in ollama_block
    preflight_block = text.split("run_mac_preflight()")[1].split("python_version_triple()")[0]
    assert "sync_install_receipt" not in preflight_block


def test_uninstall_stops_ollama_brew_service():
    text = (REPO_ROOT / "scripts/uninstall-dev.sh").read_text(encoding="utf-8")
    assert "brew services stop ollama" in text


def test_uninstall_keep_data_mode_documented():
    text = (REPO_ROOT / "scripts/uninstall-dev.sh").read_text(encoding="utf-8")
    lib = (REPO_ROOT / "scripts/lib/hearth-uninstall-lib.sh").read_text(encoding="utf-8")
    assert "--keep-data" in text
    assert "run_keep_data" in text
    assert "hearth.db" in lib


def test_uninstall_remove_everything_purges_secrets():
    text = (REPO_ROOT / "scripts/uninstall-dev.sh").read_text(encoding="utf-8")
    assert "--remove-everything" in text
    assert "remove_app_support_purge" in text
    assert "hearth_telegram_vault_py purge" in text
    block = text.split("remove_ollama_model()")[1].split("remove_ollama_if_installed")[0]
    assert "HEARTH_UNINSTALL_REMOVE_OLLAMA_MODELS" in block
    assert 'ollama rm "${OLLAMA_MODEL}"' in block


def test_install_skips_ollama_pull_when_model_present():
    text = (REPO_ROOT / "scripts/install-dev.sh").read_text(encoding="utf-8")
    pull = text.split("pull_base_model()")[1].split("hearth_ollama_context_py()")[0]
    assert "already present" in pull
    assert "ollama pull" in pull


def test_install_creates_hearth_ollama_variant():
    text = (REPO_ROOT / "scripts/install-dev.sh").read_text(encoding="utf-8")
    assert "ensure_hearth_ollama_variant" in text
    assert "hearth_daemon.ollama_context" in text
    assert "HEARTH_OLLAMA_NUM_CTX" in text


def test_install_dev_mac_preflight_before_ollama_install():
    text = (REPO_ROOT / "scripts/install-dev.sh").read_text(encoding="utf-8")
    main_body = text.split("main() {", 1)[1]
    assert main_body.index("run_mac_preflight") < main_body.index("install_ollama")


def test_onboarding_store_dev_test_keys():
    store = REPO_ROOT / "HearthApp/Hearth/OnboardingStore.swift"
    content = store.read_text(encoding="utf-8")
    assert "hearth.devTestInstall" in content
    assert "applyInstallState" in content


def test_env_config_channel_flags():
    env = REPO_ROOT / "HearthApp/Hearth/EnvConfigStore.swift"
    content = env.read_text(encoding="utf-8")
    assert "HEARTH_CHANNEL_TELEGRAM_ENABLED" in content
    assert "HEARTH_CHANNEL_WHATSAPP_ENABLED" in content


def test_env_config_strips_mail_fixture_lane_keys():
    env = REPO_ROOT / "HearthApp/Hearth/EnvConfigStore.swift"
    content = env.read_text(encoding="utf-8")
    assert '"HEARTH_NB_TEST_DAEMON" || key == "HEARTH_NB_MAIL_FIXTURE"' in content
    assert '|| key == "HEARTH_NB_RESEARCH_FIXTURE"' in content
