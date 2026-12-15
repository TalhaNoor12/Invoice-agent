"""Local Streamlit workspace for processing and reviewing synthetic invoices."""

import json
import sqlite3
from collections import defaultdict
from pathlib import Path
from statistics import mean
from uuid import uuid4

import pandas as pd
import pymupdf
import streamlit as st
from pydantic import ValidationError

from invoice_agent.audit import read_audit_log, record_human_approval
from invoice_agent.extract import Invoice, LineItem, configured_invoice_model
from invoice_agent.pipeline import process_invoice
from invoice_agent.review import record_human_rejection, review_status, save_invoice_edit
from invoice_agent.ui_formatting import (
    EMPTY, ROUTES, check_rows, format_date, format_money, format_quantity, format_reason, format_timestamp, label,
    ollama_unavailable,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
FIELDS = tuple(field for field in Invoice.model_fields if field != "line_items")
ITEM_FIELDS = tuple(LineItem.model_fields)
CHECK_ICONS = {"Pass": "✓", "Fail": "✕", "Not checked": "—"}
STYLES = """
<style>
  [data-testid="stMainBlockContainer"].block-container {
    max-width: 1440px; padding: 2.25rem clamp(1rem, 4vw, 4rem) 2rem;
  }
  .st-key-masthead h1 { padding: 0; font-size: clamp(1.9rem, 4vw, 2.5rem); }
  .st-key-intake, .st-key-metrics [data-testid="stMetric"] {
    background: var(--secondary-background-color, #fff);
    border-radius: .75rem;
  }
  .st-key-intake [data-testid="stFileUploaderDropzone"] { padding: .45rem .7rem; }
  .invoice-status {
    border: 1px solid; border-radius: .65rem; padding: .65rem .85rem;
    font-weight: 700; margin: 0;
  }
  .invoice-status.approved { background: #e7f6ed; border-color: #99c9aa; color: #185537; }
  .invoice-status.review { background: #fff2d4; border-color: #dfb968; color: #6b4407; }
</style>
"""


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
            with st.container(height=480, border=True, key=f"pdf-{key}"):
                st.image(image.tobytes("png"), width="stretch")
    except (OSError, RuntimeError, ValueError):
        st.info("The PDF preview is unavailable.")


def show_checks(
    checks_json: str | None, failures_json: str, invoice_json: str | None, evidence_json: str | None = None,
) -> None:
    if checks_json is None:
        st.info("Validation and PO match results are unavailable for this decision.")
    checks = json.loads(checks_json or "{}")
    invoice = json.loads(invoice_json or "{}")
    st.dataframe([
        {"Check": name, "Result": f"{CHECK_ICONS[status]}  {status}"}
        for name, status in check_rows(invoice, checks)
    ], hide_index=True, width="stretch")
    match = checks.get("po_match")
    if match is not None:
        if match["matched"]:
            st.success("PO match: Matched")
        else:
            st.warning("PO match: Needs attention")
    reasons = (checks["validation_failures"] + match["reasons"]) if match is not None else json.loads(failures_json)
    for reason in reasons:
        st.text(reason)
    evidence = json.loads(evidence_json) if evidence_json else {}
    field_reasons = [
        {"Field": field.replace("_", " ").title(), "Gate": reason, "Reason": format_reason(reason)}
        for field, detail in evidence.get("fields", {}).items() for reason in detail["gate_reasons"]
    ]
    if field_reasons:
        st.dataframe(field_reasons, hide_index=True, width="stretch")


def show_invoice_details(entry: sqlite3.Row) -> None:
    invoice = json.loads(entry["extracted_json"] or "{}")
    fields_tab, items_tab, checks_tab = st.tabs(["Fields", "Line items", "Checks"])
    with fields_tab:
        if invoice:
            fields = {field: str(invoice[field]) if invoice.get(field) is not None else EMPTY for field in FIELDS}
            currency = invoice.get("currency")
            for field in ("subtotal", "tax", "total"):
                fields[field] = format_money(invoice.get(field), currency)
            fields["invoice_date"] = format_date(invoice.get("invoice_date"))
            st.dataframe([{"Field": label(field), "Value": value} for field, value in fields.items()],
                         hide_index=True, width="stretch")
        else:
            st.info("No fields were extracted.")
    with items_tab:
        if items := invoice.get("line_items"):
            currency = invoice.get("currency")
            st.dataframe([
                {"Description": item.get("description") or EMPTY, "Quantity": format_quantity(item.get("quantity")),
                 "Unit price": format_money(item.get("unit_price"), currency),
                 "Amount": format_money(item.get("amount"), currency)}
                for item in items
            ], hide_index=True, width="stretch")
        else:
            st.info("No line items were extracted.")
    with checks_tab:
        show_checks(entry["checks"], entry["failures"], entry["extracted_json"], dict(entry).get("evidence_json"))


def process_files(paths: list[Path]) -> None:
    if not paths:
        st.info("No sample PDFs found.")
        return

    progress = st.progress(0.0, text=f"Processing {paths[0].name}")
    counts = {"auto_approved": 0, "needs_review": 0}
    errors = []
    connection_failed = False
    for index, path in enumerate(paths, start=1):
        progress.progress((index - 1) / len(paths), text=f"{index} of {len(paths)} · {path.name}")
        try:
            result = process_invoice(path)
        except (sqlite3.Error, OSError) as exc:
            errors.append(f"{path.name}: {exc}")
        else:
            counts[result.route] += 1
            st.session_state["last_processed"] = result.audit_id
            connection_failed = connection_failed or ollama_unavailable(result.reasons)
        progress.progress(index / len(paths), text=f"Processed {index} of {len(paths)} · {path.name}")

    st.session_state["process_summary"] = (counts, errors, connection_failed)
    st.rerun()


def show_metrics(entries: list[sqlite3.Row]) -> None:
    approved = sum(entry["route"] == "auto_approved" for entry in entries)
    elapsed = [entry["elapsed_seconds"] for entry in entries if entry["elapsed_seconds"] is not None]
    with st.container(key="metrics"):
        columns = st.columns(4)
        for column, name, value in zip(columns, (
            "Invoices processed", "Auto-approved", "Needs review", "Avg. seconds per invoice"
        ), (len(entries), approved, len(entries) - approved, f"{mean(elapsed):.2f} s" if elapsed else EMPTY), strict=True):
            column.metric(name, value, border=True, height=82)


def show_intake(samples: list[Path]) -> None:
    with st.container(border=True, key="intake"):
        upload, process_upload, sample = st.columns([2.6, 1.2, 1.2], vertical_alignment="bottom")
    with upload:
        pdf = st.file_uploader("Upload a synthetic invoice PDF", type=["pdf"])
    with process_upload:
        if st.button("Process uploaded PDF", width="stretch", type="primary", disabled=pdf is None) and pdf is not None:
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
        if st.button("Process sample folder", width="stretch", type="primary", disabled=not samples):
            process_files(samples)


def process_tab(entries: list[sqlite3.Row], samples: list[Path]) -> None:
    show_metrics(entries)
    show_intake(samples)
    summary = st.session_state.get("process_summary")
    if summary:
        counts, errors, connection_failed = summary
        st.caption(f"Latest batch · {counts['auto_approved']} auto-approved · {counts['needs_review']} need review")
        if connection_failed:
            st.error("Start Ollama and try again")
        for error in errors:
            st.text(error)

    if not entries:
        return

    by_id = {entry["id"]: entry for entry in entries}
    default_id = st.session_state.get("last_processed", entries[0]["id"])
    ids = list(by_id)
    selector, status = st.columns([3, 2], vertical_alignment="bottom")
    with selector:
        audit_id = st.selectbox(
            "Processed invoice", ids, index=ids.index(default_id) if default_id in by_id else 0,
            format_func=lambda value: f"#{value} · {Path(by_id[value]['file']).name}",
            key=f"processed-{default_id}",
        )
    entry = by_id[audit_id]
    reasons = json.loads(entry["failures"])
    with status:
        if entry["route"] == "auto_approved":
            st.markdown('<p class="invoice-status approved">✓ Auto-approved</p>', unsafe_allow_html=True)
        else:
            st.markdown('<p class="invoice-status review">! Needs review</p>', unsafe_allow_html=True)
            if reasons:
                st.text(" · ".join(dict.fromkeys(map(format_reason, reasons))))
    if ollama_unavailable(reasons) and not (summary and summary[2]):
        st.error("Start Ollama and try again")
    preview, details = st.columns(2)
    with preview:
        show_pdf(entry["file"], f"processed-{audit_id}")
    with details:
        show_invoice_details(entry)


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


def entry_status(entry: sqlite3.Row, events: list[sqlite3.Row]) -> str:
    latest_action = events[-1]["action"] if events else None
    return review_status(entry["route"], entry["approved_by"], latest_action)


def review_tab(entries: list[sqlite3.Row], by_invoice: dict[int, list[sqlite3.Row]]) -> None:
    notice = st.session_state.pop("review_notice", None)
    if notice:
        saved, message = notice
        st.toast(message, icon="✅" if saved else "⚠️")
    pending = [
        entry for entry in entries
        if entry_status(entry, by_invoice[entry["id"]]) == "Pending"
    ]
    st.subheader(f"{len(pending)} waiting for review")
    if not pending:
        st.subheader("Nothing to review")
        st.info("No invoices are waiting for review.")
        return

    actor = st.text_input("Reviewer name", key="reviewer")
    for index, entry in enumerate(pending):
        audit_id = entry["id"]
        panel = st.expander(f"#{audit_id} · {Path(entry['file']).name}", expanded=index == 0,
                            key=f"review-panel-{audit_id}", on_change="rerun")
        if panel.open:
            with panel:
                review_invoice(entry, by_invoice[audit_id], actor)


def review_invoice(entry: sqlite3.Row, events: list[sqlite3.Row], actor: str) -> None:
    audit_id = entry["id"]
    version = events[-1]["id"] if events else 0
    current_json = events[-1]["after_json"] if events else entry["extracted_json"]
    checks = events[-1]["checks"] if events else entry["checks"]
    preview, details = st.columns(2)
    with preview:
        show_pdf(entry["file"], f"review-{audit_id}")
    with details:
        show_checks(checks, entry["failures"], current_json)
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
    route_column, model_column = st.columns(2)
    route = route_column.selectbox("Route", [None, *ROUTES], format_func=lambda key: ROUTES.get(key, "All routes"))
    model = model_column.selectbox("Model", [None, *sorted({entry["model_name"] for entry in entries})],
                                   format_func=lambda name: name or "All models")
    entries = [entry for entry in entries if (route is None or entry["route"] == route)
               and (model is None or entry["model_name"] == model)]
    if not entries:
        st.info("No audit entries match these filters.")
        return
    rows = pd.DataFrame([
        {"ID": entry["id"], "Timestamp (UTC)": format_timestamp(entry["timestamp"]), "File": Path(entry["file"]).name,
         "Model": entry["model_name"], "Route": ROUTES[entry["route"]],
         "Human review": entry_status(entry, by_invoice[entry["id"]]), "Approved by": entry["approved_by"]}
        for entry in entries
    ])
    st.download_button("Download CSV", rows.to_csv(index=False), file_name="invoice-audit.csv",
                       mime="text/csv", on_click="ignore")
    st.dataframe(rows, hide_index=True, width="stretch")
    by_id = {entry["id"]: entry for entry in entries}
    audit_id = st.selectbox("Audit record", list(by_id), format_func=lambda value: f"#{value} · {Path(by_id[value]['file']).name}")
    entry = by_id[audit_id]
    with st.expander("Original extraction and reasons"):
        st.json({"file": entry["file"], "invoice": json.loads(entry["extracted_json"] or "null"),
                 "failures": json.loads(entry["failures"])}, expanded=False)
    for event in by_invoice[audit_id]:
        heading = f"{event['action'].capitalize()} · {event['actor']} · {format_timestamp(event['timestamp'])}"
        if event["action"] == "edited":
            with st.expander(heading):
                st.json({"before": json.loads(event["before_json"] or "null"),
                         "after": json.loads(event["after_json"])}, expanded=False)
                show_checks(event["checks"], "[]", event["after_json"])
        else:
            st.text(heading)


def main() -> None:
    st.set_page_config(page_title="Invoice Agent", page_icon="🧾", layout="wide")
    st.markdown(STYLES, unsafe_allow_html=True)
    with st.container(key="masthead"):
        st.title("Invoice Agent", anchor=False)
        st.caption("Local AI invoice processing with human review. Runs fully offline.")
    samples = sorted((DATA_DIR / "invoices").glob("*.pdf"))
    with st.sidebar:
        st.subheader("Current model")
        st.code(configured_invoice_model(), language=None)
        st.caption("Runs locally, no API")
        st.write(f"**{len(samples)}** sample PDFs")
        st.divider()
        st.subheader("How it works")
        st.markdown("""
1. Upload a PDF or use the sample folder.
2. Read the PDF and extract fields with Ollama.
3. Validate the fields and match the purchase order.
4. Auto-approve passing invoices or send them to review.
5. Record the outcome in the audit log.
""")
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
        process_tab(entries, samples)
    with review:
        review_tab(entries, by_invoice)
    with audit:
        audit_tab(entries, by_invoice)


if __name__ == "__main__":
    main()
