"""Extract text from PDF invoices, with local OCR for sparse pages."""

import csv
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

import pymupdf
import pytesseract
from PIL import Image

MIN_TEXT_CHARACTERS = 20
OCR_DPI = 300


class OCRFailure(RuntimeError):
    """Tesseract was called but failed to return page text."""


@dataclass(frozen=True)
class Word:
    text: str
    left: float
    top: float
    right: float
    bottom: float
    confidence: float | None = None

    def same_row(self, other: "Word") -> bool:
        overlap = min(self.bottom, other.bottom) - max(self.top, other.top)
        return overlap >= 0.5 * min(self.bottom - self.top, other.bottom - other.top)


@dataclass(frozen=True)
class ParsedPDF:
    text: str
    used_ocr: bool
    page_words: list[list[Word]]
    ocr_pages: tuple[int, ...] = ()


def _ocr_page(image: Image.Image) -> tuple[str, list[Word]]:
    text, tsv = pytesseract.run_and_get_multiple_output(image, ["txt", "tsv"], lang="eng+deu")
    words = []
    for row in csv.DictReader(StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row["level"] == "5" and row["text"].strip():
            x, y, w, h = (int(row[key]) for key in ("left", "top", "width", "height"))
            words.append(Word(row["text"], x, y, x + w, y + h, float(row.get("conf", -1))))
    return text.strip(), words


def read_pdf(path: str | Path | bytes) -> ParsedPDF:
    """Keep the text and page-local word boxes from the same parsing pass."""
    page_words = []
    pages: list[str] = []
    ocr_pages = []
    with (pymupdf.open(stream=path, filetype="pdf") if isinstance(path, bytes) else pymupdf.open(path)) as document:
        for page in document:
            text = page.get_text(sort=True).strip()
            words = None
            if sum(character.isalnum() for character in text) < MIN_TEXT_CHARACTERS:
                pixmap = page.get_pixmap(dpi=OCR_DPI, colorspace=pymupdf.csRGB, alpha=False)
                with Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples) as image:
                    try:
                        ocr_text, words = _ocr_page(image)
                    except Exception as exc:
                        raise OCRFailure(str(exc)) from exc
                if ocr_text:
                    text = ocr_text
                else:
                    words = None
                ocr_pages.append(page.number)
            if words is None:
                words = [Word(word[4], *word[:4]) for word in page.get_text("words")]
            page_words.append(words)
            if text:
                pages.append(text)

    return ParsedPDF("\n\n".join(pages), bool(ocr_pages), page_words, tuple(ocr_pages))


def reread_header(pdf: bytes, page_number: int) -> list[Word]:
    """Recognize the top third of the original page at twice the initial DPI."""
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        page = document[page_number]
        header = page.rect
        header.y1 = header.y0 + header.height / 3
        pixels = page.get_pixmap(dpi=2 * OCR_DPI, clip=header, colorspace=pymupdf.csRGB, alpha=False)
        with Image.frombytes("RGB", (pixels.width, pixels.height), pixels.samples) as image:
            _, words = _ocr_page(image)
    return words


def parse_pdf(path: str | Path | bytes) -> tuple[str, bool]:
    """Return text in page order and whether any page was sent to OCR."""
    source = read_pdf(path)
    return source.text, source.used_ocr
