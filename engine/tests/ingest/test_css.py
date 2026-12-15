"""CRL-210: the inline-style reader behind the hidden-text screen, against CSS Syntax Level 3
and the computed values the screen needs."""

import time

import pytest

from corelata.ingest import css
from corelata.ingest.css import Block, Token, cascade, font_sizes, hides, read_style, tokenize


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("a\\", [Token("ident", "a�")]),
        ("\\0 x", [Token("ident", "�x")]),
        ("\\110000", [Token("ident", "�")]),
        ("\\D800", [Token("ident", "�")]),
        ("\\41 \\42", [Token("ident", "AB")]),
        ("\\\n", [Token("delim", "\\"), Token("ws", "\n")]),
        ("'a\nb'", [Token("bad-string"), Token("ws", "\n"), Token("ident", "b"), Token("string")]),
        ("'a\\\nb'", [Token("string", "ab")]),
        ("'a\\'b'", [Token("string", "a'b")]),
        ("'a\\", [Token("string", "a")]),
        ("'open", [Token("string", "open")]),
        ("url( a\\)b )", [Token("url", "a)b")]),
        ("url(a b)", [Token("bad-url")]),
        ('url(a"b) c', [Token("bad-url"), Token("ws", " "), Token("ident", "c")]),
        ("url(a\\\nb)", [Token("bad-url")]),
        ("url(a\\)b x\\))", [Token("bad-url")]),
        ("url(a", [Token("url", "a")]),
        ("url(a ", [Token("url", "a")]),
        (
            "URL(  'a')",
            [Token("function", "url"), Token("ws", " "), Token("string", "a"), Token(")")],
        ),
        ("-->", [Token("cdc")]),
        ("<!--", [Token("cdo")]),
        ("<a", [Token("delim", "<"), Token("ident", "a")]),
        ("#a1", [Token("hash", "a1")]),
        ("# ", [Token("delim", "#"), Token("ws", " ")]),
        ("@media", [Token("at", "media")]),
        ("@1", [Token("delim", "@"), Token("number", "", 1.0)]),
        ("-.5e+2px", [Token("dimension", "px", -50.0)]),
        ("+.5", [Token("number", "", 0.5)]),
        ("1e", [Token("dimension", "e", 1.0)]),
        ("50%", [Token("percentage", "", 50.0)]),
        ("--x", [Token("ident", "--x")]),
        ("-\\61", [Token("ident", "-a")]),
        ("- a", [Token("delim", "-"), Token("ws", " "), Token("ident", "a")]),
        ("a/*x*/b/*", [Token("ident", "a"), Token("ident", "b")]),
        ("\r\n\f\x00", [Token("ws", "\n\n"), Token("ident", "�")]),
    ],
)
def test_tokenizer_follows_css_syntax(text, tokens):
    assert tokenize(text) == tokens


def test_unclosed_blocks_run_to_the_end_and_a_stray_closer_is_a_token():
    style = read_style("a:f([x;y)];b:1")
    assert [d.name for d in style.declarations] == ["a"]
    value = style.declarations[0].value
    assert value[0].kind == "function"
    bracket = Block("[", "", (Token("ident", "x"), Token(";"), Token("ident", "y"), Token(")")))
    rest = (Token(";"), Token("ident", "b"), Token(":"), Token("number", "", 1.0))
    assert value[0].content == (bracket, *rest)
    assert not style.ambiguous


@pytest.mark.parametrize(
    ("style", "names", "important", "ambiguous"),
    [
        ("A:1 ! IMPORTANT ; --B:2", ["a", "--B"], [True, False], False),
        ("a:1 important", ["a"], [False], False),
        ("a:!important", ["a"], [True], False),
        ("a:(!) important", ["a"], [False], False),
        ("a b:1;c:2", ["c"], [False], False),
        ("1:2;c:2", ["c"], [False], False),
        ("a", [], [], False),
        ("a:1}", ["a"], [False], True),
        ("x{}a:1", ["a"], [False], True),
    ],
)
def test_declarations(style, names, important, ambiguous):
    read = read_style(style)
    assert [d.name for d in read.declarations] == names
    assert [d.important for d in read.declarations] == important
    assert read.ambiguous is ambiguous


