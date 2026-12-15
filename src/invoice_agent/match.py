"""Load purchase orders into SQLite and match them to extracted invoices."""

import csv
import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .extract import Invoice

DEFAULT_PO_CSV = Path(__file__).resolve().parents[2] / "data" / "purchase_orders.csv"
PO_COLUMNS = ("po_number", "vendor", "currency", "subtotal", "tax", "total")


@dataclass(frozen=True)
class MatchResult:
    matched: bool
    reasons: tuple[str, ...] = ()


def _decimal_text(value: str, column: str, line: int) -> str:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid {column} on purchase-order CSV line {line}") from exc
    if not amount.is_finite():
        raise ValueError(f"Invalid {column} on purchase-order CSV line {line}")
    return str(amount)


def _read_orders(csv_path: str | Path) -> list[tuple[str, ...]]:
    orders = []
    with open(csv_path, encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, strict=True)
        headers = reader.fieldnames or []
        if sorted(headers) != sorted(PO_COLUMNS):
            raise ValueError(f"Purchase-order CSV must have these columns: {', '.join(PO_COLUMNS)}")

        for row in reader:
            values = tuple((row[column] or "").strip() for column in PO_COLUMNS)
            if None in row or not all(values):
                raise ValueError(f"Missing or extra fields on purchase-order CSV line {reader.line_num}")
            amounts = tuple(
                _decimal_text(value, column, reader.line_num)
                for column, value in zip(PO_COLUMNS[3:], values[3:], strict=True)
            )
            orders.append(values[:3] + amounts)
    return orders


def load_purchase_orders(
    connection: sqlite3.Connection, csv_path: str | Path = DEFAULT_PO_CSV
) -> None:
    """Replace the purchase-order table contents with a complete CSV snapshot."""
    orders = _read_orders(csv_path)
    connection.execute("SAVEPOINT load_purchase_orders")
    try:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS purchase_orders (
                po_number TEXT PRIMARY KEY NOT NULL,
                vendor TEXT NOT NULL,
                currency TEXT NOT NULL,
                subtotal TEXT NOT NULL,
                tax TEXT NOT NULL,
                total TEXT NOT NULL
            )
        """)
        connection.execute("DELETE FROM purchase_orders")
        connection.executemany(
            "INSERT INTO purchase_orders (po_number, vendor, currency, subtotal, tax, total) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            orders,
        )
        connection.execute("RELEASE SAVEPOINT load_purchase_orders")
    except BaseException:
        connection.execute("ROLLBACK TO SAVEPOINT load_purchase_orders")
        connection.execute("RELEASE SAVEPOINT load_purchase_orders")
        raise


def contains_purchase_order_value(connection: sqlite3.Connection, value: str) -> bool:
    """Check the imported PO snapshot, independently of the invoice's linked PO."""
    return connection.execute(
        "SELECT 1 FROM purchase_orders WHERE ? IN (po_number, vendor, currency, subtotal, tax, total) LIMIT 1",
        (value,),
    ).fetchone() is not None


def get_purchase_order(connection: sqlite3.Connection, po_number: str) -> dict[str, str] | None:
    row = connection.execute(
        "SELECT po_number, vendor, currency, subtotal, tax, total FROM purchase_orders WHERE po_number = ?",
        (po_number,),
    ).fetchone()
    return dict(zip(PO_COLUMNS, row, strict=True)) if row is not None else None


def match_purchase_order(invoice: Invoice, connection: sqlite3.Connection) -> MatchResult:
    """Return whether the invoice matches its PO and any reasons it failed."""
    po_number = (invoice.po_number or "").strip()
    if not po_number:
        return MatchResult(False, ("missing_po_number",))

    order = get_purchase_order(connection, po_number)
    if order is None:
        return MatchResult(False, ("unknown_po",))

    po_vendor, po_currency, po_total = order["vendor"], order["currency"], order["total"]
    reasons = []
    vendor = (invoice.vendor or "").strip()
    if not vendor:
        reasons.append("missing_vendor")
    elif vendor != po_vendor:
        reasons.append("vendor_mismatch")

    currency = (invoice.currency or "").strip()
    if not currency:
        reasons.append("missing_currency")
    elif currency != po_currency:
        reasons.append("currency_mismatch")

    if invoice.total is None:
        reasons.append("missing_total")
    elif currency == po_currency and invoice.total > Decimal(po_total):
        reasons.append("total_exceeds_po")

    return MatchResult(not reasons, tuple(reasons))
