"""HEA-548 synthetic component checks. Never use installed search roots."""

import os
import time
from pathlib import Path

import pytest
import yaml

from document_fixtures import build_text_pdf
from hearth_nb.documents import file_finder as finder

DATA = Path(__file__).resolve().parents[2] / "evals/features/hea548-local-file-search-duplicate-finder.yaml"
SUITE = yaml.safe_load(DATA.read_text(encoding="utf-8"))["cases"][0]["metadata"]


@pytest.fixture
def folder(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    root = home / "Search"
    root.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_NB_FILE_SEARCH_ENABLED", "1")
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(root))
    return root


def snapshot(folder):
    return {p: (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns, p.stat().st_ino)
            for p in [folder, *folder.rglob("*")]}


@pytest.mark.parametrize("case", SUITE["component_cases"], ids=lambda c: c["name"])
def test_named_case(folder, case):
    for name, body, seconds in SUITE["component_files"]:
        path = folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(body, encoding="utf-8")
        os.utime(path, (seconds, seconds))
    before = snapshot(folder)
    report = finder.find_files(folder, **case["filters"])
    assert snapshot(folder) == before
    assert report.skipped == 0
    assert [(m.path, m.size) for m in report.matches] == [
        (folder / path, size) for path, size in case["matches"]
    ]
    for m in report.matches:
        assert (m.size, m.modified_ns) == (len(before[m.path][0]), before[m.path][1])
    assert [[str(m.path.relative_to(folder)) for m in group]
            for group in report.duplicates] == case.get("groups", [])
    assert report.reclaimable_bytes == case.get("bytes", 0)


def test_pdf_content_and_skips(folder):
    terms = folder / "terms.pdf"
    size = terms.write_bytes(build_text_pdf(["Policy", "Insurance details"]))
    (folder / "other.pdf").write_bytes(build_text_pdf(["Not related"]))
    (folder / "broken.pdf").write_bytes(b"broken")
    before = snapshot(folder)
    report = finder.find_files(folder, extension="pdf", contains="insurance")
    assert [(m.path, m.size) for m in report.matches] == [(terms, size)]
    assert report.skipped == 1
    assert snapshot(folder) == before


def test_pdf_parser_uses_remaining_deadline(folder, monkeypatch):
    subfolder = folder / "nested"
    subfolder.mkdir()
    (subfolder / "slow.pdf").write_bytes(build_text_pdf(["Insurance"]))
    monkeypatch.setattr(finder, "_PDF_MATCH", "import time; time.sleep(10)")
    monkeypatch.setattr(finder.fs, "WALK_MAX_WALL_SEC", 0.5)
    start = time.monotonic()
    with pytest.raises(TimeoutError, match="Search limit reached"):
        finder.find_files(folder, contains="insurance")
    assert time.monotonic() - start < 5


@pytest.mark.parametrize("blocked_name", ["nested", "."], ids=["child", "root"])
def test_unreadable_directory(folder, monkeypatch, blocked_name):
    subfolder = folder / "nested"
    subfolder.mkdir()
    (subfolder / "hidden-by-permissions.txt").write_bytes(b"blocked")
    readable = folder / "readable.txt"
    readable.write_bytes(b"fixture")
    before = snapshot(folder)
    blocked = folder / blocked_name
    real_open = os.open

    def fail_open(path, flags, *args, **kwargs):
        if path == blocked:
            raise PermissionError("cannot open directory")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", fail_open)
    if blocked == folder:
        with pytest.raises(PermissionError, match="cannot open directory"):
            finder.find_files(folder)
    else:
        report = finder.find_files(folder)
        assert [(m.path, m.size) for m in report.matches] == [(readable, 7)]
        assert report.skipped == 1
    assert snapshot(folder) == before


def test_boundary_and_special_entries(folder, monkeypatch):
    outside = folder.parent / "Elsewhere"
    outside.mkdir()
    sample = outside / "sample.txt"
    sample.write_text("fiction")
    (folder / "link").symlink_to(sample)
    (folder / "escape").symlink_to(outside)
    (folder / "local.env").write_text("fiction")
    (folder / ".hidden").write_text("fiction")
    os.mkfifo(folder / "pipe")
    assert not finder.find_files(folder, duplicates=True).matches
    for path in (outside, folder / "escape", folder / "..", Path(".")):
        with pytest.raises(PermissionError):
            finder.find_files(path)
    monkeypatch.setattr(finder.fs.connection_scopes, "permits", lambda _: False)
    with pytest.raises(PermissionError):
        finder.find_files(folder)


