import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import ollama
import pytest

from invoice_agent import extract

GERMAN_INVOICE = (
    Path(__file__).resolve().parents[1] / "data" / "invoices" / "invoice-002-de-layout-2.pdf"
)
VALID_REPLY = json.dumps({
    "vendor": "Demo Dowerg",
    "invoice_number": "INV-0002",
    "invoice_date": "2025-08-24",
    "currency": "EUR",
    "line_items": [
        {"description": "Aufbewahrungsbox", "quantity": 6, "unit_price": "94.55", "amount": "567.30"},
        {"description": "Versand", "quantity": None, "unit_price": None, "amount": "10.00"},
    ],
    "subtotal": "577.30",
    "tax": None,
    "total": "589.99",
    "po_number": None,
})


class FakeClient:
    def __init__(self, *replies: str) -> None:
        self.replies = iter(replies)
        self.calls: list[dict[str, Any]] = []

    def chat(self, **request: Any) -> ollama.ChatResponse:
        self.calls.append(request)
        return ollama.ChatResponse(message=ollama.Message(role="assistant", content=next(self.replies)))


def test_extract_validates_invoice_and_sends_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INVOICE_MODEL", "custom-local-model")
    client = FakeClient(VALID_REPLY)
    document = "Rechnung INV-0002\nGesamtbetrag: 589,99 EUR"

    result = extract.extract_invoice(document, client)

    assert result.error is None
    invoice = result.invoice
    assert invoice is not None
    assert invoice.invoice_date == date(2025, 8, 24)
    assert invoice.total == Decimal("589.99")
    assert invoice.tax is None
    assert invoice.po_number is None
    assert invoice.line_items is not None
    assert invoice.line_items[0].quantity == Decimal("6")
    assert invoice.line_items[0].unit_price == Decimal("94.55")
    assert invoice.line_items[1].quantity is None

    request, = client.calls
    assert request["model"] == "custom-local-model"
    assert request["options"] == {"temperature": 0, "num_ctx": 8192, "num_predict": 1024}
    assert request["think"] is False
    assert request["format"] == extract.Invoice.model_json_schema()
    system, user = request["messages"]
    assert system["role"] == "system"
    assert "null" in system["content"]
    assert "Never guess" in system["content"]
    assert user == {"role": "user", "content": document}


def test_extract_retries_invalid_json_and_accepts_explicit_nulls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INVOICE_MODEL", raising=False)
    empty_invoice = dict.fromkeys(extract.Invoice.model_fields)
    client = FakeClient("invalid JSON", json.dumps(empty_invoice))

    result = extract.extract_invoice("Rechnung", client)

    assert result.error is None
    assert result.invoice is not None
    assert result.invoice.model_dump() == empty_invoice
    assert [call["model"] for call in client.calls] == ["gemma4:12b", "gemma4:12b"]
    assert "previous response was invalid" in client.calls[1]["messages"][0]["content"]


def test_extract_returns_second_validation_error() -> None:
    bad_invoice = json.loads(VALID_REPLY)
    bad_invoice["invoice_date"] = "not a date"
    client = FakeClient("{}", json.dumps(bad_invoice))

    result = extract.extract_invoice("Rechnung", client)

    assert len(client.calls) == 2
    assert result.invoice is None
    assert result.error is not None
    assert "after two attempts" in result.error
    assert "invoice_date" in result.error


@pytest.mark.parametrize("valid", [True, False])
@pytest.mark.parametrize("docker", [False, True])
def test_cli_parses_pdf_and_reports_result(
    valid: bool, docker: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient(VALID_REPLY) if valid else FakeClient("{}", "{}")
    if docker:
        monkeypatch.setenv("INVOICE_OLLAMA_HOST", "http://host.docker.internal:11434")
    else:
        monkeypatch.delenv("INVOICE_OLLAMA_HOST", raising=False)

    class AsyncClient:
        async def chat(self, **request: Any) -> ollama.ChatResponse:
            return client.chat(**request)

    @asynccontextmanager
    async def local_client(*, host: str, timeout: int, **kwargs: Any):
        assert host == ("http://host.docker.internal:11434" if docker else "http://127.0.0.1:11434")
        assert timeout == 120
        yield AsyncClient()

    monkeypatch.setattr(extract.ollama, "AsyncClient", local_client)

    status = extract.main([str(GERMAN_INVOICE)])
    output = capsys.readouterr()

    assert "Rechnungsnummer: INV-0002" in client.calls[0]["messages"][1]["content"]
    if valid:
        assert status == 0
        assert output.err == ""
        assert json.loads(output.out)["invoice_number"] == "INV-0002"
    else:
        assert status == 1
        assert output.out == ""
        assert "failed validation" in output.err


def test_deadline_cancels_pending_ollama_request(monkeypatch: pytest.MonkeyPatch) -> None:
    events = []

    class StuckClient:
        async def chat(self, **request: Any) -> ollama.ChatResponse:
            events.append("requested")
            try:
                await asyncio.Event().wait()
            finally:
                events.append("cancelled")

    @asynccontextmanager
    async def local_client(**kwargs: Any):
        try:
            yield StuckClient()
        finally:
            events.append("closed")

    monkeypatch.setattr(extract.ollama, "AsyncClient", local_client)
    monkeypatch.setattr(extract, "REQUEST_TIMEOUT_SECONDS", 0.01)
    result = extract.extract_invoice("Rechnung")

    assert result.invoice is None
    assert result.error and "timed out" in result.error
    assert events == ["requested", "cancelled", "closed"]


def test_thinking_unsupported_retries_without_option() -> None:
    class LegacyClient(FakeClient):
        def chat(self, **request: Any) -> ollama.ChatResponse:
            if request["think"] is False:
                raise ollama.ResponseError("model does not support thinking", 400)
            return super().chat(**request)

    client = LegacyClient(VALID_REPLY)
    assert extract.extract_invoice("Rechnung", client).invoice is not None
    assert client.calls[0]["think"] is None
