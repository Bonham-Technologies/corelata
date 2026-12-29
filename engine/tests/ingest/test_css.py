"""CRL-210: the inline-style reader behind the hidden-text screen, against CSS Syntax Level 3
and the computed values the screen needs."""

import pytest

from corelata.ingest import css
from corelata.ingest.css import Block, Token, cascade, font_sizes, hides, read_style, tokenize
from tests.timing import GROWTH, grows_linearly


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
    "style",
    [
        # font-size-adjust:0 makes the used font size zero, and it is inherited
        "font-size-adjust:0",
        "font-size-adjust:0.0 !important",
        "font-size-adjust:ex-height 0",
        "font-size-adjust:CAP-HEIGHT 0",
        "font-size-adjust:calc(1 - 1)",
        "font-size-adjust:sign(1)",
        "font-size-adjust:var(--a)",
        "font-size-adjus\\74:0",
        # content-visibility:hidden skips the element's contents
        "content-visibility:hidden",
        "content-visibility:Hidden !important",
        "content-visibility:var(--c)",
        # a transform that flattens the element to a line or a point
        "transform:scale(0)",
        "transform:scale(0, 1)",
        "transform:scale(1,0)",
        "transform:scale(0%)",
        "transform:scaleX(0)",
        "transform:scaley(0)",
        "transform:scale3d(0, 1, 1)",
        "transform:scale3d(1, 0, 1)",
        "transform:matrix(0, 0, 0, 0, 0, 0)",
        "transform:matrix(1, 2, 2, 4, 10, 10)",
        "transform:matrix3d(0,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1)",
        "transform:matrix3d(1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,0)",
        "transform:translateX(10px) scale(0) rotate(45deg)",
        "transform:scale(calc(1 - 1))",
        "transform:scale(sign(1))",
        "transform:scale(var(--s))",
        "transform:scale(0) !important",
        "-webkit-transform:scale(0)",
        "scale:0",
        "scale:1 0",
        "scale:0% 100%",
        "scale:0 1 1",
        "scale:var(--s)",
        # a rotation that turns the element edge-on, so it shows as a line
        "transform:rotateX(90deg)",
        "transform:rotatex(-90DEG)",
        "transform:rotateY(270deg)",
        "transform:rotateY(0.25turn)",
        "transform:rotateX(100grad)",
        "transform:rotateX(1.5707963267948966rad)",
        "transform:rotateX(36090deg)",
        "transform:perspective(500px) rotateX(90deg)",
        "transform:rotate3d(1, 0, 0, 90deg)",
        "transform:rotate3d(1, 1, 0, 90deg)",
        "transform:rotate3d(0, 2, 0, -90deg)",
        "transform:rotateX(calc(90deg))",
        "transform:rotate3d(1, 0, sign(1), 90deg)",
        "rotate:x 90deg",
        "rotate:90deg Y",
        "rotate:1 0 0 90deg",
        "rotate:-90deg 0 1 0",
        "rotate:x calc(90deg)",
        "rotate:var(--r)",
        # a clip-path that clips everything
        "clip-path:inset(50%)",
        "clip-path:inset(50% 0)",
        "clip-path:inset(0 50%)",
        "clip-path:inset(0 60% 0 40%)",
        "clip-path:inset(0 0 100%)",
        "clip-path:inset(50% round 4px)",
        "clip-path:inset(0 50% 0 50%) padding-box",
        "clip-path:inset(0 10% 0 90%)",
        "clip-path:INSET(10% 20% 90%)",
        "clip-path:inset(calc(25% + 25%) 0)",
        "clip-path:inset(50%) border-box",
        "clip-path:inset(sign(1))",
        "-webkit-clip-path:inset(50%)",
        "clip-path:circle(0)",
        "clip-path:circle(0px at 50% 50%)",
        "clip-path:circle(0%)",
        "clip-path:circle(calc(10% - 20%))",
        "clip-path:circle(sign(1))",
        "clip-path:ellipse(0 10px)",
        "clip-path:ellipse(10px 0% at center)",
        # a circle or ellipse centred on the box's edge with its default `closest-side` radius,
        # or lying outside the box
        "clip-path:circle(at 0 0)",
        "clip-path:circle(at left top)",
        "clip-path:circle(at top left)",
        "clip-path:circle(at Left)",
        "clip-path:circle(at bottom)",
        "clip-path:circle(at 100% 50%)",
        "clip-path:circle(at right 0 top 0)",
        "clip-path:circle(at bottom 0% left 30%)",
        "clip-path:circle(closest-side at 0 50%)",
        "clip-path:circle(closest-corner at 0 0)",
        "clip-path:circle(1px at -10px -10px)",
        "clip-path:circle(10% at 200% 50%)",
        "clip-path:circle(10px at -20px 50%)",
        "clip-path:circle(5px at -5px 50%)",
        "clip-path:circle(at calc(0px) 50%)",
        "clip-path:circle(at sign(1) 50%)",
        "clip-path:ellipse(at 0 0)",
        "clip-path:ellipse(closest-side 10px at left)",
        "clip-path:ellipse(farthest-side closest-side at 50% 0)",
        "clip-path:ellipse(closest-side at 0 50%)",
        "clip-path:ellipse(5px 5px at -5px 50%)",
        "clip-path:ellipse(1px 1px at 200% 200%)",
        # a polygon that lies outside the box
        "clip-path:polygon(-3px -3px, -2px -3px, -2px -2px)",
        "clip-path:polygon(0 101%, 50% 200%, 100% 101%)",
        "clip-path:polygon(100% 0, 200% 0, 150% 100%)",
        "clip-path:polygon(0 -1px, 100% -1px, 50% -10px)",
        "clip-path:polygon(0 0)",
        "clip-path:polygon(0 0, 100% 100%)",
        "clip-path:polygon(0 0, 0 0, 0 0)",
        "clip-path:polygon(10px 10px, 10px 10px, 10px 10px)",
        "clip-path:polygon(0 0, 100% 0, 50% 0)",
        "clip-path:polygon(0 0, 50% 50%, 100% 100%)",
        "clip-path:polygon(evenodd, 10px 0, 10px 50%, 10px 100%)",
        "clip-path:polygon(round 4px, 0 0, 100% 0)",
        "clip-path:polygon(0 0, 1vw 1vw, 100vw 100vw)",
        "clip-path:polygon(0 0, 1px 1px, sign(1) 0)",
        "clip-path:var(--c)",
        # a shape that is not worked out, as a value Corelata cannot work out
        "clip-path:url(#c)",
        "clip-path:url('#c')",
        "clip-path:path('M0 0')",
        "clip-path:PATH(evenodd, 'M0 0 L1 1')",
        "clip-path:shape(from 0 0, line to 10px 10px)",
        "clip-path:url(#c) border-box",
        # rect() and xywh() that leave no area of the box
        "clip-path:rect(0 0 0 0)",
        "clip-path:rect(auto auto 0 auto)",
        "clip-path:rect(10px auto 10px auto)",
        "clip-path:rect(50% auto 40% auto round 2px)",
        "clip-path:rect(auto 10% auto 20%)",
        "clip-path:rect(100% auto auto auto)",
        "clip-path:rect(auto auto auto calc(100% + 1px))",
        "clip-path:rect(auto 0 auto auto)",
        "clip-path:rect(sign(1) auto auto auto)",
        "clip-path:xywh(0 0 0 0)",
        "clip-path:xywh(0 0 100% 0)",
        "clip-path:xywh(0 0 0 100% round 5px)",
        "clip-path:xywh(100% 0 10px 10px)",
        "clip-path:xywh(-10px 0 10px 10px)",
        "clip-path:xywh(0 0 calc(10px - 20px) 10px)",
        # inset() that leaves only area outside the box
        "clip-path:inset(100% 0 -50% 0)",
        # a zero width with an overflow that clips horizontally
        "width:0;overflow:hidden",
        "max-width:0;overflow:hidden",
        "inline-size:0;overflow-x:hidden",
        "max-inline-size:0px;overflow:clip",
        "width:0;overflow-x:clip",
        "width:0;overflow-y:hidden",
        "width:0;overflow:visible hidden",
        "width:0;overflow:hidden visible",
        "width:0;overflow-inline:hidden",
        "width:0%;overflow:auto",
        "width:calc(0px);overflow:hidden",
        "width:var(--w);overflow:hidden",
        "width:inherit;overflow:hidden",
        "width:0;overflow:var(--o)",
    ],
)
def test_crl_248_hiding_tricks_hide(style):
    """CRL-248: further inline styles that leave no text to see."""
    assert hides(read_style(style), 16.0, 16.0)


