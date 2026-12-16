import json
import shutil
import sqlite3
import sys
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import ollama
import pytest

from evals import compare, run

FIXTURES = Path(__file__).resolve().parents[1] / "data" / "invoices"
VALID = "invoice-001-en-layout-1"
WRONG_TOTAL = "invoice-051-en-layout-3"
MISSING_PO = "invoice-054-en-layout-2"


class FakeClient:
    def __init__(self, *replies: str) -> None:
        self.replies = iter(replies)
        self.models: list[str] = []

    def chat(self, **request: Any) -> ollama.ChatResponse:
        self.models.append(request["model"])
        message = ollama.Message(role="assistant", content=next(self.replies))
        return ollama.ChatResponse(message=message)


@pytest.fixture
def fixtures(tmp_path: Path) -> Path:
    folder = tmp_path / "invoices"
    folder.mkdir()
    for stem in (MISSING_PO, VALID, WRONG_TOTAL):
        for suffix in (".pdf", ".json"):
            shutil.copyfile(FIXTURES / (stem + suffix), folder / (stem + suffix))
    return folder


def test_eval_scores_and_highlights_false_approval(
    fixtures: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INVOICE_MODEL", "qwen3.5:9b")
    _, valid, _ = run.load_fixtures(fixtures)[0]
    _, wrong, _ = run.load_fixtures(fixtures)[1]
    valid_fields = valid.model_dump(mode="json")
    # Different decimal encodings of the same value should compare equal.
    valid_fields["total"] += "0"
    wrong_fields = wrong.model_dump(mode="json")
    wrong_fields["total"] = str(Decimal(wrong_fields["subtotal"]) + Decimal(wrong_fields["tax"]))
    client = FakeClient(json.dumps(valid_fields), json.dumps(wrong_fields), "invalid", "invalid")

    report, path = run.run_evaluation(fixtures_dir=fixtures, results_dir=tmp_path / "results", client=client)

    assert client.models == ["qwen3.5:9b"] * 4
    assert report["invoices_processed"] == 3
    assert report["extraction_failures"] == 1
    assert report["average_seconds_per_invoice"] > 0
    assert report["auto_approval_rate"] == pytest.approx(1 / 3)
    assert report["faulty_wrongly_auto_approved"] == 0
    assert report["wrongly_auto_approved_fixtures"] == []
    assert report["invoices"][1]["reasons"] == ["ungrounded_amount"]
    assert report["field_accuracy"]["total"] == {"correct": 1, "total": 3, "accuracy": 1 / 3}
    assert report["field_accuracy"]["po_number"] == {"correct": 2, "total": 3, "accuracy": 2 / 3}
    assert report["field_accuracy"]["line_items"]["correct"] == 2
    assert list(report["invoices"][1]["mismatches"]) == ["total"]
    assert len(report["invoices"][2]["mismatches"]) == len(run.Invoice.model_fields)
    assert path.suffix == ".json" and json.loads(path.read_text(encoding="utf-8")) == report
    with closing(sqlite3.connect(path.with_name(report["audit_database"]))) as connection:
        assert connection.execute("SELECT COUNT(*) FROM invoice_audit").fetchone() == (3,)

    run.print_report(report)
    first_line = capsys.readouterr().out.splitlines()[0]
    assert first_line == "FAULTY INVOICES WRONGLY AUTO-APPROVED: 0 / 2 (target: 0)"


def test_model_flag_and_comparison_cli(
    fixtures: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = []
    evaluate = run.run_evaluation

    def fake_run(**options: Any) -> tuple[dict, Path]:
        replies = [invoice.model_dump_json() for _, invoice, _ in run.load_fixtures(fixtures)]
        client = FakeClient(*replies)
        report, path = evaluate(fixtures_dir=fixtures, results_dir=tmp_path, client=client, **options)
        assert client.models == [report["model"]] * len(replies)
        paths.append(path)
        return report, path

    monkeypatch.setenv("INVOICE_MODEL", "gemma4:12b")
    monkeypatch.setattr(run, "run_evaluation", fake_run)
    for model in ("gemma4:12b", "qwen3.5:9b"):
        monkeypatch.setattr(sys, "argv", ["evals.run", "--model", model])
        assert run.main() == 0
        capsys.readouterr()

    assert paths[0] != paths[1]
    monkeypatch.setattr(sys, "argv", ["evals.compare", *map(str, paths)])
    assert compare.main() == 0
    output = capsys.readouterr().out
    assert "First: gemma4:12b" in output
    assert "Second: qwen3.5:9b" in output
    assert "FAULTY INVOICES WRONGLY AUTO-APPROVED" in output
    assert "+0.0 pp" in output

    second = json.loads(paths[1].read_text(encoding="utf-8"))
    second["fixture_fingerprint"] = "another fixture set"
    paths[1].write_text(json.dumps(second), encoding="utf-8")
    assert compare.main() == 0
    output = capsys.readouterr().out
    assert "Different fixture set or purchase orders. Deltas omitted." in output
    assert " pp" not in output


@pytest.mark.parametrize("size", [6, 12, 58, 60])
def test_sample_is_balanced_reproducible_and_has_every_fault(size: int) -> None:
    all_fixtures = run.load_fixtures(FIXTURES)
    selected = run.select_sample(all_fixtures, size)
    paths = [pdf for pdf, _, _ in selected]

    assert len(set(paths)) == size
    assert paths == sorted(paths)
    assert paths == [pdf for pdf, _, _ in run.select_sample(list(reversed(all_fixtures)), size)]
    for language in ("en", "de"):
        assert sum(run.fixture_language(pdf) == language for pdf in paths) == size // 2
    assert set(run.REQUIRED_FAULTS) <= {fault for _, _, fault in selected}

    earlier_numbers = set()
    for _, invoice, fault in selected:
        if fault == run.DUPLICATE_FAULT:
            assert invoice.invoice_number in earlier_numbers
        elif fault is None:
            earlier_numbers.add(invoice.invoice_number)


@pytest.mark.parametrize("size", [0, 4, 7, 62])
def test_invalid_sample_size_is_rejected(size: int) -> None:
    with pytest.raises(ValueError, match="--sample"):
        run.select_sample(run.load_fixtures(FIXTURES), size)


def test_sample_cli_prints_exact_files_and_exercises_duplicate_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = run.select_sample(run.load_fixtures(FIXTURES), 6)
    client = FakeClient(*(invoice.model_dump_json() for _, invoice, _ in selected))
    evaluate = run.run_evaluation

    def fake_run(**options: Any) -> tuple[dict, Path]:
        return evaluate(results_dir=tmp_path, client=client, **options)

    monkeypatch.setenv("INVOICE_MODEL", "gemma4:12b")
    monkeypatch.setattr(run, "run_evaluation", fake_run)
    custom_db = tmp_path / "audits" / "sample.sqlite3"
    monkeypatch.setattr(sys, "argv", ["evals.run", "--sample", "6", "--db", str(custom_db)])

    assert run.main() == 0
    output = capsys.readouterr().out.splitlines()
    assert [line.strip() for line in output if line.strip().endswith(".pdf")] == [
        pdf.name for pdf, _, _ in selected
    ]
    report_path, = tmp_path.glob("*.json")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["sample"] == {"size": 6, "seed": run.SAMPLE_SEED}
    assert report["audit_database"] == str(custom_db.resolve())
    assert custom_db.is_file()
    assert report["faulty_wrongly_auto_approved"] == 0
    duplicate = next(invoice for invoice in report["invoices"] if invoice["fault_type"] == run.DUPLICATE_FAULT)
    assert duplicate["reasons"] == ["duplicate_invoice_number"]


def test_limit_resume_and_timeout_continuation(
    fixtures: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INVOICE_MODEL", "gemma4:12b")
    replies = [invoice.model_dump_json() for _, invoice, _ in run.load_fixtures(fixtures)]
    first, _ = run.run_evaluation(fixtures_dir=fixtures, results_dir=tmp_path, limit=1, client=FakeClient(replies[0]))
    assert first["invoices_processed"] == 1

    class TimingOutClient(FakeClient):
        timed_out = False

        def chat(self, **request: Any) -> ollama.ChatResponse:
            if not self.timed_out:
                self.timed_out = True
                raise TimeoutError()
            return super().chat(**request)

    second, _ = run.run_evaluation(
        fixtures_dir=fixtures, results_dir=tmp_path, client=TimingOutClient(replies[2]), progress=True, resume=True
    )
    assert second["audit_database"] == first["audit_database"]
    assert second["invoices_processed"] == second["timed_invoices"] == 3
    assert second["invoices_resumed"] == 1
    _, timeout, after_timeout = second["invoices"]
    assert not timeout["extraction_succeeded"] and timeout["route"] == "needs_review"
    assert "timed out" in timeout["reasons"][0]
    assert after_timeout["extraction_succeeded"]
    output = capsys.readouterr().out
    assert f"1/3 {VALID}.pdf resumed" in output
    assert f"2/3 {WRONG_TOTAL}.pdf starting" in output
    assert output.splitlines()[-1].endswith("needs_review")

    replay, _ = run.run_evaluation(fixtures_dir=fixtures, results_dir=tmp_path, client=FakeClient(), resume=True)
    assert replay["invoices_resumed"] == 3
    assert replay["invoices"] == second["invoices"]


def test_reuses_ordered_legacy_audit_without_inventing_timings(
    fixtures: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INVOICE_MODEL", "gemma4:12b")
    audit_path = tmp_path / "legacy.sqlite3"
    pdf, invoice, _ = run.load_fixtures(fixtures)[0]
    run.process_invoice(pdf, db_path=audit_path, client=FakeClient(invoice.model_dump_json()))
    with run.audit_transaction(audit_path) as connection:
        connection.execute("ALTER TABLE invoice_audit DROP COLUMN elapsed_seconds")

    report, _ = run.run_evaluation(
        fixtures_dir=fixtures, results_dir=tmp_path, limit=1, client=FakeClient(), resume=True
    )

    assert report["audit_database"] == audit_path.name
    assert report["invoices_resumed"] == 1
    assert report["timed_invoices"] == 0
    assert report["average_seconds_per_invoice"] is None


def test_default_runs_use_fresh_po_seeded_databases(fixtures: Path, tmp_path: Path) -> None:
    paths = []
    for _ in range(2):
        # Failed extraction bypasses PO matching, so any PO rows must come from seeding.
        report, path = run.run_evaluation(
            fixtures_dir=fixtures, results_dir=tmp_path, limit=1, client=FakeClient("invalid", "invalid")
        )
        db_path = path.with_suffix(".sqlite3")
        assert report["audit_database"] == db_path.name
        assert report["invoices_resumed"] == 0
        with closing(sqlite3.connect(db_path)) as db:
            assert db.execute("SELECT COUNT(*) FROM purchase_orders").fetchone() == (50,)
            assert db.execute("SELECT COUNT(*) FROM invoice_audit").fetchone() == (1,)
        paths.append(db_path)
    assert paths[0] != paths[1]


def test_custom_database_requires_resume_to_reuse(fixtures: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "custom.sqlite3"
    options = dict(fixtures_dir=fixtures, results_dir=tmp_path, limit=1, db_path=path)
    monkeypatch.setenv("INVOICE_MODEL", "gemma4:12b")
    _, invoice, _ = run.load_fixtures(fixtures)[0]
    run.run_evaluation(**options, client=FakeClient(invoice.model_dump_json()))
    with pytest.raises(FileExistsError, match="--resume"):
        run.run_evaluation(**options, client=FakeClient())
    report, _ = run.run_evaluation(**options, client=FakeClient(), resume=True)
    assert report["invoices_resumed"] == 1

    monkeypatch.setenv("INVOICE_MODEL", "qwen3.5:9b")
    with pytest.raises(ValueError, match="different model"):
        run.run_evaluation(**options, client=FakeClient(), resume=True)


def test_scan_scoring_and_checkpoint_ocr(fixtures: Path, tmp_path: Path, monkeypatch) -> None:
    from invoice_agent import parse

    # Keep this test independent of Tesseract and Ollama while exercising the
    # real image-only input, sparse-page branch, and extraction validation.
    scan = tmp_path / "scans"
    scan.mkdir()
    pdf, truth, _ = run.load_fixtures(fixtures)[0]
    source = FIXTURES.parent / "scans" / "heavy" / pdf.name
    shutil.copyfile(source, scan / pdf.name)
    shutil.copyfile(pdf.with_suffix(".json"), scan / pdf.with_suffix(".json").name)
    languages = []

    def fake_ocr(image, extensions, *, lang):
        languages.append(lang)
        return ["Synthetic OCR invoice", ""]

    monkeypatch.setattr(parse.pytesseract, "run_and_get_multiple_output", fake_ocr)
    raw = truth.model_dump(mode="json")
    raw["total"] = f"{truth.total:,.2f}"
    raw["vendor"] = None
    raw["invoice_date"] = "2000-01-01"
    options = dict(dataset="scans-heavy", fixtures_dir=scan, results_dir=tmp_path / "results")
    report, path = run.run_evaluation(**options, client=FakeClient(json.dumps(raw), json.dumps(raw)))
    assert path.parent.name == "scans-heavy" and report["set"] == "scans-heavy"
    assert languages == ["eng+deu"]
    assert report["ocr_used"] == 1 and report["ocr_unknown"] == 0
    record, = report["invoices"]
    assert record["ocr_used"] is True and record["route"] == "needs_review"
    assert record["decision_evidence"]["ocr_engine"] == "Tesseract"
    assert record["decision_evidence"]["gate_reasons"] == record["reasons"]
    assert report["extraction_failures"] == 1
    assert report["errors_per_tier"] == {"critical": 1, "important": 1, "minor": 1}
    assert {k: v["type"] for k, v in record["mismatches"].items()} == {
        "total": "format_drift", "vendor": "missing", "invoice_date": "wrong_value",
    }
    replay, _ = run.run_evaluation(**options, client=FakeClient(), resume=True)
    assert replay["invoices"] == report["invoices"] and languages == ["eng+deu"]


def test_silent_errors_and_comparable_sets(fixtures: Path, tmp_path: Path) -> None:
    _, invoice, _ = run.load_fixtures(fixtures)[0]
    reply = invoice.model_dump(mode="json")
    # A wrong identifier can pass arithmetic, duplicate and PO checks.
    reply["invoice_number"] = "OTHER-001"
    report, _ = run.run_evaluation(fixtures_dir=fixtures, results_dir=tmp_path, limit=1,
                                   client=FakeClient(json.dumps(reply)))
    assert report["faulty_wrongly_auto_approved"] == 0
    assert report["silent_critical_errors"] == 0 and report["silent_critical_fixtures"] == []
    assert report["additional_correct_sent_to_review"] == 1
    assert report["additional_correct_sent_to_review_fixtures"] == [VALID]
    assert set(report["invoices"][0]["reasons"]) == {"invoice_number_not_found", "invoice_number_format"}
    report_dir = tmp_path / "scans-medium"
    report_dir.mkdir()
    medium = {**report, "set": "scans-medium", "ocr_used": 1}
    (report_dir / "20260101Z.json").write_text(json.dumps(medium))
    (report_dir / "20260201Z.json").write_text(json.dumps({**medium, "model": "other"}))
    heldout_dir = tmp_path / "heldout-light"
    heldout_dir.mkdir()
    heldout = {**medium, "set": "heldout-light", "label_fingerprint": "different heldout corpus"}
    (heldout_dir / "20260101Z.json").write_text(json.dumps(heldout))
    table = run.comparison_table(report, tmp_path)
    assert "| heldout-clean | heldout-light | heldout-medium | heldout-heavy |" in table
    assert "| Invoices using OCR | 0 | — | 1 | — | — | 1 | — | — |" in table
    assert "| invoice_number_format | 0 / 1 | — | 0 / 1 | — | — | 0 / 1 | — | — |" in table
    assert "| SILENT CRITICAL ERRORS | 0/0 | — | 0/0 | — |" in table
    assert "| Invoices using OCR | 0 | — | 1 | — |" in table
    assert "| invoice_number missing / wrong value / format drift | 0 / 1 / 0 |" in table
