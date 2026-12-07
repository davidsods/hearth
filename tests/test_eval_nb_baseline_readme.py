"""HEA-205: the documented nb baseline capture must match the gate's repeat and seed."""

from __future__ import annotations

import re
from pathlib import Path

from hearth_daemon.eval.reliability import GATE_MIN_REPEAT

README = Path(__file__).resolve().parents[1] / "evals/baselines/nb/README.md"


def test_documented_capture_and_gate_use_gate_repeat_and_seed() -> None:
    blocks = re.findall(r"```bash\n(.*?)```", README.read_text(encoding="utf-8"), re.DOTALL)
    commands = [b for b in blocks if "hearth_daemon.eval" in b]

    assert any("--write-baseline-metrics" in c for c in commands)
    assert any("--gate" in c for c in commands)
    for command in commands:
        assert f"--repeat {GATE_MIN_REPEAT} " in command
        assert "--seed 42" in command
