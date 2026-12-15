from pathlib import Path

import pymupdf
import pytest
from PIL import Image

from invoice_agent import parse

INVOICES = Path(__file__).resolve().parents[1] / "data" / "invoices"
ENGLISH_INVOICE = INVOICES / "invoice-001-en-layout-1.pdf"
GERMAN_INVOICE = INVOICES / "invoice-002-de-layout-2.pdf"


@pytest.mark.parametrize(
    ("invoice", "number", "label", "total"),
    [
        (ENGLISH_INVOICE, "INV-0001", "Invoice number", "8,900.90 EUR"),
        (GERMAN_INVOICE, "INV-0002", "Rechnungsnummer", "5.250,54 EUR"),
    ],
)
def test_parse_text_invoice(
    invoice: Path, number: str, label: str, total: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_ocr(*args: object, **kwargs: object) -> str:
        pytest.fail("A text invoice should not be sent to OCR")

    monkeypatch.setattr(parse.pytesseract, "run_and_get_multiple_output", unexpected_ocr)

    text, used_ocr = parse.parse_pdf(invoice)

    assert label in text
    assert number in text
    assert total in text
    assert used_ocr is False


@pytest.mark.parametrize("with_text_page", [False, True], ids=["image-only", "mixed"])
def test_parse_scanned_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_text_page: bool) -> None:
    scan = tmp_path / "scan.pdf"
    with pymupdf.open(GERMAN_INVOICE) as original, pymupdf.open() as document:
        source = original[0]
        if with_text_page:
            document.insert_pdf(original)
        page = document.new_page(width=source.rect.width, height=source.rect.height)
        page.insert_image(page.rect, pixmap=source.get_pixmap())
        if with_text_page:
            page.insert_text((24, 24), "Page 2")
        document.save(scan)

    ocr_calls = 0

    def fake_ocr(image: Image.Image, extensions: list[str], *, lang: str) -> list[str]:
        nonlocal ocr_calls
        ocr_calls += 1
        assert lang == "eng+deu"
        assert image.mode == "RGB"
        assert image.width >= 2_400 and image.height >= 3_400
        assert any(low < high for low, high in image.getextrema())
        return ["Rechnung aus OCR\n", ""]

    monkeypatch.setattr(parse.pytesseract, "run_and_get_multiple_output", fake_ocr)

    text, used_ocr = parse.parse_pdf(scan)

    assert used_ocr is True
    assert ocr_calls == 1
    if with_text_page:
        assert text.split("\n\n")[-1] == "Rechnung aus OCR"
        assert "INV-0002" in text
    else:
        assert text == "Rechnung aus OCR"
