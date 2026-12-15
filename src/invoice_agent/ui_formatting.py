"""Format already-recorded invoice data for the Streamlit views."""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

EMPTY = "—"
CURRENCY_SYMBOLS = {"EUR": "€", "USD": "$"}
ROUTES = {"auto_approved": "Auto-approved", "needs_review": "Needs review"}
REASON_LABELS = {
    "invoice_number_is_po": "Invoice number matches purchase-order data",
    "invoice_number_not_found": "Invoice number could not be verified beside its label",
    "invoice_number_format": "Invoice number does not match an allowed format",
    "invoice_number_config_invalid": "Invoice number format configuration could not be loaded",
    "invoice_number_unstable": "The two header reads could not confirm the same invoice number",
    "ungrounded_amount": "An extracted amount does not match the document",
    "ambiguous_amount": "A labelled amount could not be identified unambiguously",
    "missing_po_number": "Missing PO number",
    "unknown_po": "Purchase order not found",
    "vendor_mismatch": "Vendor differs from the purchase order",
    "currency_mismatch": "Currency differs from the purchase order",
    "total_exceeds_po": "Invoice total exceeds the PO amount",
    "total_mismatch": "Subtotal plus tax differs from the invoice total",
    "line_items_subtotal_mismatch": "Line-item amounts differ from the subtotal",
    "duplicate_invoice_number": "Invoice number already processed",
    "future_invoice_date": "Invoice date is in the future",
    "invalid_invoice_date": "Invalid invoice date",
    "unsupported_currency": "Currency is outside the supported EUR and USD set",
}


def label(field: str) -> str:
    return "PO number" if field == "po_number" else field.replace("_", " ").capitalize()


def format_reason(reason: str) -> str:
    code, separator, detail = reason.partition(":")
    if code == "missing_required_field" and separator:
        name = label(detail)
        return f"Missing {name if detail == 'po_number' else name.lower()}"
    message = REASON_LABELS.get(code, label(code))
    return f"{message}: {detail.strip()}" if separator else message


def format_money(value: str | None, currency: str | None) -> str:
    if value is None:
        return EMPTY
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return str(value)
    if not amount.is_finite():
        return str(value)
    symbol = CURRENCY_SYMBOLS.get(currency or "", "")
    if symbol:
        sign = "−" if amount < 0 else ""
        return f"{sign}{symbol}{amount.copy_abs():,.2f}"
    return f"{amount:,.2f} {currency or ''}".strip()


def format_quantity(value: str | None) -> str:
    if value is None:
        return EMPTY
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return str(value)
    whole, dot, fractional = f"{amount:,f}".partition(".")
    fractional = fractional.rstrip("0")
    return whole + (dot + fractional if fractional else "")


def format_date(value: str | None) -> str:
    if not value:
        return EMPTY
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return value


def format_timestamp(value: str | None) -> str:
    if not value:
        return EMPTY
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return value
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone(UTC)
    return timestamp.strftime("%d %b %Y, %H:%M:%S") + " UTC"


def check_rows(invoice: dict[str, Any], checks: dict[str, Any]) -> list[tuple[str, str]]:
    """Display recorded failures and mark rules with missing inputs as unchecked."""
    failures = set(checks.get("validation_failures", ()))
    po = checks.get("po_match") or {}
    po_failures = set(po.get("reasons", ()))
    validation_ran = "validation_failures" in checks and not any(
        reason.startswith("validation_failed:") for reason in failures
    )
    po_ran = bool(po) and not any(reason.startswith("po_import_failed:") for reason in po_failures)
    has_po = po_ran and not po_failures.intersection({"unknown_po", "missing_po_number"})
    items = invoice.get("line_items") or []
    rules = (
        ("Line items sum to subtotal", validation_ran and bool(items) and invoice.get("subtotal") is not None
         and all(item.get("amount") is not None for item in items), "line_items_subtotal_mismatch" in failures),
        ("Subtotal plus tax equals total", validation_ran and all(invoice.get(key) is not None for key in (
            "subtotal", "tax", "total"
        )), "total_mismatch" in failures),
        ("Invoice date", validation_ran and bool(invoice.get("invoice_date")),
         bool(failures.intersection({"invalid_invoice_date", "future_invoice_date"}))),
        ("Supported currency", validation_ran and bool(str(invoice.get("currency") or "").strip()),
         "unsupported_currency" in failures),
        ("Required fields", validation_ran,
         any(reason.startswith("missing_required_field:") for reason in failures)),
        ("Unique invoice number", validation_ran and bool(str(invoice.get("invoice_number") or "").strip()),
         "duplicate_invoice_number" in failures),
        ("Purchase order exists", po_ran, po_ran and not has_po),
        ("Total within PO amount", has_po and not po_failures.intersection({
            "currency_mismatch", "missing_currency", "missing_total"
        }), "total_exceeds_po" in po_failures),
    )
    return [(name, "Fail" if failed else "Pass" if checked else "Not checked") for name, checked, failed in rules]


def ollama_unavailable(reasons: list[str] | tuple[str, ...]) -> bool:
    return any("ollama" in reason.lower() and any(marker in reason.lower() for marker in (
        "failed to connect", "connection refused", "all connection attempts failed"
    )) for reason in reasons)
