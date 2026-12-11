import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_agent.extract import Invoice
from invoice_agent.match import MatchResult, load_purchase_orders, match_purchase_order

INVOICES = Path(__file__).resolve().parents[1] / "data" / "invoices"
CSV_HEADER = "po_number,vendor,currency,subtotal,tax,total\n"
REPLACEMENT_ROW = "PO-NEW,Demo Vendor,EUR,9.50,0.50,10.00\n"


def read_invoice(path: Path) -> tuple[Invoice, str | None]:
    fields = json.loads(path.read_text(encoding="utf-8"))
    fault = fields.pop("fault_type")
    fields["invoice_date"] = fields.pop("date")
    return Invoice.model_validate(fields), fault


@pytest.fixture
def connection() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as connection:
        load_purchase_orders(connection)
        yield connection


@pytest.fixture
def invoice() -> Invoice:
    return read_invoice(INVOICES / "invoice-001-en-layout-1.json")[0]


def test_matches_generated_invoices(connection: sqlite3.Connection) -> None:
    expected = {
        None: MatchResult(True),
        "wrong_total": MatchResult(False, ("total_exceeds_po",)),
        "missing_po": MatchResult(False, ("missing_po_number",)),
        "unknown_po": MatchResult(False, ("unknown_po",)),
        "duplicate_invoice_number": MatchResult(True),
    }
    paths = sorted(INVOICES.glob("*.json"))
    assert len(paths) == 60
    assert connection.execute("SELECT COUNT(*) FROM purchase_orders").fetchone() == (50,)
    for path in paths:
        invoice, fault = read_invoice(path)
        assert match_purchase_order(invoice, connection) == expected[fault], path.name


@pytest.mark.parametrize(
    ("difference", "expected"),
    [
        ("-0.01", MatchResult(True)),
        ("0.00", MatchResult(True)),
        ("0.01", MatchResult(False, ("total_exceeds_po",))),
    ],
)
def test_po_total_boundary(
    connection: sqlite3.Connection, invoice: Invoice, difference: str, expected: MatchResult
) -> None:
    assert invoice.total is not None
    updated = invoice.model_copy(update={"total": invoice.total + Decimal(difference)})

    assert match_purchase_order(updated, connection) == expected


def test_match_trims_vendor_whitespace(connection: sqlite3.Connection, invoice: Invoice) -> None:
    updated = invoice.model_copy(update={"vendor": f"  {invoice.vendor}  "})

    assert match_purchase_order(updated, connection) == MatchResult(True)


def test_vendor_and_currency_mismatches(connection: sqlite3.Connection, invoice: Invoice) -> None:
    updated = invoice.model_copy(update={"vendor": "Other vendor", "currency": "USD"})

    assert match_purchase_order(updated, connection) == MatchResult(
        False, ("vendor_mismatch", "currency_mismatch")
    )


def test_missing_matching_fields(connection: sqlite3.Connection, invoice: Invoice) -> None:
    updated = invoice.model_copy(update={"vendor": None, "currency": None, "total": None})

    assert match_purchase_order(updated, connection) == MatchResult(
        False, ("missing_vendor", "missing_currency", "missing_total")
    )


def test_reload_replaces_orders_and_keeps_decimal_text(
    connection: sqlite3.Connection, invoice: Invoice, tmp_path: Path
) -> None:
    csv_path = tmp_path / "replacement.csv"
    csv_path.write_text(CSV_HEADER + REPLACEMENT_ROW, encoding="utf-8")

    load_purchase_orders(connection, csv_path)

    assert connection.execute("SELECT po_number, total, typeof(total) FROM purchase_orders").fetchall() == [
        ("PO-NEW", "10.00", "text"),
    ]
    assert match_purchase_order(invoice, connection) == MatchResult(False, ("unknown_po",))


def test_duplicate_csv_rows_roll_back_replacement(
    connection: sqlite3.Connection, invoice: Invoice, tmp_path: Path
) -> None:
    csv_path = tmp_path / "duplicate.csv"
    csv_path.write_text(CSV_HEADER + REPLACEMENT_ROW * 2, encoding="utf-8")
    previous = connection.execute("SELECT * FROM purchase_orders ORDER BY po_number").fetchall()

    with pytest.raises(sqlite3.IntegrityError):
        load_purchase_orders(connection, csv_path)

    assert connection.execute("SELECT * FROM purchase_orders ORDER BY po_number").fetchall() == previous
    assert match_purchase_order(invoice, connection) == MatchResult(True)


def test_invalid_csv_amount_preserves_previous_orders(
    connection: sqlite3.Connection, invoice: Invoice, tmp_path: Path
) -> None:
    csv_path = tmp_path / "invalid.csv"
    csv_path.write_text(CSV_HEADER + "PO-NEW,Demo Vendor,EUR,9.50,0.50,NaN\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid total"):
        load_purchase_orders(connection, csv_path)

    assert match_purchase_order(invoice, connection) == MatchResult(True)
