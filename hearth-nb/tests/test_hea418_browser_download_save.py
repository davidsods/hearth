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


def test_folder_replacement_at_link_rolls_back_publication(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    moved = tmp_path / "moved"
    link = os.link

    def replace_before_link(*args, **kwargs):
        if args[1] == plan.filename:
            folder.rename(moved)
            folder.mkdir(mode=0o700)
        return link(*args, **kwargs)

    monkeypatch.setattr(os, "link", replace_before_link)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert list(moved.iterdir()) == []
    assert list(folder.iterdir()) == []


def test_temporary_entry_replaced_during_stream_is_never_published(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    unrelated = tmp_path / "unrelated.pdf"
    unrelated.write_bytes(OTHER_PDF)

    def replace_temporary_entry():
        yield PDF[:5]
        (temporary,) = folder.glob(".download-*.part")
        temporary.unlink()
        temporary.symlink_to(unrelated)
        yield PDF[5:]

    with pytest.raises(DownloadRefused, match="temporary file changed"):
        save_download(plan, approvals, approvals.issue(plan), replace_temporary_entry(), data_dir=tmp_path)
    assert not os.path.lexists(folder / plan.filename)
    (replacement,) = folder.iterdir()
    assert replacement.readlink() == unrelated
    assert unrelated.read_bytes() == OTHER_PDF


def test_rollback_preserves_replacement_at_published_name(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    moved = tmp_path / "moved"
    link = os.link

    real_open = os.open
    linked = []

    def record_link(*args, **kwargs):
        link(*args, **kwargs)
        linked.append(1)

    def replace_after_publication_is_observed(path, *args, **kwargs):
        if linked and len(linked) == 1 and kwargs.get("dir_fd") is None:
            linked.append(2)  # the post-publication destination check opens the folder again
            folder.rename(moved)
            folder.mkdir(mode=0o700)
            published = moved / plan.filename
            published.unlink()
            published.write_bytes(OTHER_PDF)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "link", record_link)
    monkeypatch.setattr(os, "open", replace_after_publication_is_observed)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert list(moved.iterdir()) == [moved / plan.filename]
    assert (moved / plan.filename).read_bytes() == OTHER_PDF
    assert list(folder.iterdir()) == []


def test_rollback_keeps_directory_swapped_in_at_published_name(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved = tmp_path / "downloads", tmp_path / "moved"
    link = os.link

    def swap_in_directory_after_publish(*args, **kwargs):
        link(*args, **kwargs)
        if args[1] == plan.filename:
            folder.rename(moved)
            folder.mkdir(mode=0o700)
            (moved / plan.filename).unlink()
            (moved / plan.filename).mkdir()

    monkeypatch.setattr(os, "link", swap_in_directory_after_publish)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert any(p.is_dir() for p in moved.iterdir())  # the swapped-in directory is kept, never deleted
    assert list(folder.iterdir()) == []


def test_temporary_cleanup_failure_after_publication_rolls_the_save_back(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    unlink = os.unlink
    failed = []

    def unlink_fails_once_for_temporary(name, *args, **kwargs):
        if str(name).endswith(".part") and not failed:
            failed.append(name)
            raise OSError("injected")
        return unlink(name, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink_fails_once_for_temporary)
    with pytest.raises(DownloadRefused, match="could not be removed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []


def test_replacement_between_check_and_link_is_not_left_at_final_name(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    link = os.link

    def swap_then_link(*args, **kwargs):
        if args[1] == plan.filename:
            (temporary,) = folder.glob(".discard-*.part")
            temporary.unlink()
            temporary.write_bytes(OTHER_PDF)
        link(*args, **kwargs)

    monkeypatch.setattr(os, "link", swap_then_link)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    # The planted entry is not ours so it stays under its hidden name; the approved name must never hold it.
    assert [p.name for p in folder.iterdir() if not p.name.startswith(".discard-")] == []


def test_cleanup_never_removes_entry_swapped_in_before_cleanup(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    ftruncate = os.ftruncate
    swapped = []

    def swap_then_truncate(fd, length):
        (part,) = folder.glob(".download-*.part")
        swapped.append(part.name)
        part.unlink()
        part.write_bytes(b"keep")
        return ftruncate(fd, length)

    monkeypatch.setattr(os, "ftruncate", swap_then_truncate)
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF, b"x"], data_dir=tmp_path)
    (kept,) = folder.iterdir()
    assert kept.name == swapped[0] and kept.read_bytes() == b"keep"


def test_vanished_staging_entry_after_substitution_leaves_nothing_published(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    link = os.link

    def swap_link_and_remove(*args, **kwargs):
        if args[1] != plan.filename:
            return link(*args, **kwargs)
        (part,) = folder.glob(".discard-*.part")
        part.unlink()
        part.write_bytes(OTHER_PDF)
        link(*args, **kwargs)
        part.unlink()

    monkeypatch.setattr(os, "link", swap_link_and_remove)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert list(folder.iterdir()) == []  # the unapproved PDF is never left at the approved name


def test_replacement_right_after_link_is_never_deleted(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"

    def replace_after_link_then_fail(*args):
        if (folder / plan.filename).exists():  # runs again only once the link has published
            (folder / plan.filename).unlink()
            (folder / plan.filename).write_bytes(b"keep")
            raise DownloadRefused("injected")

    monkeypatch.setattr(download_save, "_verify_destination", replace_after_link_then_fail)
    with pytest.raises(DownloadRefused, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert (folder / plan.filename).read_bytes() == b"keep"
    assert [p.name for p in folder.iterdir()] == [plan.filename]


def test_replacement_just_before_staging_removal_is_never_deleted(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_rename, swapped = tmp_path / "downloads", os.rename, []

    def swap_then_rename(src, dst, **kwargs):
        if str(src).startswith(".download-") and not swapped:
            swapped.append(1)
            (folder / src).unlink()
            (folder / src).write_bytes(b"keep")
        return real_rename(src, dst, **kwargs)

    monkeypatch.setattr(os, "rename", swap_then_rename)
    with pytest.raises(DownloadRefused):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert b"keep" in [p.read_bytes() for p in folder.iterdir()]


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


def test_lookup_error_right_after_publication_rolls_back(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    link, real_stat = os.link, os.stat
    linked = []

    def record(*args, **kwargs):
        link(*args, **kwargs)
        linked.append(1)

    def stat_fails_once_after_link(*args, **kwargs):
        if linked and kwargs.get("dir_fd") is not None and len(linked) == 1:
            linked.append(2)
            raise PermissionError("injected")
        return real_stat(*args, **kwargs)

    monkeypatch.setattr(os, "link", record)
    monkeypatch.setattr(os, "stat", stat_fails_once_after_link)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert list((tmp_path / "downloads").iterdir()) == []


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


def test_setup_failure_never_removes_replaced_part_entry(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, unrelated = tmp_path / "downloads", tmp_path / "unrelated"
    unrelated.write_bytes(b"keep")
    fdopen = os.fdopen

    def replace_then_fail(*args, **kwargs):
        (part,) = folder.glob(".download-*.part")
        part.unlink()
        part.symlink_to(unrelated)
        raise OSError("injected")

    monkeypatch.setattr(os, "fdopen", replace_then_fail)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert fdopen is not os.fdopen
    assert unrelated.read_bytes() == b"keep"
    (leftover,) = folder.iterdir()
    assert leftover.is_symlink()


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
        (part,) = folder.glob(".download-*.part")
        part.unlink()
        part.write_bytes(b"keep")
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


def test_cleanup_rename_failure_leaves_no_bytes_behind(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_rename, calls = os.rename, []

    def fail_after_publication(src, dst, **kwargs):
        calls.append(src)
        if len(calls) > 1:
            raise PermissionError("injected")
        return real_rename(src, dst, **kwargs)

    monkeypatch.setattr(os, "rename", fail_after_publication)
    with pytest.raises(DownloadRefused, match="could not be removed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert all(p.stat().st_size == 0 for p in (tmp_path / "downloads").iterdir())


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
