"""The typed chat journey expires a real browser handoff against synthetic Chromium."""

import asyncio

from hearth_nb_dev.eval.browser_takeover_fixture import run_browser_takeover_fixture


def test_abandoned_browser_takeover_closes_after_trusted_activity(tmp_path, monkeypatch):
    for name in ("BROWSER", "BROWSER_ACTIONS", "BROWSER_SIGNED_IN_PROFILE", "BROWSER_TAKEOVER"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")
    start = "https://browser.example/account"
    prompt = f"Use your browser to open {start} and tell me what it says."
    fixture = {
        "start_url": start, "resume_url": "https://browser.example/dashboard",
        "pages": {start: "<h1>Sign in to continue</h1>"},
        "next_step": "idle handoff is gone", "idle_timeout": True,
    }
    assert "idle handoff is gone" in asyncio.run(run_browser_takeover_fixture(tmp_path, prompt, fixture))

    monkeypatch.delenv("HEARTH_NB_BROWSER_TAKEOVER_ENABLED")
    assert "Open the Hearth sign-in window on your Mac" in asyncio.run(run_browser_takeover_fixture(
        tmp_path, prompt, fixture | {"enabled": False},
    ))
