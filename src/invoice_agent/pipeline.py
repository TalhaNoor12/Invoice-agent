"""Process an invoice through parsing, extraction, validation, matching and routing."""

import csv
import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from time import perf_counter

from .audit import DEFAULT_AUDIT_DB, audit_transaction, record_decision, seen_invoice_number
from .evidence import decision_evidence
from .extract import ExtractionResult, Invoice, InvoiceLLMClient, configured_invoice_model, extract_invoice
from .identity import LOW_CONFIDENCE, NumberRead, document_numbers, format_failure, header_reads_agree
from .match import DEFAULT_PO_CSV, MatchResult, contains_purchase_order_value, load_purchase_orders, match_purchase_order
from .parse import OCRFailure, ParsedPDF, read_pdf
from .route import Route, route_invoice
from .validate import validate_invoice


@dataclass(frozen=True)
class ProcessResult:
    route: Route
    reasons: tuple[str, ...]
    invoice: Invoice | None
    audit_id: int


@dataclass(frozen=True)
class InvoiceChecks:
    validation_failures: tuple[str, ...]
    po_match: MatchResult

    def to_json(self) -> str:
        return json.dumps(asdict(self))


def check_invoice(
    invoice: Invoice,
    connection: sqlite3.Connection,
    po_csv: str | Path = DEFAULT_PO_CSV,
    *,
    exclude_audit_id: int = 0,
    source: ParsedPDF | None = None,
    number_reads: list[NumberRead] | None = None,
    number_config: Path | None = None,
) -> InvoiceChecks:
    number = invoice.invoice_number
    seen = (
        (number,) if number is not None
        and seen_invoice_number(connection, number, exclude_audit_id=exclude_audit_id) else ()
    )
    try:
        failures = validate_invoice(invoice, seen, source=source)
    except ArithmeticError as exc:
        failures = [f"validation_failed: {exc}"]
    number = number or ""
    lookup = number.strip()
    is_po = bool(lookup and lookup == (invoice.po_number or "").strip())
    try:
        load_purchase_orders(connection, po_csv)
    except (OSError, ValueError, csv.Error, sqlite3.IntegrityError) as exc:
        match = MatchResult(False, (f"po_import_failed: {exc}",))
        # A failed refresh may have left the previous complete snapshot intact.
        has_orders = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'purchase_orders'"
        ).fetchone() is not None
    else:
        match = match_purchase_order(invoice, connection)
        has_orders = True
    if is_po or (lookup and has_orders and contains_purchase_order_value(connection, lookup)):
        failures.append("invoice_number_is_po")
    if source is not None:
        reads = number_reads if number_reads is not None else document_numbers(source)
        if {r.number for r in reads} != {number}:
            failures.append("invoice_number_not_found")
    if number:
        reason = format_failure(number, invoice.vendor, number_config)
        if reason:
            failures.append(reason)
    return InvoiceChecks(tuple(failures), match)


def _extract_pdf(
    path: str | Path | bytes, client: InvoiceLLMClient | None, model_name: str
) -> tuple[ExtractionResult, ParsedPDF | None, bool | None]:
    try:
        source = read_pdf(path)
    except Exception as exc:
        return ExtractionResult(error=f"parse_failed: {exc}"), None, True if isinstance(exc, OCRFailure) else None
    if not source.text.strip():
        return ExtractionResult(error="parse_failed: PDF contains no text"), source, source.used_ocr
    try:
        result = extract_invoice(source.text, client, model=model_name)
    except Exception as exc:
        result = ExtractionResult(error=str(exc))
    if result.error is not None or result.invoice is None:
        result = ExtractionResult(error=f"extraction_failed: {result.error or 'No invoice returned'}",
                                  rejected_fields=result.rejected_fields)
    return result, source, source.used_ocr


def process_invoice(
    path: str | Path,
    *,
    db_path: str | Path = DEFAULT_AUDIT_DB,
    po_csv: str | Path = DEFAULT_PO_CSV,
    client: InvoiceLLMClient | None = None,
    pdf_bytes: bytes | None = None,
    keep_eval_diagnostics: bool = False,
    number_config: Path | None = None,
    actor: str | None = None,
    reason: str | None = None,
) -> ProcessResult:
    """Process a PDF and commit an audit record before returning its route."""
    started = perf_counter()
    model_name = configured_invoice_model()
    try:
        pdf = pdf_bytes if pdf_bytes is not None else Path(path).read_bytes()
    except OSError as exc:
        extraction, source, ocr_used = ExtractionResult(error=f"parse_failed: {exc}"), None, None
        pdf = b""
    else:
        extraction, source, ocr_used = _extract_pdf(pdf, client, model_name)

    invoice = extraction.invoice
    reads = document_numbers(source) if source and invoice else []
    low_confidence = source and any(
        r.page in source.ocr_pages and (r.confidence is None or r.confidence < LOW_CONFIDENCE) for r in reads
    )
    reread_stable = None
    rereads = {}
    while True:
        with audit_transaction(db_path) as connection:
            checks = check_invoice(invoice, connection, po_csv, source=source, number_reads=reads,
                                   number_config=number_config) if invoice else None
            failures = list(checks.validation_failures) if checks else []
            if extraction.error:
                failures.append(extraction.error)
            suspect = any(f.startswith("invoice_number_") for f in failures)
            needs_reread = invoice and ocr_used and reread_stable is None and (suspect or low_confidence)
            if not needs_reread:
                if reread_stable is False and checks:
                    failures.append("invoice_number_unstable")
                    checks = InvoiceChecks(tuple(failures), checks.po_match)
                decision = route_invoice(invoice is not None, failures, checks.po_match if checks else None)
                audit_id = record_decision(
                    connection, path, model_name, invoice, decision, checks=checks.to_json() if checks else None,
                    elapsed_seconds=perf_counter() - started, actor=actor, reason=reason, ocr_used=ocr_used,
                    evidence_json=json.dumps(decision_evidence(
                        invoice, source, reads, rereads, decision.reasons, ocr_used, reread_stable
                    )),
                    rejected_json=(json.dumps(extraction.rejected_fields) if keep_eval_diagnostics
                                   and extraction.rejected_fields is not None else None),
                )
                return ProcessResult(decision.route, decision.reasons, invoice, audit_id)

        # OCR can be slow. Release the write lock, then repeat the duplicate and
        # PO checks in the transaction that commits the decision.
        assert source is not None
        reread_stable = header_reads_agree(pdf, reads, next(iter(source.ocr_pages), 0), rereads)
