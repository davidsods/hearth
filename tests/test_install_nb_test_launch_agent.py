from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_nb_test_install_script_does_not_touch_production_label() -> None:
    script = (REPO / "scripts/install-nb-test-launch-agent.sh").read_text(encoding="utf-8")
    assert "com.hearth.nb-test" in script
    assert "com.hearth.daemon.plist" in script
    assert "com.hearth.daemon-test" not in script.replace("com.hearth.daemon.plist", "")
    # Must refuse if production plist checksum changes.
    assert "production plist" in script.lower()


def test_nb_test_plist_template_uses_nb_test_paths_only() -> None:
    plist = (REPO / "scripts/com.hearth.nb-test.plist.template").read_text(encoding="utf-8")
    assert "com.hearth.nb-test" in plist
    assert "com.hearth.daemon" not in plist
    assert "HEARTH_DATA_DIR" in plist
    assert "hearth_nb" in plist
    assert "PYTHONPATH" in plist
    assert "__HEARTH_REPO__/src" in plist


def test_nb_test_plist_template_enables_document_qa() -> None:
    plist = (REPO / "scripts/com.hearth.nb-test.plist.template").read_text(encoding="utf-8")
    assert "HEARTH_NB_DOCUMENT_QA_ENABLED" in plist
    assert "<string>1</string>" in plist.split("HEARTH_NB_DOCUMENT_QA_ENABLED", 1)[1]


def test_nb_test_plist_template_enables_multiturn_history() -> None:
    plist = (REPO / "scripts/com.hearth.nb-test.plist.template").read_text(encoding="utf-8")
    assert "HEARTH_NB_HISTORY_ENABLED" in plist
    assert "<string>1</string>" in plist.split("HEARTH_NB_HISTORY_ENABLED", 1)[1]


def test_nb_test_plist_template_enables_os_egress_for_test_bot() -> None:
    plist = (REPO / "scripts/com.hearth.nb-test.plist.template").read_text(encoding="utf-8")
    assert "hearth-nb-os-egress-wrap.sh" in plist
    assert "HEARTH_NB_OS_EGRESS_ENFORCE" in plist
    assert "HEARTH_EGRESS_LOG" in plist

