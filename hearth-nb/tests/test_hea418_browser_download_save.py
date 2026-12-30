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

from hearth_nb.browser import download_save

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
    assert (folder.stat().st_mode & 0o777) == 0o700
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


def test_replacement_before_cleanup_is_kept_and_not_ours_is_never_deleted(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_ftruncate = tmp_path / "downloads", os.ftruncate

    def swap_then_truncate(fd, length):
        (folder / plan.filename).unlink()
        (folder / plan.filename).write_bytes(b"keep")
        return real_ftruncate(fd, length)

    monkeypatch.setattr(os, "ftruncate", swap_then_truncate)
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF, b"x"], data_dir=tmp_path)
    assert [(p.name, p.read_bytes()) for p in folder.iterdir()] == [(plan.filename, b"keep")]


def test_replacement_between_check_and_removal_is_never_deleted(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_rename = tmp_path / "downloads", os.rename

    def swap_then_rename(src, dst, **kwargs):
        if str(dst).startswith(".discard-"):
            (folder / src).unlink()
            (folder / src).write_bytes(b"keep")
        return real_rename(src, dst, **kwargs)

    monkeypatch.setattr(os, "rename", swap_then_rename)
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF, b"x"], data_dir=tmp_path)
    assert [(p.name, p.read_bytes()) for p in folder.iterdir()] == [(plan.filename, b"keep")]


def test_final_entry_swapped_before_publication_exposes_nothing(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_stat, swapped = tmp_path / "downloads", os.stat, []

    real_fchmod = os.fchmod

    def refuse_to_publish(fd, mode):
        if mode:
            raise AssertionError("must not publish a swapped entry")
        return real_fchmod(fd, mode)

    def swap_before_check(path, *args, **kwargs):
        if path == plan.filename and not swapped:
            swapped.append(1)
            (folder / path).unlink()
            (folder / path).write_bytes(OTHER_PDF)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "fchmod", refuse_to_publish)
    monkeypatch.setattr(os, "stat", swap_before_check)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert [(p.name, p.read_bytes()) for p in folder.iterdir()] == [(plan.filename, OTHER_PDF)]


def test_swap_after_publication_check_is_refused(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_fchmod = tmp_path / "downloads", os.fchmod

    def swap_then_chmod(fd, mode):
        if mode:
            (folder / plan.filename).unlink()
            (folder / plan.filename).write_bytes(OTHER_PDF)
        return real_fchmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", swap_then_chmod)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert [(p.name, p.read_bytes()) for p in folder.iterdir()] == [(plan.filename, OTHER_PDF)]


def test_directory_replacing_entry_is_restored_and_single_unlink_failure_leaves_nothing(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_ftruncate = tmp_path / "downloads", os.ftruncate

    def swap_for_directory(fd, length):
        (folder / plan.filename).unlink()
        (folder / plan.filename).mkdir()
        return real_ftruncate(fd, length)

    monkeypatch.setattr(os, "ftruncate", swap_for_directory)
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF, b"x"], data_dir=tmp_path)
    assert [p.name for p in folder.iterdir()] == [plan.filename] and (folder / plan.filename).is_dir()


def test_single_unlink_failure_after_restoring_replacement_leaves_no_second_link(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_ftruncate, real_unlink, failed = tmp_path / "downloads", os.ftruncate, os.unlink, []

    def swap(fd, length):
        (folder / plan.filename).unlink()
        (folder / plan.filename).write_bytes(b"keep")
        return real_ftruncate(fd, length)

    def unlink_once_fails(path, *args, **kwargs):
        if str(path).startswith(".discard-") and not failed:
            failed.append(1)
            raise OSError("injected")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "ftruncate", swap)
    monkeypatch.setattr(os, "unlink", unlink_once_fails)
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF, b"x"], data_dir=tmp_path)
    monkeypatch.undo()
    assert [(p.name, p.read_bytes()) for p in folder.iterdir()] == [(plan.filename, b"keep")]


def test_lookup_failure_during_cleanup_leaves_no_file(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_stat, failed = os.stat, []

    def fail_once_on_hold(path, *args, **kwargs):
        if str(path).startswith(".discard-") and not failed:
            failed.append(1)
            raise PermissionError("injected")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", fail_once_on_hold)
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF, b"x"], data_dir=tmp_path)
    monkeypatch.undo()
    assert list((tmp_path / "downloads").iterdir()) == []


def test_persistent_rename_failure_still_leaves_no_file(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()

    def rename_fails(*args, **kwargs):
        raise PermissionError("injected")

    monkeypatch.setattr(os, "rename", rename_fails)
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF, b"x"], data_dir=tmp_path)
    monkeypatch.undo()
    assert list((tmp_path / "downloads").iterdir()) == []


def test_oversize_with_failing_staging_unlink_leaves_no_bytes(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()

    def unlink_fails(*args, **kwargs):
        raise OSError("injected")

    monkeypatch.setattr(os, "unlink", unlink_fails)
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF, b"x"], data_dir=tmp_path)
    monkeypatch.undo()
    # Unlink keeps failing, so an emptied staging file may remain, but never any approved bytes or a PDF name.
    assert all(p.stat().st_size == 0 and p.name.endswith(".part") for p in (tmp_path / "downloads").iterdir())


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


def test_setup_failure_leaves_no_part_file_and_spends_approval(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    token = approvals.issue(plan)

    def fdopen_fails(*args, **kwargs):
        raise OSError("injected")

    monkeypatch.setattr(os, "fdopen", fdopen_fails)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, token, [PDF], data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []
    assert not approvals.consume(token, plan)


def test_identity_failure_never_removes_replaced_entry(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_fstat = tmp_path / "downloads", os.fstat

    def swap_then_fail(fd):
        if not stat.S_ISREG(real_fstat(fd).st_mode):
            return real_fstat(fd)
        (folder / plan.filename).unlink()
        (folder / plan.filename).write_bytes(b"keep")
        raise OSError("injected")

    monkeypatch.setattr(os, "fstat", swap_then_fail)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert [p.read_bytes() for p in folder.iterdir()] == [b"keep"]


def test_existing_directory_at_final_name_stays_in_place(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    folder.mkdir(mode=0o700)
    (folder / plan.filename).mkdir()
    with pytest.raises(DownloadRefused, match="already saved"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert [p.name for p in folder.iterdir()] == [plan.filename] and (folder / plan.filename).is_dir()


def test_passing_identity_failure_leaves_no_staging_file(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_fstat, failed = os.fstat, []

    def fail_once(fd):
        if not stat.S_ISREG(real_fstat(fd).st_mode) or failed:
            return real_fstat(fd)
        failed.append(1)
        raise OSError("injected")

    monkeypatch.setattr(os, "fstat", fail_once)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert list((tmp_path / "downloads").iterdir()) == []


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
