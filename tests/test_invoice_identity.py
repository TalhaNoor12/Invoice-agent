import json
from pathlib import Path

import pytest

from invoice_agent import identity, parse
from invoice_agent.parse import Word
from invoice_agent.pipeline import process_invoice
from test_pipeline import FakeClient, VALID, audit_rows, fixture_reply


def ocr_output(lines: list[str], token: str, confidence: float) -> list[str]:
    rows = ["level\tleft\ttop\twidth\theight\ttext\tconf"]
    for line_number, line in enumerate(lines):
        x = 12
        for word in line.split():
            width = 8 * len(word)
            score = confidence if word == token else 96.0
            rows.append(f"5\t{x}\t{20 * line_number}\t{width}\t12\t{word}\t{score}")
            x += width + 4
    return ["\n".join(lines), "\n".join(rows)]


@pytest.mark.parametrize(("stem", "number", "header", "confidence", "reread", "reasons"), [
    ("invoice-002-de-layout-2", "PO-0002", "Bestellnummer: PO-0002", 90.6,
     "Rechnungsnummer: INV-0002", {"invoice_number_is_po", "invoice_number_not_found", "invoice_number_format",
                                    "invoice_number_unstable"}),
    ("invoice-009-en-layout-1", "INW-O009", "Invoice number INW-O009", 65.3,
     "Invoice number: INV-0009", {"invoice_number_format", "invoice_number_unstable"}),
    ("invoice-038-en-layout-2", "INY-O038", "invoice number: INY-O038", 65.8,
     "Invoice number: INY-O038", {"invoice_number_format"}),
    ("invoice-009-en-layout-1", "INV-0009", "Invoice number: INV-0009", 79.9,
     "Invoice number: INV-0008", {"invoice_number_unstable"}),
    ("invoice-009-en-layout-1", "INV-0009", "Invoice number: INV-0009", 79.9,
     "Invoice number: INV-0009", set()),
    ("invoice-009-en-layout-1", "INV-0009", "Invoice number: INV-0009", 80,
     None, set()),
    ("invoice-009-en-layout-1", "INV-0009", "Invoice number: INV-0009", 79.9,
     "", {"invoice_number_unstable"}),
    ("invoice-009-en-layout-1", "INV-0009 ", "Invoice number: INV-0009", 96,
     "Invoice number: INV-0009", {"invoice_number_not_found", "invoice_number_format"}),
])
def test_scan_identity(tmp_path, monkeypatch, stem, number, header, confidence, reread, reasons):
    pdf = VALID.parents[1] / "scans" / "heavy" / f"{stem}.pdf"
    fields = json.loads(fixture_reply(pdf)[0])
    fields["invoice_number"] = number
    calls = []

    def fake_ocr(image, extensions, *, lang):
        assert lang == "eng+deu"
        calls.append(image.size)
        if len(calls) == 1:
            summary = [f"{key.capitalize()}: {fields[key]}" for key in ("subtotal", "tax", "total")]
            return ocr_output([header, *summary], number, confidence)
        assert len(calls) == 2 and reread is not None
        return ocr_output([reread], number, 98)

    monkeypatch.setattr(parse.pytesseract, "run_and_get_multiple_output", fake_ocr)
    db = tmp_path / "audit.sqlite3"
    result = process_invoice(pdf, db_path=db, client=FakeClient(json.dumps(fields)))
    assert set(result.reasons) == reasons
    assert result.route == ("needs_review" if reasons else "auto_approved")
    row, = audit_rows(db)
    assert set(json.loads(row["checks"])["validation_failures"]) == reasons
    if reread is not None:
        full, crop = calls
        assert crop[0] == pytest.approx(2 * full[0], abs=2)
        assert crop[1] == pytest.approx(2 * full[1] / 3, abs=2)
    else:
        assert len(calls) == 1


