"""Render draft Markdown into local document bytes."""

import io
import re
import textwrap
from itertools import groupby

_BLOCK = re.compile(r"^(#{1,6}|[-*+]|\d+\.)\s+(.+)$")
_INLINE = re.compile(r"(\*\*|__|(?<!\w)[*`])(.+?)\1")
_TABLE_SEPARATOR = re.compile(r":?-{3,}:?")


class PdfTextEncodingError(ValueError):
    """The PDF's WinAnsi font cannot represent the draft text."""


def _blocks(markdown: str):
    for line in markdown.splitlines():
        match = _BLOCK.fullmatch(line.strip())
        marker, body = match.groups() if match else ("", line.strip())
        yield marker, _INLINE.sub(r"\2", body)


def _table_rows(markdown: str) -> list[list[str]]:
    rows = [
        [cell.strip() for cell in line.strip()[1:-1].split("|")]
        for line in markdown.splitlines()
    ]
    if (
        len(rows) < 2
        or any(len(row) != len(rows[0]) for row in rows)
        or not all(_TABLE_SEPARATOR.fullmatch(cell) for cell in rows[1])
    ):
        return []
    return [rows[0], *rows[2:]]


def create_document(
    title: str, format: str, content_markdown: str, *, formatted_docx: bool = False,
) -> bytes:
    """Render in memory. Formatted DOCX adds a visible title and simple pipe tables.

    Tables use outer pipes, a Markdown header separator and equal-width rows.
    """
    if format == "md":
        return (content_markdown.rstrip() + "\n").encode()
    output = io.BytesIO()
    if format == "docx":
        from docx import Document

        document = Document()
        document.core_properties.title = title
        if formatted_docx:
            document.add_paragraph(title, style="Title")
        groups = groupby(
            content_markdown.splitlines(),
            key=lambda line: formatted_docx and line.strip().startswith("|")
            and line.strip().endswith("|"),
        )
        for pipe_lines, lines in groups:
            markdown = "\n".join(lines)
            rows = _table_rows(markdown) if pipe_lines else []
            if rows:
                table = document.add_table(rows=0, cols=len(rows[0]), style="Table Grid")
                for row in rows:
                    for cell, text in zip(table.add_row().cells, row):
                        cell.text = _INLINE.sub(r"\2", text)
                continue
            for marker, body in _blocks(markdown):
                if marker.startswith("#"):
                    document.add_heading(body, level=len(marker))
                elif marker in {"-", "*", "+"}:
                    document.add_paragraph(body, style="List Bullet")
                elif body:
                    document.add_paragraph(f"{marker} {body}" if marker else body)
        document.save(output)
    elif format == "pdf":
        _write_pdf(title, content_markdown, output)
    else:
        raise ValueError("Unsupported document format")
    return output.getvalue()


def _write_pdf(title: str, markdown: str, output: io.BytesIO) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject as name

    rows = []
    try:
        for marker, body in _blocks(markdown):
            heading = marker.startswith("#")
            if marker and not heading:
                body = f"{marker} {body}"
            for line in textwrap.wrap(body, 63 if heading else 78) or [""]:
                rows.append((13 if heading else 11, line.encode("cp1252").hex()))
    except UnicodeEncodeError as exc:
        raise PdfTextEncodingError("Text cannot be represented in WinAnsi encoding") from exc

    writer = PdfWriter()
    writer.add_metadata({"/Title": title})
    font = DictionaryObject({
        name("/Type"): name("/Font"), name("/Subtype"): name("/Type1"),
        name("/BaseFont"): name("/Courier"), name("/Encoding"): name("/WinAnsiEncoding"),
    })
    resources = DictionaryObject({name("/Font"): DictionaryObject({name("/F1"): font})})
    for offset in range(0, len(rows), 46):
        page = writer.add_blank_page(width=612, height=792)
        page[name("/Resources")] = resources
        stream = DecodedStreamObject()
        commands = []
        for row, (size, encoded) in enumerate(rows[offset:offset + 46]):
            commands.append(f"BT /F1 {size} Tf 48 {744 - row * 15} Td <{encoded}> Tj ET")
        stream.set_data("\n".join(commands).encode("ascii"))
        page.replace_contents(stream)
    writer.write(output)
