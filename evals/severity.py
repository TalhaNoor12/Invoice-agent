"""Score recorded fields against paired labels without changing invoice routing."""

import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import TypeAdapter, ValidationError

from invoice_agent.extract import Invoice

FIELD_TIERS = {
    "critical": ("total", "tax", "currency", "po_number", "invoice_number"),
    "important": ("vendor", "subtotal", "line_items"),
    "minor": ("invoice_date",),
}
ERROR_TYPES = ("missing", "wrong_value", "format_drift")
AMOUNTS = {"total", "tax", "subtotal", "quantity", "unit_price", "amount"}
FIELD_ADAPTERS = {key: TypeAdapter(field.annotation) for key, field in Invoice.model_fields.items()}


def error_type(field: str, expected: Any, actual: Any) -> str:
    if actual is None or (isinstance(actual, str) and not actual.strip()):
        return "missing"
    if field == "line_items" and isinstance(expected, list) and isinstance(actual, list):
        if len(actual) < len(expected):
            return "missing"
        if len(actual) == len(expected) and all(isinstance(item, dict) for item in actual):
            kinds = {error_type(key, value, item.get(key))
                     for label, item in zip(expected, actual) for key, value in label.items()
                     if value != item.get(key)}
            if "missing" in kinds:
                return "missing"
            if kinds == {"format_drift"}:
                return "format_drift"
    if isinstance(actual, str) and isinstance(expected, str):
        if " ".join(actual.casefold().split()) == " ".join(expected.casefold().split()):
            return "format_drift"
        if field in AMOUNTS:
            for pattern, group, decimal in (
                (r"[+-]?(?:\d+|\d{1,3}(?:\.\d{3})+),\d+", ".", ","),
                (r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", ",", "."),
            ):
                if re.fullmatch(pattern, actual.strip()):
                    normalized = actual.strip().replace(group, "").replace(decimal, ".")
                    if Decimal(normalized) == Decimal(expected):
                        return "format_drift"
        if field == "invoice_date":
            for pattern in ("%d.%m.%Y", "%m/%d/%Y", "%d/%m/%Y"):
                try:
                    if datetime.strptime(actual, pattern).date().isoformat() == expected:
                        return "format_drift"
                except ValueError:
                    continue
    return "wrong_value"


def field_mismatches(expected: Invoice, actual: Invoice | None, rejected: dict | None = None) -> dict:
    labels = expected.model_dump(mode="json")
    evidence = actual.model_dump(mode="json") if actual else rejected or {}
    mismatches = {}
    for field, label in labels.items():
        value = evidence.get(field)
        if actual is not None and getattr(actual, field) == getattr(expected, field):
            continue
        if actual is None and field in evidence:
            try:
                typed = FIELD_ADAPTERS[field].validate_json(json.dumps(value), strict=True)
                if typed == getattr(expected, field):
                    continue
            except ValidationError:
                pass
        mismatches[field] = {"expected": label, "extracted": value, "type": error_type(field, label, value)}
    return mismatches


def summarize(records: list[dict]) -> dict:
    fields = {field: dict.fromkeys(ERROR_TYPES, 0) for field in Invoice.model_fields}
    tiers = dict.fromkeys(FIELD_TIERS, 0)
    silent = []
    for record in records:
        errors = record["mismatches"]
        for field, mismatch in errors.items():
            fields[field][mismatch["type"]] += 1
        for tier, names in FIELD_TIERS.items():
            tiers[tier] += len(errors.keys() & names)
        if record["route"] == "auto_approved" and errors.keys() & FIELD_TIERS["critical"]:
            silent.append(record["fixture"])
    return {
        "errors_per_field": fields,
        "errors_per_tier": tiers,
        "field_tiers": {tier: list(names) for tier, names in FIELD_TIERS.items()},
        "silent_critical_errors": len(silent),
        "silent_critical_fixtures": silent,
    }
