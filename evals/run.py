"""Evaluate a local Ollama model on synthetic invoice PDFs."""

import argparse
import csv
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from itertools import product
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory

from evals.severity import field_mismatches, summarize
from evals.review_summary import outcome_text, regression_outcomes, review_reason_counts
from evals.set_comparison import DATASETS, HELDOUT_SETS, comparison_table
from invoice_agent.audit import audit_transaction
from invoice_agent.extract import Invoice, InvoiceLLMClient, configured_invoice_model
from invoice_agent.match import DEFAULT_PO_CSV, load_purchase_orders
from invoice_agent.pipeline import process_invoice

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "data" / "invoices"
RESULTS = ROOT / "evals" / "results"
SCORING_VERSION = 3
SAMPLE_SEED = 42
LANGUAGES = ("en", "de")
DUPLICATE_FAULT = "duplicate_invoice_number"
REQUIRED_FAULTS = ("wrong_total", "missing_po", "unknown_po", DUPLICATE_FAULT)

type Fixture = tuple[Path, Invoice, str | None]


def load_fixtures(directory: Path) -> list[Fixture]:
    pdfs = {pdf.stem: pdf for pdf in directory.glob("*.pdf")}
    labels = {label.stem: label for label in directory.glob("*.json")}
    if pdfs.keys() != labels.keys():
        unpaired = ", ".join(sorted(pdfs.keys() ^ labels.keys()))
        raise ValueError(f"Unpaired PDF or ground truth in {directory}: {unpaired}")
    if not pdfs:
        raise ValueError(f"No invoice fixtures in {directory}")

    fixtures = []
    for name in sorted(pdfs):
        ground_truth = json.loads(labels[name].read_text(encoding="utf-8"))
        if not isinstance(ground_truth, dict) or "fault_type" not in ground_truth or "date" not in ground_truth:
            raise ValueError(f"Ground truth is missing date or fault_type: {labels[name]}")
        fault = ground_truth.pop("fault_type")
        if fault is not None and (not isinstance(fault, str) or not fault.strip()):
            raise ValueError(f"Invalid fault_type in {labels[name]}")
        ground_truth["invoice_date"] = ground_truth.pop("date")
        fixtures.append((pdfs[name], Invoice.model_validate(ground_truth), fault))
    return fixtures


def fixture_language(pdf: Path) -> str:
    parts = pdf.stem.split("-")
    if len(parts) < 3 or parts[2] not in LANGUAGES:
        raise ValueError(f"Cannot determine fixture language from {pdf.name}")
    return parts[2]


def select_sample(fixtures: list[Fixture], size: int) -> list[Fixture]:
    """Select a reproducible bilingual sample with a usable case for each fault."""
    if size < 6 or size % 2:
        raise ValueError("--sample needs an even size of at least 6 to cover all faults and the duplicate's original")
    if size > len(fixtures):
        raise ValueError(f"--sample {size} exceeds the {len(fixtures)} available invoices")

    shuffled = sorted(fixtures, key=lambda fixture: fixture[0])
    Random(SAMPLE_SEED).shuffle(shuffled)
    languages = {pdf: fixture_language(pdf) for pdf, _, _ in shuffled}
    originals = {
        invoice.invoice_number: pdf for pdf, invoice, fault in shuffled
        if fault is None and invoice.invoice_number is not None
    }
    pairs = {
        pdf: originals[invoice.invoice_number]
        for pdf, invoice, fault in shuffled
        if fault == DUPLICATE_FAULT and invoice.invoice_number in originals
        and originals[invoice.invoice_number] < pdf
    }
    by_fault = {
        fault: [pdf for pdf, _, label in shuffled if label == fault and (fault != DUPLICATE_FAULT or pdf in pairs)]
        for fault in REQUIRED_FAULTS
    }
    for fault, pdfs in by_fault.items():
        if not pdfs:
            raise ValueError(f"--sample cannot cover {fault} with the available fixtures")

    quota = size // 2
    regular = {
        language: [pdf for pdf, _, fault in shuffled if languages[pdf] == language and fault != DUPLICATE_FAULT]
        for language in LANGUAGES
    }
    for required in product(*by_fault.values()):
        selected = set(required)
        selected.update(pairs[pdf] for pdf in required if pdf in pairs)
        remaining = {language: quota - sum(languages[pdf] == language for pdf in selected) for language in LANGUAGES}
        if any(count < 0 for count in remaining.values()):
            continue
        for language in LANGUAGES:
            extra = [pdf for pdf in regular[language] if pdf not in selected][:remaining[language]]
            selected.update(extra)
            remaining[language] -= len(extra)
        for pdf, original in pairs.items():
            language = languages[pdf]
            if remaining[language] and pdf not in selected and original in selected:
                selected.add(pdf)
                remaining[language] -= 1
        if len(selected) == size:
            return sorted((fixture for fixture in shuffled if fixture[0] in selected), key=lambda fixture: fixture[0])

    raise ValueError(f"Cannot select {size} invoices with equal language counts and every fault type")


