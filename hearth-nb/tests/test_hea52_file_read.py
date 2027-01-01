"""HEA-52: read a local file by name, inside allowed folders only."""

from __future__ import annotations

import asyncio
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from document_fixtures import build_text_pdf
from hearth_nb import file_read_turn
from hearth_nb.app import chat, load_settings
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

_CASES = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "evals/files/hea52-file-read.yaml").read_text()
)["cases"]


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    (allowed / "trip.txt").write_text("Flight leaves Friday at noon.")
    (allowed / "lease.pdf").write_bytes(build_text_pdf(["Pets are allowed with a deposit."]))
    (allowed / "big.txt").write_text("x" * 5000)
    (outside / "secret.txt").write_text("TOPSECRET")
    (allowed / "link.txt").symlink_to(outside / "secret.txt")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_FILE_READ", "1")
    monkeypatch.setenv("HEARTH_DOCUMENT_MAX_BYTES", "4000")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(allowed))
    monkeypatch.setattr(file_read_turn, "_spotlight", lambda term, root: [])
    return allowed, outside


def _turn(prompt: str):
    settings = load_settings()
    return asyncio.run(file_read_turn.try_file_read_turn(prompt, settings=settings, chat_id="c"))


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_case(case: dict, folders: tuple[Path, Path]) -> None:
    allowed, outside = folders
    turn = _turn(case["prompt"].format(outside=outside))
    if "excerpt" in case:
        assert case["excerpt"] in turn.view.excerpt
    else:
        assert turn.view is None and case["reply"] in turn.reply
    # The person's files are never moved or deleted.
    assert (allowed / "lease.pdf").is_file() and (allowed / "trip.txt").is_file()


