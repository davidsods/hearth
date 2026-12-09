"""Live Mac eval. Run with HEARTH_NB_SEARCH_MY_FILES=1 and the desired local model."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from hearth_nb.app import load_settings
from hearth_nb.settings import reload_settings
from hearth_nb.documents.file_index import NO_ANSWER, SEARCH, run_command

cases = json.loads(Path(__file__).with_suffix(".json").read_text())
model = load_settings().ollama_model
with TemporaryDirectory() as temp:
    folder = Path(temp, "docs")
    folder.mkdir()
    for filename, contents, _ in cases:
        if filename:
            (folder / filename).write_text(contents)
    db = Path(temp, "data")
    os.environ["HEARTH_HEARTH_DB"] = str(db / "hearth.db")
    reload_settings()
    if run_command(db, model, "index-folder", str(folder)) != "Indexed 20 readable files.":
        raise SystemExit("Could not index the eval fixtures.")
    scores = [
        sum(f"\nSource: {filename}" in reply if filename else reply == NO_ANSWER
            for reply in (run_command(db, model, SEARCH, question) for _ in range(5)))
        for filename, _, question in cases
    ]
print(f"{sum(scores[:20])}/100 citations, {scores[-1]}/5 refusals")
raise SystemExit(min(scores) < 5)
