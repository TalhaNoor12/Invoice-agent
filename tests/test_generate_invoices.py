import csv
import json
import subprocess
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path

GENERATOR = Path(__file__).resolve().parents[1] / "data" / "generate.py"


def test_generate_invoice_fixtures(tmp_path: Path) -> None:
    subprocess.run(
        [sys.executable, str(GENERATOR), "--output-dir", str(tmp_path)],
        check=True,
    )
    invoice_dir = tmp_path / "invoices"
    truth_files = sorted(invoice_dir.glob("*.json"))
    pdf_files = sorted(invoice_dir.glob("*.pdf"))
    assert len(truth_files) == len(pdf_files) == 60
    assert [path.stem for path in truth_files] == [path.stem for path in pdf_files]

    languages = Counter(path.stem.split("-")[2] for path in truth_files)
    layouts = Counter(path.stem.split("-")[-1] for path in truth_files)
    assert languages == {"en": 30, "de": 30}
    assert layouts == {"1": 15, "2": 15, "3": 15, "4": 15}

    invoices = [json.loads(path.read_text(encoding="utf-8")) for path in truth_files]
    assert {invoice["currency"] for invoice in invoices} == {"EUR", "USD"}
    assert all(3 <= len(invoice["line_items"]) <= 8 for invoice in invoices)
    assert Counter(invoice["fault_type"] for invoice in invoices) == {
        None: 50,
        "wrong_total": 3,
        "missing_po": 3,
        "unknown_po": 2,
        "duplicate_invoice_number": 2,
    }

    with (tmp_path / "purchase_orders.csv").open(encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        po_fields = reader.fieldnames
        orders = list(reader)
    assert po_fields is not None
    orders_by_po = {order["po_number"]: order for order in orders}
    assert len(orders) == len(orders_by_po) == 50
    valid = {invoice["invoice_number"]: invoice for invoice in invoices if invoice["fault_type"] is None}
    assert len(valid) == 50

    for invoice in invoices:
        fault = invoice["fault_type"]
        po_number = invoice["po_number"]
        computed_total = Decimal(invoice["subtotal"]) + Decimal(invoice["tax"])
        assert (Decimal(invoice["total"]) != computed_total) == (fault == "wrong_total")
        if fault is None:
            assert orders_by_po[po_number] == {field: invoice[field] for field in po_fields}
        elif fault == "missing_po":
            assert po_number is None
        elif fault == "unknown_po":
            assert po_number and po_number not in orders_by_po
        elif fault == "duplicate_invoice_number":
            original = valid[invoice["invoice_number"]]
            assert invoice == {**original, "fault_type": fault}
        elif fault == "wrong_total":
            assert orders_by_po[po_number]["total"] == str(computed_total)
