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


def _notices(path) -> list[tuple[str, int]]:
    return [(n.code.value, n.count) for n in ingest_file(path).notices]


CAFE = "1\n00:00:01,000 --> 00:00:02,000\nCafé, naïve “quote”\n"


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_a_utf16_transcript_with_a_byte_order_mark_is_read(tmp_path, encoding):
    """CRL-296: subtitle tools on Windows save as "Unicode", UTF-16 with a mark."""
    path = _write(tmp_path, "wide.srt", "\ufeff" + CAFE.replace("\n", "\r\n"), encoding)
    assert _cues(path) == [("00:00:01–00:00:02", "Café, naïve “quote”")]
    assert _notices(path) == []
    vtt = _write(tmp_path, "wide.vtt", "\ufeffWEBVTT\n\n00:01.000 --> 00:02.000\nHi\n", encoding)
    assert _cues(vtt) == [("00:00:01–00:00:02", "Hi")]


def test_a_cut_off_utf16_transcript_is_refused(tmp_path):
    path = tmp_path / "cut.srt"
    path.write_bytes(("\ufeff" + CAFE).encode("utf-16-le")[:-1])
    with pytest.raises(IngestError, match=r"^cut\.srt is not valid UTF-16 \(byte \d+\); re-save"):
        ingest_file(path)


@pytest.mark.parametrize(
    "raw",
    [
        CAFE.encode("utf-16-le"),  # no mark, so nothing says it is UTF-16
        "1\n00:00:01,000 --> 00:00:02,000\nHi\n".encode("utf-16-le"),  # valid UTF-8, with NULs
        ("\ufeff" + CAFE).encode("utf-32-le"),  # starts with the UTF-16 mark's two bytes
        CAFE.encode("cp1252") + b"\x00",
    ],
)
def test_a_transcript_holding_nul_is_refused_in_any_encoding(tmp_path, raw):
    path = tmp_path / "nul.srt"
    path.write_bytes(raw)
    with pytest.raises(IngestError, match=r"SubRip file \(it holds binary data\)$"):
        ingest_file(path)


def test_a_windows_1252_transcript_is_read_and_says_so(tmp_path):
    """CRL-296: as the EML reader does (CRL-229), and the analyst is told which charset was
    assumed, because a Cyrillic or Polish file would read as the wrong letters."""
    path = _write(tmp_path, "cafe.srt", CAFE, "cp1252")
    assert _cues(path) == [("00:00:01–00:00:02", "Café, naïve “quote”")]
    [notice] = ingest_file(path).notices
    assert (notice.code.value, notice.count) == ("charset_assumed", 4)
    assert notice.text == (
        "4 characters outside plain ASCII were read as Windows-1252, because the file is not "
        "UTF-8 (if they look wrong, re-save the file as UTF-8)"
    )
    one = _write(tmp_path, "one.srt", CAFE.split("Caf")[0] + "Café\n", "cp1252")
    assert ingest_file(one).notices[0].text.startswith("1 character outside plain ASCII was read")


def test_a_byte_windows_1252_does_not_map_is_counted_as_unreadable(tmp_path):
    path = tmp_path / "odd.srt"
    path.write_bytes(b"1\n00:00:01,000 --> 00:00:02,000\nCaf\xe9 \x81 &#0;\n")
    assert _cues(path) == [("00:00:01–00:00:02", "Café \ufffd \ufffd")]
    unreadable, assumed = ingest_file(path).notices
    assert (unreadable.code.value, unreadable.count) == ("unreadable_characters", 1)
    assert unreadable.text == (
        "1 character could not be read and shows as a replacement mark (the file is not UTF-8, "
        "and Windows-1252 has no character for it)"
    )
    assert (assumed.code.value, assumed.count) == ("charset_assumed", 1)
    path.write_bytes(b"1\n00:00:01,000 --> 00:00:02,000\nHi \x81\n")
    assert _notices(path) == [("unreadable_characters", 1)]  # nothing was read by the guess


def test_a_utf8_transcript_with_a_stray_byte_keeps_its_other_characters(tmp_path):
    """Never re-read whole as Windows-1252, which would turn each `é` into two wrong letters. A
    mark that was in the file already is not counted."""
    path = tmp_path / "stray.srt"
    path.write_bytes((CAFE.rstrip() + " \ufffd ").encode("utf-8-sig") + b"\xe9\n")
    assert _cues(path) == [("00:00:01–00:00:02", "Café, naïve “quote” \ufffd \ufffd")]
    [notice] = ingest_file(path).notices
    assert (notice.code.value, notice.count) == ("unreadable_characters", 1)
    assert "(the file is UTF-8 with bytes that are not)" in notice.text


def test_an_accidental_utf8_pair_does_not_make_a_windows_1252_file_utf8(tmp_path):
    """`É…` in Windows-1252 is also one UTF-8 character; the other letters show the file is not."""
    text = "1\n00:00:01,000 --> 00:00:02,000\nÉTÉ… L’ÉCOLE FERMÉE\n"
    path = _write(tmp_path, "caps.srt", text, "cp1252")
    assert _cues(path) == [("00:00:01–00:00:02", "ÉTÉ… L’ÉCOLE FERMÉE")]
    assert _notices(path) == [("charset_assumed", 6)]


def test_a_utf8_mark_is_dropped_before_the_fallback(tmp_path):
    path = tmp_path / "mark.vtt"
    path.write_bytes(b"\xef\xbb\xbfWEBVTT\n\n00:01.000 --> 00:02.000\nCaf\xe9\n")
    assert _cues(path) == [("00:00:01–00:00:02", "Café")]


def test_cues_that_would_share_a_locator_keep_their_milliseconds(tmp_path):
    """CRL-296: overlapping cues within the same seconds each have a place of their own; every
    other locator keeps its form. An empty cue gives no unit, so it takes no locator."""
    path = _write(
        tmp_path,
        "same.vtt",
        "WEBVTT\n\n00:01.000 --> 00:02.000\nOne.\n\n00:01.100 --> 00:02.900\nTwo.\n\n"
        "00:01.100 --> 00:01.900\nThree.\n\n00:03.250 --> 00:04.000\nFour.\n\n"
        "00:03.500 --> 00:04.000\n<i></i>\n\n1:00:05.007 --> 1:00:06.000\nFive.\n\n"
        "1:00:05.007 --> 1:00:06.000\nSix.\n",
    )
    assert _cues(path) == [
        ("00:00:01.000–00:00:02.000", "One."),
        ("00:00:01.100–00:00:02.900", "Two."),
        ("00:00:01–00:00:01", "Three."),
        ("00:00:03–00:00:04", "Four."),
        ("01:00:05.007–01:00:06.000", "Five."),
        ("01:00:05.007–01:00:06.000", "Six."),  # exactly the same times: the same place
    ]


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
