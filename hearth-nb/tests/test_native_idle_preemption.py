"""Regression at the scheduler's process-shared composer marker boundary."""

import asyncio
import os
from contextlib import closing
from types import SimpleNamespace

from hearth_nb.idle_scheduler import IdleScheduler
from hearth_nb_dev.eval.agent_entry import run_mac_composer_idle_scenario


def test_composer_edit_interrupts_background_and_draft_clear_extends_cooldown(tmp_path):
    asyncio.run(run_mac_composer_idle_scenario(tmp_path))


def test_existing_composer_marker_does_not_extend_startup_cooldown(tmp_path):
    marker = tmp_path / "nb" / "mac-composer-activity"
    marker.parent.mkdir()
    marker.touch()
    os.utime(marker, (1, 1))

    now = 1000.0
    settings = SimpleNamespace(
        data_dir=tmp_path, ollama_base_url="http://127.0.0.1:11434/v1", ollama_model="synthetic",
    )
    lane = IdleScheduler(settings, cooldown=10, clock=lambda: now, power=lambda: None)
    with closing(lane.db):
        now += 10
        assert lane.eligible()
