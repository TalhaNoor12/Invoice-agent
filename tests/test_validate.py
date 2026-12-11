import csv
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_agent.extract import Invoice
from invoice_agent.validate import validate_invoice

DATA = Path(__file__).resolve().parents[1] / "data"
TODAY = date(2026, 1, 1)


def read_invoice(path: Path) -> tuple[Invoice, str | None]:
    fields = json.loads(path.read_text(encoding="utf-8"))
    fault = fields.pop("fault_type")
    fields["invoice_date"] = fields.pop("date")
    return Invoice.model_validate(fields), fault


@pytest.fixture
def invoice() -> Invoice:
    return read_invoice(DATA / "invoices" / "invoice-001-en-layout-1.json")[0]


@pytest.mark.parametrize(
    ("difference", "expected"),
    [
        ("-0.02", ["line_items_subtotal_mismatch"]),
        ("-0.01", []),
        ("0.00", []),
        ("0.01", []),
        ("0.02", ["line_items_subtotal_mismatch"]),
    ],
)
def test_subtotal_tolerance(invoice: Invoice, difference: str, expected: list[str]) -> None:
    assert invoice.subtotal is not None and invoice.tax is not None
    subtotal = invoice.subtotal + Decimal(difference)
    updated = invoice.model_copy(update={"subtotal": subtotal, "total": subtotal + invoice.tax})

    assert validate_invoice(updated, set(), today=TODAY) == expected


def test_total_must_match_exactly(invoice: Invoice) -> None:
    assert invoice.total is not None
    updated = invoice.model_copy(update={"total": invoice.total + Decimal("0.01")})

    assert validate_invoice(updated, set(), today=TODAY) == ["total_mismatch"]


@pytest.mark.parametrize(
    ("invoice_date", "expected"),
    [
        (TODAY, []),
        (TODAY + timedelta(days=1), ["future_invoice_date"]),
        ("2025-02-30", ["invalid_invoice_date"]),
    ],
)
def test_invoice_date(invoice: Invoice, invoice_date: date | str, expected: list[str]) -> None:
    # model_copy can introduce a value that would normally be rejected by extraction.
    updated = invoice.model_copy(update={"invoice_date": invoice_date})

    assert validate_invoice(updated, set(), today=TODAY) == expected


@pytest.mark.parametrize(
    "field",
    ["vendor", "invoice_number", "invoice_date", "currency", "line_items", "subtotal", "tax", "total", "po_number"],
)
def test_required_field(invoice: Invoice, field: str) -> None:
    updated = invoice.model_copy(update={field: None})

    assert validate_invoice(updated, set(), today=TODAY) == [f"missing_required_field:{field}"]


def test_empty_lines_and_blank_fields(invoice: Invoice) -> None:
    updated = invoice.model_copy(update={"vendor": "  ", "currency": "", "line_items": []})

    assert validate_invoice(updated, set(), today=TODAY) == [
        "missing_required_field:vendor",
        "missing_required_field:currency",
        "missing_required_field:line_items",
    ]


def test_missing_item_amount(invoice: Invoice) -> None:
    assert invoice.line_items is not None
    first, *remaining = invoice.line_items
    updated = invoice.model_copy(update={"line_items": [first.model_copy(update={"amount": None}), *remaining]})

    assert validate_invoice(updated, set(), today=TODAY) == ["missing_required_field:line_items[0].amount"]


def test_independent_failures_are_collected_without_changing_history(invoice: Invoice) -> None:
    assert invoice.invoice_number is not None
    seen = {invoice.invoice_number, "INV-OTHER"}
    updated = invoice.model_copy(update={"po_number": None, "total": Decimal("0"), "currency": "GBP"})

    assert validate_invoice(updated, seen, today=TODAY) == [
        "missing_required_field:po_number",
        "total_mismatch",
        "unsupported_currency",
        "duplicate_invoice_number",
    ]
    assert seen == {invoice.invoice_number, "INV-OTHER"}


def test_generated_invoices_cover_all_fault_types() -> None:
    expected = {
        None: [],
        "wrong_total": ["total_mismatch"],
        "missing_po": ["missing_required_field:po_number"],
        "unknown_po": [],
        "duplicate_invoice_number": ["duplicate_invoice_number"],
    }
    with (DATA / "purchase_orders.csv").open(encoding="utf-8", newline="") as file:
        po_numbers = {row["po_number"] for row in csv.DictReader(file)}

    seen_numbers: set[str] = set()
    tested_faults: set[str | None] = set()
    for path in sorted((DATA / "invoices").glob("*.json")):
        invoice, fault = read_invoice(path)
        assert validate_invoice(invoice, seen_numbers, today=TODAY) == expected[fault], path.name
        tested_faults.add(fault)
        if fault is None:
            assert invoice.invoice_number is not None
            seen_numbers.add(invoice.invoice_number)
        if fault == "unknown_po":
            assert invoice.po_number and invoice.po_number not in po_numbers

    assert len(seen_numbers) == 50
    assert tested_faults == set(expected)