def fixture_fingerprint(paths: list[Path], po_csv: Path, *, include_pdf: bool = True) -> str:
    digest = hashlib.sha256()
    labels = [pdf.with_suffix(".json") for pdf in paths]
    inputs = [po_csv, *paths, *labels] if include_pdf else [po_csv, *labels]
    for path in inputs:
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def read_progress(db: sqlite3.Connection, model: str) -> dict[Path, sqlite3.Row]:
    db.row_factory = sqlite3.Row
    return {
        Path(row["file"]).resolve(): row
        for row in db.execute("SELECT * FROM invoice_audit WHERE model_name = ? ORDER BY id", (model,))
    }


def resume_database(
    results_dir: Path, model: str, selection: str, paths: list[Path], *, allow_legacy: bool
) -> Path:
    candidates = []
    for path in results_dir.glob("*.sqlite3"):
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "invoice_audit" not in tables:
                continue
            known_selection = "eval_selection" in tables
            if known_selection:
                if db.execute("SELECT model, selection FROM eval_selection").fetchone() != (model, selection):
                    continue
            elif not allow_legacy:
                continue
            if db.execute("SELECT 1 FROM invoice_audit WHERE model_name != ? LIMIT 1", (model,)).fetchone():
                continue
            files = list(read_progress(db, model))
            if (known_selection or files) and files == paths[:len(files)]:
                candidates.append((len(files), path.name, path))
    if not candidates:
        raise ValueError(f"No compatible eval checkpoint for {model} in {results_dir}")
    return max(candidates)[2]


