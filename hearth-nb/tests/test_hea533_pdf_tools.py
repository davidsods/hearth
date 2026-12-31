"""HEA-533: merge, split and redact PDFs. Synthetic files only."""

from __future__ import annotations

import io
import time

import pypdfium2 as pdfium
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, StreamObject, TextStringObject

from hearth_nb.documents import pdf_tools
from hearth_nb.documents.pdf_tools import PdfToolError, Targets, assemble, inspect, redact, scan


def make_pdf(path, pages, *, rotate=0, crop=None, password="", metadata=None):
    """Each page is a list of raw drawing commands or (x, y, text) lines."""
    writer = PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(400, 500)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = StreamObject()
        stream.set_data("\n".join(
            line if isinstance(line, str) else f"BT /F1 14 Tf {line[0]} {line[1]} Td ({line[2]}) Tj ET" for line in lines).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
        if rotate:
            page.rotate(rotate)
        if crop:
            page.cropbox.lower_left, page.cropbox.upper_right = crop[:2], crop[2:]
    if metadata:
        writer.add_metadata(metadata)
    if password:
        writer.encrypt(password)
    writer.write(str(path))
    return path


def words(data):
    return [page.extract_text().strip() for page in PdfReader(io.BytesIO(data)).pages]


def picture(data, index=0):
    document = pdfium.PdfDocument(data)
    try:
        return document[index].render(scale=2).to_pil().convert("L")
    finally:
        document.close()


def assert_covered(tmp_path, lines, secret_lines, targets, **page):
    """Every dot the match drew is under a black box, and the boxes stay small."""
    with_secret = make_pdf(tmp_path / "with.pdf", [[*lines, *secret_lines]], **page)
    without = make_pdf(tmp_path / "without.pdf", [lines], **page)
    data, findings = redact(with_secret, targets)
    shown, clean = picture(data), picture(without.read_bytes())
    assert shown.size == clean.size
    black = sum(1 for got, expected in zip(shown.tobytes(), clean.tobytes(), strict=True) if got < 60 and expected > 200)
    original = picture(with_secret.read_bytes())
    ink = sum(1 for a, b in zip(original.tobytes(), clean.tobytes(), strict=True) if a < 128 <= b)
    hidden = sum(1 for a, b, c in zip(original.tobytes(), clean.tobytes(), shown.tobytes(), strict=True) if a < 128 <= b and c < 60)
    assert ink and hidden == ink and 1.5 * ink < black < len(shown.tobytes()) / 4
    assert words(data) == [""]
    return data, findings


def test_merge_keeps_order_counts_and_originals(tmp_path):
    a = make_pdf(tmp_path / "a.pdf", [[(20, 400, "alpha one")], [(20, 400, "alpha two")]])
    b = make_pdf(tmp_path / "b.pdf", [[(20, 400, "beta one")]])
    before = a.read_bytes(), b.read_bytes()
    assert words(assemble([(b, None), (a, None)])) == ["beta one", "alpha one", "alpha two"]
    assert words(assemble([(a, [1])])) == ["alpha two"]
    assert (a.read_bytes(), b.read_bytes()) == before


def test_a_page_left_out_does_not_travel_along(tmp_path):
    writer = PdfWriter()
    make_pdf(tmp_path / "two.pdf", [[(20, 400, "keep")], [(20, 400, "LEFTOUT")]])
    writer.append(str(tmp_path / "two.pdf"))
    link = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Link"),
        NameObject("/Rect"): ArrayObject([NumberObject(n) for n in (0, 0, 50, 50)]),
        NameObject("/Dest"): ArrayObject([writer.pages[1].indirect_reference, NameObject("/Fit")])})
    writer.pages[0][NameObject("/Annots")] = ArrayObject([writer._add_object(link)])
    writer.write(str(tmp_path / "linked.pdf"))
    data = assemble([(tmp_path / "linked.pdf", [0])])
    everything = b"".join(
        obj.get_data() for i in range(1, 60) if isinstance(obj := PdfReader(io.BytesIO(data)).get_object(i), StreamObject))
    assert b"keep" in everything and b"LEFTOUT" not in everything + data


@pytest.mark.parametrize("pages", [[2], [-1], []])
def test_pages_that_are_not_there(tmp_path, pages):
    a = make_pdf(tmp_path / "a.pdf", [[(20, 400, "x")], [(20, 400, "y")]])
    with pytest.raises(PdfToolError, match="has 2 pages"):
        assemble([(a, pages)])


def test_inspect_and_files_that_do_not_open(tmp_path):
    info = inspect(make_pdf(tmp_path / "a.pdf", [[(1, 1, "x")]] * 3, metadata={"/Title": "Sample\nLease", "/Author": "A" * 900}))
    assert (info.pages, info.size, info.metadata["Title"], len(info.metadata["Author"])) == (3, (400, 500), "Sample Lease", 200)
    locked = make_pdf(tmp_path / "locked.pdf", [[(1, 1, "x")]], password="pw")
    (tmp_path / "fake.pdf").write_text("not a pdf")
    for path, said in ((locked, "protected with a password"), (tmp_path / "fake.pdf", "isn't a PDF I can read")):
        for work in (lambda p: assemble([(p, None)]), inspect, lambda p: redact(p, Targets(kinds=("ssn",)))):
            with pytest.raises(PdfToolError, match=said):
                work(path)


