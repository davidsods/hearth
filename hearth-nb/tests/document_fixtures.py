"""Tiny local PDF bytes for hermetic document tests (no hearth_daemon import)."""

from __future__ import annotations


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


def _pdf_text_stream(text: str) -> bytes:
    safe = text.encode("latin-1", errors="replace").decode("latin-1")
    lines = ["BT", "/F1 12 Tf", "72 720 Td", f"({safe}) Tj", "ET"]
    return "\n".join(lines).encode("latin-1")


def _serialize_pdf(objects: dict[int, bytes]) -> bytes:
    parts = [b"%PDF-1.4\n"]
    offsets: dict[int, int] = {}
    for obj_id in sorted(objects):
        offsets[obj_id] = sum(len(part) for part in parts)
        parts.append(f"{obj_id} 0 obj\n".encode())
        parts.append(objects[obj_id])
        parts.append(b"\nendobj\n")
    xref_start = sum(len(part) for part in parts)
    parts.append(f"xref\n0 {max(objects) + 1}\n".encode())
    parts.append(b"0000000000 65535 f \n")
    for obj_id in range(1, max(objects) + 1):
        off = offsets.get(obj_id, 0)
        parts.append(f"{off:010d} 00000 n \n".encode())
    parts.append(f"trailer\n<< /Size {max(objects) + 1} /Root 1 0 R >>\n".encode())
    parts.append(f"startxref\n{xref_start}\n%%EOF\n".encode())
    return b"".join(parts)


def write_docx(path: Path, text: str) -> None:
    from docx import Document

    document = Document()
    for line in text.split("\n") or [""]:
        document.add_paragraph(line)
    document.save(str(path))


def write_xlsx(path: Path, rows: list[list[str]]) -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    if sheet is None:
        raise RuntimeError("openpyxl workbook has no active sheet")
    for row_index, row in enumerate(rows, start=1):
        for col_index, value in enumerate(row, start=1):
            sheet.cell(row=row_index, column=col_index, value=value)
    workbook.save(path)


def write_pptx(path: Path, slide_texts: list[str]) -> None:
    from pptx import Presentation
    from pptx.util import Inches

    presentation = Presentation()
    layout = presentation.slide_layouts[6]
    for text in slide_texts:
        slide = presentation.slides.add_slide(layout)
        box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(8), Inches(1))
        box.text_frame.text = text
    presentation.save(str(path))