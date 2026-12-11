"""Process an invoice through parsing, extraction, validation, matching and routing."""

import csv
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .audit import DEFAULT_AUDIT_DB, audit_transaction, record_decision, seen_invoice_number
from .extract import Invoice, InvoiceLLMClient, configured_invoice_model, extract_invoice
from .match import DEFAULT_PO_CSV, MatchResult, load_purchase_orders, match_purchase_order
from .parse import parse_pdf
from .route import Route, route_invoice
from .validate import validate_invoice


@dataclass(frozen=True)
class ProcessResult:
    route: Route
    reasons: tuple[str, ...]
    invoice: Invoice | None
    audit_id: int


def _extract_pdf(
    path: str | Path, client: InvoiceLLMClient | None, model_name: str
) -> tuple[Invoice | None, list[str]]:
    try:
        text, _ = parse_pdf(path)
    except Exception as exc:
        return None, [f"parse_failed: {exc}"]
    if not text.strip():
        return None, ["parse_failed: PDF contains no text"]

    try:
        result = extract_invoice(text, client, model=model_name)
    except Exception as exc:
        return None, [f"extraction_failed: {exc}"]
    if result.error is not None or result.invoice is None:
        return None, [f"extraction_failed: {result.error or 'No invoice returned'}"]
    return result.invoice, []


def process_invoice(
    path: str | Path,
    *,
    db_path: str | Path = DEFAULT_AUDIT_DB,
    po_csv: str | Path = DEFAULT_PO_CSV,
    client: InvoiceLLMClient | None = None,
) -> ProcessResult:
    """Process a PDF and commit an audit record before returning its route."""
    model_name = configured_invoice_model()
    invoice, failures = _extract_pdf(path, client, model_name)
    match = None

    with audit_transaction(db_path) as connection:
        if invoice is not None:
            number = invoice.invoice_number
            seen = (number,) if number is not None and seen_invoice_number(connection, number) else ()
            try:
                failures.extend(validate_invoice(invoice, seen))
            except ArithmeticError as exc:
                failures.append(f"validation_failed: {exc}")
            try:
                load_purchase_orders(connection, po_csv)
            except (OSError, ValueError, csv.Error, sqlite3.IntegrityError) as exc:
                match = MatchResult(False, (f"po_import_failed: {exc}",))
            else:
                match = match_purchase_order(invoice, connection)

        decision = route_invoice(invoice is not None, failures, match)
        audit_id = record_decision(connection, path, model_name, invoice, decision)

    return ProcessResult(decision.route, decision.reasons, invoice, audit_id)
