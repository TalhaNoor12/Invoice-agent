"""Record the source words and failed gates for critical invoice fields."""

import re
from functools import lru_cache

import pytesseract

from .extract import Invoice
from .identity import NumberRead, labelled_numbers
from .parse import OCR_DPI, ParsedPDF, Word
from .validate import amount_gate_reasons, labelled_amount_rows, source_amounts

CRITICAL_FIELDS = ("total", "tax", "currency", "po_number", "invoice_number")
FIELD_GATES = {
    "total": {"total_mismatch", "missing_total", "total_exceeds_po"},
    "tax": {"total_mismatch"},
    "currency": {"unsupported_currency", "missing_currency", "currency_mismatch"},
    "po_number": {"missing_po_number", "unknown_po", "vendor_mismatch", "currency_mismatch", "total_exceeds_po",
                  "po_import_failed"},
    "invoice_number": {"duplicate_invoice_number"},
}
LABELS = {
    "currency": re.compile(r"\b(?:currency|w[äa]hrung)\b", re.I),
    "po_number": re.compile(r"\b(?:po\s+(?:number|no)|purchase\s+order|bestellnummer)\b", re.I),
}


@lru_cache(maxsize=1)
def ocr_version() -> str | None:
    try:
        return str(pytesseract.get_tesseract_version())
    except (OSError, RuntimeError):
        return None


def tokens(words: list[Word] | tuple[Word, ...], page: int, dpi: int | None) -> list[dict]:
    return [
        {"text": w.text, "page": page + 1, "bbox": [w.left, w.top, w.right, w.bottom],
         "confidence": w.confidence if w.confidence is not None and w.confidence >= 0 else None, "dpi": dpi}
        for w in dict.fromkeys(words)
    ]


def decision_evidence(
    invoice: Invoice | None, source: ParsedPDF | None, reads: list[NumberRead],
    rereads: dict[int, list[Word]], reasons: tuple[str, ...], ocr_used: bool | None, reread_stable: bool | None,
) -> dict:
    amount_reasons = amount_gate_reasons(invoice, source) if invoice and source else {}
    fields = {}
    pages = [(words, labelled_amount_rows(words)) for words in source.page_words] if source else []
    for field in CRITICAL_FIELDS:
        value = getattr(invoice, field) if invoice else None
        gates = FIELD_GATES[field]
        field_reasons = [reason for reason in reasons if reason.partition(":")[0] in gates
                         or reason == f"missing_required_field:{field}"
                         or (field == "invoice_number" and reason.startswith("invoice_number_"))]
        field_reasons.extend(reason for reason in amount_reasons.get(field, []) if reason in reasons)
        fields[field] = {"gate_reasons": list(dict.fromkeys(field_reasons)), "tokens": []}
        for page, (words, amount_rows) in enumerate(pages):
            selected = []
            if field in ("total", "tax"):
                selected.extend(w for row, _ in amount_rows.get(field, []) for w in row)
            elif field == "invoice_number":
                selected.extend(w for read in reads if read.page == page for w in read.words)
            else:
                for label in words:
                    if LABELS[field].match(label.text):
                        selected.extend(w for w in words if w.same_row(label))
                if field == "po_number":
                    for label in words:
                        if label.text.casefold() in {"po", "purchase"}:
                            row = sorted((w for w in words if w.same_row(label)), key=lambda w: w.left)
                            if LABELS[field].search(" ".join(w.text for w in row)):
                                selected.extend(row)
            if value is not None:
                if field in ("total", "tax"):
                    selected.extend(w for w in words if value in source_amounts(w.text))
                else:
                    selected.extend(w for w in words if w.text.strip("():") == str(value))
            fields[field]["tokens"].extend(tokens(selected, page, OCR_DPI if page in source.ocr_pages else None))
    fields["invoice_number"]["reread_agreed"] = reread_stable
    fields["invoice_number"]["reread_tokens"] = [
        token for page, words in rereads.items()
        for token in tokens([w for read in labelled_numbers(words, page) for w in read.words] or words,
                            page, 2 * OCR_DPI)
    ]
    return {"ocr_engine": "Tesseract" if ocr_used else None,
            "ocr_engine_version": ocr_version() if ocr_used else None,
            "gate_reasons": list(reasons), "fields": fields}