def _size(style: str, parent: float = 16.0, root: float = 16.0) -> float | None:
    return cascade(font_sizes(read_style(style), parent, root))


@pytest.mark.parametrize(
    ("style", "px"),
    [
        ("font-size:12pt", 16.0),
        ("font-size:1in", 96.0),
        ("font-size:2em", 32.0),
        ("font-size:2ex", 16.0),
        ("font-size:1rlh", 0.0),
        ("font-size:1lh", 0.0),
        ("font-size:1svw", 3.2),
        ("font-size:calc(14px + 0.5vw)", 15.6),
        ("font-size:calc(100vw - 999px)", 0.0),
        ("font-size:50%", 8.0),
        ("font-size:x-large", 24.0),
        ("font-size:larger", 19.2),
        ("font-size:math", 16.0),
        ("font-size:initial", 16.0),
        ("font-size:revert-layer", 16.0),
        ("font-size:1deg", None),
        ("font-size:1px 2px", None),
        ("font-size:'1px'", None),
        ("font-size:bogus", None),
        ("font-size:f(1px)", None),
        ("font-size:calc(2px * 3)", 6.0),
        ("font-size:calc(3 * 2px)", 6.0),
        ("font-size:calc(12px / 2)", 6.0),
        ("font-size:calc(1px / 0)", 1e9),
        ("font-size:calc(-1px / 0)", 0.0),
        ("font-size:calc(1px * infinity)", 1e9),
        ("font-size:1e400px", 1e9),
        ("font-size:calc(1px * pi)", 3.141592653589793),
        ("font-size:calc(1px * nan)", 0.0),
        ("font-size:calc((1px + 1px) * 2)", 4.0),
        ("font-size:calc(1px * calc(2))", 2.0),
        ("font-size:max(1px, 2px, 3px)", 3.0),
        ("font-size:min(1px, nan * 1px)", 0.0),
        ("font-size:clamp(1px, 5px, 3px)", 3.0),
        ("font-size:clamp(1px, 5px)", 0.0),
        ("font-size:max(1px, 2)", 0.0),
        ("font-size:calc(2)", 0.0),
        ("font-size:calc(1px + 1)", 0.0),
        ("font-size:calc(1px * 1px)", 0.0),
        ("font-size:calc(1px / 1px)", 0.0),
        ("font-size:calc(1px 1px)", 0.0),
        ("font-size:calc()", 0.0),
        ("font-size:calc(1px + [2px])", 0.0),
        ("font-size:calc(1px + f(2px))", 0.0),
        ("font-size:calc(1px + 'a')", 0.0),
        ("font-size:calc(1px + 1foo)", 0.0),
        ("font-size:calc(1px +(2px))", 0.0),
        ("font-size:abs(-1px)", 0.0),
        ("font-size:calc(" + "1px + " * 50 + "1px)", 51.0),
        ("font-size:calc(" + "1px + " * 200 + "1px)", 0.0),
        ("font-size:calc((" + "1px + " * 200 + "1px))", 0.0),
        ("font:13px a;font-size:2em !important;font:14px a", 32.0),
        ("font:1em/normal a", 16.0),
        ("font:1em/1.2 a", 16.0),
        ("font:1em/12px a", 16.0),
        ("font:1em/calc(2px) a", 16.0),
        ("font:1em/-1 a", None),
        ("font:1em/-1px a", None),
        ("font:1em/bogus a", None),
        ("font:1em/'1' a", None),
        ("font:1em/ ", None),
        ("font:normal normal normal normal normal 1em a", None),
        ("font:initial", 16.0),
        ("font:13px initial", None),
        ("font:13px inherit", None),
        ("font:inherit 13px a", None),
        ("font:13px 'a' 'b'", None),
        ("font:13px a 'b'", None),
        ("font:13px a, 'b', c d", 13.0),
        ("font:13px ,a", None),
        ("font:13px a,,b", None),
        ("font:13px #a", None),
        ("font:13px default", None),
        ("font:oblique 10deg 13px a", 13.0),
        ("font:oblique 10px a", 10.0),
        ("font:expanded 13px a", 13.0),
        ("font:normal", None),
        ("font:", None),
    ],
)
def test_font_sizes(style, px):
    assert _size(style) == px


