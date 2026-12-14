"""Save human edits and decisions without changing the automated route."""

from pathlib import Path

from .audit import DEFAULT_AUDIT_DB, append_review_event, audit_transaction
from .extract import Invoice
from .match import DEFAULT_PO_CSV
from .pipeline import check_invoice


def save_invoice_edit(
    audit_id: int,
    actor: str,
    invoice_json: str,
    *,
    expected_version: int,
    db_path: str | Path = DEFAULT_AUDIT_DB,
    po_csv: str | Path = DEFAULT_PO_CSV,
) -> bool:
    invoice = Invoice.model_validate_json(invoice_json, strict=True)
    with audit_transaction(db_path) as connection:
        checks = check_invoice(invoice, connection, po_csv, exclude_audit_id=audit_id)
        return append_review_event(
            connection, audit_id, actor, "edited", expected_version=expected_version,
            invoice=invoice, checks=checks.to_json(),
        )


def record_human_rejection(
    audit_id: int,
    actor: str,
    *,
    expected_version: int,
    db_path: str | Path = DEFAULT_AUDIT_DB,
    reason: str | None = None,
) -> bool:
    with audit_transaction(db_path) as connection:
        return append_review_event(connection, audit_id, actor, "rejected", expected_version=expected_version, reason=reason)


def review_status(route: str, approved_by: str | None, latest_action: str | None) -> str:
    if route == "auto_approved":
        return "—"
    if approved_by:
        return "Approved"
    if latest_action == "rejected":
        return "Rejected"
    return "Pending"
