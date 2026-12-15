"""Generate paired synthetic invoice PDFs and ground truth for local evals."""

import argparse
import csv
import json
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from random import Random

from faker import Faker
from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Table, TableStyle

DEFAULT_SEED = 42
HELDOUT_SEED = 2026042
HELDOUT_OFFSETS = tuple(map(Decimal, ("25.50", "-3.00", "1200.00")))
CENT = Decimal("0.01")
MARGIN = 48
PAGE_WIDTH, PAGE_HEIGHT = A4
CONTENT_WIDTH = PAGE_WIDTH - 2 * MARGIN
ACCENTS = ("#204568", "#285342", "#704329", "#353C59")
LABELS = {
    "en": {
        "title": "Invoice", "number": "Invoice number", "date": "Invoice date",
        "po": "PO number", "currency": "Currency", "description": "Description",
        "quantity": "Qty", "unit_price": "Unit price", "amount": "Amount",
        "subtotal": "Subtotal", "tax": "Tax", "total": "Total",
    },
    "de": {
        "title": "Rechnung", "number": "Rechnungsnummer", "date": "Rechnungsdatum",
        "po": "Bestellnummer", "currency": "Währung", "description": "Beschreibung",
        "quantity": "Menge", "unit_price": "Einzelpreis", "amount": "Betrag",
        "subtotal": "Zwischensumme", "tax": "MwSt.", "total": "Gesamtbetrag",
    },
}
PRODUCTS = (
    ("Desk lamp", "Schreibtischlampe"),
    ("Shipping box", "Versandkarton"),
    ("Cable organizer", "Kabelhalter"),
    ("Document tray", "Ablagefach"),
    ("Label roll", "Etikettenrolle"),
    ("Packing tape", "Klebeband"),
    ("Storage bin", "Aufbewahrungsbox"),
    ("Clipboard", "Klemmbrett"),
)
FAULTS = ("wrong_total",) * 3 + ("missing_po",) * 3 + ("unknown_po",) * 2 + (
    "duplicate_invoice_number",
) * 2
PO_FIELDS = ("po_number", "vendor", "currency", "subtotal", "tax", "total")


@dataclass(frozen=True)
class LineItem:
    description: str
    quantity: int
    unit_price: Decimal
    amount: Decimal


@dataclass(frozen=True)
class Invoice:
    vendor: str
    invoice_number: str
    date: date
    currency: str
    line_items: list[LineItem]
    subtotal: Decimal
    tax: Decimal
    total: Decimal
    po_number: str | None
    fault_type: str | None = None


def make_invoice(index: int, language: str, currency: str, fake: Faker, rng: Random) -> Invoice:
    product_language = int(language == "de")
    descriptions = rng.sample(PRODUCTS, rng.randint(3, 8))
    items = []
    for product in descriptions:
        quantity = rng.randint(1, 15)
        price = rng.randint(350, 24_995) * CENT
        items.append(LineItem(product[product_language], quantity, price, quantity * price))

    subtotal = sum((item.amount for item in items), Decimal("0.00"))
    rate = Decimal("0.19") if language == "de" else Decimal("0.075")
    tax = (subtotal * rate).quantize(CENT, rounding=ROUND_HALF_UP)
    return Invoice(
        vendor=f"Demo {fake.company()}",
        invoice_number=f"INV-{index + 1:04d}",
        date=date(2025, 1, 1) + timedelta(days=rng.randrange(365)),
        currency=currency,
        line_items=items,
        subtotal=subtotal,
        tax=tax,
        total=subtotal + tax,
        po_number=f"PO-{index + 1:04d}",
    )


