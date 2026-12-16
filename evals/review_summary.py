"""Summarize recorded review decisions without replaying extraction."""

from collections import Counter

REASON_TYPES = (
    "total_mismatch", "ungrounded_amount", "ambiguous_amount", "invoice_number_is_po",
    "invoice_number_not_found", "invoice_number_unstable", "low_ocr_confidence", "vendor_mismatch",
)
REGRESSION_SCANS = {
    "invoice-051-en-layout-3": "scans-medium",
    "invoice-052-de-layout-4": "scans-light",
    "invoice-002-de-layout-2": "scans-heavy",
    "invoice-009-en-layout-1": "scans-heavy",
    "invoice-038-en-layout-2": "scans-heavy",
}


def review_reason_counts(records: list[dict] | None) -> dict[str, dict[str, int]] | None:
    if records is None:
        return None
    counts = {group: Counter(dict.fromkeys(REASON_TYPES, 0)) for group in ("faulty", "correct")}
    for record in records:
        if record["route"] != "needs_review":
            continue
        if record.get("reasons") is None or "fault_type" not in record:
            return None
        group = "faulty" if record["fault_type"] is not None else "correct"
        counts[group].update({reason.partition(":")[0] for reason in record["reasons"]})
    return {group: dict(sorted(values.items())) for group, values in counts.items()}


def regression_outcomes(dataset: str, records: list[dict] | None) -> dict[str, dict]:
    if not dataset.startswith("scans-") or records is None:
        return {}
    return {
        record["fixture"]: {"route": record["route"], "reasons": record.get("reasons")}
        for record in records if record["fixture"] in REGRESSION_SCANS
    }


def outcome_text(outcome: dict | None) -> str:
    if outcome is None:
        return "—"
    if outcome["route"] != "needs_review":
        return outcome["route"]
    reasons = outcome["reasons"]
    return ", ".join(reasons) if reasons else "needs_review (no reason recorded)"
