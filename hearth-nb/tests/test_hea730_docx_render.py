"""Exercise the local DOCX renderer with the HEA-730 synthetic draft."""

from io import BytesIO
from pathlib import Path

import yaml
from docx import Document

from hearth_nb.documents.render import create_document


def test_formatted_docx_round_trip():
    fixture = Path(__file__).resolve().parents[2] / "evals/features/hea730-create-docx-document.yaml"
    (case,) = yaml.safe_load(fixture.read_text(encoding="utf-8"))["cases"]
    draft = case["inputs"]
    expected = case["expected_output"]

    formatted = Document(BytesIO(create_document(**draft, formatted_docx=True)))
    assert formatted.core_properties.title == draft["title"]
    assert [[p.style.name, p.text] for p in formatted.paragraphs] == expected["paragraphs"]
    (table,) = formatted.tables
    assert [[cell.text for cell in row.cells] for row in table.rows] == expected["table"]

    legacy = Document(BytesIO(create_document(**draft)))
    assert legacy.core_properties.title == draft["title"]
    assert legacy.paragraphs[0].text == "Setup"
    assert "| Task | Lead |" in [paragraph.text for paragraph in legacy.paragraphs]
    assert not legacy.tables
