import json
from decimal import Decimal

import pytest

from invoice_agent import parse
from invoice_agent.extract import Invoice
from invoice_agent.parse import ParsedPDF, Word
from invoice_agent.pipeline import process_invoice
from invoice_agent.validate import grounding_failures
from test_pipeline import FakeClient, VALID, fixture_reply


# Text order and bounding boxes reproduced with eng+deu at 300 DPI. The
# bottom-of-page labels and values are in different OCR blocks on both scans.
@pytest.mark.parametrize(("level", "stem", "terms", "boxes", "replacement"), [
    ("medium", "invoice-051-en-layout-3",
     ["Subtotal", "Tax", "Total", "5,890.59", "441.79", "6,342.38"],
     [(1444,1440,164,38), (1444,1524,74,36), (1444,1607,107,37),
      (1989,1432,175,41), (2027,1514,138,35), (1991,1598,176,43)], "6332.38"),
    ("light", "invoice-052-de-layout-4",
     ["Zwischensumme", "MwSt.", "Gesamtbetrag", "3.454,59", "656,37", "4.120,96"],
     [(1450,1364,341,36), (1451,1448,120,35), (1450,1529,302,46),
      (1996,1367,174,40), (2033,1452,137,38), (1994,1534,176,41)], "4110.96"),
])
def test_split_ocr_blocks_do_not_authorize_a_recalculated_total(
    tmp_path, monkeypatch, level, stem, terms, boxes, replacement,
):
    text = "\n".join(terms[:3]) + "\n\nAmount\n" + "\n".join(f"{t} USD" for t in terms[3:])
    tsv = "level\tleft\ttop\twidth\theight\ttext\n" + "\n".join(
        f"5\t{x}\t{y}\t{w}\t{h}\t{term}" for term, (x,y,w,h) in zip(terms, boxes, strict=True)
    )
    number = "INV-" + stem.split("-")[1].zfill(4)
    text = "Invoice number: " + number + "\n" + text
    tsv += f"\n5\t10\t20\t35\t10\tInvoice\n5\t47\t20\t40\t10\tnumber:\n5\t90\t20\t60\t10\t{number}"
    monkeypatch.setattr(parse.pytesseract, "run_and_get_multiple_output", lambda *a, **kw: [text, tsv])
    pdf = VALID.parents[1] / "scans" / level / f"{stem}.pdf"
    fields = json.loads(fixture_reply(pdf)[0])
    source = parse.read_pdf(pdf)
    assert source.used_ocr and grounding_failures(Invoice.model_validate(fields), source) == []
    fields["total"] = replacement
    result = process_invoice(pdf, db_path=tmp_path / "audit.sqlite3", client=FakeClient(json.dumps(fields)))
    assert result.route == "needs_review" and result.reasons == ("ungrounded_amount",)

    # Even if the invented sum appears in a different block, the printed total
    # row is authoritative. Presence-only matching would allow this extraction.
    decoy = ParsedPDF(text + "\nPrevious balance: " + replacement, True, source.page_words)
    assert grounding_failures(Invoice.model_validate(fields), decoy) == ["ungrounded_amount"]


@pytest.mark.parametrize("label,field", [("Summe", "total"), ("Subtotal", "subtotal"), ("MwSt.", "tax")])
def test_ambiguous_amount_rows_and_missing_fields(label, field):
    invoice = Invoice.model_validate_json(fixture_reply(VALID)[0]).model_copy(
        update={"total": None, "subtotal": None, "tax": None} | {field: Decimal("1234.56")}
    )
    words = [Word(label, 5, 20, 45, 30), Word("1\u202f234,56", 70, 20, 120, 30)]
    source = ParsedPDF(f"{label} 1\u202f234,56  USD\nReference: 2.000,00", False, [words])
    assert grounding_failures(invoice, source) == []
    words.append(Word("2.000,00", 140, 20, 180, 30))
    assert grounding_failures(invoice, source) == ["ambiguous_amount"]
    words[:] = [words[0]]  # Neither amount is associated with the labelled row.
    assert grounding_failures(invoice, source) == ["ambiguous_amount"]


def test_unlabelled_digital_amounts_require_whole_values():
    fields = {"subtotal": Decimal("1234.56"), "tax": Decimal("10.23"), "total": Decimal("1244.79")}
    invoice = Invoice.model_validate_json(fixture_reply(VALID)[0]).model_copy(update=fields)
    text = "USD 1 234 . 56\n10,23 USD\nEUR 1.244,79"
    assert grounding_failures(invoice, ParsedPDF(text, False, [])) == []
    for field, amount in fields.items():
        changed = invoice.model_copy(update={field: amount - 1000})
        assert grounding_failures(changed, ParsedPDF(text, False, [])) == ["ungrounded_amount"]