def test_rem_follows_the_root():
    assert _size("font-size:2rem", 16.0, 0.0) == 0.0
    assert _size("font-size:2rem", 0.0, 10.0) == 20.0


@pytest.mark.parametrize(
    ("style", "hidden"),
    [
        ("opacity:0", True),
        ("opacity:-0.5", True),
        ("opacity:0%", True),
        ("opacity:calc(50% - 50%)", True),
        ("opacity:calc(1px)", True),
        ("opacity:abs(1)", True),
        ("opacity:f(0)", False),
        ("opacity:0 0", False),
        ("opacity:a", False),
        ("opacity:'0'", False),
        ("height:inherit;overflow:hidden", True),
        ("height:0 0;overflow:hidden", False),
        ("height:0;overflow:revert", True),
        ("height:0;overflow-y:hidden auto", False),
        ("height:0;overflow-x:hidden auto", False),
        ("height:0;overflow:a b c", False),
        ("height:0;overflow:", False),
        ("height:0;overflow-inline:auto", True),
        ("height:0;overflow-x:clip", False),
        ("max-height:calc(1em - 16px);overflow:hidden", True),
        ("visibility:collapse", True),
        ("mso-hide:var(--a)", True),
        ("display:block", False),
    ],
)
def test_hides(style, hidden):
    assert hides(read_style(style), 16.0, 16.0) is hidden


@pytest.mark.parametrize(
    "text",
    [
        "(" * 40_000,
        "font-size:" + "calc(" * 10_000,
        "font-size:calc(" + "(" * 20_000 + "1px" + ")" * 20_000 + ")",
        "font-size:calc(" + "1px + " * 5_000 + "1px)",
        "font-size:calc(" + "1px * " * 5_000 + "1)",
        "font-size:max(" + "1px, " * 7_000 + "1px)",
        "font:" + "normal " * 10_000,
        "font:13px " + "a," * 10_000 + "a",
        "font:13px " + "a " * 10_000,
        "\\" * 40_000,
        "\\" + "a" * 200_000,
        "\\" + "1" * 200_000,
        "'" + "\\" * 40_001,
        "url(" + "\\)" * 20_000,
        "url(" + "a " * 20_000,
        "-" * 40_000,
        "1" * 100_000 + "e" * 100_000,
        "#" * 40_000,
        "@" * 40_000,
        "/*" * 100_000,
        "<!--" * 20_000,
        "x{}" * 10_000,
        "}" * 40_000,
        "a:" + "!" * 40_000 + "important",
        "a:" + " " * 200_000 + "!important",
        "height:0;" * 5_000 + "overflow:hidden",
        "--a:" + "var(" * 10_000,
        "a:" + "[" * 40_000,
        "a:" + " /**/" * 60_000 + "x",
        "a:x" + " /**/" * 60_000,
        "a:x" + " /**/" * 60_000 + " ! /**/ important" + " /**/" * 60_000,
    ],
)
def test_a_hostile_style_is_read_in_linear_time(text):
    """CRL-210: the hand-written reader has no backtracking and no recursion over brackets. The
    runs are shorter than `test_no_pattern_backtracks_on_long_runs` uses, since the reader is
    Python, not a regex engine; a quadratic reader would still take minutes on them. Most are
    longer than `MAX_STYLE`, which `read_style` does not read, so the reader is called directly."""
    css._read_cached.cache_clear()
    started = time.perf_counter()
    style = css._read(text)
    font_sizes(style, 0.0, 16.0)
    font_sizes(style, 16.0, 16.0)
    hides(style, 16.0, 16.0)
    assert time.perf_counter() - started < 2


def test_a_style_too_long_to_read_hides_its_element():
    """CRL-210: reading a style takes some hundred times its length in memory, so one longer
    than `MAX_STYLE` is not read, and it hides its element; a long one under it is read, and
    only a short one is cached."""
    style = read_style("a:b;" * (css.MAX_STYLE // 4) + "x")
    assert style.overlong and hides(style, 16.0, 16.0)
    assert font_sizes(style, 0.0, 16.0) == []
    long = read_style("color:red;" * (css.MAX_STYLE // 10))
    assert not long.overlong and not hides(long, 16.0, 16.0)
    css._read_cached.cache_clear()
    read_style("color:red;" * 200)
    read_style("color:red")
    assert css._read_cached.cache_info().currsize == 1
