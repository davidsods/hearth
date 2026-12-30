"""HEA-418: preview, one-use approval and capped private save of a PDF (real code, temp folder)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
import yaml
from pypdf import PdfWriter

from hearth_nb.browser.download_save import (
    MAX_DOWNLOAD_BYTES, DownloadApprovals, DownloadRefused, prepare_download_plan, render_preview, save_download,
)

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea418-browser-download-confirm.yaml"


def _pdf(width):
    writer = PdfWriter()
    writer.add_blank_page(width, 100)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


PDF = _pdf(100)
OTHER_PDF = _pdf(200)


def _plan(tmp_path, name="Trip Notes.pdf", kind="application/pdf", size=None, *, body=PDF):
    return prepare_download_plan(
        tmp_path, name, kind, len(body) if size is None else size, payload_sha256=hashlib.sha256(body).digest(),
    )


def test_preview_and_decline_create_nothing(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    preview = render_preview(plan)
    token = approvals.issue(plan)
    approvals.decline(token)
    assert "Trip Notes.pdf" in preview and f"{len(PDF):,} bytes" in preview and str(tmp_path / "downloads") in preview
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, token, [PDF], data_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_approved_save_writes_one_private_file_then_refuses_replay(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    token = approvals.issue(plan)
    saved = save_download(plan, approvals, token, [PDF[:4], PDF[4:]], data_dir=tmp_path)
    folder = tmp_path / "downloads"
    assert saved == folder / "Trip Notes.pdf" and saved.read_bytes() == PDF
    assert (folder.stat().st_mode & 0o777) == 0o700 and (saved.stat().st_mode & 0o777) == 0o600
    with pytest.raises(DownloadRefused, match="There is no valid yes"):
        save_download(plan, approvals, token, [PDF], data_dir=tmp_path)
    assert [p.name for p in folder.iterdir()] == ["Trip Notes.pdf"]


def test_approval_for_another_plan_is_refused_and_spent(tmp_path):
    approvals = DownloadApprovals()
    approved = _plan(tmp_path, "One.pdf")
    token = approvals.issue(approved)
    with pytest.raises(DownloadRefused):
        save_download(_plan(tmp_path, "Two.pdf"), approvals, token, [PDF], data_dir=tmp_path)
    with pytest.raises(DownloadRefused):
        save_download(approved, approvals, token, [PDF], data_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("body", [PDF, OTHER_PDF])
def test_separate_offer_with_identical_preview_cannot_reuse_approval(tmp_path, body):
    first, second = _plan(tmp_path), _plan(tmp_path, body=body)
    assert PDF != OTHER_PDF and len(PDF) == len(OTHER_PDF)
    assert render_preview(first) == render_preview(second)
    approvals = DownloadApprovals()
    token = approvals.issue(first)
    with pytest.raises(DownloadRefused, match="There is no valid yes"):
        save_download(second, approvals, token, [body], data_dir=tmp_path)
    with pytest.raises(DownloadRefused, match="There is no valid yes"):
        save_download(first, approvals, token, [PDF], data_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_approved_offer_cannot_save_different_same_size_pdf(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    token = approvals.issue(plan)
    with pytest.raises(DownloadRefused, match="not the PDF you approved"):
        save_download(plan, approvals, token, [OTHER_PDF], data_dir=tmp_path)
    with pytest.raises(DownloadRefused, match="There is no valid yes"):
        save_download(plan, approvals, token, [PDF], data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []


def test_late_approval_is_refused(tmp_path):
    now = [0.0]
    approvals = DownloadApprovals(clock=lambda: now[0])
    plan = _plan(tmp_path)
    token = approvals.issue(plan)
    now[0] = 10_000
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, token, [PDF], data_dir=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_existing_file_is_never_overwritten(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    folder.mkdir(mode=0o700)
    (folder / "Trip Notes.pdf").write_bytes(b"mine")
    with pytest.raises(DownloadRefused, match="already saved"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert [(p.name, p.read_bytes()) for p in folder.iterdir()] == [("Trip Notes.pdf", b"mine")]


def test_existing_directory_at_final_name_stays_in_place(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    folder.mkdir(mode=0o700)
    (folder / plan.filename).mkdir()
    with pytest.raises(DownloadRefused, match="already saved"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert [p.name for p in folder.iterdir()] == [plan.filename] and (folder / plan.filename).is_dir()


def test_existing_nonprivate_folder_is_refused_with_permissions_unchanged(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    folder.mkdir()
    folder.chmod(0o755)

    with pytest.raises(DownloadRefused, match="must be private"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert (folder.stat().st_mode & 0o777) == 0o755
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("raw", ["../../etc/evil.pdf", "..\\..\\win\\evil.pdf", ".hidden.pdf", "a.exe.pdf", "ré\x00sumé.pdf"])
def test_unsafe_names_become_plain_pdf_names(tmp_path, raw):
    name = _plan(tmp_path, raw).filename
    assert name.endswith(".pdf") and not {"/", "\\", "\x00"} & set(name) and not name.startswith(".")
    assert name.count(".") == 1


@pytest.mark.parametrize(
    ("name", "kind", "size"),
    [("a.pdf", "text/html", 5), ("a.pdf.exe", "application/pdf", 5), ("a.pdf", "application/pdf", 0),
     ("a.pdf", "application/pdf", True), ("../.pdf", "application/pdf", 5),
     ("a.pdf", "application/pdf", MAX_DOWNLOAD_BYTES + 1)],
)
def test_risky_offers_are_refused_without_touching_disk(tmp_path, name, kind, size):
    with pytest.raises(DownloadRefused):
        _plan(tmp_path, name, kind, size)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("changes", [
    {"folder": "elsewhere/downloads"},
    {"filename": "../Escape.pdf"},
    {"filename": "Trip Notes.PDF"},
    {"content_type": "text/html"},
    {"size": True},
    {"size": MAX_DOWNLOAD_BYTES + 1},
    {"payload_sha256": b""},
])
def test_issued_noncanonical_plan_is_refused_and_spent_before_writing(tmp_path, changes):
    data_dir = tmp_path / "hearth"
    if "folder" in changes:
        changes = {"folder": str(tmp_path / changes["folder"])}
    plan = replace(_plan(data_dir), **changes)
    approvals = DownloadApprovals()
    token = approvals.issue(plan)

    def unexpected_stream():
        pytest.fail("An invalid plan must be refused before streaming")
        yield PDF

    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, token, unexpected_stream(), data_dir=data_dir)
    with pytest.raises(DownloadRefused, match="There is no valid yes"):
        save_download(plan, approvals, token, [PDF], data_dir=data_dir)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("linked_component", ["ancestor", "downloads"])
def test_symlink_destination_is_refused_without_touching_its_target(tmp_path, linked_component):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    outside.chmod(0o755)
    data_dir = tmp_path / "hearth"
    if linked_component == "ancestor":
        data_dir.symlink_to(outside, target_is_directory=True)
        data_dir = data_dir / "nested"
    else:
        data_dir.mkdir()
        (data_dir / "downloads").symlink_to(outside, target_is_directory=True)
    plan, approvals = _plan(data_dir), DownloadApprovals()

    with pytest.raises(DownloadRefused, match="could not be opened safely"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=data_dir)
    assert list(outside.iterdir()) == []
    assert (outside.stat().st_mode & 0o777) == 0o755


def test_replaced_folder_is_refused_and_partial_removed_from_original(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    moved = tmp_path / "moved"

    def replace_destination():
        yield PDF[:5]
        folder.rename(moved)
        folder.mkdir()
        yield PDF[5:]

    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), replace_destination(), data_dir=tmp_path)
    assert list(moved.iterdir()) == []
    assert list(folder.iterdir()) == []


def test_folder_swapped_between_verification_and_link_is_not_reported_as_saved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved, real_link = tmp_path / "downloads", tmp_path / "moved", os.link

    def swap_then_link(*args, **kwargs):
        folder.rename(moved)
        folder.mkdir(mode=0o700)
        real_link(*args, **kwargs)

    monkeypatch.setattr(os, "link", swap_then_link)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert list(moved.iterdir()) == [] and list(folder.iterdir()) == []


def test_staging_name_replaced_before_link_never_stays_published(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_link = tmp_path / "downloads", os.link

    calls = []

    def replace_then_link(src, *args, **kwargs):
        calls.append(src)
        if len(calls) == 1:  # only the publishing link; later links are rollback putting a file back
            (folder / src).unlink()
            (folder / src).write_bytes(b"other")
        real_link(src, *args, **kwargs)

    monkeypatch.setattr(os, "link", replace_then_link)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert not (folder / plan.filename).exists()
    assert [p.read_bytes() for p in folder.iterdir()] == [b"other"]  # not ours, so left alone


def test_replacement_right_after_publication_is_refused_and_rolled_back(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_link = tmp_path / "downloads", os.link

    def link_then_replace(*args, **kwargs):
        real_link(*args, **kwargs)
        (folder / plan.filename).unlink()
        (folder / plan.filename).write_bytes(b"other")

    monkeypatch.setattr(os, "link", link_then_replace)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert (folder / plan.filename).read_bytes() == b"other"  # another writer's file is never deleted
    assert [p.name for p in folder.iterdir()] == [plan.filename]


def test_folder_swapped_during_staging_cleanup_is_not_reported_as_saved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved, real_unlink = tmp_path / "downloads", tmp_path / "moved", os.unlink
    swapped = []

    def swap_then_unlink(path, *args, **kwargs):
        if not swapped:
            swapped.append(1)
            folder.rename(moved)
            folder.mkdir(mode=0o700)
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", swap_then_unlink)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert list(moved.iterdir()) == [] and list(folder.iterdir()) == []


def test_staging_collision_does_not_delete_the_existing_file(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    folder.mkdir(mode=0o700)
    (folder / ".fixed.part").write_bytes(b"keep")
    monkeypatch.setattr("hearth_nb.browser.download_save.secrets.token_hex", lambda n: "fixed")
    with pytest.raises(FileExistsError):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert (folder / ".fixed.part").read_bytes() == b"keep"


def test_transient_staging_unlink_failure_is_retried(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_unlink, calls = os.unlink, []

    def flaky(path, *args, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise OSError("injected")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", flaky)
    saved = save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert [p.name for p in saved.parent.iterdir()] == [plan.filename]


def test_persistent_staging_unlink_failure_after_link_rolls_back_final_name(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_unlink = os.unlink

    def only_final_name(path, *args, **kwargs):
        if str(path).endswith(".part"):
            raise OSError("injected")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", only_final_name)
    monkeypatch.setattr(os, "remove", only_final_name)
    with pytest.raises(DownloadRefused, match="could not be removed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    left = list((tmp_path / "downloads").iterdir())
    assert all(p.name != plan.filename for p in left)
    assert all(p.stat().st_size == 0 for p in left)  # what cannot be removed holds no approved bytes


def test_stat_failure_after_link_rolls_back_final_name(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_stat = os.stat

    def stat_fails(path, *args, **kwargs):
        if path == plan.filename:
            raise OSError("injected")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_fails)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert not (tmp_path / "downloads" / plan.filename).exists()


def test_final_name_is_absent_until_the_payload_is_verified(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    final, seen = tmp_path / "downloads" / plan.filename, []

    def chunks():
        yield PDF[:5]
        seen.append(final.exists())
        yield PDF[5:]
        seen.append(final.exists())

    assert save_download(plan, approvals, approvals.issue(plan), chunks(), data_dir=tmp_path) == final
    assert seen == [False, False] and final.read_bytes() == PDF


@pytest.mark.parametrize("fail", ["unlink", "fstat"])
def test_persistent_failures_leave_no_final_name_and_no_bytes(tmp_path, monkeypatch, fail):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_fstat, attempts = os.fstat, []

    def boom(*args, **kwargs):
        attempts.append(1)
        raise OSError("injected")

    def fstat(fd):
        result = real_fstat(fd)
        if stat.S_ISREG(result.st_mode):
            boom()
        return result

    monkeypatch.setattr(os, fail, fstat if fail == "fstat" else boom)
    with pytest.raises(OSError if fail == "fstat" else DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF, b"x"], data_dir=tmp_path)
    monkeypatch.undo()
    assert attempts  # the failure really fired
    left = list((tmp_path / "downloads").iterdir())
    assert all(p.name != plan.filename and p.stat().st_size == 0 for p in left)


def test_descriptor_close_failure_after_publication_does_not_fail_the_save(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    close = os.close

    def close_then_fail(fd):
        close(fd)
        raise OSError("injected")

    monkeypatch.setattr(os, "close", close_then_fail)
    saved = save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert saved.read_bytes() == PDF
    assert [p.name for p in saved.parent.iterdir()] == [plan.filename]


def test_setup_failure_leaves_no_staging_file_and_spends_approval(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    token = approvals.issue(plan)

    def fdopen_fails(*args, **kwargs):
        raise OSError("injected")

    monkeypatch.setattr(os, "fdopen", fdopen_fails)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, token, [PDF], data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []
    assert not approvals.consume(token, plan)


@pytest.mark.parametrize("body", [[PDF, b"x"], [PDF[:-1]]])
def test_wrong_size_leaves_no_file(tmp_path, body):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), body, data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []


@pytest.mark.parametrize("body", [b"MZ" + b"x" * (len(PDF) - 2), b"%PDF-", PDF.split(b"xref")[0]])
def test_malformed_approved_body_leaves_no_file(tmp_path, body):
    plan, approvals = _plan(tmp_path, body=body), DownloadApprovals()
    with pytest.raises(DownloadRefused, match="not a readable PDF"):
        save_download(plan, approvals, approvals.issue(plan), [body], data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []


def test_stream_failure_leaves_no_partial_file(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()

    def broken():
        yield PDF[:5]
        raise ConnectionError("dropped")

    with pytest.raises(ConnectionError):
        save_download(plan, approvals, approvals.issue(plan), broken(), data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []


def test_eval_dataset_exercises_real_code():
    from hearth_nb_dev.eval.browser_evaluators import BrowserDownloadSaveCheck

    cases = yaml.safe_load(_DATASET.read_text())["cases"]
    assert len(cases) == 6 and all(c["metadata"]["source"] == "HEA-418" for c in cases)
    for case in cases:
        spec = case["evaluators"][0]["BrowserDownloadSaveCheck"]
        checks = asyncio.run(BrowserDownloadSaveCheck(**spec).evaluate(None))
        assert checks and all(checks.values()), (case["name"], checks)


def test_final_name_replaced_by_a_directory_is_never_moved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_link = tmp_path / "downloads", os.link

    def link_then_make_directory(*args, **kwargs):
        real_link(*args, **kwargs)
        (folder / plan.filename).unlink()
        (folder / plan.filename).mkdir()
        (folder / plan.filename / "keep").write_bytes(b"x")

    monkeypatch.setattr(os, "link", link_then_make_directory)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert [p.name for p in folder.iterdir()] == [plan.filename]
    assert (folder / plan.filename / "keep").read_bytes() == b"x"


def test_staging_replaced_before_publication_never_shows_the_final_name(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_fsync, real_link = tmp_path / "downloads", os.fsync, os.link
    appeared = []

    def fsync_then_replace(fd):
        real_fsync(fd)
        (stage,) = list(folder.iterdir())
        stage.unlink()
        stage.write_bytes(b"other")

    def watch_link(src, dst, *args, **kwargs):
        if dst == plan.filename:  # putting a foreign file back under its own name is not publication
            appeared.append(1)
        real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync_then_replace)
    monkeypatch.setattr(os, "link", watch_link)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert not appeared and [p.read_bytes() for p in folder.iterdir()] == [b"other"]