@pytest.mark.parametrize("page", [{}, {"rotate": 90}, {"rotate": 180}, {"rotate": 270}, {"crop": (10, 30, 390, 480)},
                                  {"rotate": 90, "crop": (10, 30, 390, 480)}])
def test_a_match_is_painted_over_on_any_page_layout(tmp_path, page):
    _, findings = assert_covered(tmp_path, [(30, 400, "Applicant")], [(30, 300, "123-45-6789")], Targets(kinds=("ssn",)), **page)
    assert findings.counts == {"ssn": 1}


@pytest.mark.parametrize("drawn", [
    "BT /F1 14 Tf 0.7071 0.7071 -0.7071 0.7071 100 100 Tm (jqy@sample.com) Tj ET",
    "BT /F1 14 Tf 0 1 -1 0 100 100 Tm (jqy@sample.com) Tj ET",
    "BT /F1 60 Tf 0.6 0 0 1 20 200 Tm (jqy@sample.com) Tj ET",
    "BT /F1 14 Tf 8 Tc 20 200 Td (jqy@sample.com) Tj ET",
    "BT /F1 14 Tf 20 200 Td (jqy@sample.com) Tj 0.4 0 Td (jqy@sample.com) Tj ET",
    "BT /F1 14 Tf 20 200 Td (jqy@sample.com) Tj 2 -2 Td (jqy@sample.com) Tj ET",
    "BT /F1 14 Tf 20 200 Td (j) Tj 10.9 0 Td (y@sample.com) Tj -7.8 0 Td (q) Tj ET",
    "q 2 0 0.8 1.5 30 20 cm BT /F1 10 Tf 1 Tr 10 50 Td (jqy@sample.com) Tj ET Q",
])
def test_turned_large_and_spaced_text(tmp_path, drawn):
    assert_covered(tmp_path, [(30, 450, "Contact")], [drawn], Targets(kinds=("email",)))


def test_nothing_hidden_survives(tmp_path):
    """Invisible text, form values, comments, attachments, bookmarks and metadata all go."""
    source = make_pdf(tmp_path / "a.pdf", [["BT 3 Tr /F1 14 Tf 20 200 Td (Jane Example) Tj ET", (20, 300, "Lease")], [(20, 300, "Page two")]],
                      metadata={"/Author": "Jane Example"})
    writer = PdfWriter(clone_from=str(source))
    fields = ArrayObject()
    for annotation in (
        {"/Subtype": NameObject("/Widget"), "/FT": NameObject("/Tx"), "/T": TextStringObject("n"), "/V": TextStringObject("Jane Example"),
         "/DA": TextStringObject("/Helv 12 Tf 0 g")},
        {"/Subtype": NameObject("/Text"), "/Contents": TextStringObject("Jane Example")},
    ):
        made = writer._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"), NameObject("/Rect"): ArrayObject([NumberObject(n) for n in (20, 100, 220, 125)]),
            **{NameObject(k): v for k, v in annotation.items()}}))
        fields.append(made)
    writer.pages[1][NameObject("/Annots")] = fields
    writer._root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): ArrayObject(fields[:1])})
    writer.add_attachment("note.txt", b"Jane Example")
    writer.add_outline_item(title="Jane Example", page_number=0)
    writer.write(str(source))
    data, findings = redact(source, Targets(terms=("jane example",)))
    assert findings.counts == {"jane example": 2} and findings.on_pages == [1, 2]
    reader = PdfReader(io.BytesIO(data))
    assert words(data) == ["", ""] and not reader.attachments and not reader.outline and "/AcroForm" not in reader.trailer["/Root"]
    assert not any(b"Jane" in obj.get_data() for i in range(1, 40) if isinstance(obj := _object(reader, i), StreamObject))
    assert b"Jane" not in data and "Jane" not in str(reader.metadata)


def _object(reader, number):
    try:
        return reader.get_object(number)
    except Exception:
        return None


@pytest.mark.parametrize(("kind", "text", "count"), [
    ("ssn", "123-45-6789", 1), ("ssn", "123 45 6789", 1), ("ssn", "123456789", 1), ("ssn", "XXX-XX-6789", 1), ("ssn", "2026-01-03", 0),
    ("ssn", "1123-45-6789", 0), ("ssn", "123.45.6789 and 987-65-4321", 2),
    ("account", "4111 1111 1111 1111", 1), ("account", "3782-822463-10005", 1), ("account", "000123456789", 1),
    ("account", "Account number: 55-1234", 1), ("account", "Acct ending in 4321", 1), ("account", "GB82 WEST 1234 5698 7654 32", 1),
    ("account", "Account ****6789", 1), ("account", "2026-01-03", 0), ("account", "Room 1204", 0), ("account", "Account opened in May", 0),
    ("email", "a.b+c@mail.sample.co.uk", 1), ("email", "sample.com", 0),
    ("phone", "(212) 555-0142", 1), ("phone", "+1 212.555.0142", 1), ("phone", "212-555-0142 x9", 1), ("phone", "+44 20 7946 0958", 1),
    ("phone", "$1,234,567.00", 0),
])
def test_patterns(kind, text, count):
    assert len(pdf_tools._matches(text, Targets(kinds=(kind,)))) == count, pdf_tools._matches(text, Targets(kinds=(kind,)))


