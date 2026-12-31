"""HEA-418: preview, one-use approval and capped private save of a PDF (real code, temp folder)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from contextlib import contextmanager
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


def test_save_leaves_exactly_one_private_file(tmp_path):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    saved = save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert saved.read_bytes() == PDF and stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert [p.name for p in saved.parent.iterdir()] == [plan.filename]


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


def test_file_created_after_write_is_refused_and_left_alone(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    final = tmp_path / "downloads" / plan.filename

    _after_write(monkeypatch, lambda: final.write_bytes(b"other"))
    with pytest.raises(DownloadRefused, match="already saved"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert [p.read_bytes() for p in final.parent.iterdir()] == [b"other"]


def _never(*args, **kwargs):
    raise OSError("injected")


def test_sync_failure_leaves_no_file_even_when_cleanup_syscalls_fail(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()

    def fail_sync():
        monkeypatch.setattr(os, "unlink", _never)
        monkeypatch.setattr(os, "ftruncate", _never)
        _never()

    _after_write(monkeypatch, fail_sync)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []


def test_destination_stat_failure_leaves_no_file_and_allows_retry(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    real_lstat = Path.lstat

    def lstat(path, *args, **kwargs):
        if path == folder:
            raise OSError("injected")
        return real_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", lstat)
        with pytest.raises(DownloadRefused, match="folder changed"):
            save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
        assert list(folder.iterdir()) == []
    assert save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path).read_bytes() == PDF


def test_failed_staging_fstat_leaves_no_file(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_fstat = os.fstat

    def fstat(fd):
        result = real_fstat(fd)
        if stat.S_ISREG(result.st_mode):
            raise OSError("injected")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", fstat)
        with pytest.raises(OSError, match="injected"):
            save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
        assert list((tmp_path / "downloads").iterdir()) == []
    assert save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path).read_bytes() == PDF


def test_metadata_failure_after_publication_refuses_without_rolling_back(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    publish = download_save._publish

    def publish_then_fail_metadata(*args):
        publish(*args)
        patch.setattr(os, "fstat", _never)
        patch.setattr(os, "stat", _never)

    with monkeypatch.context() as patch:
        patch.setattr(download_save, "_publish", publish_then_fail_metadata)
        with pytest.raises(DownloadRefused, match="could not confirm"):
            save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    saved = tmp_path / "downloads" / plan.filename
    assert saved.read_bytes() == PDF
    assert [p.name for p in saved.parent.iterdir()] == [plan.filename]


def test_bytes_changed_in_place_after_write_are_refused(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_fsync = os.fsync

    def corrupt(fd):
        real_fsync(fd)
        os.pwrite(fd, OTHER_PDF, 0)

    monkeypatch.setattr(os, "fsync", corrupt)
    with pytest.raises(DownloadRefused, match="changed while it was saved"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []


def test_folder_replaced_by_a_symlink_to_the_moved_folder_is_not_reported_as_saved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved = tmp_path / "downloads", tmp_path / "moved"

    def swap():
        folder.rename(moved)
        folder.symlink_to(moved, target_is_directory=True)

    _after_write(monkeypatch, swap)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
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
    pytest.importorskip("pydantic_evals")
    pytest.importorskip("hearth_daemon")
    from hearth_nb_dev.eval.browser_evaluators import BrowserDownloadSaveCheck

    cases = yaml.safe_load(_DATASET.read_text())["cases"]
    assert len(cases) == 6 and all(c["metadata"]["source"] == "HEA-418" for c in cases)
    for case in cases:
        spec = case["evaluators"][0]["BrowserDownloadSaveCheck"]
        checks = asyncio.run(BrowserDownloadSaveCheck(**spec).evaluate(None))
        assert checks and all(checks.values()), (case["name"], checks)


def test_directory_created_after_write_is_never_moved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    final = tmp_path / "downloads" / plan.filename

    def create():
        final.mkdir()
        (final / "keep").write_bytes(b"x")

    _after_write(monkeypatch, create)
    with pytest.raises(DownloadRefused, match="already saved"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert [p.name for p in final.parent.iterdir()] == [plan.filename]
    assert (final / "keep").read_bytes() == b"x"


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_short_write_then_failure_leaves_no_partial_file(tmp_path, monkeypatch, cleanup_fails):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    real_write, calls = os.write, []

    def short_then_fail(fd, data):
        calls.append(1)
        if len(calls) == 1:
            if cleanup_fails:
                monkeypatch.setattr(os, "unlink", _never)
                monkeypatch.setattr(os, "ftruncate", _never)
            return real_write(fd, data[:5])
        raise OSError("injected")

    monkeypatch.setattr(os, "write", short_then_fail)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert len(calls) == 2
    assert list((tmp_path / "downloads").iterdir()) == []
    monkeypatch.undo()
    assert save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path).read_bytes() == PDF


def test_folder_swapped_during_the_final_path_walk_is_not_reported_as_saved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved = tmp_path / "downloads", tmp_path / "moved"
    real_open, swapped = os.open, []

    def open_then_swap(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if path == "downloads":
            swapped.append(1)
            if len(swapped) == 2:  # (the first walk creates the folder) the final walk has just obtained its descriptor
                folder.rename(moved)
                folder.mkdir(mode=0o700)
        return fd

    monkeypatch.setattr(os, "open", open_then_swap)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    monkeypatch.undo()
    assert len(swapped) == 2 and list(moved.iterdir()) == []


def test_folder_opened_during_final_walk_must_still_be_private(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    real_open, opened = os.open, 0

    def open_then_chmod(path, flags, *args, **kwargs):
        nonlocal opened
        fd = real_open(path, flags, *args, **kwargs)
        if path == "downloads":
            opened += 1
            if opened == 2:
                folder.chmod(0o755)
        return fd

    monkeypatch.setattr(os, "open", open_then_chmod)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    assert list(folder.iterdir()) == []


def test_folder_swapped_after_verification_is_never_written(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved = tmp_path / "downloads", tmp_path / "moved"
    verify = download_save._verify_destination

    @contextmanager
    def verify_then_swap(*args):
        with verify(*args) as fd:
            folder.rename(moved)
            folder.mkdir(mode=0o700)
            yield fd

    monkeypatch.setattr(download_save, "_verify_destination", verify_then_swap)
    with pytest.raises(DownloadRefused, match="folder changed"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert list(moved.iterdir()) == [] and list(folder.iterdir()) == []


def test_folder_swapped_at_publication_is_not_reported_as_saved(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder, moved = tmp_path / "downloads", tmp_path / "moved"
    publish = download_save._publish

    def publish_then_swap(*args):
        publish(*args)
        folder.rename(moved)
        folder.mkdir(mode=0o700)

    monkeypatch.setattr(download_save, "_publish", publish_then_swap)
    with pytest.raises(DownloadRefused, match="could not confirm"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert (moved / plan.filename).read_bytes() == PDF
    assert list(folder.iterdir()) == []


def test_publication_failure_does_not_rename_or_remove_unrelated_entries(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    folder.mkdir(mode=0o700)
    other = folder / ".gone-aa"
    other.write_bytes(b"mine")

    def fail_publication(*args):
        monkeypatch.setattr(os, "rename", pytest.fail)
        monkeypatch.setattr(os, "unlink", pytest.fail)
        _never()

    monkeypatch.setattr(download_save, "_publish", fail_publication)
    with pytest.raises(OSError, match="injected"):
        save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert [(entry.name, entry.read_bytes()) for entry in folder.iterdir()] == [(other.name, b"mine")]


@pytest.mark.parametrize("replacement", [PDF, OTHER_PDF, None])
def test_staging_path_cannot_supply_the_published_bytes(tmp_path, monkeypatch, replacement):
    plan, approvals = _plan(tmp_path), DownloadApprovals()
    folder = tmp_path / "downloads"
    other = folder / ".part-aa"

    def plant_entry():
        assert list(folder.iterdir()) == []
        if replacement is None:
            other.symlink_to("elsewhere")
        else:
            other.write_bytes(replacement)
            other.chmod(0o644)

    _after_write(monkeypatch, plant_entry)
    saved = save_download(plan, approvals, approvals.issue(plan), [PDF], data_dir=tmp_path)
    assert saved.read_bytes() == PDF
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert saved.lstat().st_ino != other.lstat().st_ino
    if replacement is None:
        assert other.readlink() == Path("elsewhere")
    else:
        assert other.read_bytes() == replacement


def test_oversize_chunk_is_refused_before_copying_it(tmp_path, monkeypatch):
    plan, approvals = _plan(tmp_path), DownloadApprovals()

    class NoCopy(bytearray):
        def __iadd__(self, data):
            pytest.fail("oversize chunk was copied")

    monkeypatch.setattr(download_save, "bytearray", NoCopy, raising=False)
    with pytest.raises(DownloadRefused, match="bigger"):
        save_download(plan, approvals, approvals.issue(plan), [PDF + b"x"], data_dir=tmp_path)
    assert list((tmp_path / "downloads").iterdir()) == []


def test_issuing_approval_prunes_only_expired_entries(tmp_path):
    now = [0.0]
    plan, approvals = _plan(tmp_path), DownloadApprovals(clock=lambda: now[0])
    expired = approvals.issue(plan)
    now[0] += 1
    valid = approvals.issue(plan)
    now[0] += download_save.APPROVAL_TTL_SECONDS
    new = approvals.issue(plan)
    assert expired not in approvals._open
    assert approvals.consume(valid, plan)
    assert approvals.consume(new, plan)
