"""Extract text from PDF invoices, with local OCR for sparse pages."""

from pathlib import Path

import pymupdf
import pytesseract
from PIL import Image

MIN_TEXT_CHARACTERS = 20
OCR_DPI = 300


class OCRFailure(RuntimeError):
    """Tesseract was called but failed to return page text."""


def parse_pdf(path: str | Path | bytes) -> tuple[str, bool]:
    """Return text in page order and whether any page was sent to OCR.

    OCR requires Tesseract with the English and German language data installed.
    """
    pages: list[str] = []
    used_ocr = False
    with (pymupdf.open(stream=path, filetype="pdf") if isinstance(path, bytes) else pymupdf.open(path)) as document:
        for page in document:
            text = page.get_text(sort=True).strip()
            if sum(character.isalnum() for character in text) < MIN_TEXT_CHARACTERS:
                pixmap = page.get_pixmap(dpi=OCR_DPI, colorspace=pymupdf.csRGB, alpha=False)
                with Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples) as image:
                    try:
                        ocr_text = pytesseract.image_to_string(image, lang="eng+deu").strip()
                    except Exception as exc:
                        raise OCRFailure(str(exc)) from exc
                text = ocr_text or text
                used_ocr = True
            if text:
                pages.append(text)

    return "\n\n".join(pages), used_ocr
