"""WebVTT and SubRip transcripts (CRL-151): one unit per cue, its text with markup stripped and a
voice tag's speaker as a prefix, located by the cue's start and end; nothing calls a model."""

import pytest

from corelata.ingest.base import IngestError
from corelata.ingest.registry import ingest_file
from corelata.ingest.units import make_source
from corelata.schema import BlockKind


def _write(tmp_path, name: str, text: str, encoding: str = "utf-8"):
    path = tmp_path / name
    path.write_bytes(text.encode(encoding))
    return path


def _cues(path, **kwargs) -> list[tuple[str, str]]:
    return [(u.locator, u.text) for u in make_source("src1", path, **kwargs).units]


VTT = """\ufeffWEBVTT - Varna port interview
Kind: captions
Language: en

NOTE This comment spans
two lines and is skipped.

STYLE
::cue { color: lime }

REGION
id:fred width:40%

intro
00:01:12.000 --> 00:01:15.500 align:start position:10%
<v Harbour Master>Arrivals rose in <b>August</b>,
<i>mostly</i> grain &amp; coal.</v>

01:16.250 --> 01:18.000
<v.loud Pilot>Three berths<00:01:17.000> were closed.

00:01:20.000 --> 00:01:21.000
<c.yellow>&lt;inaudible&gt;</c>

00:01:22.000 --> 00:01:22.000
<v   >

1:02:03.004 --> 1:02:05.000
Done.
"""


def test_a_webvtt_transcript_gives_one_unit_per_cue_located_by_its_times(tmp_path):
    path = _write(tmp_path, "interview.vtt", VTT.replace("\n", "\r\n"))
    doc = ingest_file(path)
    assert doc.format == "vtt"
    assert {b.kind for b in doc.blocks} == {BlockKind.PARAGRAPH}
    assert _cues(path) == [
        (
            "00:01:12–00:01:15",
            "Harbour Master: Arrivals rose in August,\nmostly grain & coal.",
        ),
        ("00:01:16–00:01:18", "Pilot: Three berths were closed."),
        ("00:01:20–00:01:21", "<inaudible>"),
        ("01:02:03–01:02:05", "Done."),  # the empty cue above gives no unit
    ]


SRT = """1
00:00:01,000 --> 00:00:04,250 X1:100 X2:200 Y1:10 Y2:20
<i>Arrivals rose</i> in
{\\an8}<font color="#ffff00">August.</font>

2
00:00:05.500 --> 00:00:07,000
Grain and coal.
"""


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_a_subrip_transcript_gives_one_unit_per_cue(tmp_path, newline):
    path = _write(tmp_path, "call.srt", SRT.replace("\n", newline))
    assert ingest_file(path).format == "srt"
    assert _cues(path) == [
        ("00:00:01–00:00:04", "Arrivals rose in\nAugust."),
        ("00:00:05–00:00:07", "Grain and coal."),
    ]


def test_a_subrip_cue_without_an_index_is_read(tmp_path):
    path = _write(tmp_path, "bare.srt", "00:00:01,000 --> 00:00:02,000\nHello.\n")
    assert _cues(path) == [("00:00:01–00:00:02", "Hello.")]


@pytest.mark.parametrize(
    ("name", "text", "reason"),
    [
        ("a.vtt", "", "it does not begin with WEBVTT"),
        ("a.vtt", "WEBVTTX\n\n00:01.000 --> 00:02.000\nHi\n", "it does not begin with WEBVTT"),
        ("a.vtt", "1\n00:00:01,000 --> 00:00:02,000\nHi\n", "it does not begin with WEBVTT"),
        ("a.vtt", "WEBVTT\n\nNOTE only a comment\n", "it holds no cues"),
        ("a.srt", "\n\n", "it holds no cues"),
        (
            "a.vtt",
            "WEBVTT\n00:01.000 --> 00:02.000\nHi\n",
            "line 2: a blank line must separate the header from the first cue",
        ),
        ("a.srt", "1\nHello there.\n", "line 1: no cue timing"),
        ("a.srt", "Hello there.\n", "line 1: no cue timing"),
        ("a.srt", "1\n00:00:01 --> 00:00:02\nHi\n", "line 2: bad cue timing"),
        ("a.srt", "00:61:00,000 --> 00:62:00,000\nHi\n", "line 1: bad cue timing"),
        ("a.vtt", "WEBVTT\n\n00:01.000 -> 00:02.000\nHi\n", "line 3: no cue timing"),
        (
            "a.vtt",
            "WEBVTT\n\n00:05.000 --> 00:02.000\nHi\n",
            "line 3: the cue ends before it starts",
        ),
        ("a.srt", "1\n00:00:01,000 --> 00:00:02,000\nHi\n\nstray line\n", "line 5: no cue timing"),
        ("a.srt", "1\n00:00:01,000 --> 00:00:02,000\nHi\x00\n", "it holds binary data"),
    ],
)
def test_a_malformed_transcript_is_refused(tmp_path, name, text, reason):
    kind = "WebVTT" if name.endswith(".vtt") else "SubRip"
    path = _write(tmp_path, name, text)
    with pytest.raises(IngestError) as caught:
        ingest_file(path)
    assert str(caught.value) == f"{name} is not a readable {kind} file ({reason})"


