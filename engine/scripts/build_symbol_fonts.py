"""Build the PDF's two symbol fonts (CRL-209) from the Noto project's own releases.

    cd engine && uv run python scripts/build_symbol_fonts.py           # write the subsets
    cd engine && uv run python scripts/build_symbol_fonts.py --check   # rebuild and compare

Each source is a release zip pinned by URL and SHA-256. The subsets are cut with fontTools (the
version in `uv.lock`) from the unhinted TTF, as the vendored Noto Serif and Noto Sans are, with the
timestamp kept, so the same zip and fontTools give the same bytes. The MATH table goes: WeasyPrint
does no math layout. Each subset also keeps those of `SPACES` its source has: a space between two
symbols is shaped in the symbol's font, and without a glyph of its own the PDF fails PDF/A-2
(6.2.11.4.1, 6.2.11.8). Both fonts are under the SIL Open Font License 1.1 with no Reserved Font
Name, so the subsets keep their names; `OFL.txt` carries their copyright lines."""

import argparse
import hashlib
import io
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont

FONTS_DIR = Path(__file__).resolve().parent.parent / "corelata" / "render" / "fonts"

# The spaces kept where the source has them (Symbols 2 has U+0020 and U+00A0 only); other spaces,
# such as the en and em spaces Math has, are shaped in the text font.
SPACES = (0x0020, 0x00A0, 0x2009, 0x200A, 0x202F, 0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF)


@dataclass(frozen=True)
class Source:
    out: str
    url: str
    sha256: str
    member: str
    ranges: tuple[tuple[int, int], ...]
    drop_tables: tuple[str, ...] = ()

    def code_points(self) -> list[int]:
        points = {p for lo, hi in self.ranges for p in range(lo, hi + 1)}
        return sorted(points | set(SPACES))


SOURCES = (
    Source(
        out="NotoSansSymbols2-Subset.ttf",
        url="https://github.com/notofonts/symbols/releases/download/"
        "NotoSansSymbols2-v2.008/NotoSansSymbols2-v2.008.zip",
        sha256="346c930bbe8eb946701a05c54e9c11a2094dee1d93c387bf1771c0a3e335688f",
        member="NotoSansSymbols2/unhinted/ttf/NotoSansSymbols2-Regular.ttf",
        ranges=(
            (0x25A0, 0x25FF),  # Geometric Shapes: ■ ● ◆ ▪ ◦ and the other list bullets
            (0x2600, 0x26FF),  # Miscellaneous Symbols: ☐ ☑ ☒ ★
            (0x2700, 0x27BF),  # Dingbats: ✓ ✔ ✕ ✗ ✘
            (0x2B00, 0x2BFF),  # Miscellaneous Symbols and Arrows
        ),
    ),
    Source(
        out="NotoSansMath-Subset.ttf",
        url="https://github.com/notofonts/math/releases/download/"
        "NotoSansMath-v3.000/NotoSansMath-v3.000.zip",
        sha256="ac351837b41f8a897f020b97fb0f075ad574c1e9669fb5839ada1f92fd748356",
        member="NotoSansMath/unhinted/ttf/NotoSansMath-Regular.ttf",
        ranges=(
            (0x2190, 0x21FF),  # Arrows: → ← ↔ ⇒
            (0x2200, 0x22FF),  # Mathematical Operators: ≤ ≥ ≠ ≈ ∞
            (0x27F0, 0x27FF),  # Supplemental Arrows-A
            (0x2900, 0x297F),  # Supplemental Arrows-B
        ),
        drop_tables=("MATH",),
    ),
)


def fetch(source: Source) -> bytes:
    with urllib.request.urlopen(source.url) as response:
        data = response.read()
    got = hashlib.sha256(data).hexdigest()
    if got != source.sha256:
        raise SystemExit(f"{source.url}: SHA-256 {got}, expected {source.sha256}")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(source.member)


def build(source: Source, ttf: bytes) -> bytes:
    options = subset.Options()
    options.hinting = False
    options.notdef_outline = True
    options.name_IDs = ["*"]
    options.name_languages = ["*"]
    options.drop_tables += list(source.drop_tables)
    font = TTFont(io.BytesIO(ttf), recalcTimestamp=False)
    subsetter = subset.Subsetter(options)
    subsetter.populate(unicodes=source.code_points())
    subsetter.subset(font)
    out = io.BytesIO()
    font.save(out)
    return out.getvalue()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare, write nothing")
    args = parser.parse_args(argv)
    stale = []
    for source in SOURCES:
        data = build(source, fetch(source))
        path = FONTS_DIR / source.out
        digest = hashlib.sha256(data).hexdigest()
        print(f"{source.out}: {len(data)} bytes, sha256 {digest}")
        if args.check:
            if not path.exists() or path.read_bytes() != data:
                stale.append(source.out)
        else:
            path.write_bytes(data)
    if stale:
        print(f"differs from the committed file: {', '.join(stale)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
