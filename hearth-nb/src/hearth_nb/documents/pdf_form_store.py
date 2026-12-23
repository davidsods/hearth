"""Keep the last uploaded fillable PDF per chat so a later "fill it out" can use it (HEA-236)."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from hearth_nb.documents.files import safe_file_key
from hearth_nb.documents.pdf_form import MAX_PDF_BYTES, PdfFormError, read_form_fields

_NAME = "source.pdf"
_META = "meta.json"


def _folder(data_dir: Path, chat_id: str) -> Path:
    return Path(data_dir) / "pdf_forms" / safe_file_key(chat_id)


def forget_form(data_dir: Path, chat_id: str) -> None:
    shutil.rmtree(_folder(data_dir, chat_id), ignore_errors=True)


def retain_form_if_fillable(data_dir: Path, chat_id: str, source: Path, filename: str) -> bool:
    """Copy ``source`` aside when it has fillable fields; otherwise forget any older form."""
    try:
        fillable = source.stat().st_size <= MAX_PDF_BYTES and bool(read_form_fields(source))
    except (OSError, PdfFormError):
        fillable = False
    forget_form(data_dir, chat_id)
    if not fillable:
        return False
    folder = _folder(data_dir, chat_id)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = folder / (_NAME + ".part")
    shutil.copyfile(source, staged)
    os.chmod(staged, 0o600)
    staged.replace(folder / _NAME)
    (folder / _META).write_text(json.dumps({"filename": filename}), encoding="utf-8")
    return True


def load_form(data_dir: Path, chat_id: str) -> tuple[Path, str] | None:
    folder = _folder(data_dir, chat_id)
    path = folder / _NAME
    try:
        name = str(json.loads((folder / _META).read_text(encoding="utf-8"))["filename"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (path, name) if path.is_file() else None