def test_failed_final_directory_validation_discards_scan(folder, monkeypatch):
    child = folder / "child"
    nested = child / "nested"
    nested.mkdir(parents=True)
    readable = folder / "readable.txt"
    for path in (readable, child / "copy.txt", nested / "nested.txt"):
        path.write_bytes(b"fixture")
    before = snapshot(folder)
    real_path = finder._opened_path
    child_checks = 0

    def descriptor_path(fd):
        nonlocal child_checks
        opened = real_path(fd)
        if opened == nested:
            pytest.fail("must not scan a child of the rejected directory")
        if opened == child:
            child_checks += 1
            if child_checks == 2:
                return folder.parent / child.name
        return opened

    monkeypatch.setattr(finder, "_opened_path", descriptor_path)
    report = finder.find_files(folder, duplicates=True)

    assert [(m.path, m.size) for m in report.matches] == [(readable, 7)]
    assert report.skipped == 1
    assert not report.duplicates
    assert report.reclaimable_bytes == 0
    assert snapshot(folder) == before


def test_disabled_and_limits(folder, monkeypatch):
    (folder / "one.txt").write_text("fixture")
    monkeypatch.setattr(finder.fs, "WALK_MAX_ENTRIES_SCANNED", 0)
    with pytest.raises(TimeoutError):
        finder.find_files(folder)
    monkeypatch.delenv("HEARTH_NB_FILE_SEARCH_ENABLED")
    with pytest.raises(PermissionError):
        finder.find_files(folder)


def test_hardlinks_are_not_reclaimable(folder):
    first = folder / "original"
    first.write_bytes(b"abc")
    os.link(first, folder / "alias")
    report = finder.find_files(folder, duplicates=True)
    assert report.skipped == 2
    assert report.reclaimable_bytes == 0


def test_swap_before_hash_is_skipped(folder, monkeypatch):
    one = folder / "one"
    one.write_bytes(b"abc")
    (folder / "two").write_bytes(b"abc")
    real_open = os.open

    def swap(path, flags, *args, **kwargs):
        if path == one:
            one.write_bytes(b"changed")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    report = finder.find_files(folder, duplicates=True)
    assert [m.path for m in report.matches] == [folder / "two"]
    assert report.skipped == 1
    assert not report.duplicates


@pytest.mark.parametrize("failure", ["open", "read"])
def test_unreadable_hash_candidate_does_not_discard_other_matches(folder, monkeypatch, failure):
    blocked = folder / "blocked"
    for path in (blocked, folder / "copy-a", folder / "copy-b"):
        path.write_bytes(b"abc")
    before = snapshot(folder)
    real_open, real_read = os.open, os.read

    def fail_open(path, flags, *args, **kwargs):
        if path == blocked:
            raise PermissionError("cannot open")
        return real_open(path, flags, *args, **kwargs)

    def fail_read(fd, size):
        if finder._opened_path(fd) == blocked:
            raise OSError("cannot read")
        return real_read(fd, size)

    with monkeypatch.context() as patch:
        if failure == "open":
            patch.setattr(os, "open", fail_open)
        else:
            patch.setattr(os, "read", fail_read)
        report = finder.find_files(folder, duplicates=True)

    expected = [(folder / "copy-a", 3), (folder / "copy-b", 3)]
    assert [(m.path, m.size) for m in report.matches] == expected
    assert [[(m.path, m.size) for m in group] for group in report.duplicates] == [expected]
    assert report.reclaimable_bytes == 3
    assert report.skipped == 1
    assert snapshot(folder) == before


def test_large_file_metadata_only_and_unique_size_skips_hash(folder, monkeypatch):
    limit = 200 * 1024 * 1024
    for name, size in (("exact", limit), ("larger", limit + 1)):
        with (folder / name).open("wb") as stream:
            stream.truncate(size)

    def no_hash():
        pytest.fail("a unique size should not be hashed")

    monkeypatch.setattr(finder.hashlib, "sha256", no_hash)
    report = finder.find_files(folder, over_bytes=limit, duplicates=True)
    assert [(m.path.name, m.size) for m in report.matches] == [("larger", limit + 1)]
    assert not report.duplicates


def test_descriptor_outside_root_rejected_before_content(folder, monkeypatch):
    (folder / "one.txt").write_text("fiction")
    real_path = finder._opened_path

    def redirected(fd):
        opened = real_path(fd)
        return opened if opened == folder else folder.parent / "other.txt"

    monkeypatch.setattr(finder, "_opened_path", redirected)
    monkeypatch.setattr(finder, "_content_matches", lambda *_: pytest.fail("must not read"))
    report = finder.find_files(folder, contains="fiction")
    assert not report.matches and report.skipped == 1
