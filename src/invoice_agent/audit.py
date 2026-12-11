"""Persist routing decisions and later human approvals in SQLite."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .extract import Invoice
from .route import RouteDecision

DEFAULT_AUDIT_DB = Path(__file__).resolve().parents[2] / "data" / "audit.sqlite3"


@contextmanager
def audit_transaction(db_path: str | Path = DEFAULT_AUDIT_DB) -> Iterator[sqlite3.Connection]:
    """Serialize duplicate checks and decision records in one write transaction."""
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS invoice_audit (
                id INTEGER PRIMARY KEY,
                timestamp TEXT NOT NULL,
                file TEXT NOT NULL,
                model_name TEXT NOT NULL,
                invoice_number TEXT,
                extracted_json TEXT,
                failures TEXT NOT NULL,
                route TEXT NOT NULL CHECK (route IN ('auto_approved', 'needs_review')),
                approved_by TEXT
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS invoice_audit_invoice_number ON invoice_audit (invoice_number)
        """)
        yield connection


def seen_invoice_number(connection: sqlite3.Connection, number: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM invoice_audit WHERE invoice_number = ? LIMIT 1", (number,)
    ).fetchone() is not None


def record_decision(
    connection: sqlite3.Connection,
    file: str | Path,
    model_name: str,
    invoice: Invoice | None,
    decision: RouteDecision,
) -> int:
    cursor = connection.execute(
        """
        INSERT INTO invoice_audit (timestamp, file, model_name, invoice_number, extracted_json, failures, route)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now(UTC).isoformat(),
            str(file),
            model_name,
            invoice.invoice_number if invoice is not None else None,
            invoice.model_dump_json() if invoice is not None else None,
            json.dumps(decision.reasons),
            decision.route,
        ),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def record_human_approval(
    audit_id: int, approved_by: str, *, db_path: str | Path = DEFAULT_AUDIT_DB
) -> bool:
    """Record the first human approval of a review decision."""
    approved_by = approved_by.strip()
    if not approved_by:
        raise ValueError("An approver name is required")

    with audit_transaction(db_path) as connection:
        result = connection.execute(
            """
            UPDATE invoice_audit SET approved_by = ?
            WHERE id = ? AND route = 'needs_review' AND approved_by IS NULL
            """,
            (approved_by, audit_id),
        )
        return result.rowcount == 1
