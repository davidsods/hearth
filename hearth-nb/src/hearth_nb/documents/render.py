"""Render the draft's Markdown headings, paragraphs and lists into local files."""

import io
import re
import textwrap

_BLOCK = re.compile(r"^(#{1,6}|[-*+]|\d+\.)\s+(.+)$")
_INLINE = re.compile(r"(\*\*|__|(?<!\w)[*`])(.+?)\1")


def _blocks(markdown: str):
    for line in markdown.splitlines():
        match = _BLOCK.fullmatch(line.strip())
        marker, body = match.groups() if match else ("", line.strip())
        yield marker, _INLINE.sub(r"\2", body)


def create_document(title: str, format: str, content_markdown: str) -> bytes:
    if format == "md":
        return (content_markdown.rstrip() + "\n").encode()
    output = io.BytesIO()
    if format == "docx":
        from docx import Document

        document = Document()
        document.core_properties.title = title
        for marker, body in _blocks(content_markdown):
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

    writer = PdfWriter()
    writer.add_metadata({"/Title": title})
    font = DictionaryObject({
        name("/Type"): name("/Font"), name("/Subtype"): name("/Type1"),
        name("/BaseFont"): name("/Courier"), name("/Encoding"): name("/WinAnsiEncoding"),
    })
    resources = DictionaryObject({name("/Font"): DictionaryObject({name("/F1"): font})})
    rows = []
    for marker, body in _blocks(markdown):
        heading = marker.startswith("#")
        if marker and not heading:
            body = f"{marker} {body}"
        rows.extend((heading, line) for line in textwrap.wrap(body, 63 if heading else 78) or [""])
    for offset in range(0, len(rows), 46):
        page = writer.add_blank_page(width=612, height=792)
        page[name("/Resources")] = resources
        stream = DecodedStreamObject()
        commands = []
        for row, (heading, line) in enumerate(rows[offset:offset + 46]):
            size = 13 if heading else 11
            encoded = line.encode("cp1252").hex()
            commands.append(f"BT /F1 {size} Tf 48 {744 - row * 15} Td <{encoded}> Tj ET")
        stream.set_data("\n".join(commands).encode("ascii"))
        page.replace_contents(stream)
    writer.write(output)
