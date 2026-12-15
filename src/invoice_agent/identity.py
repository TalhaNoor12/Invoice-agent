"""Identify invoice numbers from labelled document rows and configured formats."""

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .parse import ParsedPDF, Word, reread_header

DEFAULT_CONFIG = Path(__file__).with_name("invoice_numbers.toml")
LOW_CONFIDENCE = 80
LABEL = re.compile(
    r"(?:invoice\s+(?:number|no\.?)|rechnungsnummer|rechnung\s+nr\.?)"
    r"(?:\s*[:#]\s*|\s+)(?P<number>[^\s:#]+)(?=\s|$)", re.IGNORECASE,
)


def format_failure(number: str, vendor: str | None, config_path: Path | None = None) -> str | None:
    path = config_path or Path(os.environ.get("INVOICE_NUMBER_CONFIG") or DEFAULT_CONFIG)
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
        vendors = config.get("vendors", {})
        if not isinstance(vendors, dict):
            raise ValueError("vendors must be a table")
        patterns = vendors.get(vendor, config["patterns"])
        if not isinstance(patterns, list) or not all(isinstance(p, str) and p for p in patterns):
            raise ValueError("patterns must be a list of regular expressions")
        compiled = [re.compile(pattern) for pattern in patterns]
    except (OSError, ValueError, KeyError, re.error):
        return "invoice_number_config_invalid"
    if compiled and not any(pattern.fullmatch(number) for pattern in compiled):
        return "invoice_number_format"
    return None


@dataclass(frozen=True)
class NumberRead:
    number: str
    page: int
    confidence: float | None
    words: tuple[Word, ...] = ()


def labelled_numbers(words: list[Word], page: int) -> list[NumberRead]:
    """Read the first whole token after a recognized label on its visual row."""
    reads = []
    for label in words:
        if not label.text.casefold().startswith(("invoice", "rechnung")):
            continue
        row = sorted((w for w in words if w.left >= label.left and w.same_row(label)), key=lambda w: w.left)
        text = " ".join(w.text for w in row)
        match = LABEL.match(text)
        if match:
            index = text[:match.start("number")].count(" ")
            reads.append(NumberRead(match["number"], page, row[index].confidence, tuple(row[:index + 1])))
    return reads


def document_numbers(source: ParsedPDF) -> list[NumberRead]:
    return [read for page, words in enumerate(source.page_words) for read in labelled_numbers(words, page)]


def header_reads_agree(pdf: bytes, reads: list[NumberRead], fallback_page: int, rereads: dict[int, list[Word]]) -> bool:
    pages = sorted({read.page for read in reads}) or [fallback_page]
    for page in pages:
        first = {r.number for r in reads if r.page == page}
        try:
            words = reread_header(pdf, page)
        except (OSError, RuntimeError, ValueError):
            return False
        rereads[page] = words
        second = {r.number for r in labelled_numbers(words, page)}
        if len(first) != 1 or first != second:
            return False
    return True