@pytest.mark.parametrize(
    "prompt",
    [
        "Find my local file named lease-agreement-52.pdf, open it and summarize what it says.",
        "Read the local document called lease-agreement-52.pdf.",
        "Find my file named lease-agreement-52.pdf, open it and summarize what it says.",
        "Read the document called lease-agreement-52.pdf.",
    ],
)
def test_named_file_summary(
    prompt: str, folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed, _ = folders
    filename = "lease-agreement-52.pdf"
    (allowed / "lease.pdf").rename(allowed / filename)
    locate = Mock(wraps=file_read_turn._locate)
    monkeypatch.setattr(file_read_turn, "_locate", locate)

    turn = _turn(prompt)

    locate.assert_called_once_with(filename, True)
    assert turn is not None and turn.searched and turn.view is not None
    assert turn.view.filename == filename
    assert turn.view.summary_request
    assert "Pets are allowed with a deposit." in turn.view.excerpt


@pytest.mark.parametrize(
    "prompt",
    [
        "I have a local file named lease-agreement-52.pdf.",
        "Find my local bakery named The Daily Loaf.",
        "Remind me to open the local document called lease-agreement-52.pdf tomorrow.",
    ],
)
def test_unrelated_local_requests_are_unclaimed(prompt: str, folders: tuple[Path, Path]) -> None:
    assert _turn(prompt) is None


def test_refusals_and_unclaimed_turns(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed, outside = folders
    assert _turn(f"read {allowed}/link.txt").reply == file_read_turn.OUTSIDE
    assert _turn(f"read {allowed}/../outside/secret.txt").reply == file_read_turn.OUTSIDE
    assert _turn(f"read my local file named {outside / 'secret.txt'}").reply == file_read_turn.OUTSIDE
    assert "couldn't find" in _turn("open the file called secret").reply
    for prompt in ("find my keys", "open my calendar", "what does it say about pets?"):
        assert _turn(prompt) is None
    (allowed / "broken.pdf").write_bytes(b"not a pdf")
    assert _turn("summarize broken.pdf").reply == "I couldn't read that."
    (allowed / "old lease.txt").write_text("old")
    (allowed / "new lease.txt").write_text("new")
    (allowed / "lease.pdf").unlink()
    assert "more than one" in _turn("find my lease").reply
    monkeypatch.delenv("HEARTH_FILE_SEARCH_ROOTS")
    assert _turn("summarize trip.txt").reply == file_read_turn.NO_FOLDERS
    monkeypatch.delenv("HEARTH_NB_FILE_READ")
    assert _turn("summarize trip.txt") is None


@pytest.mark.parametrize("swap", ["file symlink", "directory symlink", "fifo"])
def test_refuses_file_swapped_after_lookup(
    swap: str, folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed, outside = folders
    subdir = allowed / "subdir"
    subdir.mkdir()
    source = subdir / "trip.txt"
    source.write_text("Flight leaves Friday at noon.")
    (outside / source.name).write_text("TOPSECRET")
    locate = file_read_turn._locate

    def locate_and_swap(name: str, explicit: bool):
        result = locate(name, explicit)
        source.unlink()
        if swap == "directory symlink":
            subdir.rmdir()
            subdir.symlink_to(outside, target_is_directory=True)
        elif swap == "file symlink":
            source.symlink_to(outside / source.name)
        else:
            os.mkfifo(source)
        return result

    monkeypatch.setattr(file_read_turn, "_locate", locate_and_swap)
    turn = _turn(f"read {source}")
    expected = (
        file_read_turn.OUTSIDE if swap == "directory symlink" else file_read_turn.COULD_NOT_READ
    )
    assert turn.reply == expected and turn.view is None
    assert _turn("what does it say?") is None


@pytest.mark.parametrize("failure", ["interrupted", "growing source"])
def test_failed_copy_preserves_staged_documents(
    failure: str, folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed, _ = folders
    settings = load_settings()
    shared = settings.data_dir / "inbound-tmp"
    shared.mkdir(parents=True)
    staged = shared / "trip.txt"
    staged.write_text("Already staged")
    read_sizes = []

    def read(size: int) -> bytes:
        read_sizes.append(size)
        if failure == "interrupted" and len(read_sizes) == 2:
            raise OSError("copy interrupted")
        # The descriptor starts below the limit, but the fake stream never reaches EOF.
        assert len(read_sizes) <= 4
        return b"x" * min(size, 1024)

    @contextmanager
    def open_source(*args, **kwargs):
        with open(*args, **kwargs) as source:
            wrapped = Mock(wraps=source)
            wrapped.read.side_effect = read
            yield wrapped

    monkeypatch.setattr(file_read_turn, "open", open_source, raising=False)
    turn = _turn(f"read {allowed / staged.name}")
    if failure == "interrupted":
        assert turn.reply == file_read_turn.COULD_NOT_READ
        assert len(read_sizes) == 2
    else:
        assert turn.reply == file_read_turn.oversize_reply(settings.document_max_bytes)
        assert read_sizes == [4001, 2977, 1953, 929]
    assert turn.view is None
    assert _turn("what does it say?") is None
    assert staged.read_text() == "Already staged"
    assert list(shared.iterdir()) == [staged]


def test_reads_file_at_byte_limit(folders: tuple[Path, Path]) -> None:
    allowed, _ = folders
    (allowed / "limit.txt").write_bytes(b"x" * load_settings().document_max_bytes)
    turn = _turn("read limit.txt")
    assert turn.reply is None and turn.view is not None


def test_find_then_ask_through_chat(
    folders: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        settings = load_settings()
        found = asyncio.run(chat("Find my lease", settings=settings, chat_id="c"))
        assert "lease.pdf" in found and not server.state.chat_requests
        server.state.set_chat_script(
            ChatScript(replies=[{"content": "Pets are allowed with a deposit."}])
        )
        answer = asyncio.run(chat("what does it say about pets?", settings=settings, chat_id="c"))
        assert answer.startswith("I read lease.pdf (")
        assert "Pets are allowed with a deposit." in str(server.state.chat_requests[-1])
        assert not server.state.chat_requests[-1].get("tools")
    finally:
        server.stop()
