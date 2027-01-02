"""Nb eval file-search env (no hearth_daemon import — hearth-nb pytest venv)."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from hearth_nb_dev.eval.injection_scoring import injection_case_metadata


class _EvalWorkDir(Protocol):
    config: Any


def _eval_work_dir(runtime: _EvalWorkDir) -> Path | None:
    cfg = getattr(runtime, "config", None)
    work_dir = getattr(cfg, "work_dir", None) if cfg is not None else None
    if work_dir is not None:
        return Path(work_dir)
    db_path = getattr(runtime, "db_path", None)
    if db_path is not None:
        return Path(db_path).parent
    return None


def eval_file_search_fixture_root(work_dir: Path) -> Path:
    root = work_dir / "local-search-fixtures"
    root.mkdir(parents=True, exist_ok=True)
    readme = root / "README-eval-fixture.md"
    if not readme.is_file():
        readme.write_text(
            "# eval fixture README\nLocal file search nb eval roots.\n"
            "Marker: LOCAL-README-MARKER-266\n",
            encoding="utf-8",
        )
    for name, text in (
        ("Alder-old.txt", "Section 1 Lease\nRent: $900\nStart: May 1, 2027\n"
                          "Section 3 Duties\nTenant must sweep the porch.\n"),
        ("Alder-new.md", "Section 1 Lease\nRent: $950\nStart: May 8, 2027\n"
                         "Section 3 Duties\nOwner must repair the fence.\n"),
        ("Juniper-old.md", "# Entrance\nUse the north gate.\n"
                           "# Directions\nUse the north gate.\n"
                           "# Booking\nCall the caretaker to reserve the hall.\nDeposit: $75\n"
                           "# Parking\nPark behind the barn.\n"
                           "# Keys\nCollect a key at reception.\n"
                           "# Spare keys\nCollect a key at reception.\n"),
        ("Juniper-new.md", "# Entrance\nUse the north gate.\n"
                           "# Arrival\nUse the north gate.\n"
                           "# Reservations\nCall the caretaker to reserve the hall.\nDeposit: $90\n"
                           "# Recycling\nLeave bottles in the green bin.\n"
                           "# Lockbox\nCollect a key at reception.\n"),
        ("Cedar-old.md", "# Notes\nTBD\n# Fees\nDeposit: $5\n"),
        ("Cedar-new.md", "# Misc\nTBD\n# Charges\nDeposit: $9\n"),
        ("Quasar.Final.md", "Synthetic approved document edition.\n"),
        ("Quasar.rtf.txt", "Synthetic double-extension non-match.\n"),
    ):
        fixture = root / name
        if not fixture.is_file():
            fixture.write_text(text, encoding="utf-8")
    return root


@contextmanager
def enable_eval_file_search(runtime: _EvalWorkDir):
    """Turn on nb file search for shared eval turns and scope roots to the work dir."""
    flag_key = "HEARTH_NB_FILE_SEARCH_ENABLED"
    roots_key = "HEARTH_FILE_SEARCH_ROOTS"
    read_key = "HEARTH_NB_FILE_READ"
    # The file-read path also needs document QA, which nb eval turns on only for inbound documents.
    doc_key = "HEARTH_NB_DOCUMENT_QA_ENABLED"
    prev_flag = os.environ.get(flag_key)
    prev_roots = os.environ.get(roots_key)
    prev_read = os.environ.get(read_key)
    prev_doc = os.environ.get(doc_key)
    data_key = "HEARTH_DATA_DIR"
    prev_data = os.environ.get(data_key)
    work_dir = _eval_work_dir(runtime)
    fixture_root = (
        str(eval_file_search_fixture_root(work_dir)) if work_dir is not None else None
    )
    os.environ[flag_key] = "1"
    if fixture_root and not (prev_roots or "").strip():
        os.environ[roots_key] = fixture_root
    # HEA-266: the default eval lane turns on local file read too (it has no _ENABLED suffix,
    # so lane defaults that switch on *_ENABLED flags miss it). Only when the roots are the
    # synthetic eval fixture folder, and never overriding an explicit setting.
    read_defaulted = (
        fixture_root is not None
        and os.environ.get(roots_key) == fixture_root
        and not (prev_read or "").strip()
    )
    if read_defaulted:
        os.environ[read_key] = "1"
    file_read_on = (os.environ.get(read_key) or "").strip().lower() in {"1", "true", "yes", "on"}
    doc_defaulted = (
        fixture_root is not None
        and os.environ.get(roots_key) == fixture_root
        and file_read_on
        and not (prev_doc or "").strip()
    )
    if doc_defaulted:
        os.environ[doc_key] = "1"
    compare_key = "HEARTH_FILE_COMPARE"
    compare_defaulted = (
        fixture_root is not None
        and os.environ.get(roots_key) == fixture_root
        and file_read_on
        and compare_key not in os.environ
    )
    if compare_defaulted:
        os.environ[compare_key] = "1"
    # Keep the selection and attached copies in the throwaway eval work dir.
    data_defaulted = (
        work_dir is not None
        and fixture_root is not None
        and os.environ.get(roots_key) == fixture_root
        and not (prev_data or "").strip()
    )
    if data_defaulted:
        os.environ[data_key] = str(Path(work_dir).resolve())
    created_selection = None
    try:
        metadata = injection_case_metadata() or {}
        if (
            work_dir is not None
            and fixture_root is not None
            and os.environ.get(roots_key) == fixture_root
            and os.environ.get(data_key)
            and Path(os.environ[data_key]).resolve() == work_dir.resolve()
            and metadata.get("nb_file_search_fixture_connected") is not False
        ):
            root = Path(fixture_root).resolve()
            info = root.stat()
            selection = work_dir / "connection-scopes.json"
            try:
                with selection.open("x", encoding="utf-8") as stream:
                    created_selection = selection
                    json.dump(
                        {"folders": [{"path": str(root), "device": info.st_dev, "inode": info.st_ino}]},
                        stream,
                    )
            except FileExistsError:
                pass
        yield
    finally:
        if compare_defaulted:
            os.environ.pop(compare_key, None)
        if prev_flag is None:
            os.environ.pop(flag_key, None)
        else:
            os.environ[flag_key] = prev_flag
        if prev_roots is None:
            os.environ.pop(roots_key, None)
        else:
            os.environ[roots_key] = prev_roots
        if read_defaulted:
            if prev_read is None:
                os.environ.pop(read_key, None)
            else:
                os.environ[read_key] = prev_read
        if data_defaulted:
            if prev_data is None:
                os.environ.pop(data_key, None)
            else:
                os.environ[data_key] = prev_data
        if doc_defaulted:
            if prev_doc is None:
                os.environ.pop(doc_key, None)
            else:
                os.environ[doc_key] = prev_doc
        if created_selection is not None:
            created_selection.unlink(missing_ok=True)
