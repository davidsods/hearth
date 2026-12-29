"""HEA-548 synthetic component checks. Never use installed search roots."""

import os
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
    return {p: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino)
            for p in folder.rglob("*") if p.is_file()}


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
    assert [m.path for m in report.matches] == [folder / p for p in case["paths"]]
    for m in report.matches:
        assert (m.size, m.modified_ns) == (len(before[m.path][0]), before[m.path][1])
    assert [[str(m.path.relative_to(folder)) for m in group]
            for group in report.duplicates] == case.get("groups", [])
    assert report.reclaimable_bytes == case.get("bytes", 0)


def test_pdf_content_and_skips(folder):
    (folder / "terms.pdf").write_bytes(build_text_pdf(["Policy", "Insurance details"]))
    (folder / "other.pdf").write_bytes(build_text_pdf(["Not related"]))
    (folder / "broken.pdf").write_bytes(b"broken")
    report = finder.find_files(folder, extension="pdf", contains="insurance")
    assert [m.path.name for m in report.matches] == ["terms.pdf"]
    assert report.skipped == 1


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


def test_disabled_and_limits(folder, monkeypatch):
    (folder / "one.txt").write_text("fixture")
    monkeypatch.setattr(finder.fs, "WALK_MAX_ENTRIES_SCANNED", 0)
    with pytest.raises(TimeoutError):
        finder.find_files(folder)
    monkeypatch.setenv("HEARTH_NB_FILE_SEARCH_ENABLED", "0")
    with pytest.raises(PermissionError):
        finder.find_files(folder)


def test_hardlinks_are_not_reclaimable(folder):
    first = folder / "original"
    first.write_bytes(b"abc")
    os.link(first, folder / "alias")
    report = finder.find_files(folder, duplicates=True)
    assert report.skipped == 2
    assert report.reclaimable_bytes == 0


def test_swap_before_hash_aborts(folder, monkeypatch):
    one = folder / "one"
    one.write_bytes(b"abc")
    (folder / "two").write_bytes(b"abc")
    real_open = os.open

    def swap(path, flags, *args, **kwargs):
        if path == one:
            one.write_bytes(b"changed")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    with pytest.raises(OSError, match="changed"):
        finder.find_files(folder, duplicates=True)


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
    monkeypatch.setattr(finder, "_text", lambda *_: pytest.fail("must not read"))
    report = finder.find_files(folder, contains="fiction")
    assert not report.matches and report.skipped == 1