@pytest.mark.parametrize(
    "style",
    [
        "font-size-adjust:none",
        "font-size-adjust:0.5",
        "font-size-adjust:from-font",
        "font-size-adjust:ex-height from-font",
        "font-size-adjust:-1",
        "font-size-adjust:0px",
        "font-size-adjust:0%",
        "font-size-adjust:bogus 0",
        "font-size-adjust:0 0",
        "font-size-adjust:calc(0.5)",
        "content-visibility:auto",
        "content-visibility:visible",
        "content-visibility:hidden 1",
        "transform:none",
        "transform:scale(0.5)",
        "transform:scale(-1)",
        "transform:scale(calc(-1))",
        "transform:scale(1, -1)",
        "transform:scale3d(1, 1, 0)",
        "transform:scaleZ(0)",
        "transform:matrix(1, 0, 0, 1, 0, 0)",
        "transform:matrix3d(1,0,0,0, 0,1,0,0, 0,0,0,0, 0,0,0,1)",
        "transform:rotate(45deg)",
        "transform:translate(0, 0)",
        "transform:scale(0 1)",
        "transform:scale()",
        "transform:scale(1, 1, 1)",
        "transform:scale(a)",
        "transform:scale(0px)",
        "transform:scale((0))",
        "transform:matrix(0, 0, 0, 0)",
        "transform:scale",
        "transform:(0)",
        "scale:none",
        "scale:1 1 0",
        "scale:2",
        "scale:1 2 3 4",
        "scale:0px",
        "transform:rotateX(45deg)",
        "transform:rotateX(0)",
        "transform:rotateX(180deg)",
        "transform:rotateZ(90deg)",
        "transform:rotate(90deg)",
        "transform:rotate3d(0, 0, 1, 90deg)",
        "transform:rotate3d(0, 0, 0, 90deg)",
        "transform:rotate3d(1, 1, 1, 90deg)",
        "transform:rotateX(90px)",
        "transform:rotateX(90)",
        "transform:rotateX(90deg, 1deg)",
        "transform:rotate3d(1, 0, 90deg)",
        "transform:rotate3d(a, 0, 0, 90deg)",
        "rotate:none",
        "rotate:90deg",
        "rotate:z 90deg",
        "rotate:x 45deg",
        "rotate:w 90deg",
        "rotate:x y",
        "rotate:0 0 1 90deg",
        "rotate:90deg 0 0 1",
        "rotate:1 0 90deg",
        "clip-path:none",
        "clip-path:inset(0)",
        "clip-path:inset(10%)",
        "clip-path:inset(49% 0)",
        "clip-path:inset(100px)",
        "clip-path:inset(-10px)",
        "clip-path:inset(0 round 50%)",
        "clip-path:inset(a)",
        "clip-path:inset()",
        "clip-path:inset(1px 2px 3px 4px 5px)",
        "clip-path:circle()",
        "clip-path:circle(50%)",
        "clip-path:circle(closest-side)",
        "clip-path:circle(10px at 0 0)",
        "clip-path:circle(at 30% 30%)",
        "clip-path:circle(at center)",
        "clip-path:circle(at 1px 1px)",
        "clip-path:circle(farthest-side at 0 0)",
        "clip-path:circle(farthest-corner at 0 0)",
        "clip-path:circle(closest-corner at 50% 50%)",
        "clip-path:circle(closest-side at 50% 50%)",
        "clip-path:circle(at center bottom 1px)",
        "clip-path:circle(at 0 0 0)",
        "clip-path:circle(at foo)",
        "clip-path:circle(at 10px left)",
        "clip-path:circle(at top 10px)",
        "clip-path:circle(at left 10px right 10px)",
        "clip-path:circle(at left 0 top)",
        "clip-path:circle(at 1deg 0)",
        "clip-path:circle(bogus at 0 0)",
        "clip-path:circle(5px at -4px 50%)",
        "clip-path:circle(10px at 200% 50%)",
        "clip-path:ellipse(closest-corner at 0 0)",
        "clip-path:ellipse(farthest-side at 0 0)",
        "clip-path:ellipse(closest-side farthest-side at 50% 0)",
        "clip-path:ellipse(5px 5px at -4px 50%)",
        "clip-path:polygon(-1px -1px, 1px -1px, 1px 1px)",
        "clip-path:polygon(0 100%, 50% 101%, 100% 100%, 50% 99%)",
        "clip-path:circle(-1px)",
        "clip-path:circle(-1%)",
        "clip-path:circle(1deg)",
        "clip-path:ellipse(-1% 0)",
        "clip-path:circle(0 0)",
        "clip-path:ellipse()",
        "clip-path:ellipse(10px 20px)",
        "clip-path:ellipse(0)",
        "clip-path:polygon(0 0, 100% 0, 50% 100%)",
        "clip-path:polygon(0 0, 50% 50%, 100px 100px)",
        "clip-path:polygon()",
        "clip-path:polygon(0 0 0)",
        "clip-path:polygon(0 0, a 0)",
        "clip-path:polygon(nonzero)",
        "clip-path:polygon(evenodd, 0 0, 100% 0, 0 100%)",
        "clip-path:inset(0 10% 0 89%)",
        "clip-path:border-box",
        "clip-path:rect(0 100% 100% 0)",
        "clip-path:rect(auto auto auto auto)",
        "clip-path:rect(10px 20px 30px 5px round 2px)",
        "clip-path:rect(0 0 0)",
        "clip-path:rect(a 0 0 0)",
        "clip-path:rect(0 0 0 0 0)",
        "clip-path:xywh(0 0 100% 100%)",
        "clip-path:xywh(-10px -10px 20px 20px)",
        "clip-path:xywh(0 0 -1px 10px)",
        "clip-path:xywh(0 0 10px)",
        "clip-path:xywh(0 0 auto 10px)",
        "clip-path:bogus(0)",
        "width:0",
        "width:0;overflow:visible",
        "width:0;overflow-y:clip",
        "width:0;overflow:visible clip",
        "width:50%;overflow:hidden",
        "width:1px;overflow:hidden",
        "min-width:0;overflow:hidden",
        "height:0;overflow-x:clip",
    ],
)
def test_crl_248_lookalikes_stay_visible(style):
    """CRL-248: a value that leaves text to see, or one CSS drops, hides nothing."""
    assert not hides(read_style(style), 16.0, 16.0)


