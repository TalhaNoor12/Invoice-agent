import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from invoice_agent import audit, review
from invoice_agent.extract import Invoice
from invoice_agent.route import RouteDecision
from invoice_mcp import models as m
from invoice_mcp.tools import MAX_PDF_BYTES, RESULTS, InvoiceTools, snapshot
from test_pipeline import FakeClient, VALID, fixture_reply

ACTOR = "mcp:test-client"


@pytest.fixture
def tools(tmp_path: Path) -> InvoiceTools:
    return InvoiceTools(db_path=tmp_path / "audit.sqlite3", inbox=VALID.parent,
                        results=tmp_path, client=FakeClient(fixture_reply(VALID)[0]))


def test_process_preview_and_commit(tools: InvoiceTools) -> None:
    preview = asyncio.run(tools.process_invoice(m.Process(path=VALID.name), ACTOR))
    assert preview.status == "preview" and preview.untrusted["path"] == VALID.name
    assert not tools.db_path.exists() and not tools.client.calls
    request = m.Process(path=VALID.name, confirm=True, reason=" Test intake ")
    result = asyncio.run(tools.process_invoice(request, ACTOR))
    assert result.route == "auto_approved" and result.status == "committed"
    with snapshot(tools.db_path) as connection:
        row = audit.read_decisions(connection)[0]
        assert (row["actor"], row["reason"], row["file"]) == (ACTOR, "Test intake", str(VALID))
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM invoice_audit")
    invoice = tools.get_invoice(m.InvoiceId(audit_id=result.audit_id))
    assert invoice.untrusted["invoice"]["invoice_number"] == "INV-0001"
    po = tools.get_purchase_order(m.PurchaseOrderId(po_number=invoice.untrusted["invoice"]["po_number"]))
    assert po.vendor == invoice.untrusted["invoice"]["vendor"]
    assert tools.list_review_queue().items == []
    assert tools.explain_decision(m.InvoiceId(audit_id=result.audit_id)).explanation == ["All automated checks passed."]


def test_invalid_extraction_and_review_conflict(tools: InvoiceTools) -> None:
    tools.client = FakeClient("invalid extraction")
    process = m.Process(path=VALID.name, confirm=True, reason="Process")
    result = asyncio.run(tools.process_invoice(process, ACTOR))
    assert result.route == "needs_review"
    preview = m.Review(audit_id=result.audit_id, expected_version=0)
    assert tools.review_invoice(preview, ACTOR, "approve").status == "preview"
    assert not tools.get_invoice(preview).events
    commit = m.Review(audit_id=result.audit_id, expected_version=0, confirm=True, reason=" Reviewed ")
    assert tools.review_invoice(commit, ACTOR, "approve").status == "committed"
    assert tools.review_invoice(commit, ACTOR, "reject").status == "conflict"
    assert not tools.list_review_queue().items
    history = tools.search_audit_log(m.Search(audit_id=result.audit_id, action="approved")).records
    event, = history
    assert (event.actor, event.untrusted["reason"]) == (ACTOR, "Reviewed")
    entry = tools.get_invoice(preview)
    assert entry.review_status == "Approved" and entry.route == "needs_review" and len(entry.events) == 1


