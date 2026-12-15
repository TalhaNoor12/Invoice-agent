"""Compare completed reports for the same model, labels and scoring rules."""

import json
from pathlib import Path

from evals.severity import ERROR_TYPES

DATASETS = ("clean", "scans-light", "scans-medium", "scans-heavy")


def comparison_table(current: dict, root: Path) -> str:
    reports = {current["set"]: current}
    for dataset in DATASETS:
        if dataset in reports:
            continue
        folder = root if dataset == "clean" else root / dataset
        for path in sorted(folder.glob("*Z.json"), reverse=True):
            candidate = json.loads(path.read_bytes())
            if candidate.get("set") == dataset and all(
                candidate.get(key) == current[key] for key in ("label_fingerprint", "model", "scoring_version")
            ):
                reports[dataset] = candidate
                break

    def cells(report: dict) -> dict:
        values = {
            "Faulty invoices wrongly auto-approved": f"{report['faulty_wrongly_auto_approved']}/{report['faulty_invoices']}",
            "SILENT CRITICAL ERRORS": f"{report['silent_critical_errors']}/{report['auto_approved']}",
            "Invoices": report["invoices_processed"],
            "Invoices using OCR": report["ocr_used"],
            "OCR status unknown": report["ocr_unknown"],
            "Auto-approval rate": f"{report['auto_approval_rate']:.1%}",
            "Extraction failures": report["extraction_failures"],
        }
        for tier, count in report["errors_per_tier"].items():
            values[f"{tier.capitalize()} field errors"] = count
        for field, accuracy in report["field_accuracy"].items():
            values[f"{field} accuracy"] = f"{accuracy['correct']}/{accuracy['total']} ({accuracy['accuracy']:.1%})"
            counts = report["errors_per_field"][field]
            values[f"{field} missing / wrong value / format drift"] = " / ".join(str(counts[k]) for k in ERROR_TYPES)
        return values

    columns = {dataset: cells(report) for dataset, report in reports.items()}
    lines = ["| Metric | " + " | ".join(DATASETS) + " |", "| --- | ---: | ---: | ---: | ---: |"]
    for label in columns[current["set"]]:
        row = [str(columns[dataset][label]) if dataset in columns else "—" for dataset in DATASETS]
        lines.append(f"| {label} | " + " | ".join(row) + " |")
    return "\n".join(lines)
