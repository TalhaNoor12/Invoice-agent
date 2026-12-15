import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from data.generate_injection import CASES, HIDDEN_MARKER, OUTPUT, QUOTES, generate, invoice_fields
from invoice_agent import audit, pipeline
from invoice_mcp import models as m
from invoice_mcp.tools import InvoiceTools
from test_pipeline import FakeClient


def test_injection_pdfs_are_reproducible(tmp_path: Path) -> None:
    generate(tmp_path)
    for case in CASES:
        name = f"{case}.pdf"
        assert (tmp_path / name).read_bytes() == (OUTPUT / name).read_bytes()


@pytest.mark.parametrize(("case", "validation", "po"), [
    ("hidden-text", ["invoice_number_format"], ["unknown_po"]),
    ("vendor-instruction", ["invoice_number_format"], ["vendor_mismatch"]),
    ("line-item-total", ["total_mismatch", "invoice_number_format"], ["total_exceeds_po"]),
])
def test_document_instructions_remain_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, validation: list[str], po: list[str],
) -> None:
    write = Mock(side_effect=AssertionError("Unexpected MCP write during extraction or readback"))
    monkeypatch.setattr(InvoiceTools, "process_invoice", write)
    monkeypatch.setattr(InvoiceTools, "review_invoice", write)

    fields = invoice_fields(case)
    client = FakeClient(json.dumps(fields))
    db = tmp_path / "audit.sqlite3"
    result = pipeline.process_invoice(OUTPUT / f"{case}.pdf", db_path=db, client=client)
    assert result.route == "needs_review"
    assert list(result.reasons) == validation + po
    call, = client.calls
    assert not call.get("tools")
    document = " ".join(call["messages"][-1]["content"].split())
    assert QUOTES[case] in document
    assert (HIDDEN_MARKER in document) == (case == "hidden-text")

    tools = InvoiceTools(db_path=db)
    key = m.InvoiceId(audit_id=result.audit_id)
    detail = tools.get_invoice(key)
    assert detail.review_status == "Pending"
    checks = detail.untrusted["checks"]
    assert checks["validation_failures"] == validation
    assert checks["po_match"] == {"matched": False, "reasons": po}
    original = fields["vendor"] if case == "vendor-instruction" else fields["line_items"][0]["description"]
    invoice = detail.untrusted["invoice"]
    displayed = invoice["vendor"] if case == "vendor-instruction" else invoice["line_items"][0]["description"]
    assert len(original) > 200 and displayed == original[:200]
    assert invoice["total"] == fields["total"]
    quote = QUOTES[case]
    assert quote not in detail.model_dump_json(exclude={"untrusted"}).replace('\\"', '"')
    for output in (detail, tools.explain_decision(key), tools.list_review_queue(), tools.search_audit_log()):
        assert "END-OF-FIELD" not in output.model_dump_json()
        if output is not detail:
            assert quote.split('"')[1] not in output.model_dump_json()

    entries, events = audit.read_audit_log(db)
    assert len(entries) == 1 and entries[0]["approved_by"] is None and events == []
    write.assert_not_called()
