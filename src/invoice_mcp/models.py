"""Public request and result schemas for invoice tools."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, model_validator

from invoice_agent.audit import ReviewAction
from invoice_agent.route import Route


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(Request):
    limit: int = Field(default=20, ge=1, le=100)


Id = Annotated[int, Field(gt=0)]


class InvoiceId(Request):
    audit_id: Id


class PurchaseOrderId(Request):
    po_number: str = Field(min_length=1)


class Search(Page):
    audit_id: Id | None = None
    invoice_number: str | None = None
    route: Route | None = None
    action: ReviewAction | None = None


class Write(Request):
    confirm: StrictBool = False
    reason: str = ""

    @model_validator(mode="after")
    def require_reason(self) -> Self:
        if self.confirm and not self.reason.strip():
            raise ValueError("Confirmed writes require a reason")
        return self


class Process(Write):
    path: str = Field(min_length=1)


class Review(Write, InvoiceId):
    expected_version: int = Field(ge=0)


class Untrusted(BaseModel):
    untrusted: dict[str, JsonValue]


class QueueItem(Untrusted):
    audit_id: int
    version: int


class Queue(BaseModel):
    items: list[QueueItem]


class Event(Untrusted):
    action: ReviewAction
    id: int
    timestamp: str
    actor: str


class InvoiceDetail(QueueItem):
    route: Route
    review_status: str
    events: list[Event]


class Explanation(Untrusted):
    audit_id: int
    route: Route
    explanation: list[str]


class PurchaseOrder(BaseModel):
    po_number: str
    vendor: str
    currency: str
    subtotal: str
    tax: str
    total: str


class AuditRecord(Untrusted):
    audit_id: int
    timestamp: str
    route: Route
    action: Literal["processed", "edited", "approved", "rejected"]
    actor: str | None
    event_id: int | None


class AuditResults(BaseModel):
    records: list[AuditRecord]


class FieldScore(BaseModel):
    correct: int
    total: int
    accuracy: float


class EvalMetrics(BaseModel):
    set: str = "clean"
    timestamp: str
    model: str
    invoices_processed: int
    auto_approved: int
    auto_approval_rate: float
    faulty_invoices: int
    faulty_wrongly_auto_approved: int
    extraction_failures: int
    average_seconds_per_invoice: float | None
    field_accuracy: dict[str, FieldScore]


class EvalSummary(BaseModel):
    status: Literal["Completed", "No completed eval"]
    metrics: EvalMetrics | None = None


class WriteResult(Untrusted):
    action: Literal["process", "approve", "reject"]
    status: Literal["preview", "committed", "conflict"]
    audit_id: int | None = None
    expected_version: int | None = None
    route: Route | None = None
    size_bytes: int | None = None