def initialize_run(
    path: Path, model: str, selection: str, paths: list[Path], po_csv: Path, *, resume: bool, allow_legacy: bool
) -> dict[Path, sqlite3.Row]:
    with audit_transaction(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS eval_selection (model TEXT, selection TEXT)")
        saved = db.execute("SELECT model, selection FROM eval_selection").fetchone()
        progress = read_progress(db, model)
        if resume:
            if db.execute("SELECT 1 FROM invoice_audit WHERE model_name != ? LIMIT 1", (model,)).fetchone():
                raise ValueError(f"Audit database contains decisions from a different model: {path}")
            if list(progress) != paths[:len(progress)] or (saved is None and (not allow_legacy or not progress)):
                raise ValueError(f"Audit database has no compatible eval checkpoint: {path}")
        if saved is None:
            db.execute("INSERT INTO eval_selection VALUES (?, ?)", (model, selection))
        elif tuple(saved) != (model, selection):
            raise ValueError(f"Evaluation selection does not match the audit in {path}")
        if not resume:
            load_purchase_orders(db, po_csv)
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS eval_model_file ON invoice_audit (model_name, file)")
        return progress


def run_evaluation(
    *,
    dataset: str = "clean",
    fixtures_dir: Path | None = None,
    results_dir: Path = RESULTS,
    po_csv: Path | None = None,
    client: InvoiceLLMClient | None = None,
    sample: int | None = None,
    limit: int | None = None,
    progress: bool = False,
    db_path: Path | None = None,
    resume: bool = False,
) -> tuple[dict, Path]:
    model = configured_invoice_model()
    if dataset not in DATASETS:
        raise ValueError(f"Unknown evaluation set: {dataset}")
    heldout = ROOT / "data" / "heldout"
    number_config = None
    if dataset in HELDOUT_SETS:
        fixtures_dir = fixtures_dir or heldout / dataset.removeprefix("heldout-")
        po_csv = po_csv or heldout / "purchase_orders.csv"
        number_config = heldout / "invoice_numbers.toml"
    elif fixtures_dir is None:
        fixtures_dir = FIXTURES if dataset == "clean" else ROOT / "data" / "scans" / dataset.removeprefix("scans-")
    po_csv = po_csv or DEFAULT_PO_CSV
    if dataset != "clean":
        results_dir = results_dir / dataset
    fixtures = load_fixtures(fixtures_dir)
    if sample is not None and limit is not None:
        raise ValueError("Use either --sample or --limit")
    if limit is not None and limit < 1:
        raise ValueError("--limit must be positive")
    if sample is not None:
        fixtures = select_sample(fixtures, sample)
    paths = [pdf.resolve() for pdf, _, _ in fixtures]
    selection = ("sample:" if sample is not None else "ordered:") + fixture_fingerprint(paths, po_csv)
    if number_config is not None:
        selection += ":" + hashlib.sha256(number_config.read_bytes()).hexdigest()
    fixtures = fixtures[:limit]
    fingerprint = fixture_fingerprint([pdf for pdf, _, _ in fixtures], po_csv)
    started = datetime.now(UTC)
    timestamp = started.strftime("%Y%m%dT%H%M%S%fZ")
    results_dir.mkdir(parents=True, exist_ok=True)
    result_path = results_dir / f"{timestamp}.json"
    if resume:
        audit_path = db_path if db_path is not None else resume_database(
            results_dir, model, selection, paths, allow_legacy=sample is None
        )
        if not audit_path.is_file():
            raise FileNotFoundError(f"No eval database to resume at {audit_path}")
    else:
        audit_path = db_path if db_path is not None else result_path.with_suffix(".sqlite3")
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            audit_path.touch(exist_ok=False)
        except FileExistsError as exc:
            raise FileExistsError(f"Eval database already exists at {audit_path}. Use --resume to reuse it.") from exc
    try:
        saved = initialize_run(
            audit_path, model, selection, paths, po_csv, resume=resume, allow_legacy=sample is None
        )
    except Exception:
        if not resume:
            audit_path.unlink()
        raise

    if progress and sample is not None:
        print(f"Sampled {sample} PDFs (seed {SAMPLE_SEED}):", flush=True)
        for pdf, _, _ in fixtures:
            print(f"  {pdf.name}", flush=True)

    correct = dict.fromkeys(Invoice.model_fields, 0)
    records = []
    resumed = 0
    for index, (pdf, expected, fault) in enumerate(fixtures, 1):
        pdf = pdf.resolve()
        prefix = f"{index}/{len(fixtures)} {pdf.name}"
        row = saved.get(pdf)
        if row is None:
            if progress:
                print(f"{prefix} starting", flush=True)
            with closing(sqlite3.connect(audit_path)) as db:
                try:
                    process_invoice(pdf, db_path=audit_path, po_csv=po_csv, client=client,
                                    keep_eval_diagnostics=True, number_config=number_config)
                except sqlite3.IntegrityError:
                    if pdf not in read_progress(db, model):
                        raise
                row = read_progress(db, model)[pdf]
        else:
            resumed += 1
            prefix += " resumed"
        elapsed = row["elapsed_seconds"]
        if progress:
            timing = f"{elapsed:.2f}s" if elapsed is not None else "time unavailable"
            print(f"{prefix} {timing} {row['route']}", flush=True)

        invoice = Invoice.model_validate_json(row["extracted_json"], strict=True) if row["extracted_json"] else None
        mismatches = field_mismatches(expected, invoice, json.loads(row["rejected_json"] or "null"))
        for field in correct.keys() - mismatches.keys():
            correct[field] += 1
        records.append({
            "fixture": pdf.stem,
            "fault_type": fault,
            "seconds": elapsed,
            "decision_evidence": json.loads(row["evidence_json"]) if row["evidence_json"] else None,
            "ocr_used": bool(row["ocr_used"]) if row["ocr_used"] is not None else None,
            "route": row["route"],
            "reasons": json.loads(row["failures"]),
            "extraction_succeeded": invoice is not None,
            "mismatches": mismatches,
            "audit_id": row["id"],
        })

    count = len(records)
    timings = [record["seconds"] for record in records if record["seconds"] is not None]
    auto_approved = [record for record in records if record["route"] == "auto_approved"]
    wrong_approvals = [record["fixture"] for record in auto_approved if record["fault_type"] is not None]
    valid_reviews = [r for r in records if r["fault_type"] is None and r["route"] == "needs_review"]
    new_gates = {"ungrounded_amount", "ambiguous_amount", "invoice_number_is_po", "invoice_number_not_found",
                 "invoice_number_format", "invoice_number_config_invalid", "invoice_number_unstable"}
    additional_reviews = [r["fixture"] for r in valid_reviews if r["reasons"] and set(r["reasons"]) <= new_gates]
    report = {
        "review_reason_counts": review_reason_counts(records),
        "regression_outcomes": regression_outcomes(dataset, records),        "correct_sent_to_review": len(valid_reviews),
        "correct_sent_to_review_fixtures": [r["fixture"] for r in valid_reviews],
        "additional_correct_sent_to_review": len(additional_reviews),
        "additional_correct_sent_to_review_fixtures": additional_reviews,
        "timestamp": started.isoformat(),
        "set": dataset,
        "label_fingerprint": fixture_fingerprint([pdf for pdf, _, _ in fixtures], po_csv, include_pdf=False),
        "ocr_used": sum(r["ocr_used"] is True for r in records),
        "ocr_unknown": sum(r["ocr_used"] is None for r in records),
        **summarize(records),
        "model": model,
        "scoring_version": SCORING_VERSION,
        "fixture_fingerprint": fingerprint,
        "sample": {"size": sample, "seed": SAMPLE_SEED} if sample is not None else None,
        "audit_database": (audit_path.name if audit_path.parent.resolve() == results_dir.resolve()
                           else str(audit_path.resolve())),
        "invoices_processed": count,
        "invoices_resumed": resumed,
        "timed_invoices": len(timings),
        "average_seconds_per_invoice": sum(timings) / len(timings) if timings else None,
        "auto_approved": len(auto_approved),
        "auto_approval_rate": len(auto_approved) / count,
        "faulty_invoices": sum(record["fault_type"] is not None for record in records),
        "faulty_wrongly_auto_approved": len(wrong_approvals),
        "wrongly_auto_approved_fixtures": wrong_approvals,
        "extraction_failures": sum(not record["extraction_succeeded"] for record in records),
        "field_accuracy": {
            field: {"correct": hits, "total": count, "accuracy": hits / count}
            for field, hits in correct.items()
        },
        "invoices": records,
    }
    with TemporaryDirectory(dir=results_dir) as directory:
        temporary_path = Path(directory) / result_path.name
        temporary_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary_path.replace(result_path)
    return report, result_path


def print_report(report: dict) -> None:
    wrong = report["faulty_wrongly_auto_approved"]
    print(f"FAULTY INVOICES WRONGLY AUTO-APPROVED: {wrong} / {report['faulty_invoices']} (target: 0)")
    print(f"SILENT CRITICAL ERRORS: {report['silent_critical_errors']} / {report['auto_approved']} auto-approved")
    print(f"CORRECT INVOICES SENT TO REVIEW: {report['correct_sent_to_review']} / "
          f"{report['invoices_processed'] - report['faulty_invoices']}")
    print(f"ADDITIONAL CORRECT REVIEWS FROM GROUNDING AND IDENTITY GATES: "
          f"{report['additional_correct_sent_to_review']}")
    if report["silent_critical_fixtures"]:
        print("Silent critical fixtures: " + ", ".join(report["silent_critical_fixtures"]))
    if wrong:
        print("Wrongly auto-approved: " + ", ".join(report["wrongly_auto_approved_fixtures"]))
    print(f"\nSet: {report['set']}  Model: {report['model']}")
    print(f"OCR used: {report['ocr_used']} invoices ({report['ocr_unknown']} unknown)")
    print(f"{'Metric':<30} {'Result':>12}")
    print(f"{'Invoices processed':<30} {report['invoices_processed']:>12}")
    print(f"{'Invoices resumed':<30} {report['invoices_resumed']:>12}")
    print(f"{'Extraction failures':<30} {report['extraction_failures']:>12}")
    average = report["average_seconds_per_invoice"]
    timing = f"{average:.2f}" if average is not None else "n/a"
    print(f"{'Average seconds per invoice':<30} {timing:>12} ({report['timed_invoices']} timed)")
    print(f"{'Auto-approval rate':<30} {report['auto_approval_rate']:>12.1%}")
    print(f"\n{'Field':<21} {'Correct':>7} {'Total':>6} {'Accuracy':>9}")
    for field, score in report["field_accuracy"].items():
        print(f"{field:<21} {score['correct']:>7} {score['total']:>6} {score['accuracy']:>9.1%}")

    print("\nReview reasons (faulty / correct)")
    counts = report["review_reason_counts"]
    if counts is not None:
        for reason in sorted(counts["faulty"].keys() | counts["correct"].keys()):
            print(f"  {reason}: {counts['faulty'].get(reason, 0)} / {counts['correct'].get(reason, 0)}")
    if report["regression_outcomes"]:
        print("\nRegression cases")
        for fixture, outcome in report["regression_outcomes"].items():
            print(f"  {fixture}: {outcome_text(outcome)}")

    failures = sorted(
        (record for record in report["invoices"] if record["mismatches"]),
        key=lambda record: (-len(record["mismatches"]), record["fixture"]),
    )
    if failures:
        print("\nUp to five worst extraction failures (by number of incorrect fields)")
        for record in failures[:5]:
            print(f"  {record['fixture']}: {', '.join(record['mismatches'])}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=configured_invoice_model(), help="Local Ollama model tag")
    parser.add_argument("--set", dest="dataset", choices=DATASETS, default="clean")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--sample", type=int, metavar="N", help="Sample an even number of PDFs (at least 6), covering both languages and all faults")
    selection.add_argument("--limit", type=int, metavar="N", help="Evaluate the first N PDFs in filename order")
    parser.add_argument("--db", type=Path, metavar="PATH", help="Use a custom SQLite audit database path")
    parser.add_argument("--resume", action="store_true", help="Reuse an existing compatible eval audit database")
    args = parser.parse_args()
    if not args.model.strip():
        parser.error("--model must not be empty")
    os.environ["INVOICE_MODEL"] = args.model.strip()
    try:
        report, path = run_evaluation(
            dataset=args.dataset, sample=args.sample, limit=args.limit, progress=True, db_path=args.db, resume=args.resume
        )
    except (OSError, ValueError, csv.Error, sqlite3.Error) as exc:
        parser.exit(1, f"Evaluation failed: {exc}\n")
    print_report(report)
    root = path.parent if args.dataset == "clean" else path.parent.parent
    table = comparison_table(report, root)
    table_path = path.with_suffix(".md")
    table_path.write_text(table + "\n", encoding="utf-8")
    print(f"\n{table}\n\nComparison: {table_path}")
    print(f"\nResults: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
