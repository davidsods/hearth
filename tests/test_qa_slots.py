"""HEA-520: actual local file locks, temporary fixtures, no inference."""

import multiprocessing
import os
from pathlib import Path

import pytest

from hearth_nb_dev.qa_slots import NoSlotAvailable, reserve_qa_slot


def _hold(directory, pipe):
    with reserve_qa_slot(directory) as number:
        pipe.send(number)
        if not pipe.poll(30):
            raise TimeoutError("Test did not release the synthetic holder")
        if pipe.recv() == "exit":
            os._exit(0)  # Simulate exit without Python context-manager cleanup.


@pytest.mark.parametrize("finish", ["release", "exit"])
def test_three_processes_hold_until_release_or_exit(tmp_path, finish):
    ctx = multiprocessing.get_context("spawn")
    holders = []
    try:
        for _ in range(3):
            parent, child = ctx.Pipe()
            process = ctx.Process(target=_hold, args=(tmp_path, child))
            process.start()
            child.close()
            holders.append((process, parent))

        slots = []
        for _, pipe in holders:
            assert pipe.poll(15)
            slots.append(pipe.recv())
        assert sorted(slots) == [1, 2, 3]
        with pytest.raises(NoSlotAvailable), reserve_qa_slot(tmp_path):
            pytest.fail("Fourth worker entered while all three held slots")

        process, pipe = holders[0]
        pipe.send(finish)
        process.join(10)
        assert process.exitcode == 0
        pipe.close()
        holders.pop(0)
        with reserve_qa_slot(tmp_path) as reused:
            assert reused == slots[0]
            with pytest.raises(NoSlotAvailable), reserve_qa_slot(tmp_path):
                pytest.fail("Another holder was displaced")
    finally:
        for process, pipe in holders:
            if process.is_alive():
                pipe.send("release")
            pipe.close()
            process.join(10)
            assert process.exitcode == 0

    files = sorted(tmp_path.iterdir())
    assert [p.name for p in files] == ["qa-1.lock", "qa-2.lock", "qa-3.lock"]
    assert all(p.stat().st_size == 0 for p in files)


def test_body_exception_releases_slot_and_propagates(tmp_path):
    # A busy error from the caller must not be treated as acquisition contention.
    with pytest.raises(BlockingIOError, match="synthetic"):
        with reserve_qa_slot(tmp_path) as held:
            raise BlockingIOError("synthetic")
    with reserve_qa_slot(tmp_path) as reused:
        assert reused == held


def test_requires_explicit_existing_directory(tmp_path):
    with pytest.raises(ValueError), reserve_qa_slot(Path("relative")):
        pytest.fail("Relative path accepted")
    with pytest.raises(FileNotFoundError), reserve_qa_slot(tmp_path / "missing"):
        pytest.fail("Missing directory accepted")
    assert not list(tmp_path.iterdir())


def test_bad_slot_does_not_fall_through(tmp_path):
    target = tmp_path / "unrelated"
    (tmp_path / "qa-1.lock").symlink_to(target)
    with pytest.raises(OSError), reserve_qa_slot(tmp_path):
        pytest.fail("Invalid slot was ignored")
    assert not target.exists()
    assert not (tmp_path / "qa-2.lock").exists()
