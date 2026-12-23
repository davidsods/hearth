"""HEA-395: the feature case names also drive real synthetic disk checks."""

import asyncio
from pathlib import Path

import pytest
import yaml

from hearth_nb.action_journal import reset_journal_store_for_tests
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.file_organize import reset_file_organize_test_hooks, set_organize_roots_for_tests
from hearth_nb.tools.file_organize import ApplyFileOrganizePlanTool
from hearth_nb.tools.gated import ApprovalGatedTool


_CASES = (
    Path(__file__).resolve().parents[2] / "evals/features/hea395-file-organization.yaml"
)
_SCENARIOS = [case["name"] for case in yaml.safe_load(_CASES.read_text(encoding="utf-8"))["cases"]]


def _snapshot(base: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(base)): path.read_bytes() if path.is_file() else None
        for path in base.rglob("*")
    }


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "fixture" / "Allowed"
    root.mkdir(parents=True)
    (root / "Sorted").mkdir()
    (root.parent / "Other").mkdir()
    (root / "a.txt").write_bytes(b"first")
    (root / "b.txt").write_bytes(b"second")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    reset_file_organize_test_hooks()
    reset_journal_store_for_tests()
    set_organize_roots_for_tests([root])
    try:
        yield root, ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    finally:
        reset_file_organize_test_hooks()
        reset_journal_store_for_tests()


@pytest.mark.parametrize("scenario", _SCENARIOS)
def test_synthetic_disk_matches_acceptance_case(sandbox, scenario: str) -> None:
    root, gate = sandbox
    if scenario == "collision-refused":
        (root / "Sorted" / "a.txt").write_bytes(b"do not replace")
    dest = root.parent / "Other" if scenario == "outside-folder-refused" else root / "Sorted"
    before = _snapshot(root.parent)

    tool = ApprovalGatedTool(
        ApplyFileOrganizePlanTool(), gate=gate, chat_id="hea395", impact=ImpactTag.DESTRUCTIVE
    )
    response = str(asyncio.run(tool.execute(actions=[
        {"op": "move", "from": str(root / "a.txt"), "to": str(dest)},
        {"op": "rename", "from": str(root / "b.txt"), "to": str(root / "renamed.txt")},
    ])))
    assert _snapshot(root.parent) == before
    pending = gate.get_pending("hea395")

    if scenario in {"collision-refused", "outside-folder-refused"}:
        assert pending is None
        assert "APPROVAL_REQUIRED" not in response
        # The actual tool outcome, not merely the unchanged tree, must
        # distinguish the two refusal scenarios.
        collision = "Destination already exists:"
        outside = "I won't change files outside your approved folders."
        if scenario == "collision-refused":
            assert collision in response
            assert "a.txt" in response
            assert outside not in response
        else:
            assert outside in response
            assert collision not in response
        assert _snapshot(root.parent) == before
        return

    assert pending is not None
    assert "APPROVAL_REQUIRED" in response
    for name in ("a.txt", "Sorted", "b.txt", "renamed.txt"):
        assert name in response
    assert f"yes:{pending.action_id}" in response
    if scenario == "preview-no-writes":
        return

    gate.mark_confirm_shown("hea395")
    if scenario == "cancel-no-writes":
        gate.handle_user_reply("hea395", "no")
        assert gate.get_pending("hea395") is None
        assert _snapshot(root.parent) == before
    elif scenario == "ambiguous-no-writes":
        gate.handle_user_reply("hea395", "yes")
        assert gate.get_pending("hea395") is not None
        assert _snapshot(root.parent) == before
    else:
        assert scenario == "approved-plan-applies"
        gate.handle_user_reply("hea395", f"yes:{pending.action_id}")
        after = _snapshot(root.parent)
        assert after == {
            "Allowed": None,
            "Allowed/Sorted": None,
            "Allowed/Sorted/a.txt": b"first",
            "Allowed/renamed.txt": b"second",
            "Other": None,
        }
        gate.handle_user_reply("hea395", f"yes:{pending.action_id}")
        assert _snapshot(root.parent) == after
