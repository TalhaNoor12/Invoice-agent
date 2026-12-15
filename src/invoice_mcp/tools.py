"""Local invoice operations exposed by the stdio adapter."""

import asyncio
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from itertools import islice
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

from invoice_agent import audit, match, pipeline, review
from invoice_agent.extract import InvoiceLLMClient
from invoice_agent.ui_formatting import REASON_LABELS, format_reason
from invoice_agent.validate import REQUIRED_FIELDS

from . import models as m

MAX_PDF_BYTES = 5 * 1024 * 1024
RESULTS = audit.DEFAULT_AUDIT_DB.parents[1] / "evals" / "results"
FAILURE_LABELS = {
    **REASON_LABELS,
    "parse_failed": "The PDF could not be read",
    "extraction_failed": "Invoice extraction failed",
    "validation_failed": "Invoice validation failed",
    "po_import_failed": "The purchase orders could not be loaded",
    "po_match_failed": "The purchase order check failed",
    "missing_vendor": "The vendor is missing",
    "missing_currency": "The currency is missing",
    "missing_total": "The invoice total is missing",
}


def clipped(value: JsonValue) -> JsonValue:
    if isinstance(value, str):
        return value[:200]
    if isinstance(value, list):
        return [clipped(item) for item in value]
    if isinstance(value, dict):
        return {key: clipped(item) for key, item in value.items()}
    return value


def stored(blob: str | None) -> JsonValue:
    return clipped(json.loads(blob)) if blob else None


def explain(reason: str) -> str:
    code, _, detail = reason.partition(":")
    if code == "missing_required_field":
        if detail in REQUIRED_FIELDS or detail == "line_items" or re.fullmatch(r"line_items\[\d{1,9}\]\.amount", detail):
            return format_reason(reason) + "."
        return "A required invoice field is missing."
    return FAILURE_LABELS.get(code, "An additional failure was recorded") + "."


@contextmanager
def snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        yield connection


