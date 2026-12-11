"""Local Streamlit workspace for processing and reviewing synthetic invoices."""

import json
import sqlite3
from collections import defaultdict
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pymupdf
import streamlit as st
from pydantic import ValidationError

from invoice_agent.audit import read_audit_log, record_human_approval
from invoice_agent.extract import Invoice, LineItem
from invoice_agent.pipeline import process_invoice
from invoice_agent.review import record_human_rejection, save_invoice_edit

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
FIELDS = tuple(field for field in Invoice.model_fields if field != "line_items")
ITEM_FIELDS = tuple(LineItem.model_fields)
LABELS = {"po_number": "PO number", "unit_price": "Unit price"}


def label(field: str) -> str:
    return LABELS.get(field, field.replace("_", " ").capitalize())


def show_pdf(file: str, key: str) -> None:
    st.subheader("Invoice PDF")
    try:
        with pymupdf.open(file) as document:
            if not document.page_count:
                st.info("This PDF has no pages.")
                return
            index = 0
            if document.page_count > 1:
                page = st.number_input("Page", 1, document.page_count, key=f"page-{key}")
                index = int(page) - 1
            page = document[index]
            scale = min(1.6, 1400 / max(page.rect.width, page.rect.height, 1))
            image = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            st.image(image.tobytes("png"), width="stretch")
    except (OSError, RuntimeError, ValueError):
        st.info("The PDF preview is unavailable.")


def show_checks(checks_json: str | None, failures_json: str) -> None:
    if checks_json is None:
        st.info("Validation and PO match results are unavailable for this decision.")
        for failure in json.loads(failures_json):
            st.text(failure)
        return

    checks = json.loads(checks_json)
    validation, po_match = st.columns(2)
    with validation:
        st.markdown("**Validation**")
        failures = checks["validation_failures"]
        if failures:
            for failure in failures:
                st.text(failure)
        else:
            st.success("Passed")
    with po_match:
        st.markdown("**PO match**")
        match = checks["po_match"]
        if match["matched"]:
            st.success("Matched")
        else:
            for reason in match["reasons"]:
                st.text(reason)


def show_fields(invoice_json: str | None) -> None:
    st.subheader("Extracted fields")
    if invoice_json is None:
        st.info("No fields were extracted.")
        return

    invoice = json.loads(invoice_json)
    fields = [{"Field": label(field), "Value": invoice[field] or ""} for field in FIELDS]
    st.dataframe(fields, hide_index=True, width="stretch")
    if invoice["line_items"]:
        st.markdown("**Line items**")
        st.dataframe(invoice["line_items"], hide_index=True, width="stretch")


def process_files(paths: list[Path]) -> None:
    if not paths:
        st.info("No sample PDFs found.")
        return

    progress = st.progress(0.0)
    counts = {"auto_approved": 0, "needs_review": 0}
    errors = []
    for index, path in enumerate(paths, start=1):
        try:
            result = process_invoice(path)
        except (sqlite3.Error, OSError) as exc:
            errors.append(f"{path.name}: {exc}")
        else:
            counts[result.route] += 1
            st.session_state["last_processed"] = result.audit_id
        progress.progress(index / len(paths), text=f"Processed {index} of {len(paths)}")

    st.session_state["process_summary"] = (counts, errors)
    st.rerun()


def process_tab(entries: list[sqlite3.Row]) -> None:
    upload, sample = st.columns(2)
    with upload:
        pdf = st.file_uploader("Upload a synthetic invoice PDF", type=["pdf"])
        if st.button("Process uploaded PDF", type="primary", disabled=pdf is None) and pdf is not None:
            folder = DATA_DIR / "uploads" / uuid4().hex
            path = folder / Path(pdf.name.replace("\\", "/")).name
            try:
                folder.mkdir(parents=True)
                path.write_bytes(pdf.getvalue())
            except OSError as exc:
                st.error(f"Could not save the PDF: {exc}")
            else:
                process_files([path])
    with sample:
        samples = sorted((DATA_DIR / "invoices").glob("*.pdf"))
        st.write(f"{len(samples)} sample PDFs")
        if st.button("Process sample folder", disabled=not samples):
            process_files(samples)

    summary = st.session_state.get("process_summary")
    if summary:
        counts, errors = summary
        st.write(f"{counts['auto_approved']} auto-approved · {counts['needs_review']} need review")
        for error in errors:
            st.text(error)

    if not entries:
        return

    by_id = {entry["id"]: entry for entry in entries}
    default_id = st.session_state.get("last_processed", entries[0]["id"])
    ids = list(by_id)
    audit_id = st.selectbox(
        "Processed invoice", ids, index=ids.index(default_id) if default_id in by_id else 0,
        format_func=lambda value: f"#{value} · {Path(by_id[value]['file']).name}",
        key=f"processed-{default_id}",
    )
    entry = by_id[audit_id]
    st.caption("Auto-approved" if entry["route"] == "auto_approved" else "Needs review")
    preview, details = st.columns(2)
    with preview:
        show_pdf(entry["file"], f"processed-{audit_id}")
    with details:
        show_fields(entry["extracted_json"])
        show_checks(entry["checks"], entry["failures"])


def clean_value(value: object) -> str | None:
    if pd.isna(value):
        return None
    return str(value).strip() or None


