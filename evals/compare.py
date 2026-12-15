"""Print a side-by-side comparison of two invoice evaluation reports."""

import argparse
import json
from pathlib import Path


def print_comparison(first: dict, second: dict) -> None:
    differences = []
    if first["fixture_fingerprint"] != second["fixture_fingerprint"]:
        differences.append("fixture set or purchase orders")
    if first["scoring_version"] != second["scoring_version"]:
        differences.append("scoring rules")
    if differences:
        print(f"Different {' and '.join(differences)}. Deltas omitted.")

    columns = (f"First: {first['model']}", f"Second: {second['model']}")
    width = max(17, *(len(column) for column in columns))
    label_width = 40

    def row(label: str, left: str, right: str, delta: str = "—") -> None:
        print(f"{label:<{label_width}} {left:>{width}} {right:>{width}} {delta:>12}")

    row("Metric", *columns, "Delta")
    first_wrong = first["faulty_wrongly_auto_approved"]
    second_wrong = second["faulty_wrongly_auto_approved"]
    row(
        "FAULTY INVOICES WRONGLY AUTO-APPROVED",
        f"{first_wrong} / {first['faulty_invoices']}",
        f"{second_wrong} / {second['faulty_invoices']}",
        f"{second_wrong - first_wrong:+d}" if not differences else "—",
    )
    if "silent_critical_errors" in first or "silent_critical_errors" in second:
        row("SILENT CRITICAL ERRORS", str(first.get("silent_critical_errors", "n/a")),
            str(second.get("silent_critical_errors", "n/a")))
    print("Target: zero faulty auto-approvals")
    for name, label in (
        ("invoices_processed", "Invoices processed"),
        ("extraction_failures", "Extraction failures"),
        ("average_seconds_per_invoice", "Average seconds per invoice"),
        ("auto_approval_rate", "Auto-approval rate"),
    ):
        left, right = first[name], second[name]
        if name == "auto_approval_rate":
            values = (f"{left:.1%}", f"{right:.1%}", f"{(right - left) * 100:+.1f} pp")
        elif name == "average_seconds_per_invoice":
            first_timed = first.get("timed_invoices", first["invoices_processed"])
            second_timed = second.get("timed_invoices", second["invoices_processed"])
            complete = first_timed == first["invoices_processed"] and second_timed == second["invoices_processed"]
            values = (
                f"{left:.2f} ({first_timed} timed)" if left is not None else "n/a",
                f"{right:.2f} ({second_timed} timed)" if right is not None else "n/a",
                f"{right - left:+.2f} s" if complete and left is not None and right is not None else "—",
            )
        else:
            values = (str(left), str(right), f"{right - left:+d}")
        row(label, values[0], values[1], values[2] if not differences else "—")

    print()
    row("Field accuracy", *columns, "Delta")
    first_fields, second_fields = first["field_accuracy"], second["field_accuracy"]
    for field in dict.fromkeys([*first_fields, *second_fields]):
        left, right = first_fields.get(field), second_fields.get(field)
        values = [f"{score['accuracy']:.1%} ({score['correct']}/{score['total']})" if score else "—"
                  for score in (left, right)]
        delta = f"{(right['accuracy'] - left['accuracy']) * 100:+.1f} pp" if left and right and not differences else "—"
        row(field, *values, delta)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    args = parser.parse_args()
    try:
        first = json.loads(args.first.read_text(encoding="utf-8"))
        second = json.loads(args.second.read_text(encoding="utf-8"))
        print_comparison(first, second)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, f"Could not compare reports: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
