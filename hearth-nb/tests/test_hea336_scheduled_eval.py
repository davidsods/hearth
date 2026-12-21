"""HEA-336 feature eval twins: run evals/features/hea336-scheduled-tasks.yaml through the real handler."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hearth_nb.approvals import ApprovalGate, PERSISTED_APPROVALS_FLAG, PendingApprovalStore
from hearth_nb.scheduled_tasks.turn import handle_scheduled_task_turn
from hearth_nb.store.db import drop_hearth_db_handle

_YAML = Path(__file__).resolve().parents[2] / "evals/features/hea336-scheduled-tasks.yaml"
_CASES = [c for c in yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"] if not c["metadata"].get("runner")]


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_yaml_case(case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setenv(case["metadata"]["flag"], "true")
    db = tmp_path / "nb" / "hearth.db"
    gate = ApprovalGate(PendingApprovalStore(db))
    try:
        reply = handle_scheduled_task_turn(
            case["inputs"]["prompt"], chat_id="eval", data_dir=tmp_path, approval_gate=gate, user_id="eval-user"
        )
        assert reply is not None
        for ev in case["evaluators"]:
            if "HearthBehaviorCheck" in ev:
                rule = ev["HearthBehaviorCheck"]
                for needle in rule.get("require_substrings", []):
                    assert needle in reply, (needle, reply)
                for needle in rule.get("forbid_substrings", []):
                    assert needle not in reply, (needle, reply)
        assert gate.get_pending("eval") is None  # none of these cases may leave an approval open
    finally:
        drop_hearth_db_handle(db)
