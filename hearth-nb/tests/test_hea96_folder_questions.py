"""Mixed-format persistence and citation checks with no model or daemon."""

import re
from collections import Counter
from pathlib import Path
from time import perf_counter

import yaml

from document_fixtures import build_text_pdf, write_docx
from hearth_nb.documents import file_index as index
from hearth_nb.store.db import reset_hearth_db_cache_for_tests


DATA = Path(__file__).resolve().parents[2] / "evals/features/hea96-folder-questions.yaml"


def test_hea96_folder_questions(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    data = yaml.safe_load(DATA.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) == len({c["question"] for c in cases}) == 20
    documents = {c["file"]: c["quote"] for c in cases}
    formats = (".txt", ".md", ".pdf", ".docx")
    assert Counter(Path(f).suffix for f in documents) == {ext: 5 for ext in formats}
    topics = [Path(f).stem for f in documents]
    for n in range(480):
        documents[f"archive-{n:03}{formats[n % 4]}"] = f"Archive record {n} is filed."

    root = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(root / "hearth.db"))
    monkeypatch.setenv(index.FLAG, "1")
    folder = root / "fiction"
    folder.mkdir()
    for name, text in documents.items():
        path = folder / name
        if path.suffix == ".pdf":
            path.write_bytes(build_text_pdf([text]))
        elif path.suffix == ".docx":
            write_docx(path, text)
        else:
            path.write_text(text, encoding="utf-8")

    embedded = []
    queries = []
    quoted = []

    class Fake:
        def embed(self, texts, *, query=False):
            (queries if query else embedded).extend(texts)
            vectors = []
            for text in texts:
                words = set(re.findall(r"[a-z]+", text.lower()))
                hits = [int(topic in words) for topic in topics]
                vectors.append([*hits, int(not any(hits))])
            return vectors

        def quote(self, query, passages, model):
            quoted.append(query)
            # Copy only the top retrieved text. Never supply the expected filename.
            if query == data["unanswered"]:
                return {"source": 1, "quote": "The fee is five dollars."}
            return {"source": 1, "quote": passages[0].text}

    monkeypatch.setattr(index, "Ollama", Fake)
    reset_hearth_db_cache_for_tests()
    try:
        start = perf_counter()
        assert index.run_command(root, "", "index-folder", str(folder)) == "Indexed 500 readable files."
        print(f"HEA-96 fake-vector indexing only: {perf_counter() - start:.2f}s")
        reset_hearth_db_cache_for_tests()
        with index.open_index(root) as db:
            rows = db.execute("SELECT path, text FROM indexed_passage").fetchall()
            assert len(rows) == 500
            assert dict(rows) == {str(folder / f): text for f, text in documents.items()}

        for case in cases:
            reply = index.run_command(root, "", index.SEARCH, case["question"])
            page = ", page 1" if case["file"].endswith(".pdf") else ""
            assert reply == f'“{case["quote"]}”\n\nSource: {case["file"]}{page}'
        assert index.run_command(root, "", index.SEARCH, data["unanswered"]) == index.NO_ANSWER
        assert queries == [c["question"] for c in cases] + [data["unanswered"]]
        assert quoted == queries
        assert Counter(embedded) == Counter(documents.values())
    finally:
        reset_hearth_db_cache_for_tests()
