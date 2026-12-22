"""CRL-278: what a report says about how a source was turned into text, from ingest's record and
the analyst's statement, never from a model."""

import pytest

from corelata.processing import derived_processing, names_tool, processing_statement
from corelata.schema import SourceStatement
from corelata.testing.sources import coglossa_source, text_source

WHISPER = SourceStatement(processing="transcribed with Whisper large-v3")


def _file(format_: str = "pdf", stated: SourceStatement | None = None, **provenance):
    return text_source("src1", "Text.").model_copy(
        update={
            "format": format_,
            "provenance": provenance,
            "stated": stated or SourceStatement(),
        }
    )


def _coglossa(format_: str = "coglossa", **provenance):
    return coglossa_source("src1").model_copy(
        update={"format": format_, "provenance": {"coglossa_run_id": "run-42", **provenance}}
    )


@pytest.mark.parametrize(
    ("source", "text"),
    [
        (
            _file(ocr_pages=[1, 2, 4], ocr_engine="Tesseract 5.3.0", ocr_languages=["eng", "fra"]),
            "text recovered by OCR (3 pages), Tesseract 5.3.0, languages eng, fra",
        ),
        (
            _file("png", ocr_pictures=["image"], ocr_engine="Tesseract", ocr_languages=["eng"]),
            "text recovered by OCR (1 picture), Tesseract, language eng",
        ),
        # stored before the engine was recorded: Tesseract is the only engine there was
        (
            _file(ocr_pages=[1], ocr_languages=["eng"]),
            "text recovered by OCR (1 page), Tesseract, language eng",
        ),
        (_file(ocr_pages=[1], ocr_languages="eng"), "text recovered by OCR (1 page), Tesseract"),
        (
            _coglossa(coglossa_version="0.6.0", coglossa_models=["qwen3", "gemma3"]),
            "translated by Coglossa 0.6.0, Coglossa run run-42, models qwen3, gemma3",
        ),
        (
            _coglossa(coglossa_version="0.6.0"),
            "translated by Coglossa 0.6.0, Coglossa run run-42, models not recorded",
        ),
        (
            _coglossa("coglossa-guide", coglossa_version="0.6.0", coglossa_models=["qwen3"]),
            "translation guide written by Coglossa 0.6.0, Coglossa run run-42, model qwen3",
        ),
        (
            _coglossa("coglossa-guide", part="guide"),
            "translation guide written by Coglossa (version not recorded), Coglossa run run-42, "
            "models not recorded",
        ),
        (_file("vtt"), "transcript; how it was transcribed is not recorded"),
        (_file("srt"), "transcript; how it was transcribed is not recorded"),
        (_file("vtt", WHISPER), "transcript"),
        (_file("txt"), ""),
        (_file("txt", WHISPER), ""),
    ],
)
def test_the_derived_text_of_each_kind_of_source(source, text):
    assert derived_processing(source) == text


def test_the_statement_joins_the_derived_text_and_the_analysts():
    assert processing_statement(_file("txt")) == ""
    assert processing_statement(_file("txt", WHISPER)) == "transcribed with Whisper large-v3"
    assert processing_statement(_file("vtt", WHISPER)) == (
        "transcript; transcribed with Whisper large-v3"
    )


def test_text_from_an_export_is_kept_to_one_short_line():
    """A Coglossa export is a file anyone can write: its run id and version are cut to a length
    and lose their line breaks and control characters."""
    source = _coglossa(
        coglossa_run_id="run\n42\x00", coglossa_version="9" * 500, coglossa_models=["a\r\nb", 7]
    )
    text = derived_processing(source)
    assert text == f"translated by Coglossa {'9' * 99}…, Coglossa run run 42, model a b"


def test_only_a_transcript_nobody_described_names_no_tool():
    assert not names_tool(_file("vtt")) and not names_tool(_file("srt"))
    assert names_tool(_file("vtt", WHISPER))
    assert names_tool(_file(ocr_pages=[1])) and names_tool(_coglossa())
    assert names_tool(_file("txt"))