def apply_fault(invoice: Invoice, matching_invoice: Invoice, fault: str, offset: Decimal = Decimal("10.00")) -> Invoice:
    if fault == "wrong_total":
        return replace(
            matching_invoice,
            invoice_number=invoice.invoice_number,
            total=matching_invoice.total + offset,
            fault_type=fault,
        )
    if fault == "missing_po":
        return replace(invoice, po_number=None, fault_type=fault)
    if fault == "unknown_po":
        return replace(invoice, po_number=f"UNKNOWN-{invoice.po_number}", fault_type=fault)
    return replace(matching_invoice, fault_type=fault)


def format_money(amount: Decimal, language: str) -> str:
    formatted = f"{amount:,.2f}"
    return formatted.translate(str.maketrans(".,", ",.")) if language == "de" else formatted


def draw_header(pdf: Canvas, invoice: Invoice, labels: dict[str, str], language: str, layout: int) -> None:
    top = PAGE_HEIGHT - MARGIN
    right = PAGE_WIDTH - MARGIN
    accent = HexColor(ACCENTS[layout])
    pdf.setFillColor(accent)
    if layout == 3:
        pdf.rect(MARGIN, top - 76, CONTENT_WIDTH, 76, fill=1, stroke=0)
        pdf.setFillColor(white)

    pdf.setFont("Helvetica-Bold", 25)
    if layout == 1:
        pdf.drawRightString(right, top - 25, labels["title"])
    elif layout == 2:
        pdf.drawCentredString(PAGE_WIDTH / 2, top - 25, labels["title"])
    else:
        title_x = MARGIN + 16 if layout == 3 else MARGIN
        pdf.drawString(title_x, top - 30, labels["title"])

    pdf.setFont("Helvetica-Bold", 12)
    if layout == 2:
        pdf.drawCentredString(PAGE_WIDTH / 2, top - 52, invoice.vendor)
    elif layout == 3:
        pdf.drawString(MARGIN + 16, top - 55, invoice.vendor)
    else:
        pdf.drawString(MARGIN, top - 54 if layout == 0 else top - 23, invoice.vendor)

    visible_date = invoice.date.strftime("%d.%m.%Y") if language == "de" else invoice.date.isoformat()
    details = [f"{labels['number']}: {invoice.invoice_number}", f"{labels['date']}: {visible_date}"]
    if invoice.po_number is not None:
        details.append(f"{labels['po']}: {invoice.po_number}")
    details.append(f"{labels['currency']}: {invoice.currency}")

    pdf.setFillColor(accent)
    pdf.setFont("Helvetica", 10)
    for position, detail in enumerate(details):
        if layout == 0:
            pdf.drawRightString(right, top - 86 - 16 * position, detail)
        elif layout == 1:
            pdf.drawString(MARGIN, top - 68 - 16 * position, detail)
        else:
            x = MARGIN + (position % 2) * CONTENT_WIDTH / 2
            pdf.drawString(x, top - 104 - 17 * (position // 2), detail)


def draw_items(pdf: Canvas, invoice: Invoice, labels: dict[str, str], language: str, layout: int) -> float:
    columns = ("description", "quantity", "unit_price", "amount")
    rows = [[labels[column] for column in columns]]
    rows.extend([
        item.description, str(item.quantity), format_money(item.unit_price, language),
        format_money(item.amount, language),
    ] for item in invoice.line_items)
    table = Table(rows, colWidths=(CONTENT_WIDTH - 245, 55, 95, 95), rowHeights=25)
    accent = HexColor(ACCENTS[layout])
    rules = [
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("LINEBELOW", (0, 0), (-1, 0), 1, accent),
    ]
    if layout in (0, 3):
        rules.extend([
            ("BACKGROUND", (0, 0), (-1, 0), accent),
            ("TEXTCOLOR", (0, 0), (-1, 0), white),
        ])
    if layout in (0, 2):
        rules.append(("ROWBACKGROUNDS", (0, 1), (-1, -1), [HexColor("#F0F3F5"), white]))
    if layout == 3:
        rules.append(("GRID", (0, 1), (-1, -1), 0.4, HexColor("#C2C7D2")))

    table.setStyle(TableStyle(rules))
    _, height = table.wrapOn(pdf, CONTENT_WIDTH, PAGE_HEIGHT)
    bottom = PAGE_HEIGHT - MARGIN - (176, 148, 155, 160)[layout] - height
    table.drawOn(pdf, MARGIN, bottom)
    return bottom


def write_pdf(path: Path, invoice: Invoice, language: str, layout: int) -> None:
    labels = LABELS[language]
    pdf = Canvas(str(path), pagesize=A4, invariant=1)
    pdf.setTitle(f"{labels['title']} {invoice.invoice_number}")
    draw_header(pdf, invoice, labels, language, layout)
    bottom = draw_items(pdf, invoice, labels, language, layout)

    right = MARGIN + 200 if layout == 1 else PAGE_WIDTH - MARGIN
    pdf.setFillColor(HexColor(ACCENTS[layout]))
    for row, field in enumerate(("subtotal", "tax", "total")):
        y = bottom - 27 - 20 * row
        pdf.setFont("Helvetica-Bold" if field == "total" else "Helvetica", 11)
        pdf.drawString(right - 200, y, labels[field])
        amount = format_money(getattr(invoice, field), language)
        pdf.drawRightString(right, y, f"{amount} {invoice.currency}")

    pdf.save()


def generate(output_dir: Path, seed: int = DEFAULT_SEED, *, heldout: bool = False) -> None:
    rng = Random(seed)
    fakers = {"en": Faker("en_US"), "de": Faker("de_DE")}
    for fake in fakers.values():
        fake.seed_instance(seed)

    invoice_dir = output_dir / ("clean" if heldout else "invoices")
    invoice_dir.mkdir(parents=True, exist_ok=True)
    valid_invoices: list[Invoice] = []
    for index in range(50 + len(FAULTS)):
        batch, layout = divmod(index, len(ACCENTS))
        language = ("en", "de")[(layout + batch) % 2]
        currency = ("EUR", "USD")[(layout // 2 + batch) % 2]
        invoice = make_invoice(index, language, currency, fakers[language], rng)
        if heldout and language == "de":
            invoice = replace(invoice, invoice_number=f"RE-2026-{index + 1:04d}")
        if index < 50:
            valid_invoices.append(invoice)
        else:
            # Four batches earlier is valid and has the same layout, language, and currency.
            matching_invoice = valid_invoices[index - 4 * len(ACCENTS)]
            fault = FAULTS[index - 50]
            if heldout and fault == "wrong_total":
                invoice = apply_fault(invoice, matching_invoice, fault, HELDOUT_OFFSETS[index - 50])
            else:
                invoice = apply_fault(invoice, matching_invoice, fault)

        fixture = invoice_dir / f"invoice-{index + 1:03d}-{language}-layout-{layout + 1}"
        write_pdf(fixture.with_suffix(".pdf"), invoice, language, layout)
        payload = json.dumps(asdict(invoice), ensure_ascii=False, indent=2, default=str)
        fixture.with_suffix(".json").write_text(payload + "\n", encoding="utf-8")

    with (output_dir / "purchase_orders.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=PO_FIELDS)
        writer.writeheader()
        writer.writerows({field: getattr(invoice, field) for field in PO_FIELDS} for invoice in valid_invoices)

    if heldout:
        (output_dir / "invoice_numbers.toml").write_text(
            r"patterns = ['INV-\d{4}', 'RE-2026-\d{4}']" + "\n", encoding="utf-8"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--profile", choices=("default", "heldout"), default="default")
    args = parser.parse_args()
    data = Path(__file__).resolve().parent
    heldout = args.profile == "heldout"
    output = args.output_dir or (data / "heldout" if heldout else data)
    seed = args.seed if args.seed is not None else (HELDOUT_SEED if heldout else DEFAULT_SEED)
    generate(output, seed, heldout=heldout)


if __name__ == "__main__":
    main()
