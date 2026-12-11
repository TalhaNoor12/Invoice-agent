import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from typing import Any

import ollama
import pytest

from invoice_agent.audit import record_human_approval
from invoice_agent.pipeline import process_invoice

FIXTURES = Path(__file__).resolve().parents[1] / "data" / "invoices"
VALID = FIXTURES / "invoice-001-en-layout-1.pdf"
WRONG_TOTAL = FIXTURES / "invoice-051-en-layout-3.pdf"


class FakeClient:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def chat(self, **request: Any) -> ollama.ChatResponse:
        self.calls.append(request)
        return ollama.ChatResponse(message=ollama.Message(role="assistant", content=self.reply))


def fixture_reply(pdf: Path) -> tuple[str, str | None]:
    fields = json.loads(pdf.with_suffix(".json").read_text(encoding="utf-8"))
    fault = fields.pop("fault_type")
    fields["invoice_date"] = fields.pop("date")
    return json.dumps(fields), fault


def audit_rows(db_path: Path) -> list[sqlite3.Row]:
    with closing(sqlite3.connect(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute("SELECT * FROM invoice_audit ORDER BY id").fetchall()


def test_success_is_committed_to_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INVOICE_MODEL", "test-local-model")
    db_path = tmp_path / "audit.sqlite3"
    client = FakeClient(fixture_reply(VALID)[0])

    result = process_invoice(VALID, db_path=db_path, client=client)

    assert result.route == "auto_approved"
    assert result.reasons == ()
    assert result.invoice is not None
    request, = client.calls
    assert "Invoice number: INV-0001" in request["messages"][-1]["content"]
    row, = audit_rows(db_path)
    assert row["id"] == result.audit_id
    assert datetime.fromisoformat(row["timestamp"]).tzinfo == UTC
    assert row["file"] == str(VALID)
    assert row["model_name"] == request["model"] == "test-local-model"
    assert row["route"] == "auto_approved"
    assert row["invoice_number"] == "INV-0001"
    assert json.loads(row["extracted_json"]) == result.invoice.model_dump(mode="json")
    assert json.loads(row["failures"]) == []
    assert row["approved_by"] is None


def test_faulty_fixtures_never_auto_approve(tmp_path: Path) -> None:
    db_path = tmp_path / "audit.sqlite3"
    expected = {
        "wrong_total": ("total_mismatch", "total_exceeds_po"),
        "missing_po": ("missing_required_field:po_number", "missing_po_number"),
        "unknown_po": ("unknown_po",),
        "duplicate_invoice_number": ("duplicate_invoice_number",),
    }
    for pdf in sorted(FIXTURES.glob("*.pdf")):
        reply, fault = fixture_reply(pdf)
        result = process_invoice(pdf, db_path=db_path, client=FakeClient(reply))
        if fault is None:
            assert result.route == "auto_approved", pdf.name
        else:
            assert result.route == "needs_review", pdf.name
            assert result.reasons == expected[fault], pdf.name

    rows = audit_rows(db_path)
    assert len(rows) == 60
    review_rows = [row for row in rows if row["route"] == "needs_review"]
    assert len(review_rows) == 10
    assert all(row["approved_by"] is None for row in rows)
    combined = next(row for row in review_rows if row["file"] == str(WRONG_TOTAL))
    assert json.loads(combined["failures"]) == ["total_mismatch", "total_exceeds_po"]
    assert combined["extracted_json"] is not None


@pytest.mark.parametrize("parse_fails", [True, False])
def test_processing_errors_are_audited_without_extracted_json(
    tmp_path: Path, parse_fails: bool
) -> None:
    db_path = tmp_path / "audit.sqlite3"
    client = FakeClient("invalid JSON")
    pdf = tmp_path / "missing.pdf" if parse_fails else VALID

    result = process_invoice(pdf, db_path=db_path, client=client)

    assert result.route == "needs_review"
    assert result.invoice is None
    reason, = result.reasons
    assert reason.startswith("parse_failed:" if parse_fails else "extraction_failed:")
    assert len(client.calls) == (0 if parse_fails else 2)
    row, = audit_rows(db_path)
    assert row["extracted_json"] is None
    assert row["approved_by"] is None
    assert json.loads(row["failures"]) == [reason]


def test_unavailable_po_csv_routes_to_review(tmp_path: Path) -> None:
    db_path = tmp_path / "audit.sqlite3"
    result = process_invoice(
        VALID,
        db_path=db_path,
        po_csv=tmp_path / "missing.csv",
        client=FakeClient(fixture_reply(VALID)[0]),
    )

    assert result.route == "needs_review"
    assert result.reasons[0].startswith("po_import_failed:")
    row, = audit_rows(db_path)
    assert json.loads(row["failures"]) == list(result.reasons)


def test_concurrent_submissions_cannot_both_auto_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "audit.sqlite3"
    reply, _ = fixture_reply(VALID)
    ready = Barrier(2)
    monkeypatch.setattr("invoice_agent.pipeline.parse_pdf", lambda _: ("Invoice INV-0001", False))

    class ConcurrentClient(FakeClient):
        def chat(self, **request: Any) -> ollama.ChatResponse:
            ready.wait(timeout=10)
            return super().chat(**request)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(process_invoice, VALID, db_path=db_path, client=ConcurrentClient(reply))
        second = pool.submit(process_invoice, VALID, db_path=db_path, client=ConcurrentClient(reply))
        results = sorted((first.result(), second.result()), key=lambda result: result.audit_id)

    assert [result.route for result in results] == ["auto_approved", "needs_review"]
    assert results[1].reasons == ("duplicate_invoice_number",)
    assert [row["route"] for row in audit_rows(db_path)] == ["auto_approved", "needs_review"]


def test_human_approval_preserves_original_decision(tmp_path: Path) -> None:
    db_path = tmp_path / "audit.sqlite3"
    reviewed = process_invoice(WRONG_TOTAL, db_path=db_path, client=FakeClient(fixture_reply(WRONG_TOTAL)[0]))
    approved = process_invoice(VALID, db_path=db_path, client=FakeClient(fixture_reply(VALID)[0]))

    assert record_human_approval(reviewed.audit_id, " Reviewer ", db_path=db_path)
    assert not record_human_approval(reviewed.audit_id, "Another reviewer", db_path=db_path)
    assert not record_human_approval(approved.audit_id, "Reviewer", db_path=db_path)
    review_row, approved_row = audit_rows(db_path)
    assert review_row["approved_by"] == "Reviewer"
    assert review_row["route"] == "needs_review"
    assert json.loads(review_row["failures"]) == list(reviewed.reasons)
    assert approved_row["approved_by"] is None
