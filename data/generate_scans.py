"""Generate reproducible image-only copies of the synthetic invoice corpus."""

import argparse
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from random import Random
from shutil import copyfile

import pymupdf
from PIL import Image, ImageChops, ImageFilter

DATA = Path(__file__).resolve().parent
SEED = 42
HELDOUT_SEED = 2026042


@dataclass(frozen=True)
class Degradation:
    dpi: int
    angle: float
    blur: float
    noise: int
    quality: int


LEVELS = {
    "light": Degradation(150, 0.45, 0.35, 4, 85),
    "medium": Degradation(150, 1.1, 0.7, 10, 60),
    "heavy": Degradation(100, 1.8, 0.95, 16, 40),
}


def render_scan(source: Path, destination: Path, level: Degradation, seed: int) -> None:
    with pymupdf.open(source) as original, pymupdf.open() as scan:
        for page in original:
            rng = Random(f"{seed}/{source.name}/{page.number}")
            pixels = page.get_pixmap(dpi=level.dpi, colorspace=pymupdf.csGRAY, alpha=False)
            image = Image.frombytes("L", (pixels.width, pixels.height), pixels.samples)
            angle = rng.uniform(0.5, 1) * rng.choice((-1, 1)) * level.angle
            image = image.rotate(angle, Image.Resampling.BICUBIC, fillcolor=255)
            image = image.filter(ImageFilter.GaussianBlur(level.blur))
            noise = Image.frombytes("L", image.size, rng.randbytes(image.width * image.height))
            noise = noise.point(lambda x: 128 + round((x / 127.5 - 1) * level.noise))
            image = ImageChops.add(image, noise, offset=-128)
            jpeg = BytesIO()
            image.save(jpeg, format="JPEG", quality=level.quality)
            target = scan.new_page(width=page.rect.width, height=page.rect.height)
            target.insert_image(target.rect, stream=jpeg.getvalue(), keep_proportion=False)
        scan.save(destination, no_new_id=True)


def generate(source: Path = DATA / "invoices", output: Path = DATA / "scans", seed: int = SEED) -> None:
    pdfs = sorted(source.glob("*.pdf"))
    if not pdfs:
        raise ValueError(f"No invoice PDFs in {source}")
    for name, level in LEVELS.items():
        folder = output / name
        folder.mkdir(parents=True, exist_ok=True)
        for pdf in pdfs:
            label = pdf.with_suffix(".json")
            render_scan(pdf, folder / pdf.name, level, seed)
            copyfile(label, folder / label.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("default", "heldout"), default="default")
    parser.add_argument("--seed", type=int)
    args = parser.parse_args()
    if args.profile == "heldout":
        root = DATA / "heldout"
        generate(root / "clean", root, args.seed if args.seed is not None else HELDOUT_SEED)
    else:
        generate(seed=args.seed if args.seed is not None else SEED)


if __name__ == "__main__":
    main()
