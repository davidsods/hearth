import pytest

from hearth_nb.documents import file_index as index
from hearth_nb.store.db import reset_hearth_db_cache_for_tests


def test_file_index_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    calls = []
    class Fake:
        def embed(self, texts, *, query=False):
            calls.extend(texts)
            return [[1, 0] if "cat" in text else [0, 1] for text in texts]

        def quote(self, query, passages, model):
            return {"source": 1, "quote": "A cat is allowed." if "cat" in query else "invented"}

    monkeypatch.setattr(index, "Ollama", Fake)
    def run(command, value):
        return index.run_command(tmp_path, "", command, value)

    folder = tmp_path / "docs"
    folder.mkdir()
    for i in range(199):
        (folder / f"file-{i:03}.md").write_text(f"Unrelated document {i}.")
    lease = folder / "lease.txt"
    lease.write_text("A cat is allowed.")
    (tmp_path / "outside.txt").write_text("Outside the selected folder.")
    (folder / "link.txt").symlink_to(tmp_path / "outside.txt")
    monkeypatch.delenv(index.FLAG, raising=False)
    assert run("index-folder", str(folder)) == "File search is off."
    assert not (tmp_path / "hearth.db").exists()
    monkeypatch.setenv(index.FLAG, "1")
    assert run("index-folder", str(folder)) == "Indexed 200 readable files."
    reset_hearth_db_cache_for_tests()
    assert "Source: lease.txt" in run(index.SEARCH, "cat?")
    assert len(calls) == 201
    assert run(index.SEARCH, "piano?") == index.NO_ANSWER
    lease.write_text("No animals are allowed.")
    assert run(index.SEARCH, "cat?") == index.NO_ANSWER
    lease.unlink()
    with index.open_index(tmp_path) as db:
        with pytest.raises(ValueError):
            index.SearchMyFiles(db, Fake()).execute({"query": 1, "path": str(tmp_path)})
    assert run("index-folder", str(folder)) == "Indexed 199 readable files."
    assert run(index.FORGET, str(folder)) == "That folder is no longer indexed."
    assert "nothing was removed" in run(index.FORGET, str(folder))
    with index.open_index(tmp_path) as db:
        assert db.execute("SELECT COUNT(*) FROM indexed_passage").fetchone() == (0,)
    assert run(index.SEARCH, "cat?") == index.NO_ANSWER
