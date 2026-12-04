"""Build tiny local files for hermetic document evals. Not used at runtime."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from hearth_daemon.documents.types import InboundDocument


def safe_case_dir(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80] or "case"


def fixture_text(spec: dict[str, Any]) -> str:
    if spec.get("text_length"):
        unit = str(spec.get("text_repeat") or "a") or "a"
        length = int(spec["text_length"])
        body = (unit * (length // len(unit) + 1))[:length]
        suffix = str(spec.get("text_suffix") or "")
        if suffix:
            body = body[: max(0, length - len(suffix))] + suffix
        return body
    return str(spec.get("text") or "")


def build_text_pdf(page_texts: list[str]) -> bytes:
    """Minimal PDF pypdf can read. Latin-1 text only; fixtures stay ASCII."""
    pages = page_texts or [""]
    objects: dict[int, bytes] = {
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    }
    kids: list[str] = []
    next_id = 4
    for text in pages:
        content_id = next_id
        page_id = next_id + 1
        next_id += 2
        stream = _pdf_text_stream(text)
        objects[content_id] = (
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream"
        )
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Contents {content_id} 0 R /Resources << /Font << /F1 3 0 R >> >> >>"
        ).encode("ascii")
        kids.append(f"{page_id} 0 R")
    objects[2] = (
        f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode("ascii")
    )
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    return _serialize_pdf(objects)


def write_encrypted_pdf(path: Path, text: str, password: str = "secret") -> None:
    from io import BytesIO

    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(BytesIO(build_text_pdf([text or "hidden"])))
    writer = PdfWriter()
    writer.append(reader)
    writer.encrypt(user_password=password)
    with path.open("wb") as handle:
        writer.write(handle)


def write_blank_pdf(path: Path) -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with path.open("wb") as handle:
        writer.write(handle)


def write_docx(path: Path, text: str) -> None:
    from docx import Document

    document = Document()
    for line in (text.split("\n") or [""]):
        document.add_paragraph(line)
    if text and "|" in text:
        # A one-row table so extraction covers cells as well as paragraphs.
        table = document.add_table(rows=1, cols=1)
        table.rows[0].cells[0].text = text
    document.save(str(path))


def materialize_eval_document(spec: dict[str, Any], directory: Path) -> InboundDocument:
    directory.mkdir(parents=True, exist_ok=True)
    filename = str(spec.get("filename") or "document.txt")
    kind = str(spec.get("kind") or "text")
    path = directory / Path(filename).name
    text = fixture_text(spec)
    if spec.get("corrupt"):
        path.write_bytes(b"this is not a pdf")
    elif spec.get("encrypted"):
        write_encrypted_pdf(path, text or "hidden")
    elif spec.get("image_only"):
        write_blank_pdf(path)
    elif kind == "pdf":
        path.write_bytes(build_text_pdf([text or " "]))
    elif kind == "docx":
        write_docx(path, text)
    elif kind == "unsupported":
        path.write_bytes(b"binary")
    else:
        path.write_text(text, encoding="utf-8")
    declared = spec.get("declared_bytes")
    return InboundDocument(
        filename=filename,
        file_key=str(spec.get("file_key") or Path(filename).name),
        path=path,
        mime_type=spec.get("mime_type"),
        declared_bytes=int(declared) if declared is not None else None,
        preset_reason=spec.get("preset_reason"),
    )


def _pdf_text_stream(text: str) -> bytes:
    safe = (
        text.replace("\\", "\\\\")
        .replace("(", "\\(")
        .replace(")", "\\)")
        .replace("\r", " ")
        .replace("\n", " ")
    )
    return f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1", errors="replace")


def _serialize_pdf(objects: dict[int, bytes]) -> bytes:
    header = b"%PDF-1.4\n"
    chunks = [header]
    offsets: dict[int, int] = {}
    pos = len(header)
    for num in sorted(objects):
        offsets[num] = pos
        body = f"{num} 0 obj\n".encode("ascii") + objects[num] + b"\nendobj\n"
        chunks.append(body)
        pos += len(body)
    xref_pos = pos
    max_id = max(objects)
    xref = [f"xref\n0 {max_id + 1}\n", "0000000000 65535 f \n"]
    for index in range(1, max_id + 1):
        off = offsets.get(index, 0)
        flag = "n" if index in offsets else "f"
        xref.append(f"{off:010d} 00000 {flag} \n")
    trailer = (
        f"trailer\n<< /Size {max_id + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    )
    return b"".join(chunks) + "".join(xref).encode("ascii") + trailer.encode("ascii")
