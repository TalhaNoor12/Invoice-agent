from invoice_agent.ui_formatting import (
    check_rows,
    format_date,
    format_money,
    format_quantity,
    format_reason,
    format_timestamp,
    ollama_unavailable,
)


def test_format_amounts_and_quantities() -> None:
    assert format_money("12345.67", "EUR") == "€12,345.67"
    assert format_money("-1234.50", "USD") == "−$1,234.50"
    assert format_money("0", "USD") == "$0.00"
    assert format_money(None, "EUR") == "—"
    assert format_quantity("1200.250") == "1,200.25"
    assert format_quantity("3.000") == "3"


def test_format_dates() -> None:
    assert format_date("2026-12-12") == "2026-12-12"
    assert format_date(None) == "—"
    assert format_timestamp("2026-12-12T10:30:00+05:00") == "12 Dec 2026, 05:30:00 UTC"
    assert format_timestamp(None) == "—"


def test_checklist_distinguishes_failed_checks_from_skipped_checks() -> None:
    invoice = {"subtotal": "10", "tax": "1", "total": "11", "invoice_date": "2026-12-12",
               "currency": "EUR", "invoice_number": "INV-1", "line_items": [{"amount": "10"}]}
    checks = {"validation_failures": ["missing_required_field:po_number"],
              "po_match": {"matched": False, "reasons": ["missing_po_number"]}}
    rows = dict(check_rows(invoice, checks))
    assert rows["Line items sum to subtotal"] == "Pass"
    assert rows["Required fields"] == "Fail"
    assert rows["Purchase order exists"] == "Fail"
    assert rows["Total within PO amount"] == "Not checked"
    assert set(dict(check_rows({}, {})).values()) == {"Not checked"}


def test_ollama_connection_hint_does_not_mask_other_extraction_errors() -> None:
    assert ollama_unavailable(["extraction_failed: Ollama request failed: Failed to connect to Ollama."])
    assert not ollama_unavailable(["extraction_failed: Ollama request timed out"])


def test_same_missing_po_reason_uses_one_friendly_label() -> None:
    assert format_reason("missing_required_field:po_number") == format_reason("missing_po_number") == "Missing PO number"
