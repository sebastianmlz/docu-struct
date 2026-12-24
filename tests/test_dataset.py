"""Check the synthetic dataset without running an extractor."""

import json
import runpy
import sys
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw, ImageStat

from docustruct.schemas.document import CENSORED_SENTINEL, DocumentExtractionResult
from docustruct.services.table_joiner import join_tables


def generate(monkeypatch: pytest.MonkeyPatch, output: Path, *options: str) -> dict[str, bytes]:
    script = Path(__file__).parents[1] / "scripts" / "generate_dataset.py"
    monkeypatch.setattr(sys, "argv", [str(script), str(output), *options])
    runpy.run_path(str(script), run_name="__main__")
    return {file.name: file.read_bytes() for file in output.iterdir()}


def test_dataset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = generate(monkeypatch, tmp_path / "clean")
    assert files == generate(monkeypatch, tmp_path / "repeat")
    scans = generate(monkeypatch, tmp_path / "scan", "--scan")
    assert scans == generate(monkeypatch, tmp_path / "repeat scan", "--scan")
    manifest = json.loads(files["manifest.json"])
    assert manifest["version"] == 1
    assert manifest["scan"] is False
    assert json.loads(scans["manifest.json"]) == {**manifest, "scan": True}
    cases = {}
    for item in manifest["documents"]:
        pdf, expected = item["pdf"], item["expected"]
        assert files[expected] == scans[expected]
        assert files[pdf] != scans[pdf]
        case = DocumentExtractionResult.model_validate_json(files[expected])
        assert case.filename == pdf
        assert case.document_id == item["id"]
        assert 1 <= case.total_pages == len(case.pages) <= 10
        for dataset in (files, scans):
            with pdfium.PdfDocument(dataset[pdf]) as document:
                assert len(document) == case.total_pages
                for page in document:
                    assert page.render().to_pil().convert("L").getextrema()[0] < 100
        assert join_tables(case.pages) == (case.unified_tables, [])
        cases[case.document_id] = case

    assert cases["split"].total_pages == 2
    assert len(cases["split"].unified_tables[0].rows) == 12
    assert cases["wide"].unified_tables[0].rows[1] == ["Gold", "22", "30", "29", "27", "19", "25"]
    assert [t.caption for t in cases["adjacent"].unified_tables] == ["Orders", "Returns"]
    assert cases["redacted"].has_censored_content
    assert cases["redacted"].unified_tables[0].rows[0] == ["North", CENSORED_SENTINEL, "6"]
    assert cases["credential"].extracted_credentials[0].id_number == "TEST-042"
    signature = cases["signed"].extracted_signatures[0]
    assert signature.has_physical_signature and signature.has_stamp_or_seal


def test_visible_marks_and_scan_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clean = generate(monkeypatch, tmp_path / "clean")
    scanned = generate(monkeypatch, tmp_path / "scanned", "--scan")

    def page(pdf: bytes) -> Image.Image:
        with pdfium.PdfDocument(pdf) as document:
            return document[0].render(scale=120 / 72).to_pil().convert("L")

    card = page(clean["credential.pdf"])
    assert ImageStat.Stat(card.crop((200, 290, 250, 340))).extrema[0][1] < 150  # Portrait
    assert ImageStat.Stat(card.crop((365, 230, 745, 510))).extrema[0][0] < 50  # Card text
    signed = page(clean["signed.pdf"])
    assert ImageStat.Stat(signed.crop((130, 310, 415, 425))).extrema[0][0] < 60  # Signature strokes
    assert ImageStat.Stat(signed.crop((600, 285, 710, 315))).extrema[0][0] < 90  # Seal rim
    assert ImageStat.Stat(signed.crop((570, 390, 740, 440))).extrema[0][0] < 90  # Seal text

    original = page(clean["redacted.pdf"])
    scan = page(scanned["redacted.pdf"])
    assert ImageStat.Stat(original.crop((350, 240, 535, 265))).extrema[0][1] < 10
    background = ImageStat.Stat(scan.crop((100, 500, 800, 1000)))
    assert 180 < background.mean[0] < 210  # Reduced contrast
    assert background.stddev[0] > 2  # Noise on blank paper

    # The right edge of the black bar rises when the page rotates.
    left = ImageStat.Stat(scan.crop((350, 229, 370, 232))).mean[0]
    right = ImageStat.Stat(scan.crop((530, 229, 550, 232))).mean[0]
    assert left - right > 60


@pytest.mark.parametrize("options", [(), ("--scan",)])
def test_printed_tables_match_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: tuple[str, ...]
) -> None:
    printed: list[str] = []
    draw_text = ImageDraw.ImageDraw.text

    def record_text(self, xy, text, *args, **kwargs):
        printed.append(text)
        return draw_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record_text)
    files = generate(monkeypatch, tmp_path, *options)
    expected = []
    for item in json.loads(files["manifest.json"])["documents"]:
        case = DocumentExtractionResult.model_validate_json(files[item["expected"]])
        for page in case.pages:
            for block in page.blocks:
                if table := block.table_data:
                    expected.extend([table.caption, *table.headers])
                    expected.extend(cell for row in table.rows for cell in row if cell != CENSORED_SENTINEL)
    assert [value for value in printed if value in expected] == expected
    assert CENSORED_SENTINEL not in printed
