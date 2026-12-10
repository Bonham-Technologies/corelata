"""CRL-186: the app image reads an XLSX workbook and a PPTX deck with no network. It builds one
small file of each with the image's own openpyxl and python-pptx, reads them with Corelata's
readers and checks every unit, a hidden sheet's row and a hidden slide's text included:
    python3 office_smoke.py
check-app-image.sh pipes it into the image; it also runs against a source checkout's engine
environment (cd engine && uv run python ../deploy/tests/office_smoke.py). Exit 0 on success."""

import tempfile
from pathlib import Path

import openpyxl
from pptx import Presentation
from pptx.util import Inches

from corelata.ingest.units import make_source


def workbook(path: Path) -> Path:
    wb = openpyxl.Workbook()
    ports = wb.active
    ports.title = "Ports"
    ports.append(["port", "tonnes"])
    ports.append(["Varna", 1200])
    notes = wb.create_sheet("Notes")
    notes.append(["note"])
    notes.append(["Provisional."])
    notes.sheet_state = "hidden"
    wb.save(path)
    return path


def deck(path: Path) -> Path:
    prs = Presentation()
    first = prs.slides.add_slide(prs.slide_layouts[1])  # Title and Content
    first.shapes.title.text = "Port activity"
    first.placeholders[1].text_frame.text = "Arrivals rose."
    second = prs.slides.add_slide(prs.slide_layouts[6])  # Blank
    box = second.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    box.text_frame.text = "Draft."
    second._element.set("show", "0")  # hidden from the slide show
    prs.save(path)
    return path


def units(path: Path) -> list[tuple[str, bool]]:
    return [(u.text, bool(u.meta.get("hidden"))) for u in make_source("src1", path).units]


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        sheet = units(workbook(Path(tmp, "ports.xlsx")))
        slides = units(deck(Path(tmp, "brief.pptx")))
    expected_sheet = [("port: Varna; tonnes: 1200", False), ("note: Provisional.", True)]
    expected_slides = [("Port activity", False), ("Arrivals rose.", False), ("Draft.", True)]
    if sheet != expected_sheet:
        raise SystemExit(f"office smoke: the XLSX was not read as expected: {sheet}")
    if slides != expected_slides:
        raise SystemExit(f"office smoke: the PPTX was not read as expected: {slides}")
    print(f"office smoke: XLSX {len(sheet)} units, PPTX {len(slides)} units, hidden ones marked")


if __name__ == "__main__":
    main()
