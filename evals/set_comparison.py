"""Compare completed reports for the same model, labels and scoring rules."""

import json
from pathlib import Path

from evals.review_summary import REASON_TYPES, REGRESSION_SCANS, outcome_text, regression_outcomes, review_reason_counts
from evals.severity import ERROR_TYPES

STANDARD_SETS = ("clean", "scans-light", "scans-medium", "scans-heavy")
HELDOUT_SETS = ("heldout-clean", "heldout-light", "heldout-medium", "heldout-heavy")
DATASETS = (*STANDARD_SETS, *HELDOUT_SETS)


def saved_reports(root: Path, dataset: str) -> list[dict]:
    folder = root if dataset == "clean" else root / dataset
    reports = []
    for path in sorted(folder.glob("*Z.json"), reverse=True):
        report = json.loads(path.read_bytes())
        if report.get("set", "clean") == dataset:
            reports.append(report)
    return reports


def comparison_table(current: dict, root: Path) -> str:
    reports = {current["set"]: current}
    for family in (STANDARD_SETS, HELDOUT_SETS):
        candidates = {
            dataset: [r for r in saved_reports(root, dataset) if
                      r["model"] == current["model"] and r["scoring_version"] == current["scoring_version"]]
            for dataset in family if dataset not in reports
        }
        if current["set"] in family:
            anchor = current
        else:
            anchor = max((r for choices in candidates.values() for r in choices),
                         key=lambda r: r["timestamp"], default=None)
        if anchor is None:
            continue
        for dataset, choices in candidates.items():
            match = next((r for r in choices if
                          r.get("label_fingerprint", r["fixture_fingerprint"]) ==
                          anchor.get("label_fingerprint", anchor["fixture_fingerprint"])), None)
            if match is not None:
                reports[dataset] = match

    def cells(report: dict) -> dict:
        family = HELDOUT_SETS if report["set"] in HELDOUT_SETS else STANDARD_SETS
        baseline = reports.get(family[0])
        values = {
            "Faulty invoices wrongly auto-approved": f"{report['faulty_wrongly_auto_approved']}/{report['faulty_invoices']}",
            "SILENT CRITICAL ERRORS": f"{report['silent_critical_errors']}/{report['auto_approved']}" if "silent_critical_errors" in report else "—",
            "Correct invoices sent to review": report.get("correct_sent_to_review", "—"),
            "Additional correct reviews from new gates": report.get("additional_correct_sent_to_review", "—"),
            "Additional correct reviews vs. clean": (
                f"{report['correct_sent_to_review'] - baseline['correct_sent_to_review']:+d}"
                if baseline and "correct_sent_to_review" in baseline and "correct_sent_to_review" in report else "—"
            ),
            "Report timestamp": report["timestamp"],
            "Invoices": report["invoices_processed"],
            "Invoices using OCR": report.get("ocr_used", "—"),
            "OCR status unknown": report.get("ocr_unknown", "—"),
            "Auto-approval rate": f"{report['auto_approval_rate']:.1%}",
            "Extraction failures": report["extraction_failures"],
        }
        for tier, count in report.get("errors_per_tier", {}).items():
            values[f"{tier.capitalize()} field errors"] = count
        for field, accuracy in report["field_accuracy"].items():
            values[f"{field} accuracy"] = f"{accuracy['correct']}/{accuracy['total']} ({accuracy['accuracy']:.1%})"
            counts = report.get("errors_per_field", {}).get(field)
            if counts is not None:
                values[f"{field} missing / wrong value / format drift"] = " / ".join(str(counts[k]) for k in ERROR_TYPES)
        return values

    columns = {dataset: cells(report) for dataset, report in reports.items()}
    counts = {dataset: review_reason_counts(report.get("invoices")) for dataset, report in reports.items()}
    outcomes = {dataset: regression_outcomes(dataset, report.get("invoices")) for dataset, report in reports.items()}

    def section(title: str) -> list[str]:
        return ["| " + title + " | " + " | ".join(DATASETS) + " |",
                "| --- |" + " --- |" * len(DATASETS)]

    def row(label: str, values: dict) -> str:
        return f"| {label} | " + " | ".join(str(values.get(dataset, "—")) for dataset in DATASETS) + " |"

    lines = section("Metric")
    for label in dict.fromkeys(label for cells_by_set in columns.values() for label in cells_by_set):
        lines.append(row(label, {dataset: values.get(label, "—") for dataset, values in columns.items()}))

    lines += ["", "## Review reasons", "",
              "Counts are faulty / correct. Each invoice counts once per reason type. — means unavailable.", ""]
    lines += section("Reason type")
    observed = {reason for split in counts.values() if split is not None
                for group in split.values() for reason in group}
    for reason in sorted(set(REASON_TYPES) | observed):
        lines.append(row(reason, {
            dataset: f"{split['faulty'].get(reason, 0)} / {split['correct'].get(reason, 0)}"
            for dataset, split in counts.items() if split is not None
        }))

    lines += ["", "## Regression cases", "",
              "Each row identifies the original failing scan set. Cells report the saved route or review reasons.", ""]
    lines += section("Fixture (original failing set)")
    for fixture, original_set in REGRESSION_SCANS.items():
        lines.append(row(f"{fixture} ({original_set})", {
            dataset: outcome_text(results.get(fixture)) for dataset, results in outcomes.items()
        }))
    return "\n".join(lines)
