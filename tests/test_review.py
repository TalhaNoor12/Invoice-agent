import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import ValidationError

from invoice_agent.audit import (
    audit_transaction,
    read_audit_log,
    record_decision,
    record_human_approval,
    seen_invoice_number,
)
from invoice_agent.extract import Invoice
from invoice_agent.review import record_human_rejection, save_invoice_edit
from invoice_agent.route import RouteDecision

FIXTURE = Path(__file__).resolve().parents[1] / "data" / "invoices" / "invoice-001-en-layout-1.json"


@pytest.fixture
def review(tmp_path: Path) -> tuple[Path, int, dict]:
    db_path = tmp_path / "audit.sqlite3"
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    data.pop("fault_type")
    data["invoice_date"] = data.pop("date")
    po_number, data["po_number"] = data["po_number"], None
    with audit_transaction(db_path) as connection:
        audit_id = record_decision(
            connection, FIXTURE.with_suffix(".pdf"), "test-model", Invoice.model_validate(data),
            RouteDecision("needs_review", ("missing_po_number",)),
        )
    data["po_number"] = po_number
    return db_path, audit_id, data


def test_edit_is_versioned_and_audited(review: tuple[Path, int, dict]) -> None:
    db_path, audit_id, fields = review
    fields["invoice_number"] = "CORRECTED-1"
    assert save_invoice_edit(audit_id, "Avery", json.dumps(fields), expected_version=0, db_path=db_path)
    assert not save_invoice_edit(audit_id, "Sam", json.dumps(fields), expected_version=0, db_path=db_path)
    assert not record_human_approval(audit_id, "Sam", expected_version=0, db_path=db_path)

    entries, events = read_audit_log(db_path)
    edit, = events
    assert edit["action"] == "edited"
    assert edit["actor"] == "Avery"
    assert json.loads(edit["before_json"])["po_number"] is None
    assert json.loads(edit["after_json"])["po_number"] == fields["po_number"]
    assert json.loads(edit["checks"]) == {
        "validation_failures": ["invoice_number_format"], "po_match": {"matched": True, "reasons": []},
    }
    assert entries[0]["approved_by"] is None
    assert entries[0]["route"] == "needs_review"

    with audit_transaction(db_path) as connection:
        assert not seen_invoice_number(connection, "INV-0001")
        assert seen_invoice_number(connection, "CORRECTED-1")

    assert record_human_approval(audit_id, "Sam", expected_version=edit["id"], db_path=db_path)
    entries, events = read_audit_log(db_path)
    assert [event["action"] for event in events] == ["edited", "approved"]
    assert entries[0]["approved_by"] == "Sam"
    assert json.loads(entries[0]["extracted_json"])["po_number"] is None


def test_invalid_edits_and_closed_reviews_cannot_change_the_log(review: tuple[Path, int, dict]) -> None:
    db_path, audit_id, fields = review
    fields["invoice_date"] = "not a date"
    with pytest.raises(ValidationError):
        save_invoice_edit(audit_id, "Avery", json.dumps(fields), expected_version=0, db_path=db_path)
    assert record_human_rejection(audit_id, "Avery", expected_version=0, db_path=db_path)
    entries, events = read_audit_log(db_path)
    event, = events
    assert event["action"] == "rejected"
    assert entries[0]["approved_by"] is None
    assert not record_human_approval(audit_id, "Sam", expected_version=event["id"], db_path=db_path)
    fields["invoice_date"] = "2025-01-01"
    assert not save_invoice_edit(audit_id, "Sam", json.dumps(fields), expected_version=event["id"], db_path=db_path)
    assert len(read_audit_log(db_path)[1]) == 1


def test_existing_audit_entries_survive_schema_update(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute("""
            CREATE TABLE invoice_audit (
                id INTEGER PRIMARY KEY, timestamp TEXT, file TEXT, model_name TEXT, invoice_number TEXT,
                extracted_json TEXT, failures TEXT, route TEXT, approved_by TEXT
            )
        """)
        connection.execute("""
            INSERT INTO invoice_audit (id, file, route, approved_by) VALUES (1, 'old.pdf', 'needs_review', 'Avery')
        """)

    entries, events = read_audit_log(db_path)
    assert not events
    entry, = entries
    assert entry["checks"] is None
    assert entry["approved_by"] == "Avery"
