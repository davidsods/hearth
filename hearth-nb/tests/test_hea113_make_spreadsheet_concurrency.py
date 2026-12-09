"""Concurrent same-title saves must not overwrite each other (HEA-113)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from hearth_nb import spreadsheet_make_turn as turn
from hearth_nb.documents.make_sheet import Spec

_SPEC = {
    "title": "Budget",
    "sheets": [{
        "name": "Month",
        "columns": [{"name": "Item"}, {"name": "Cost", "type": "number"}],
        "rows": [["Rent", 1500]],
    }],
}


def test_concurrent_same_title_saves_get_distinct_versions_and_records(tmp_path: Path) -> None:
    spec = Spec.model_validate(_SPEC)
    folder = tmp_path / "files" / "42"
    barrier = threading.Barrier(2)
    results: dict[str, dict] = {}

    def save(mid: str) -> None:
        barrier.wait()
        results[mid] = turn._save_version(
            spec, folder, as_csv=False, summary="s", marker=None, source_message_id=mid
        )

    threads = [threading.Thread(target=save, args=(m,)) for m in ("m1", "m2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(r["files"][0] for r in results.values()) == ["Budget-v1.xlsx", "Budget-v2.xlsx"]
    assert (folder / "Budget-v1.xlsx").is_file() and (folder / "Budget-v2.xlsx").is_file()
    assert set(json.loads((folder / "state.json").read_text())["turns"]) == {"m1", "m2"}
    assert [p.name for p in folder.iterdir() if p.name.startswith(".")] == []


def test_version_allocation_skips_reserved_version(tmp_path: Path) -> None:
    spec = Spec.model_validate(_SPEC)
    folder = tmp_path / "files" / "42"
    (folder / ".reserve-Budget-v1").mkdir(parents=True)
    record = turn._save_version(spec, folder, as_csv=False, summary="s", marker=None, source_message_id="m1")
    assert record["files"] == ["Budget-v2.xlsx"]