def test_pending_limit_edits_and_original_explanation(tools: InvoiceTools) -> None:
    fields = json.loads(fixture_reply(VALID)[0])
    long_text = "é" * 201
    fields["line_items"][0]["description"] = long_text
    reasons = ("duplicate_invoice_number", "extraction_failed: " + long_text, "unknown_" + long_text)
    with audit.audit_transaction(tools.db_path) as connection:
        for _ in range(3):
            audit.record_decision(connection, VALID, "test", Invoice.model_validate(fields),
                                  RouteDecision("needs_review", reasons))
    assert review.record_human_rejection(3, "reviewer", expected_version=0, db_path=tools.db_path)
    fields["invoice_number"] = "corrected"
    assert review.save_invoice_edit(2, "reviewer", json.dumps(fields), expected_version=0, db_path=tools.db_path)
    item, = tools.list_review_queue(m.Page(limit=1)).items
    assert item.audit_id == 2 and item.untrusted["invoice_number"] == "corrected"
    request = m.Review(audit_id=2, expected_version=0, confirm=True, reason="Reviewed")
    assert tools.review_invoice(request, ACTOR, "reject").status == "conflict"
    updated = m.Review(audit_id=2, expected_version=item.version, confirm=True, reason="Reviewed")
    assert tools.review_invoice(updated, ACTOR, "reject").status == "committed"
    detail = tools.get_invoice(request)
    assert detail.review_status == "Rejected"
    assert detail.untrusted["invoice"]["invoice_number"] == "corrected"
    assert detail.events[0].untrusted["after"]["line_items"][0]["description"] == long_text[:200]
    assert long_text not in detail.model_dump_json()
    assert tools.search_audit_log(m.Search(invoice_number="corrected", route="needs_review")).records[0].action == "rejected"
    explanation = tools.explain_decision(request)
    assert explanation.explanation == ["Invoice number already processed.", "Invoice extraction failed.",
                                       "An additional failure was recorded."]
    assert len(explanation.untrusted["failures"][1]) == 200


def test_inbox_boundaries(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    tools = InvoiceTools(db_path=tmp_path / "audit.sqlite3", inbox=inbox)
    (inbox / "outside.pdf").symlink_to(VALID)
    (inbox / "fake.pdf").write_bytes(b"plain text")
    (inbox / "large.pdf").write_bytes(b"%PDF-" + bytes(MAX_PDF_BYTES - 5))
    (inbox / "alias.pdf").symlink_to(inbox / "large.pdf")
    assert asyncio.run(tools.process_invoice(m.Process(path="alias.pdf"), ACTOR)).size_bytes == MAX_PDF_BYTES
    with (inbox / "large.pdf").open("ab") as stream:
        stream.write(b"x")
    for path in ("outside.pdf", str(VALID), "../inbox/alias.pdf", "fake.pdf", "large.pdf", "bad.json"):
        with pytest.raises(ValueError):
            asyncio.run(tools.process_invoice(m.Process(path=path, confirm=True, reason="intake"), ACTOR))
    assert not tools.db_path.exists()


def test_schema_limits_and_previews() -> None:
    for invalid in (0, 101):
        with pytest.raises(ValidationError):
            m.Search(limit=invalid)
    assert m.Page().limit == 20 and m.Page(limit=100).limit == 100
    for confirm, reason in ((True, " "), ("true", "intake")):
        with pytest.raises(ValidationError):
            m.Process(path=VALID.name, confirm=confirm, reason=reason)


def test_latest_completed_report(tools: InvoiceTools) -> None:
    assert tools.get_eval_summary().status == "No completed eval"
    source = max(RESULTS.glob("*.json"))
    report = json.loads(source.read_bytes())
    for name, model in (("20260101T000000000000Z.json", "first"), ("20260102T000000000000Z.json", "latest")):
        report["model"] = model
        (tools.results / name).write_text(json.dumps(report))
    (tools.results / "20260103T000000000000Z.sqlite3").touch()
    summary = tools.get_eval_summary()
    assert summary.metrics.model == "latest"
    assert "invoices" not in summary.metrics.model_dump()


def test_server_uses_configured_database(tmp_path: Path, monkeypatch) -> None:
    from invoice_mcp.server import create_server

    path = tmp_path / "selected.sqlite3"
    with audit.audit_transaction(path) as connection:
        audit.record_decision(connection, VALID, "test", None, RouteDecision("needs_review", ("parse_failed",)))
    monkeypatch.setenv("INVOICE_DB", str(path))
    _, output = asyncio.run(create_server().call_tool("list_review_queue", {}))
    assert output["items"] == [{"audit_id": 1, "version": 0, "untrusted": {"invoice_number": None}}]
