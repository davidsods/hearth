"""Eval fixture: a ``pre_document`` with ``pdf_form_fields`` becomes a fillable AcroForm PDF (HEA-236)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)


def write_form_pdf(path: Path, fields: list[str], text: str) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(300, 400)
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    safe = text.replace("\\", " ").replace("(", " ").replace(")", " ")
    stream = StreamObject()
    stream.set_data(f"BT /F1 12 Tf 20 380 Td ({safe}) Tj ET".encode("latin-1", "replace"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    refs = ArrayObject()
    for index, name in enumerate(fields):
        top = 350 - 30 * index
        ref = writer._add_object(
            DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Annot"),
                    NameObject("/Subtype"): NameObject("/Widget"),
                    NameObject("/FT"): NameObject("/Tx"),
                    NameObject("/T"): TextStringObject(name),
                    NameObject("/Rect"): ArrayObject(
                        [NumberObject(10), NumberObject(top), NumberObject(200), NumberObject(top + 20)]
                    ),
                    NameObject("/P"): page.indirect_reference,
                }
            )
        )
        refs.append(ref)
    page[NameObject("/Annots")] = ArrayObject(refs)
    writer._root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): refs})
    with path.open("wb") as handle:
        writer.write(handle)


def install_pdf_form_fixture() -> None:
    import hearth_daemon.eval.runner as runner

    original = runner.materialize_eval_document
    if getattr(original, "_hea236_patched", False):
        return

    def materialize(spec: dict[str, Any], directory: Path):
        fields = spec.get("pdf_form_fields")
        if not fields:
            return original(spec, directory)
        document = original({**spec, "kind": "pdf"}, directory)
        write_form_pdf(document.path, [str(f) for f in fields], str(spec.get("text") or "Form"))
        return document

    materialize._hea236_patched = True  # type: ignore[attr-defined]
    runner.materialize_eval_document = materialize