@pytest.mark.parametrize(
    "text",  # the style, its runs `k` times shorter
    [
        lambda k: "(" * (40_000 // k),
        lambda k: "font-size:" + "calc(" * (10_000 // k),
        lambda k: "font-size:calc(" + "(" * (20_000 // k) + "1px" + ")" * (20_000 // k) + ")",
        lambda k: "font-size:calc(" + "1px + " * (5_000 // k) + "1px)",
        lambda k: "font-size:calc(" + "1px * " * (5_000 // k) + "1)",
        lambda k: "font-size:max(" + "1px, " * (7_000 // k) + "1px)",
        lambda k: "font:" + "normal " * (10_000 // k),
        lambda k: "font:13px " + "a," * (10_000 // k) + "a",
        lambda k: "font:13px " + "a " * (10_000 // k),
        lambda k: "\\" * (40_000 // k),
        lambda k: "\\" + "a" * (200_000 // k),
        lambda k: "\\" + "1" * (200_000 // k),
        lambda k: "'" + "\\" * (40_000 // k + 1),
        lambda k: "url(" + "\\)" * (20_000 // k),
        lambda k: "url(" + "a " * (20_000 // k),
        lambda k: "-" * (40_000 // k),
        lambda k: "1" * (100_000 // k) + "e" * (100_000 // k),
        lambda k: "#" * (40_000 // k),
        lambda k: "@" * (40_000 // k),
        lambda k: "/*" * (100_000 // k),
        lambda k: "<!--" * (20_000 // k),
        lambda k: "x{}" * (10_000 // k),
        lambda k: "}" * (40_000 // k),
        lambda k: "a:" + "!" * (40_000 // k) + "important",
        lambda k: "a:" + " " * (200_000 // k) + "!important",
        lambda k: "height:0;" * (5_000 // k) + "overflow:hidden",
        lambda k: "width:0;" * (5_000 // k) + "overflow:hidden",
        lambda k: "transform:" + "scale(1) " * (10_000 // k),
        lambda k: "transform:matrix3d(" + "1," * (20_000 // k) + "1)",
        lambda k: "transform:scale(calc(" + "1 * " * (20_000 // k) + "1))",
        lambda k: "scale:" + "1 " * (20_000 // k),
        lambda k: "rotate:" + "1 " * (20_000 // k),
        lambda k: "transform:" + "rotate3d(1, 0, 0, 45deg) " * (3_000 // k),
        lambda k: "clip-path:polygon(" + "0 0, " * (5_000 // k) + "0 1px)",
        lambda k: "clip-path:polygon(" + "1px 1px, " * (4_000 // k) + "0 0)",
        lambda k: "clip-path:polygon(" + "calc(1px + 1px) 0, " * (2_000 // k) + "0 1px)",
        lambda k: "clip-path:inset(" + "1px " * (20_000 // k) + ")",
        lambda k: "clip-path:circle(" + "1px " * (20_000 // k) + ")",
        lambda k: "clip-path:" + "inset(50%) " * (10_000 // k),
        lambda k: "clip-path:rect(" + "1px " * (20_000 // k) + ")",
        lambda k: "clip-path:circle(at " + "0 " * (10_000 // k) + ")",
        lambda k: "clip-path:ellipse(" + "closest-side " * (8_000 // k) + "at 0 0)",
        lambda k: (
            "clip-path:xywh("
            + "calc(1px + 1px) " * 3
            + "calc("
            + "1px + " * (10_000 // k)
            + "1px))"
        ),
        lambda k: "clip-path:" + "bogus(1px) " * (5_000 // k) + "rect(0 0 0 0)",
        lambda k: "font-size-adjust:" + "0 " * (20_000 // k),
        lambda k: "--a:" + "var(" * (10_000 // k),
        lambda k: "a:" + "[" * (40_000 // k),
        lambda k: "a:" + " /**/" * (60_000 // k) + "x",
        lambda k: "a:x" + " /**/" * (60_000 // k),
        lambda k: "a:x" + " /**/" * (60_000 // k) + " ! /**/ important" + " /**/" * (60_000 // k),
    ],
)
def test_a_hostile_style_is_read_in_linear_time(text):
    """CRL-210: the hand-written reader has no backtracking and no recursion over brackets. The
    runs are shorter than `test_no_pattern_backtracks_on_long_runs` uses, since the reader is
    Python, not a regex engine. Most are longer than `MAX_STYLE`, which `read_style` does not
    read, so the reader is called directly."""

    def read(k: int) -> None:
        css._read_cached.cache_clear()
        style = css._read(text(k))
        font_sizes(style, 0.0, 16.0)
        font_sizes(style, 16.0, 16.0)
        hides(style, 16.0, 16.0)

    assert grows_linearly(lambda: read(GROWTH), lambda: read(1))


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
