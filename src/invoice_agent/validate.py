"""Deterministic invoice checks before purchase-order matching."""

import re
from collections import defaultdict
from collections.abc import Collection
from datetime import date
from decimal import Decimal

from .extract import Invoice
from .parse import ParsedPDF, Word

SUBTOTAL_TOLERANCE = Decimal("0.01")
SUPPORTED_CURRENCIES = frozenset({"EUR", "USD"})
REQUIRED_FIELDS = (
    "vendor",
    "invoice_number",
    "invoice_date",
    "currency",
    "subtotal",
    "tax",
    "total",
    "po_number",
)


def _missing_fields(invoice: Invoice) -> list[str]:
    failures = []
    for field in REQUIRED_FIELDS:
        value = getattr(invoice, field)
        if value is None or (isinstance(value, str) and not value.strip()):
            failures.append(f"missing_required_field:{field}")

    if not invoice.line_items:
        failures.append("missing_required_field:line_items")
    else:
        for index, item in enumerate(invoice.line_items):
            if item.amount is None:
                failures.append(f"missing_required_field:line_items[{index}].amount")
    return failures


def _subtotal_failure(invoice: Invoice) -> str | None:
    if not invoice.line_items or invoice.subtotal is None:
        return None

    summed_amounts = Decimal("0")
    for item in invoice.line_items:
        if item.amount is None:
            return None
        summed_amounts += item.amount

    if abs(summed_amounts - invoice.subtotal) > SUBTOTAL_TOLERANCE:
        return "line_items_subtotal_mismatch"
    return None


def _total_failure(invoice: Invoice) -> str | None:
    subtotal, tax, total = invoice.subtotal, invoice.tax, invoice.total
    if subtotal is not None and tax is not None and total is not None and subtotal + tax != total:
        return "total_mismatch"
    return None


def _date_failure(invoice_date: date | None, today: date) -> str | None:
    if invoice_date is None:
        return None
    if type(invoice_date) is not date:
        return "invalid_invoice_date"
    if invoice_date > today:
        return "future_invoice_date"
    return None


AMOUNT_LABELS = {
    "total": "total", "gesamtbetrag": "total", "summe": "total",
    "subtotal": "subtotal", "zwischensumme": "subtotal",
    "tax": "tax", "mwst": "tax", "mehrwertsteuer": "tax",
}
# Match entire tokens, including the sign. Never use a substring of a date,
# invoice number, larger amount, or percentage as evidence.
AMOUNT_TOKEN = re.compile(
    r"(?<![\w.,/+\-])[-+]?\d+(?:[.,]\d+|[ ]\d{3}(?!\d))*"
    r"(?![\w.,/+\-]|[ \t]*%)"
)
MONEY_FORMAT = re.compile(
    r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?\Z"
)


def source_amounts(text: str) -> list[Decimal]:
    text = text.replace("\u00a0", " ").replace("\u202f", " ").replace("−", "-")
    # OCR sometimes inserts whitespace immediately beside a decimal separator.
    text = re.sub(r"(?<=\d)[ ]*([.,])[ ]*(?=\d)", r"\1", text)
    values = []
    for token in AMOUNT_TOKEN.finditer(text):
        raw = token.group().replace(" ", "")
        for spelling in (raw, raw.translate(str.maketrans(".,", ",."))):
            if MONEY_FORMAT.fullmatch(spelling.lstrip("+-")):
                values.append(Decimal(spelling.replace(",", "")))
                break
    return values


def labelled_amount_rows(words: list[Word]) -> dict[str, list[tuple[list[Word], list[Decimal]]]]:
    rows = defaultdict(list)
    for label in words:
        field = AMOUNT_LABELS.get(label.text.casefold().rstrip(".:"))
        if field is None:
            continue
        row = sorted((w for w in words if label.same_row(w)), key=lambda w: w.left)
        before = [w for w in row if w.right <= label.left]
        after = [w for w in row if w.left >= label.right]
        # Ignore a bare word in the middle of a sentence (e.g. a line
        # description). An isolated label can have another column to its left.
        height = label.bottom - label.top
        if before and after and label.left - before[-1].right < height and after[0].left - label.right < height:
            following = after[0].text.casefold().strip("():.")
            if following.isalpha() and following not in {"eur", "usd", *AMOUNT_LABELS}:
                continue
        if any(w is not label and w.text.casefold().rstrip(".:") in AMOUNT_LABELS for w in row):
            rows[field].append((row, []))  # Multiple summary labels compete for the same row.
            continue
        parts = []
        previous = row[0]
        for word in row:
            # A column gap must not turn two numbers into one grouped amount.
            gap = word.left - previous.right
            parts.extend(("\t" if gap > label.bottom - label.top else " ", word.text))
            previous = word
        rows[field].append((row, source_amounts("".join(parts))))
    return rows


def amount_gate_reasons(invoice: Invoice, source: ParsedPDF) -> dict[str, list[str]]:
    printed = set(source_amounts(source.text))
    labelled = defaultdict(list)
    for words in source.page_words:
        for field, rows in labelled_amount_rows(words).items():
            labelled[field].extend(values for _, values in rows)
    failures = {}
    for field in ("total", "subtotal", "tax"):
        amount = getattr(invoice, field)
        if amount is None:
            continue
        reasons = []
        rows = labelled[field]
        if amount not in printed:
            reasons.append("ungrounded_amount")
        if rows:
            if any(len(row) != 1 for row in rows) or len({row[0] for row in rows}) != 1:
                reasons.append("ambiguous_amount")
            elif rows[0][0] != amount and not reasons:
                reasons.append("ungrounded_amount")
        failures[field] = reasons
    return failures


def grounding_failures(invoice: Invoice, source: ParsedPDF) -> list[str]:
    return list(dict.fromkeys(reason for reasons in amount_gate_reasons(invoice, source).values() for reason in reasons))


def validate_invoice(
    invoice: Invoice, seen_invoice_numbers: Collection[str], *, today: date | None = None,
    source: ParsedPDF | None = None,
) -> list[str]:
    """Return the failed checks without changing the invoice or invoice-number history."""
    failures = _missing_fields(invoice)
    failures.extend(
        reason
        for reason in (
            _subtotal_failure(invoice),
            _total_failure(invoice),
            _date_failure(invoice.invoice_date, today or date.today()),
        )
        if reason is not None
    )

    currency = invoice.currency
    if currency and currency.strip() and currency not in SUPPORTED_CURRENCIES:
        failures.append("unsupported_currency")

    number = invoice.invoice_number
    if number and number.strip() and number in seen_invoice_numbers:
        failures.append("duplicate_invoice_number")

    if source is not None:
        failures.extend(grounding_failures(invoice, source))
    return failures
