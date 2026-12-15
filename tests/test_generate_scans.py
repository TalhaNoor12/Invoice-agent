from pathlib import Path

import pymupdf

from data.generate_scans import LEVELS, generate


def test_scans_preserve_pages_labels_and_seed(tmp_path: Path) -> None:
    source = tmp_path / "clean"
    source.mkdir()
    with pymupdf.open() as doc:
        for width in (216, 288):
            doc.new_page(width=width, height=144).insert_text((12, 40), "Synthetic invoice")
        doc.save(source / "invoice.pdf")
    (source / "invoice.json").write_bytes(b'{"label": "paired"}\n')
    for name in ("first", "second"):
        generate(source, tmp_path / name)
    for name, level in LEVELS.items():
        first = tmp_path / "first" / name / "invoice.pdf"
        assert first.read_bytes() == (tmp_path / "second" / name / first.name).read_bytes()
        assert first.with_suffix(".json").read_bytes() == (source / "invoice.json").read_bytes()
        with pymupdf.open(first) as doc:
            assert len(doc) == 2
            for width, page in zip((216, 288), doc, strict=True):
                assert page.rect == pymupdf.Rect(0, 0, width, 144)
                assert page.get_text() == ""
                image, = page.get_images()
                assert image[2:4] == (width * level.dpi // 72, 144 * level.dpi // 72)


def test_heldout_sets_share_labels_and_have_varied_faults() -> None:
    import csv
    from decimal import Decimal

    from evals.run import load_fixtures
    from invoice_agent.identity import format_failure

    root = Path(__file__).resolve().parents[1] / "data" / "heldout"
    fixtures = load_fixtures(root / "clean")
    assert len(fixtures) == 60
    assert {invoice.invoice_number.split("-")[0] for _, invoice, _ in fixtures} == {"INV", "RE"}
    assert all(format_failure(invoice.invoice_number, invoice.vendor, root / "invoice_numbers.toml") is None
               for _, invoice, _ in fixtures)
    with (root / "purchase_orders.csv").open() as stream:
        po_totals = {row["po_number"]: Decimal(row["total"]) for row in csv.DictReader(stream)}
    assert {invoice.total - po_totals[invoice.po_number] for _, invoice, fault in fixtures if fault == "wrong_total"} == {
        Decimal("25.50"), Decimal("-3.00"), Decimal("1200"),
    }
    for level in LEVELS:
        assert len(list((root / level).glob("*.pdf"))) == len(fixtures)
        for pdf, _, _ in fixtures:
            label = pdf.with_suffix(".json")
            assert (root / level / label.name).read_bytes() == label.read_bytes()
            with pymupdf.open(root / level / pdf.name) as doc:
                assert all(page.get_images() and not page.get_text() for page in doc)