def edit_fields(audit_id: int, version: int, actor: str, invoice_json: str | None) -> None:
    data = json.loads(invoice_json) if invoice_json else {}
    with st.form(f"edit-{audit_id}-{version}"):
        columns = st.columns(2)
        fields = {}
        for index, field in enumerate(FIELDS):
            value = data.get(field)
            with columns[index % 2]:
                value = st.text_input(label(field), value="" if value is None else str(value),
                                      key=f"field-{audit_id}-{version}-{field}")
            fields[field] = clean_value(value)

        st.markdown("**Line items**")
        lines = pd.DataFrame(data.get("line_items") or [], columns=ITEM_FIELDS, dtype="string")
        edited = st.data_editor(
            lines, hide_index=True, num_rows="dynamic", width="stretch", key=f"items-{audit_id}-{version}",
            column_config={field: st.column_config.TextColumn(label(field)) for field in ITEM_FIELDS},
        )
        if st.form_submit_button("Save edits", disabled=not actor.strip()):
            rows = [
                {field: clean_value(value) for field, value in row.items()}
                for row in edited.to_dict(orient="records")
            ]
            fields["line_items"] = [row for row in rows if any(row.values())] or None
            try:
                saved = save_invoice_edit(audit_id, actor, json.dumps(fields), expected_version=version)
            except ValidationError as exc:
                messages = [f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in exc.errors()]
                st.error("Check the edited values. Use YYYY-MM-DD for dates and a decimal point for amounts.")
                for message in messages:
                    st.text(message)
            except (OSError, sqlite3.Error) as exc:
                st.error(f"Could not save edits: {exc}")
            else:
                review_notice(saved, "Edits saved. Review is still pending.")


def review_notice(saved: bool, success: str) -> None:
    st.session_state["review_notice"] = (saved, success if saved else "This review changed. Check the latest values.")
    st.rerun()


def review_status(entry: sqlite3.Row, events: list[sqlite3.Row]) -> str:
    if entry["route"] == "auto_approved":
        return "—"
    if entry["approved_by"]:
        return "Approved"
    if events and events[-1]["action"] == "rejected":
        return "Rejected"
    return "Pending"


def review_tab(entries: list[sqlite3.Row], by_invoice: dict[int, list[sqlite3.Row]]) -> None:
    notice = st.session_state.pop("review_notice", None)
    if notice:
        saved, message = notice
        (st.success if saved else st.warning)(message)
    pending = {
        entry["id"]: entry for entry in entries
        if review_status(entry, by_invoice[entry["id"]]) == "Pending"
    }
    if not pending:
        st.info("No invoices are waiting for review.")
        return

    audit_id = st.selectbox(
        "Invoice to review", list(pending),
        format_func=lambda value: f"#{value} · {Path(pending[value]['file']).name}",
    )
    entry = pending[audit_id]
    events = by_invoice[audit_id]
    version = events[-1]["id"] if events else 0
    current_json = events[-1]["after_json"] if events else entry["extracted_json"]
    checks = events[-1]["checks"] if events else entry["checks"]
    actor = st.text_input("Reviewer name", key="reviewer")
    preview, details = st.columns(2)
    with preview:
        show_pdf(entry["file"], f"review-{audit_id}")
    with details:
        show_checks(checks, entry["failures"])
        st.subheader("Edit invoice fields")
        edit_fields(audit_id, version, actor, current_json)

        st.caption("Save field changes before recording a decision.")
        approve, reject = st.columns(2)
        try:
            if approve.button("Approve", key=f"approve-{audit_id}-{version}", disabled=not actor.strip(), type="primary"):
                review_notice(record_human_approval(audit_id, actor, expected_version=version), "Invoice approved.")
            if reject.button("Reject", key=f"reject-{audit_id}-{version}", disabled=not actor.strip()):
                review_notice(record_human_rejection(audit_id, actor, expected_version=version), "Invoice rejected.")
        except (OSError, sqlite3.Error) as exc:
            st.error(f"Could not record the decision: {exc}")


def audit_tab(entries: list[sqlite3.Row], by_invoice: dict[int, list[sqlite3.Row]]) -> None:
    if not entries:
        st.info("The audit log is empty.")
        return
    st.dataframe([
        {"ID": entry["id"], "Timestamp (UTC)": entry["timestamp"], "File": Path(entry["file"]).name,
         "Model": entry["model_name"], "Route": entry["route"],
         "Human review": review_status(entry, by_invoice[entry["id"]]), "Approved by": entry["approved_by"]}
        for entry in entries
    ], hide_index=True, width="stretch")
    by_id = {entry["id"]: entry for entry in entries}
    audit_id = st.selectbox("Audit record", list(by_id), format_func=lambda value: f"#{value} · {Path(by_id[value]['file']).name}")
    entry = by_id[audit_id]
    with st.expander("Original extraction and reasons"):
        st.json({"file": entry["file"], "invoice": json.loads(entry["extracted_json"] or "null"),
                 "failures": json.loads(entry["failures"])}, expanded=False)
    for event in by_invoice[audit_id]:
        heading = f"{event['action'].capitalize()} · {event['actor']} · {event['timestamp']}"
        if event["action"] == "edited":
            with st.expander(heading):
                st.json({"before": json.loads(event["before_json"] or "null"),
                         "after": json.loads(event["after_json"])}, expanded=False)
                show_checks(event["checks"], "[]")
        else:
            st.text(heading)


def main() -> None:
    st.set_page_config(page_title="Invoice Agent", layout="wide")
    st.title("Invoice Agent")
    try:
        entries, events = read_audit_log()
    except (OSError, sqlite3.Error) as exc:
        st.error(f"Could not open the audit log: {exc}")
        return

    by_invoice = defaultdict(list)
    for event in events:
        by_invoice[event["audit_id"]].append(event)
    process, review, audit = st.tabs(["Process", "Review queue", "Audit log"])
    with process:
        process_tab(entries)
    with review:
        review_tab(entries, by_invoice)
    with audit:
        audit_tab(entries, by_invoice)


if __name__ == "__main__":
    main()
