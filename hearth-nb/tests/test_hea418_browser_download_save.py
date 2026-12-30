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


def _after_write(monkeypatch, action):
    """Run ``action`` right after the bytes are written, before the save checks the entry it created."""
    real_fsync = os.fsync

    def fsync_then(fd):
        real_fsync(fd)
        action()

    monkeypatch.setattr(os, "fsync", fsync_then)


def _after_publish(monkeypatch, action):
    """Run ``action`` right after the approved name is published, before the save verifies the destination."""
    real_link = os.link

    def link_then(*args, **kwargs):
        real_link(*args, **kwargs)
        action()

    monkeypatch.setattr(os, "link", link_then)


def test_final_name_is_absent_while_bytes_are_written(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    final, seen = tmp_path / "downloads" / plan.filename, []
    real_write = os.write

    def write(fd, data):
        seen.append(final.exists())
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", write)
    saved = save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert seen == [False] and saved.read_bytes() == PDF and stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert [p.name for p in final.parent.iterdir()] == [plan.filename]


def test_folder_swapped_after_write_is_not_reported_as_saved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved = tmp_path / "downloads", tmp_path / "moved"

    def swap():
        folder.rename(moved)
        folder.mkdir(mode=0o700)

    _after_write(monkeypatch, swap)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert list(moved.iterdir()) == [] and list(folder.iterdir()) == []


def test_final_name_replaced_after_write_is_refused_and_left_alone(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    final = tmp_path / "downloads" / plan.filename

    _after_publish(monkeypatch, lambda: (final.unlink(), final.write_bytes(b"other")))
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert [p.read_bytes() for p in final.parent.iterdir()] == [b"other"]  # another writer's file is never deleted


def _never(*args, **kwargs):
    raise OSError("injected")


def test_persistent_unlink_failure_reports_the_emptied_leftovers(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    _after_write(monkeypatch, _never)
    monkeypatch.setattr(os, "rename", _never)
    with pytest.raises(DownloadRefused, match=r"could not be removed \(it is emptied\)"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    left = list((tmp_path / "downloads").iterdir())  # the OS refused every removal: only emptied entries remain
    assert left and all(p.stat().st_size == 0 for p in left)


def test_failed_truncate_and_unlink_do_not_claim_the_bytes_are_gone(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    _after_write(monkeypatch, _never)
    monkeypatch.setattr(os, "unlink", _never)
    monkeypatch.setattr(os, "ftruncate", _never)
    with pytest.raises(DownloadRefused, match="may still hold part of the file") as caught:
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert "emptied" not in str(caught.value)


def test_stat_failure_after_create_rolls_back_final_name(tmp_path, monkeypatch):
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
    assert list((tmp_path / "downloads").iterdir()) == []


def test_failed_fstat_after_create_leaves_nothing(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_fstat, attempts = os.fstat, []

    def fstat(fd):
        result = real_fstat(fd)
        if stat.S_ISREG(result.st_mode):
            attempts.append(1)
            raise OSError("injected")
        return result

    monkeypatch.setattr(os, "fstat", fstat)
    with pytest.raises(DownloadRefused, match=r"could not be removed \(it is emptied\)"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()  # a persistent fault: ownership cannot be proven, so nothing is deleted by name
    left = list((tmp_path / "downloads").iterdir())
    assert attempts and left and all(p.stat().st_size == 0 for p in left)
    assert plan.filename not in {p.name for p in left}  # an empty leftover never sits at the approved name
    again = save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert again.read_bytes() == PDF  # so a retry works


def _once(monkeypatch, module, attr, match=lambda *a, **k: True):
    """Make the first matching call to ``module.attr`` raise OSError."""
    real, failed = getattr(module, attr), []

    def wrapper(*args, **kwargs):
        if not failed and match(*args, **kwargs):
            failed.append(1)
            raise OSError("injected")
        return real(*args, **kwargs)

    monkeypatch.setattr(module, attr, wrapper)


def test_single_fstat_failure_leaves_nothing_and_still_saves(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_fstat = os.fstat
    _once(monkeypatch, os, "fstat", lambda fd: stat.S_ISREG(real_fstat(fd).st_mode))
    assert save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path).read_bytes() == PDF
    assert [p.name for p in (tmp_path / "downloads").iterdir()] == [plan.filename]


def test_single_staging_cleanup_failure_leaves_exactly_one_file(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    _once(monkeypatch, os, "unlink")
    saved = save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert [p.name for p in saved.parent.iterdir()] == [plan.filename]


def test_persistent_staging_cleanup_failure_after_publication_rolls_back_the_final_name(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_unlink = os.unlink
    monkeypatch.setattr(os, "unlink", lambda path, **kw: _never() if str(path).endswith(".part") else real_unlink(path, **kw))
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert list((tmp_path / "downloads").iterdir()) == []  # neither the final PDF nor the staging link is left


def test_staging_entry_swapped_before_publication_leaves_nothing_at_the_approved_name(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, real_link = tmp_path / "downloads", os.link

    def swap_then_link(src, dst, **kwargs):
        (folder / src).unlink()
        (folder / src).write_bytes(b"other")
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", swap_then_link)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert not (folder / plan.filename).exists()
    again = save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)  # a retry is not blocked
    assert again.read_bytes() == PDF


def test_folder_swapped_while_staging_is_cleaned_is_not_reported_as_saved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved, real_unlink = tmp_path / "downloads", tmp_path / "moved", os.unlink

    def unlink_then_swap(*args, **kwargs):
        real_unlink(*args, **kwargs)
        if not moved.exists():
            folder.rename(moved)
            folder.mkdir(mode=0o700)

    monkeypatch.setattr(os, "unlink", unlink_then_swap)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert list(moved.iterdir()) == [] and list(folder.iterdir()) == []


def test_newer_file_created_before_rollback_is_never_replaced_or_deleted(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    final = tmp_path / "downloads" / plan.filename

    def replace_then_fail():
        final.unlink()
        final.write_bytes(b"newer")
        raise OSError("injected")

    _after_publish(monkeypatch, replace_then_fail)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert [p.read_bytes() for p in final.parent.iterdir()] == [b"newer"]


def test_folder_replaced_by_a_symlink_to_the_moved_folder_is_not_reported_as_saved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved = tmp_path / "downloads", tmp_path / "moved"

    def swap():
        folder.rename(moved)
        folder.symlink_to(moved, target_is_directory=True)

    _after_write(monkeypatch, swap)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert list(moved.iterdir()) == [] and folder.is_symlink()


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

    def write_fails(*args, **kwargs):
        raise OSError("injected")

    monkeypatch.setattr(os, "write", write_fails)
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
    final = tmp_path / "downloads" / plan.filename

    def replace():
        final.unlink()
        final.mkdir()
        (final / "keep").write_bytes(b"x")

    _after_publish(monkeypatch, replace)
    with pytest.raises(DownloadRefused, match="changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert [p.name for p in final.parent.iterdir()] == [plan.filename] and (final / "keep").read_bytes() == b"x"


def test_short_write_then_failed_write_leaves_no_partial_bytes_when_truncate_works(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_write, calls = os.write, []

    def short_then_fail(fd, data):
        calls.append(1)
        if len(calls) == 1:
            return real_write(fd, bytes(data[:5]))
        raise OSError("injected")

    monkeypatch.setattr(os, "write", short_then_fail)
    monkeypatch.setattr(os, "unlink", _never)  # even a stuck name only holds emptied bytes
    with pytest.raises(DownloadRefused, match=r"could not be removed \(it is emptied\)"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert all(p.stat().st_size == 0 for p in (tmp_path / "downloads").iterdir())


def test_short_write_with_every_cleanup_failing_reports_the_partial_bytes(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_write, calls = os.write, []

    def short_then_fail(fd, data):
        calls.append(1)
        if len(calls) == 1:
            return real_write(fd, bytes(data[:5]))
        raise OSError("injected")

    monkeypatch.setattr(os, "write", short_then_fail)
    monkeypatch.setattr(os, "ftruncate", _never)
    monkeypatch.setattr(os, "unlink", _never)
    with pytest.raises(DownloadRefused, match="may still hold part of the file"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    left = list((tmp_path / "downloads").iterdir())
    assert left and all(0 < p.stat().st_size < len(PDF) for p in left)  # the report was honest about the bytes
    assert not (tmp_path / "downloads" / plan.filename).exists()  # a retry is never blocked by the partial file


def test_folder_swapped_during_the_final_path_walk_is_not_reported_as_saved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved = tmp_path / "downloads", tmp_path / "moved"
    real_open, swapped = os.open, []

    def open_then_swap(path, flags, *args, **kwargs):
        if path == "downloads":
            swapped.append(1)
            if len(swapped) == 3:  # (the first two create the folder) the final walk is looking the folder up: it is replaced just before
                folder.rename(moved)
                folder.mkdir(mode=0o700)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_then_swap)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert len(swapped) == 3 and list(moved.iterdir()) == []