@pytest.mark.parametrize("label", ["Invoice number", "Invoice No.", "Rechnungsnummer", "Rechnung Nr."])
def test_label_and_exact_token(label):
    tokens = [*label.split(), ":", "R/12345", "PO", "number:", "OTHER"]
    words = [Word(t, 50*i, 20, 50*i + 45, 30, 82.5) for i, t in enumerate(tokens)]
    read, = identity.labelled_numbers(words, 0)
    assert (read.number, read.page, read.confidence) == ("R/12345", 0, 82.5)


def test_purchase_order_collision_outside_linked_order(tmp_path):
    fields = json.loads(fixture_reply(VALID)[0])
    fields["invoice_number"] = "PO-0002"
    assert fields["po_number"] == "PO-0001"
    result = process_invoice(VALID, db_path=tmp_path / "audit.sqlite3", client=FakeClient(json.dumps(fields)))
    assert result.route == "needs_review"
    assert set(result.reasons) == {"invoice_number_is_po", "invoice_number_format", "invoice_number_not_found"}


def test_vendor_pattern_configuration(tmp_path: Path, monkeypatch):
    config = tmp_path / "ids.toml"
    config.write_text("patterns = ['INV-\\d{4}']\n[vendors]\nDemo = ['A/\\d+', 'B-\\d{2}']\nOther = []\n")
    monkeypatch.setenv("INVOICE_NUMBER_CONFIG", str(config))
    assert identity.format_failure("B-12", "Demo") is None
    assert identity.format_failure("A/123", "Demo") is None
    assert identity.format_failure("B-123", "Demo") == "invoice_number_format"
    assert identity.format_failure("B-12", "Unknown") == "invoice_number_format"
    assert identity.format_failure("B-123", "Other") is None
    config.write_text("patterns = ['(']")
    assert identity.format_failure("INV-0001", "Demo") == "invoice_number_config_invalid"


CASES = json.loads((Path(__file__).parent / "regression_cases" / "scan_failures.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_historical_scan_gate_and_audit_evidence(case, tmp_path, monkeypatch):
    pdf, = (VALID.parents[1] / "scans" / case["level"]).glob(f"invoice-{case['id']}-*.pdf")
    fields = json.loads(fixture_reply(pdf)[0])
    field = case["field"]
    assert fields[field] == case["printed"]
    fields[field] = case["extracted"]
    lines = case["ocr"]
    if field == "total":
        # The adjacent columns are separate in OCR reading order. The existing
        # amount-grounding tests also exercise their recorded word geometry.
        lines = [f"Invoice number: {fields['invoice_number']}",
                 *(f"{key} {value}" for key, value in zip(lines[:3], lines[3:], strict=True))]
    else:
        lines = [*lines, *(f"{key}: {fields[key]}" for key in ("subtotal", "tax", "total"))]

    monkeypatch.setattr(parse.pytesseract, "run_and_get_multiple_output",
                        lambda *args, **kw: ocr_output(lines, case["extracted"], 65))
    monkeypatch.setattr("invoice_agent.evidence.ocr_version", lambda: "5.5.5")
    db = tmp_path / "audit.sqlite3"
    result = process_invoice(pdf, db_path=db, client=FakeClient(json.dumps(fields)))
    assert result.route == "needs_review"
    assert case["gate"] in result.reasons
    row, = audit_rows(db)
    evidence = json.loads(row["evidence_json"])
    assert evidence["ocr_engine_version"] == "5.5.5"
    assert set(evidence["fields"]) == {"total", "tax", "currency", "po_number", "invoice_number"}
    assert case["gate"] in evidence["fields"][field]["gate_reasons"]
    words = evidence["fields"][field]["tokens"]
    assert all(len(word["bbox"]) == 4 and word["confidence"] is not None and word["dpi"] == 300 for word in words)
    if case["id"] == "002":
        assert "invoice_number_not_found" in evidence["fields"][field]["gate_reasons"]
    else:
        assert words
