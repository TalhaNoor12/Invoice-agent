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