def has_table(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def read_invoice(connection: sqlite3.Connection, audit_id: int) -> dict:
    rows = audit.read_decisions(connection, audit_id)
    if not rows:
        raise ValueError("Invoice not found")
    return dict(rows[0])


def inbox_pdf(root: Path, supplied: str, read: bool) -> tuple[Path, int, bytes | None]:
    path = Path(supplied)
    root = root.resolve(strict=True)
    if ".." in path.parts or path.suffix.lower() != ".pdf":
        raise ValueError("Expected a PDF inside the inbox")
    resolved = (root / path).resolve(strict=True)
    if root not in resolved.parents or resolved.suffix.lower() != ".pdf":
        raise ValueError("Expected a PDF inside the inbox")
    parts = resolved.relative_to(root).parts
    # Walk the resolved path by descriptor so a renamed directory or swapped
    # symlink cannot redirect the parser between validation and opening.
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(root, flags)
        stack.callback(os.close, directory)
        for part in parts[:-1]:
            directory = os.open(part, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PDF_BYTES:
            raise ValueError("Expected a regular PDF of at most 5 MB")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            if b"%PDF-" not in stream.read(1024):
                raise ValueError("Missing PDF header")
            stream.seek(0)
            content = stream.read(MAX_PDF_BYTES + 1) if read else None
        if content is not None and len(content) > MAX_PDF_BYTES:
            raise ValueError("PDF exceeds 5 MB")
    return resolved, info.st_size if content is None else len(content), content


class InvoiceTools:
    def __init__(
        self, db_path: Path = audit.DEFAULT_AUDIT_DB, inbox: Path | None = None,
        results: Path = RESULTS, client: InvoiceLLMClient | None = None,
    ) -> None:
        self.db_path = db_path
        self.inbox = inbox
        self.results = results
        self.client = client

    def list_review_queue(self, request: m.Page = m.Page()) -> m.Queue:
        """List pending invoices, newest first, with their review versions."""
        if not self.db_path.exists():
            return m.Queue(items=[])
        with snapshot(self.db_path) as connection:
            if has_table(connection, "invoice_review_events"):
                rows = connection.execute("""
                    SELECT a.id, a.route, a.approved_by, e.action, COALESCE(e.id, 0) AS version,
                           CASE WHEN e.action = 'edited' THEN e.invoice_number
                                ELSE a.invoice_number END AS invoice_number
                    FROM invoice_audit a LEFT JOIN invoice_review_events e ON e.id = (
                        SELECT MAX(id) FROM invoice_review_events WHERE audit_id = a.id)
                    WHERE a.route = 'needs_review' ORDER BY a.id DESC
                """)
            else:
                rows = connection.execute("""
                    SELECT id, route, approved_by, NULL AS action, 0 AS version, invoice_number
                    FROM invoice_audit WHERE route = 'needs_review' ORDER BY id DESC
                """)
            pending = (row for row in rows if review.review_status(
                row["route"], row["approved_by"], row["action"]
            ) == "Pending")
            return m.Queue(items=[m.QueueItem(audit_id=row["id"], version=row["version"],
                                              untrusted={"invoice_number": clipped(row["invoice_number"])})
                                  for row in islice(pending, request.limit)])

    def get_invoice(self, request: m.InvoiceId) -> m.InvoiceDetail:
        """Read current fields, original routing and review history."""
        with snapshot(self.db_path) as connection:
            entry = read_invoice(connection, request.audit_id)
            events = ([dict(row) for row in audit.read_events(connection, request.audit_id)]
                      if has_table(connection, "invoice_review_events") else [])
        latest = events[-1] if events else {}
        edit = next((event for event in reversed(events) if event["action"] == "edited"), None)
        return m.InvoiceDetail(
            audit_id=request.audit_id, route=entry["route"], version=latest.get("id", 0),
            review_status=review.review_status(entry["route"], entry["approved_by"], latest.get("action")),
            untrusted={
                "invoice": stored(edit["after_json"] if edit else entry["extracted_json"]),
                "checks": stored(edit["checks"] if edit else entry.get("checks")),
                "failures": stored(entry["failures"]), "reason": clipped(entry.get("reason")),
            },
            events=[m.Event(id=e["id"], action=e["action"], actor=e["actor"], timestamp=e["timestamp"],
                            untrusted={"reason": clipped(e.get("reason")), "before": stored(e["before_json"]),
                                       "after": stored(e["after_json"]), "checks": stored(e["checks"])})
                    for e in events],
        )

    def explain_decision(self, request: m.InvoiceId) -> m.Explanation:
        """Explain the original automated decision from its recorded reasons."""
        with snapshot(self.db_path) as connection:
            entry = read_invoice(connection, request.audit_id)
        reasons = json.loads(entry["failures"] or "[]")
        messages = [explain(reason) for reason in reasons]
        if not messages:
            messages = ["All automated checks passed." if entry["route"] == "auto_approved"
                        else "The invoice was routed for review without a recorded reason."]
        return m.Explanation(audit_id=request.audit_id, route=entry["route"], explanation=messages,
                             untrusted={"failures": clipped(reasons)})

    def get_purchase_order(self, request: m.PurchaseOrderId) -> m.PurchaseOrder:
        """Read one purchase order from the last imported snapshot."""
        with snapshot(self.db_path) as connection:
            order = (match.get_purchase_order(connection, request.po_number)
                     if has_table(connection, "purchase_orders") else None)
        if order is None:
            raise ValueError("Purchase order not found in the stored snapshot")
        return m.PurchaseOrder(**order)

    def search_audit_log(self, request: m.Search = m.Search()) -> m.AuditResults:
        """Search original decisions and review events, newest first."""
        if not self.db_path.exists():
            return m.AuditResults(records=[])
        with snapshot(self.db_path) as connection:
            records = search_records(connection, request)
        return m.AuditResults(records=records)

    def get_eval_summary(self, request: m.Request = m.Request()) -> m.EvalSummary:
        """Return aggregate metrics from the latest completed evaluation."""
        folders = [self.results, *self.results.glob("scans-*")]
        reports = (p for folder in folders for p in folder.glob("*.json") if re.fullmatch(r"\d{8}T\d{12}Z\.json", p.name))
        latest = max(reports, key=lambda path: path.name, default=None)
        if latest is None:
            return m.EvalSummary(status="No completed eval")
        return m.EvalSummary(status="Completed", metrics=m.EvalMetrics.model_validate_json(latest.read_bytes()))

    async def process_invoice(self, request: m.Process, actor: str) -> m.WriteResult:
        """Preview or process one inbox PDF using the local invoice pipeline."""
        if self.inbox is None:
            raise ValueError("Set INVOICE_INBOX_DIR to the invoice inbox")
        try:
            path, size, content = inbox_pdf(self.inbox, request.path, request.confirm)
        except (OSError, RuntimeError):
            raise ValueError("Unable to open the inbox PDF") from None
        result = m.WriteResult(action="process", status="preview", size_bytes=size,
                               untrusted={"path": clipped(str(path.relative_to(self.inbox.resolve())))})
        if request.confirm:
            decision = await asyncio.to_thread(
                pipeline.process_invoice, path, db_path=self.db_path, client=self.client, pdf_bytes=content,
                actor=actor, reason=request.reason.strip(),
            )
            result.status = "committed"
            result.audit_id = decision.audit_id
            result.route = decision.route
            result.untrusted["failures"] = clipped(list(decision.reasons))
        return result

    def review_invoice(self, request: m.Review, actor: str, action: Literal["approve", "reject"]) -> m.WriteResult:
        result = m.WriteResult(action=action, status="preview", audit_id=request.audit_id,
                               expected_version=request.expected_version, untrusted={})
        if request.confirm:
            record = audit.record_human_approval if action == "approve" else review.record_human_rejection
            saved = record(request.audit_id, actor, db_path=self.db_path,
                           expected_version=request.expected_version, reason=request.reason.strip())
            result.status = "committed" if saved else "conflict"
        return result


def search_records(connection: sqlite3.Connection, request: m.Search) -> list[m.AuditRecord]:
    # Pre-attribution databases remain queryable without a schema migration.
    def column(table: str, alias: str, name: str) -> str:
        names = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
        return f"{alias}.{name}" if name in names else "NULL"

    actor = column("invoice_audit", "a", "actor")
    reason = column("invoice_audit", "a", "reason")
    query = f"""
        SELECT a.id AS audit_id, a.timestamp, a.route, a.invoice_number, 'processed' AS action,
               {actor} AS actor, {reason} AS reason, NULL AS event_id FROM invoice_audit a
    """
    if has_table(connection, "invoice_review_events"):
        reason = column("invoice_review_events", "e", "reason")
        query += f"""
            UNION ALL SELECT a.id, e.timestamp, a.route,
                CASE WHEN edit.id IS NULL THEN a.invoice_number ELSE edit.invoice_number END,
                e.action, e.actor, {reason}, e.id
            FROM invoice_review_events e JOIN invoice_audit a ON a.id = e.audit_id
            LEFT JOIN invoice_review_events edit ON edit.id = (
                SELECT MAX(id) FROM invoice_review_events
                WHERE audit_id = e.audit_id AND action = 'edited' AND id <= e.id)
        """
    filters = request.model_dump(exclude={"limit"}, exclude_none=True)
    where = " AND ".join(f"{key} = :{key}" for key in filters) or "1"
    rows = connection.execute(f"""
        SELECT * FROM ({query}) WHERE {where}
        ORDER BY timestamp DESC, audit_id DESC, event_id DESC LIMIT :limit
    """, {**filters, "limit": request.limit})
    return [m.AuditRecord(audit_id=row["audit_id"], timestamp=row["timestamp"], route=row["route"],
                          action=row["action"], actor=row["actor"], event_id=row["event_id"],
                          untrusted={"invoice_number": clipped(row["invoice_number"]), "reason": clipped(row["reason"])})
            for row in rows]
