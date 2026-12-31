"""Exercise local presentation saves through the approval gate."""

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore


@pytest.fixture
def save(tmp_path, monkeypatch):
    from hearth_nb.tools.office_slides import OfficeSlides

    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "0")
    root = (tmp_path / "allowed").resolve()
    root.mkdir()
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "hearth.db"))
    return root, gate, OfficeSlides(gate, allowed_roots=[root])


def request(slides, folder):
    return slides.request(
        chat_id="project-chat", user_id="project-owner",
        folder=folder, filename="Project.pptx", title="Project",
        slides=[{"title": "Setup", "bullets": ["Reserve the room"]}],
    )


@pytest.mark.parametrize("redirect", [False, True], ids=["outside-at-request", "redirected-after-request"])
def test_refuses_outside_folder(save, tmp_path, redirect):
    root, gate, slides = save
    outside = tmp_path / "outside"
    outside.mkdir()
    folder = root / "slides"
    if redirect:
        folder.mkdir()
        request(slides, folder)
        pending = gate.get_pending("project-chat")
        assert pending
        assert gate.mark_confirm_delivered(pending.action_id, chat_id="project-chat", user_id="project-owner")
        folder.rmdir()
        folder.symlink_to(outside, target_is_directory=True)
        reply = gate.handle_user_reply("project-chat", "yes", user_id="project-owner")
    else:
        reply = request(slides, outside)
    assert isinstance(reply, str) and "allowed folder" in reply
    assert not gate.has_pending("project-chat")
    assert not any(outside.iterdir())
    assert set(root.iterdir()) == ({folder} if redirect else set())


def test_preserves_file_created_after_prompt(save):
    root, gate, slides = save
    destination = root / "Project.pptx"
    assert str(destination) in request(slides, root)
    assert not any(root.iterdir())

    destination.write_bytes(b"Someone else's file")
    pending = gate.get_pending("project-chat")
    assert pending
    assert gate.mark_confirm_delivered(pending.action_id, chat_id="project-chat", user_id="project-owner")
    reply = gate.handle_user_reply("project-chat", "yes", user_id="project-owner")

    assert isinstance(reply, str) and "already exists" in reply and str(destination) in reply
    assert destination.read_bytes() == b"Someone else's file"
    assert list(root.iterdir()) == [destination]
    assert not gate.has_pending("project-chat")
