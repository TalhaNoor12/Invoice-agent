import json
import shutil
from functools import partial
from pathlib import Path
from typing import Any

import ollama
import pytest
from streamlit.testing.v1 import AppTest

from app import ui
from invoice_agent.audit import read_audit_log, record_human_approval
from invoice_agent.pipeline import process_invoice
from invoice_agent.review import record_human_rejection, save_invoice_edit

FIXTURE = Path(__file__).resolve().parents[1] / "data" / "invoices" / "invoice-054-en-layout-2.pdf"


@pytest.mark.parametrize("source", ["samples", "upload"])
def test_streamlit_processing_and_review_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    sample_folder = tmp_path / "invoices"
    sample_folder.mkdir()
    shutil.copyfile(FIXTURE, sample_folder / FIXTURE.name)
    db_path = tmp_path / "audit.sqlite3"
    data = json.loads(FIXTURE.with_suffix(".json").read_text(encoding="utf-8"))
    data.pop("fault_type")
    data["invoice_date"] = data.pop("date")

    class Client:
        def chat(self, **request: Any) -> ollama.ChatResponse:
            return ollama.ChatResponse(message=ollama.Message(role="assistant", content=json.dumps(data)))

    monkeypatch.setattr(ui, "DATA_DIR", tmp_path)
    monkeypatch.setattr(ui, "read_audit_log", partial(read_audit_log, db_path))
    monkeypatch.setattr(ui, "process_invoice", partial(process_invoice, db_path=db_path, client=Client()))
    monkeypatch.setattr(ui, "save_invoice_edit", partial(save_invoice_edit, db_path=db_path))
    monkeypatch.setattr(ui, "record_human_approval", partial(record_human_approval, db_path=db_path))
    monkeypatch.setattr(ui, "record_human_rejection", partial(record_human_rejection, db_path=db_path))

    app = AppTest.from_string("from app.ui import main\nmain()", default_timeout=15).run()
    assert not app.exception
    assert [tab.label for tab in app.tabs] == ["Process", "Review queue", "Audit log"]
    button_label = "Process sample folder"
    if source == "upload":
        app.file_uploader[0].set_value((FIXTURE.name, FIXTURE.read_bytes(), "application/pdf")).run()
        button_label = "Process uploaded PDF"
    next(button for button in app.button if button.label == button_label).click().run()
    assert not app.exception
    assert app.get("image") or app.get("imgs")
    assert any(text.value == "missing_po_number" for text in app.text)

    app.text_input(key="reviewer").set_value("Avery").run()
    app.text_input(key="field-1-0-vendor").set_value("Reviewed vendor")
    next(button for button in app.button if button.label == "Save edits").click().run()
    assert not app.exception
    assert app.text_input(key="field-1-1-vendor").value == "Reviewed vendor"
    decision_label = "Approve" if source == "upload" else "Reject"
    next(button for button in app.button if button.label == decision_label).click().run()
    assert not app.exception
    assert any(info.value == "No invoices are waiting for review." for info in app.info)
    entries, events = read_audit_log(db_path)
    assert len(entries) == 1
    decision_action = "approved" if source == "upload" else "rejected"
    assert [event["action"] for event in events] == ["edited", decision_action]
    if source == "upload":
        assert entries[0]["approved_by"] == "Avery"
        stored = Path(entries[0]["file"])
        assert stored.is_relative_to(tmp_path / "uploads")
        assert stored.read_bytes() == FIXTURE.read_bytes()
