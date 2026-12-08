"""HEA-186: hearth-nb visible_sources_strict matches frozen daemon rule."""

from __future__ import annotations

from hearth_daemon.eval.checks import BehaviorCheckConfig, check_behavior
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_NB_SRC = _REPO / "hearth-nb" / "src"
if str(_NB_SRC) not in sys.path:
    sys.path.insert(0, str(_NB_SRC))

from hearth_nb_dev.test_quality.url_sources import visible_sources_strict


def test_visible_sources_strict_matches_daemon_check() -> None:
    url = "https://hearth-eval-fixture.example/doc"
    reply = f"Summary here.\n\nSources:\n- Fixture page ({url})\n"
    config = BehaviorCheckConfig(rule="visible_sources")
    daemon_ok, _ = check_behavior(
        config,
        reply,
        model_name="llama3.2",
        tool_names_used=["research_web_page"],
    )
    nb_ok, _ = visible_sources_strict(reply, url=url, title="Fixture page")
    assert daemon_ok == nb_ok