def test_a_transcript_not_in_utf8_is_refused(tmp_path):
    path = _write(tmp_path, "latin.srt", "1\n00:00:01,000 --> 00:00:02,000\nCafé\n", "latin-1")
    with pytest.raises(IngestError, match=r"^latin\.srt is not valid UTF-8 \(byte \d+\)"):
        ingest_file(path)


def test_a_transcript_whose_cues_are_all_empty_has_no_usable_text(tmp_path):
    path = _write(tmp_path, "empty.vtt", "WEBVTT\n\n00:01.000 --> 00:02.000\n<i></i>\n")
    with pytest.raises(IngestError, match=r"^empty\.vtt contains no usable text$"):
        ingest_file(path)


def test_a_transcript_stops_reading_at_the_unit_cap(tmp_path):
    """CRL-177: the reader refuses the cue past the cap as it reaches it."""
    cues = "".join(f"{i}\n00:00:0{i},000 --> 00:00:0{i},500\nLine {i}.\n\n" for i in range(1, 5))
    path = _write(tmp_path, "long.srt", cues)
    assert len(_cues(path, max_units=4)) == 4
    with pytest.raises(IngestError, match=r"^long\.srt holds more than 3 units"):
        ingest_file(path, max_units=3)


def test_unclosed_brackets_are_read_in_linear_time(tmp_path):
    """A cue line of many unclosed `<`, `<v ` or `{\\` is kept as written, and read at once: a tag
    pattern that rescanned the rest of the line from each bracket took hours on a 1 MB line."""
    n = 100_000
    for line in ("<" * n, "<v" + " " * n, "<v." + "a" * n, "{\\" * n, "{\\" + "<" * n):
        path = _write(tmp_path, "long.srt", f"1\n00:00:01,000 --> 00:00:02,000\n{line}\n")
        [(_, text)] = _cues(path)
        assert text == " ".join(line.split())


def test_brackets_inside_a_tag_leave_the_outer_ones_as_text(tmp_path):
    path = _write(tmp_path, "a.vtt", "WEBVTT\n\n00:01.000 --> 00:02.000\n<<b>x> {{\\an8}y}\n")
    assert _cues(path) == [("00:00:01–00:00:02", "<x> {y}")]


def test_an_hour_field_of_more_than_nine_digits_is_a_bad_timing(tmp_path):
    path = _write(tmp_path, "a.srt", f"1\n{'9' * 5000}:00:01,000 --> 00:00:02,000\nHi\n")
    with pytest.raises(IngestError, match=r"^a\.srt is not a readable SubRip file \(line 2: bad"):
        ingest_file(path)


def test_youtube_captions_with_a_space_line_before_the_text_are_read(tmp_path):
    """yt-dlp's auto-captions put a line of one space between a cue's timing and its text: only an
    empty line ends a WebVTT cue, so the text stays the cue's, its inline timestamps and <c> tags
    stripped."""
    path = _write(
        tmp_path,
        "auto.vtt",
        "WEBVTT\nKind: captions\nLanguage: en\n\n"
        "00:00:00.160 --> 00:00:02.389 align:start position:0%\n \n"
        "hello<00:00:00.480><c> everyone</c>\n\n"
        "00:00:02.389 --> 00:00:04.000 align:start position:0%\n \n \n",
    )
    assert _cues(path) == [("00:00:00–00:00:02", "hello everyone")]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (
            "gaps.vtt",
            "WEBVTT\n \n00:01.000 --> 00:02.000\nOne.\n \n00:03.000 --> 00:04.000\nTwo.\n",
        ),
        (
            "gaps.vtt",
            "WEBVTT\n\na\n00:01.000 --> 00:02.000\nOne.\n\t\nb\n00:03.000 --> 00:04.000\nTwo.",
        ),
        (
            "gaps.srt",
            "1\n00:00:01,000 --> 00:00:02,000\nOne.\n  \n2\n00:00:03,000 --> 00:00:04,000\nTwo.",
        ),
    ],
)
def test_separator_lines_holding_only_spaces_still_split_cues(tmp_path, name, text):
    assert _cues(_write(tmp_path, name, text)) == [
        ("00:00:01–00:00:02", "One."),
        ("00:00:03–00:00:04", "Two."),
    ]


def test_a_space_line_inside_a_cue_after_a_note_is_no_cue(tmp_path):
    """Only a cue continues past a whitespace-only line: text after a skipped NOTE is refused."""
    path = _write(tmp_path, "n.vtt", "WEBVTT\n\nNOTE a comment\n \nstray text\n")
    with pytest.raises(IngestError, match=r"\(line 5: no cue timing\)$"):
        ingest_file(path)


def test_a_character_reference_past_any_code_point_reads_as_a_replacement(tmp_path):
    """html.unescape cannot read a decimal reference of over 4,300 digits; nor can any code point
    use more than 7, so such a reference reads as U+FFFD rather than failing the file."""
    huge = "&#" + "9" * 5000 + ";"
    text = f"1\n00:00:01,000 --> 00:00:02,000\nA {huge} B &#65; &#12345678\n"
    assert _cues(_write(tmp_path, "refs.srt", text)) == [("00:00:01–00:00:02", "A � B A �")]