def test_wrapped_and_oddly_typed_text(tmp_path):
    lines = [(20, 400, "SSN 123-45-"), (20, 384, "6789 for Jane"), (20, 368, "Example, JANE  EXAMPLE and Smith\222s")]
    source = make_pdf(tmp_path / "a.pdf", [lines])
    assert scan(source, Targets(kinds=("ssn",), terms=("Jane Example", "123456789"))).counts == {"123456789": 1, "Jane Example": 2}
    assert pdf_tools.term_pattern("Zoë O’Neil").search(pdf_tools.plain_text("Zoë O'Neil"))


def test_says_which_pages_it_cannot_search(tmp_path):
    from PIL import Image

    source = make_pdf(tmp_path / "a.pdf", [[(20, 400, "123-45-6789")], []])
    Image.new("RGB", (200, 200), "gray").save(tmp_path / "scan.pdf")
    joined = tmp_path / "joined.pdf"
    joined.write_bytes(assemble([(source, None), (tmp_path / "scan.pdf", None)]))
    findings = scan(joined, Targets(kinds=("ssn",)))
    assert (findings.on_pages, findings.unreadable) == ([1], [2, 3])


def test_no_match_and_too_many_pages_make_nothing(tmp_path, monkeypatch):
    source = make_pdf(tmp_path / "a.pdf", [[(20, 400, "plain")]] * 2)
    with pytest.raises(PdfToolError, match="didn't find"):
        redact(source, Targets(kinds=("ssn",)))
    monkeypatch.setattr(pdf_tools, "MAX_REDACT_PAGES", 1)
    with pytest.raises(PdfToolError, match="up to 1"):
        redact(source, Targets(kinds=("ssn",)))


def test_text_inside_an_embedded_object(tmp_path):
    source = make_pdf(tmp_path / "a.pdf", [[(20, 400, "Lease"), "q 1 0 0 1 40 60 cm /Fm0 Do Q"]])
    writer = PdfWriter(clone_from=str(source))
    form = StreamObject()
    form.set_data(b"BT /F1 14 Tf 10 20 Td (123-45-6789) Tj ET")
    resources = writer.pages[0]["/Resources"]
    form.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"),
                 NameObject("/BBox"): ArrayObject([NumberObject(n) for n in (0, 0, 200, 60)]),
                 NameObject("/Resources"): DictionaryObject({NameObject("/Font"): resources["/Font"]})})
    resources[NameObject("/XObject")] = DictionaryObject({NameObject("/Fm0"): writer._add_object(form)})
    writer.write(str(source))
    data, findings = redact(source, Targets(kinds=("ssn",)))
    assert findings.counts == {"ssn": 1}
    before, after = (picture(d).crop((90, 820, 280, 850)) for d in (source.read_bytes(), data))
    assert min(before.tobytes()) < 60 and max(after.crop((20, 5, 160, 20)).tobytes()) < 60


@pytest.mark.parametrize("text", [
    "a" * 100_000,
    # The optional spaces in the account pattern backtrack on this non-match.
    "account " + " " * 4_000,
    "1" * 100_000,
    "Aa.-" * 25_000,
], ids=["letters", "account-whitespace", "digits", "punctuation"])
def test_matching_slow_page_text_stays_within_cpu_budget(text):
    targets = Targets(kinds=tuple(pdf_tools.KINDS), terms=("a b c", "1234567"))
    started = time.thread_time()
    assert pdf_tools._matches(text, targets) == []
    assert time.thread_time() - started < 5


def test_scan_stops_at_page_character_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_tools, "MAX_PAGE_CHARS", 3)
    with pytest.raises(PdfToolError, match="far more text"):
        scan(make_pdf(tmp_path / "a.pdf", [[(20, 400, "plain")]]), Targets(kinds=("ssn",)))


def test_letters_drawn_out_of_order_and_columns(tmp_path):
    shuffled = [(20 + 9 * i, 400, char) for i, char in sorted(enumerate("123-45-6789"), key=lambda pair: pair[0] % 3)]
    source = make_pdf(tmp_path / "a.pdf", [[*shuffled, (20, 300, "Account number"), (20, 280, "Balance"), (300, 300, "55-1234"), (300, 280, "17.20")]])
    assert scan(source, Targets(kinds=("ssn", "account"))).counts == {"ssn": 1, "account": 1}
    data, _ = redact(source, Targets(kinds=("ssn", "account")))
    assert max(picture(data).crop((44, 192, 230, 206)).tobytes()) < 60
