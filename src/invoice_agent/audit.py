"""Persist routing decisions and later human approvals in SQLite."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from .extract import Invoice
from .route import RouteDecision

DEFAULT_AUDIT_DB = Path(__file__).resolve().parents[2] / "data" / "audit.sqlite3"
ReviewAction = Literal["edited", "approved", "rejected"]


@contextmanager
def audit_transaction(db_path: str | Path = DEFAULT_AUDIT_DB) -> Iterator[sqlite3.Connection]:
    """Serialize duplicate checks and decision records in one write transaction."""
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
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
        columns = {column["name"] for column in connection.execute("PRAGMA table_info(invoice_audit)")}
        if "checks" not in columns:
            connection.execute("ALTER TABLE invoice_audit ADD COLUMN checks TEXT")
        if "elapsed_seconds" not in columns:
            connection.execute("ALTER TABLE invoice_audit ADD COLUMN elapsed_seconds REAL")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS invoice_review_events (
                id INTEGER PRIMARY KEY,
                audit_id INTEGER NOT NULL REFERENCES invoice_audit (id),
                timestamp TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL CHECK (action IN ('edited', 'approved', 'rejected')),
                before_json TEXT,
                after_json TEXT,
                invoice_number TEXT,
                checks TEXT
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS invoice_review_events_audit_id ON invoice_review_events (audit_id, id)
        """)
        if "ocr_used" not in columns:
            connection.execute("ALTER TABLE invoice_audit ADD COLUMN ocr_used INTEGER")
        for name in ("actor", "reason", "rejected_json", "evidence_json"):
            if name not in columns:
                connection.execute(f"ALTER TABLE invoice_audit ADD COLUMN {name} TEXT")
        event_columns = connection.execute("PRAGMA table_info(invoice_review_events)")
        if "reason" not in {row["name"] for row in event_columns}:
            connection.execute("ALTER TABLE invoice_review_events ADD COLUMN reason TEXT")
        yield connection


def seen_invoice_number(
    connection: sqlite3.Connection, number: str, *, exclude_audit_id: int = 0
) -> bool:
    return connection.execute(
        """
        SELECT 1 FROM invoice_audit AS audit
        LEFT JOIN invoice_review_events AS edit ON edit.id = (
            SELECT MAX(id) FROM invoice_review_events WHERE audit_id = audit.id AND action = 'edited'
        )
        WHERE audit.id != ? AND CASE WHEN edit.id IS NULL THEN audit.invoice_number
             ELSE edit.invoice_number END = ?
        LIMIT 1
        """,
        (exclude_audit_id, number),
    ).fetchone() is not None


def record_decision(
    connection: sqlite3.Connection,
    file: str | Path,
    model_name: str,
    invoice: Invoice | None,
    decision: RouteDecision,
    *,
    checks: str | None = None,
    elapsed_seconds: float | None = None,
    ocr_used: bool | None = None,
    rejected_json: str | None = None,
    evidence_json: str | None = None,
    actor: str | None = None,
    reason: str | None = None,
) -> int:
    cursor = connection.execute(
        """
        INSERT INTO invoice_audit (
            timestamp, file, model_name, invoice_number, extracted_json, failures, route, checks, elapsed_seconds, actor, reason,
            ocr_used, rejected_json, evidence_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now(UTC).isoformat(),
            str(file),
            model_name,
            invoice.invoice_number if invoice is not None else None,
            invoice.model_dump_json() if invoice is not None else None,
            json.dumps(decision.reasons),
            decision.route,
            checks,
            elapsed_seconds, actor, reason, ocr_used, rejected_json, evidence_json,
        ),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def read_audit_log(
    db_path: str | Path = DEFAULT_AUDIT_DB,
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """Read original decisions and their review events in a consistent snapshot."""
    with audit_transaction(db_path) as connection:
        return read_decisions(connection), read_events(connection)


def read_decisions(connection: sqlite3.Connection, audit_id: int | None = None) -> list[sqlite3.Row]:
    where = "" if audit_id is None else "WHERE id = ?"
    return connection.execute(f"SELECT * FROM invoice_audit {where} ORDER BY id DESC",
                              () if audit_id is None else (audit_id,)).fetchall()


def read_events(connection: sqlite3.Connection, audit_id: int | None = None) -> list[sqlite3.Row]:
    where = "" if audit_id is None else "WHERE audit_id = ?"
    return connection.execute(f"SELECT * FROM invoice_review_events {where} ORDER BY id",
                              () if audit_id is None else (audit_id,)).fetchall()


def append_review_event(
    connection: sqlite3.Connection,
    audit_id: int,
    actor: str,
    action: ReviewAction,
    *,
    expected_version: int | None,
    reason: str | None = None,
    invoice: Invoice | None = None,
    checks: str | None = None,
) -> bool:
    actor = actor.strip()
    if not actor:
        raise ValueError("A reviewer name is required")
    if (action == "edited") != (invoice is not None):
        raise ValueError("Only edit events require revised invoice fields")
    entry = connection.execute(
        "SELECT route, approved_by, extracted_json FROM invoice_audit WHERE id = ?", (audit_id,)
    ).fetchone()
    if entry is None or entry["route"] != "needs_review" or entry["approved_by"] is not None:
        return False

    latest = connection.execute(
        "SELECT id, action, after_json FROM invoice_review_events WHERE audit_id = ? ORDER BY id DESC LIMIT 1",
        (audit_id,),
    ).fetchone()
    version = latest["id"] if latest else 0
    if (latest and latest["action"] != "edited") or (expected_version is not None and version != expected_version):
        return False

    before = latest["after_json"] if latest else entry["extracted_json"]
    connection.execute(
        """
        INSERT INTO invoice_review_events
            (audit_id, timestamp, actor, action, before_json, after_json, invoice_number, checks, reason)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            audit_id, datetime.now(UTC).isoformat(), actor, action,
            before if invoice is not None else None,
            invoice.model_dump_json() if invoice is not None else None,
            invoice.invoice_number if invoice is not None else None,
            checks, reason,
        ),
    )
    if action == "approved":
        connection.execute("UPDATE invoice_audit SET approved_by = ? WHERE id = ?", (actor, audit_id))
    return True


def record_human_approval(
    audit_id: int,
    approved_by: str,
    *,
    db_path: str | Path = DEFAULT_AUDIT_DB,
    expected_version: int | None = None,
    reason: str | None = None,
) -> bool:
    """Record the first human approval of a review decision."""
    with audit_transaction(db_path) as connection:
        return append_review_event(
            connection, audit_id, approved_by, "approved", expected_version=expected_version, reason=reason
        )
