"""Deterministic invoice checks before purchase-order matching."""

from collections.abc import Collection
from datetime import date
from decimal import Decimal

from .extract import Invoice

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


def validate_invoice(
    invoice: Invoice, seen_invoice_numbers: Collection[str], *, today: date | None = None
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

    return failures
