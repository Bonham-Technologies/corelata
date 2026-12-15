"""How CSS reads an inline `style` attribute, as far as the hidden-text screen needs it
(CRL-210): the tokenizer of CSS Syntax Level 3, the declarations of a style attribute, and the
font size, opacity, height, width and overflow they set, and (CRL-248) the `font-size-adjust`,
`content-visibility`, `transform`, `scale` and `clip-path` that leave no text to see. It is
written by hand, without regular expressions, so a hostile style is read in time linear in its
length.

A value whose result Corelata does not work out reads as zero, so the screen fails toward
hidden: one that uses `var()`, `env()` or `attr()`, a math function other than `calc()`,
`min()`, `max()` and `clamp()`, a `calc()` that is malformed, nested deeper than
`_MAX_DEPTH` or longer than `_MAX_MATH`, or of the wrong type (`font-size:calc(13)`, which a
browser drops). A declaration CSS drops as invalid (an unknown unit, a negative size, a `font`
shorthand without a family) sets nothing, as in a browser."""

from collections.abc import Sequence
from functools import lru_cache
from math import copysign, cos, hypot, inf, isnan, nan, pi, radians
from typing import NamedTuple

_MAX_DEPTH = 32  # brackets nested in a math function before it reads as unknown
# Component values in a math function before it reads as unknown: a real `calc()` has a handful,
# and a long one is worked out once per sample of what the page does not say.
_MAX_MATH = 256
# A style longer than this is not read and hides its element: no real style comes near it, and
# reading one takes some hundred times its length in memory.
MAX_STYLE = 64 * 1024
_CACHED_STYLE = 1024  # a parsed style is cached only up to this length, so the cache stays small
_MEDIUM_PX = 16.0  # `font-size: medium`, the initial size
_NOMINAL_PX = 10.0  # the system fonts, and `1vw` where no viewport is sampled: some size
# What the page does not say, sampled where a length uses it: what a height percentage is of
# (the containing block's height, from none to very tall), how wide or tall the viewport is in
# px per `1vw` (320px, 1000px and 3840px), and the line height as a multiple of the font size
# (`line-height:0` or `normal`). A font size is the least it comes to over the samples, so the
# screen fails toward hidden; a height is zero only when it is zero for every sample.
_PERCENT_SAMPLES = (0.0, 1.0, 100.0, 1e4, 1e9)
_VIEWPORT_SAMPLES = (3.2, 10.0, 38.4)
_LINE_SAMPLES = (0.0, 1.2)
# The largest font size kept: browsers clamp an infinite size to a finite one, and an infinite
# one here would make `0em` beneath it NaN rather than zero.
_MAX_PX = 1e9

_WS = frozenset(" \t\n")
_DIGITS = frozenset("0123456789")
_HEX = frozenset("0123456789abcdefABCDEF")
_SIGNS = frozenset("+-")
_QUOTES = frozenset("\"'")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_PUNCTUATION = frozenset("():;,[]{}")
_OPENERS = {"(": ")", "[": "]", "{": "}", "function": ")"}


class Token(NamedTuple):
    """`kind` is the CSS token type (`ident`, `function`, `at`, `hash`, `string`, `bad-string`,
    `url`, `bad-url`, `number`, `percentage`, `dimension`, `ws`, `delim`, `cdo`, `cdc`) or the
    punctuation itself; `text` is a name, a string's value, a delim or a dimension's unit."""

    kind: str
    text: str = ""
    number: float = 0.0


class Block(NamedTuple):
    """A `(`, `[` or `{` block, or a function (`kind` "function", `name` lower-cased)."""

    kind: str
    name: str
    content: tuple["Token | Block", ...]


Value = Token | Block


class Declaration(NamedTuple):
    name: str  # escapes decoded, ASCII lower-cased unless a custom property (`--x`)
    value: tuple[Value, ...]  # without the whitespace around it and without `!important`
    important: bool


class Style(NamedTuple):
    declarations: tuple[Declaration, ...]
    # A stray `}` or a nested rule: CSS parsers before and after CSS Nesting disagree on which
    # declarations follow it, so the style can hide text but not show it (CRL-210).
    ambiguous: bool
    overlong: bool = False  # longer than `MAX_STYLE`, so not read: it hides its element


def lower(text: str) -> str:
    """CSS's ASCII case-insensitivity: `K` (the Kelvin sign) is not `k`."""
    return text.translate(_ASCII_LOWER)


# --- the tokenizer (CSS Syntax Level 3, section 4) -----------------------------------------


def _name_start(c: str) -> bool:
    return c == "_" or "a" <= c <= "z" or "A" <= c <= "Z" or c >= "\x80"


def _name_char(c: str) -> bool:
    return _name_start(c) or c in _DIGITS or c == "-"


def _char(s: str, i: int) -> str:
    return s[i] if i < len(s) else ""


def _valid_escape(s: str, i: int) -> bool:
    return _char(s, i) == "\\" and _char(s, i + 1) != "\n"


def _starts_ident(s: str, i: int) -> bool:
    c = _char(s, i)
    if c == "-":
        c2 = _char(s, i + 1)
        return _name_start(c2) or c2 == "-" or _valid_escape(s, i + 1)
    return _name_start(c) or _valid_escape(s, i)


def _starts_number(s: str, i: int) -> bool:
    c = _char(s, i)
    if c in _SIGNS:
        c, i = _char(s, i + 1), i + 1
    if c == ".":
        c = _char(s, i + 1)
    return c in _DIGITS


def _escape(s: str, i: int) -> tuple[str, int]:
    """The code point an escape stands for, `i` just after its backslash."""
    if i >= len(s):
        return "�", i
    if s[i] not in _HEX:
        return s[i], i + 1
    j = i
    while j < len(s) and j - i < 6 and s[j] in _HEX:
        j += 1
    code = int(s[i:j], 16)
    if j < len(s) and s[j] in _WS:
        j += 1
    if code == 0 or 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
        return "�", j
    return chr(code), j


def _ident(s: str, i: int) -> tuple[str, int]:
    parts: list[str] = []
    while True:
        c = _char(s, i)
        if _name_char(c):
            start = i
            while i < len(s) and _name_char(s[i]):
                i += 1
            parts.append(s[start:i])
        elif _valid_escape(s, i):
            char, i = _escape(s, i + 1)
            parts.append(char)
        else:
            return "".join(parts), i


def _digits(s: str, i: int) -> int:
    while i < len(s) and s[i] in _DIGITS:
        i += 1
    return i


def _numeric(s: str, i: int) -> tuple[Token, int]:
    start = i
    if s[i] in _SIGNS:
        i += 1
    i = _digits(s, i)
    if _char(s, i) == "." and _char(s, i + 1) in _DIGITS:
        i = _digits(s, i + 1)
    if _char(s, i) in ("e", "E"):
        j = i + 1 + (_char(s, i + 1) in _SIGNS)
        if _char(s, j) in _DIGITS:
            i = _digits(s, j)
    number = float(s[start:i])
    if _starts_ident(s, i):
        unit, i = _ident(s, i)
        return Token("dimension", lower(unit), number), i
    if _char(s, i) == "%":
        return Token("percentage", "", number), i + 1
    return Token("number", "", number), i


def _string(s: str, i: int, quote: str) -> tuple[Token, int]:
    parts: list[str] = []
    while i < len(s):
        c = s[i]
        if c == quote:
            return Token("string", "".join(parts)), i + 1
        if c == "\n":
            return Token("bad-string"), i  # the newline is read again, as whitespace
        if c == "\\":
            if _char(s, i + 1) == "\n":
                i += 2  # a line continued
            elif i + 1 < len(s):
                char, i = _escape(s, i + 1)
                parts.append(char)
            else:
                i += 1
        else:
            parts.append(c)
            i += 1
    return Token("string", "".join(parts)), i


def _non_printable(c: str) -> bool:
    return c <= "\x08" or c == "\x0b" or "\x0e" <= c <= "\x1f" or c == "\x7f"


def _url(s: str, i: int) -> tuple[Token, int]:
    parts: list[str] = []
    while i < len(s) and s[i] in _WS:
        i += 1
    while i < len(s):
        c = s[i]
        if c == ")":
            return Token("url", "".join(parts)), i + 1
        if c in _WS:
            while i < len(s) and s[i] in _WS:
                i += 1
            if i >= len(s) or s[i] == ")":
                return Token("url", "".join(parts)), i + 1
            break
        if c in _QUOTES or c == "(" or _non_printable(c):
            break
        if c == "\\":
            if not _valid_escape(s, i):
                break
            char, i = _escape(s, i + 1)
            parts.append(char)
        else:
            parts.append(c)
            i += 1
    else:
        return Token("url", "".join(parts)), i
    while i < len(s) and s[i] != ")":  # the remnants of a bad url
        i = _escape(s, i + 1)[1] if _valid_escape(s, i) else i + 1
    return Token("bad-url"), i + 1


def _ident_like(s: str, i: int) -> tuple[Token, int]:
    name, i = _ident(s, i)
    if _char(s, i) != "(":
        return Token("ident", name), i
    i += 1
    if lower(name) != "url":
        return Token("function", lower(name)), i
    while _char(s, i) in _WS and _char(s, i + 1) in _WS:
        i += 1
    if _char(s, i) in _QUOTES or (_char(s, i) in _WS and _char(s, i + 1) in _QUOTES):
        return Token("function", "url"), i
    return _url(s, i)


def tokenize(css: str) -> list[Token]:
    """The tokens of `css`, comments dropped (CSS Syntax 4.3.1)."""
    s = css.replace("\r\n", "\n").translate({0x0D: "\n", 0x0C: "\n", 0x00: "�"})
    tokens: list[Token] = []
    i = 0
    while True:
        while s.startswith("/*", i):
            end = s.find("*/", i + 2)
            i = len(s) if end < 0 else end + 2
        if i >= len(s):
            return tokens
        c = s[i]
        token: Token
        if c in _WS:
            start = i
            while i < len(s) and s[i] in _WS:
                i += 1
            token = Token("ws", s[start:i])
        elif c in _QUOTES:
            token, i = _string(s, i + 1, c)
        elif c in _PUNCTUATION:
            token, i = Token(c), i + 1
        elif c in _DIGITS or (c in "+-." and _starts_number(s, i)):
            token, i = _numeric(s, i)
        elif c == "-" and s.startswith("->", i + 1):
            token, i = Token("cdc"), i + 3
        elif c == "<" and s.startswith("!--", i + 1):
            token, i = Token("cdo"), i + 4
        elif _starts_ident(s, i):
            token, i = _ident_like(s, i)
        elif c == "#" and (_name_char(_char(s, i + 1)) or _valid_escape(s, i + 1)):
            name, i = _ident(s, i + 1)
            token = Token("hash", name)
        elif c == "@" and _starts_ident(s, i + 1):
            name, i = _ident(s, i + 1)
            token = Token("at", name)
        else:
            token, i = Token("delim", c), i + 1
        tokens.append(token)


# --- the declarations of a style attribute -------------------------------------------------


def _tree(tokens: list[Token]) -> list[Value]:
    """The tokens as component values: a block runs to its own closing token, or to the end
    when it has none, so a `;` inside brackets or a function ends no declaration."""
    top: list[Value] = []
    items = top
    stack: list[tuple[str, str, str, list[Value], list[Value]]] = []
    for token in tokens:
        if token.kind in _OPENERS:
            content: list[Value] = []
            stack.append((_OPENERS[token.kind], token.kind, token.text, items, content))
            items = content
        elif stack and token.kind == stack[-1][0]:
            _, kind, name, items, content = stack.pop()
            items.append(Block(kind, name, tuple(content)))
        else:
            items.append(token)
    while stack:
        _, kind, name, items, content = stack.pop()
        items.append(Block(kind, name, tuple(content)))
    return top


def _is(value: Value, kind: str) -> bool:
    return isinstance(value, Token) and value.kind == kind


def _declaration(name: str, value: list[Value]) -> Declaration:
    # Indexes, not repeated slicing: comments between spaces leave a run of whitespace tokens,
    # and trimming them one slice at a time would take time quadratic in the run.
    start, end = 0, len(value)
    while start < end and _is(value[start], "ws"):
        start += 1
    while end > start and _is(value[end - 1], "ws"):
        end -= 1
    important = False
    if end > start and _is(value[end - 1], "ident") and lower(value[end - 1].text) == "important":
        bang = end - 2
        while bang >= start and _is(value[bang], "ws"):
            bang -= 1
        if bang >= start and value[bang] == Token("delim", "!"):
            important = True
            end = bang
            while end > start and _is(value[end - 1], "ws"):
                end -= 1
    trimmed = tuple(value[start:end])
    return Declaration(name if name.startswith("--") else lower(name), trimmed, important)


def read_style(style: str) -> Style:
    """A style attribute's declarations in order, as CSS parses a list of declarations. What
    does not start with a name and a colon is skipped to the next `;`, or to just after a `{}`
    block, where CSS Nesting resumes after a nested rule. One longer than `MAX_STYLE` is not
    read."""
    if len(style) > MAX_STYLE:
        return Style((), ambiguous=True, overlong=True)
    if len(style) <= _CACHED_STYLE:
        return _read_cached(style)
    return _read(style)


@lru_cache(maxsize=512)
def _read_cached(style: str) -> Style:
    return _read(style)


def _read(style: str) -> Style:
    values = _tree(tokenize(style))
    declarations: list[Declaration] = []
    ambiguous = any(_is(v, "}") for v in values)
    i = 0
    while i < len(values):
        if _is(values[i], "ws") or _is(values[i], ";"):
            i += 1
            continue
        end = i
        while end < len(values) and not _is(values[end], ";"):
            if isinstance(values[end], Block) and values[end].kind == "{":
                break
            end += 1
        chunk = values[i:end]
        if end < len(values) and not _is(values[end], ";"):
            ambiguous = True  # a nested rule, not a declaration
        elif _is(chunk[0], "ident"):
            colon = 1
            while colon < len(chunk) and _is(chunk[colon], "ws"):
                colon += 1
            if colon < len(chunk) and _is(chunk[colon], ":"):
                declarations.append(_declaration(chunk[0].text, chunk[colon + 1 :]))
        i = end + 1
    return Style(tuple(declarations), ambiguous)


# --- values ----------------------------------------------------------------------------------

_SUBSTITUTIONS = frozenset({"var", "env", "attr", "if", "inherit"})
_EVALUATED_MATH = frozenset({"calc", "-webkit-calc", "-moz-calc", "min", "max", "clamp"})
_OTHER_MATH = frozenset(
    {
        "round",
        "mod",
        "rem",
        "abs",
        "sign",
        "sin",
        "cos",
        "tan",
        "asin",
        "acos",
        "atan",
        "atan2",
        "pow",
        "sqrt",
        "hypot",
        "log",
        "exp",
        "calc-size",
        "progress",
        "media-progress",
        "container-progress",
        "random",
        "sibling-index",
        "sibling-count",
    }
)
_MATH = _EVALUATED_MATH | _OTHER_MATH
_CONSTANTS = {"e": 2.718281828459045, "pi": 3.141592653589793, "infinity": inf}
_CONSTANTS |= {"-infinity": -inf, "nan": nan}
_ABSOLUTE_UNITS = {
    "px": 1.0,
    "pt": 4 / 3,
    "pc": 16.0,
    "in": 96.0,
    "cm": 96 / 2.54,
    "mm": 96 / 25.4,
    "q": 96 / 101.6,
}
_FONT_UNITS = {"em": 1.0, "ex": 0.5, "ch": 0.5, "cap": 0.7, "ic": 1.0}
_ROOT_UNITS = {"r" + unit: factor for unit, factor in _FONT_UNITS.items()}
_LINE_UNITS = frozenset({"lh", "rlh"})
_VIEWPORT_UNITS = frozenset(
    prefix + unit
    for prefix in ("", "s", "l", "d")
    for unit in ("vw", "vh", "vi", "vb", "vmin", "vmax")
) | frozenset({"cqw", "cqh", "cqi", "cqb", "cqmin", "cqmax"})
_CSS_WIDE = frozenset({"inherit", "initial", "unset", "revert", "revert-layer"})
_NOT_FAMILIES = _CSS_WIDE | {"default"}


def _parts(value: tuple[Value, ...]) -> list[Value]:
    return [v for v in value if not _is(v, "ws")]


def _keyword(parts: list[Value]) -> str | None:
    if len(parts) == 1 and _is(parts[0], "ident"):
        return lower(parts[0].text)
    return None


def substitutes(value: tuple[Value, ...]) -> bool:
    """The value uses `var()`, `env()` or the like, which Corelata does not resolve."""
    stack = [value]
    while stack:
        for v in stack.pop():
            if isinstance(v, Block):
                if v.kind == "function" and v.name in _SUBSTITUTIONS:
                    return True
                stack.append(v.content)
    return False


class _Lengths(NamedTuple):
    """What a length is measured against: the font size its `em` means, the root's for `rem`,
    what a percentage is of, the px in `1vw`, and the line height as a multiple of the font
    size, for `lh` and `rlh`."""

    font_px: float
    root_px: float
    percent_of: float
    viewport_px: float = _NOMINAL_PX
    line_ratio: float = 1.2


def _bases(
    value: Value, font_px: float, root_px: float, percents: tuple[float, ...]
) -> list[_Lengths]:
    """The bases to measure `value` against: one for each sample of what it uses and the page
    does not say (`percents` for a percentage, the viewport, the line height)."""
    percent = viewport = line = False
    stack: list[tuple[Value, ...]] = [(value,)]
    while stack:
        for v in stack.pop():
            if isinstance(v, Block):
                stack.append(v.content)
            elif v.kind == "percentage":
                percent = True
            elif v.kind == "dimension":
                viewport = viewport or v.text in _VIEWPORT_UNITS
                line = line or v.text in _LINE_UNITS
    return [
        _Lengths(font_px, root_px, p, w, r)
        for p in (percents if percent else percents[:1])
        for w in (_VIEWPORT_SAMPLES if viewport else (_NOMINAL_PX,))
        for r in (_LINE_SAMPLES if line else (1.2,))
    ]


def _length(token: Token, base: _Lengths) -> float | None:
    """A dimension, percentage or number token in px, or None when CSS reads no length in it
    (a unit it does not know, an angle, a non-zero number without a unit)."""
    if token.kind == "percentage":
        return base.percent_of * token.number / 100
    if token.kind == "number":
        return 0.0 if token.number == 0 else None
    unit = token.text
    if unit in _ABSOLUTE_UNITS:
        return token.number * _ABSOLUTE_UNITS[unit]
    if unit in _FONT_UNITS:
        return token.number * _FONT_UNITS[unit] * base.font_px
    if unit in _ROOT_UNITS:
        return token.number * _ROOT_UNITS[unit] * base.root_px
    if unit in _VIEWPORT_UNITS:
        return token.number * base.viewport_px
    if unit in _LINE_UNITS:
        return token.number * base.line_ratio * (base.font_px if unit == "lh" else base.root_px)
    return None


class _Unknown(Exception):
    """A math function whose result Corelata does not work out."""


Typed = tuple[bool, float]  # (a length, not a number; its value)


def _leaf(value: Value, base: _Lengths | None, depth: int) -> Typed:
    if isinstance(value, Block):
        if depth >= _MAX_DEPTH:
            raise _Unknown
        if value.kind == "(":
            return _sum(value.content, base, depth + 1)
        if value.kind == "function" and value.name in _EVALUATED_MATH:
            return _math(value, base, depth + 1)
        raise _Unknown
    if value.kind == "number":
        return False, value.number
    if value.kind == "ident" and lower(value.text) in _CONSTANTS:
        return False, _CONSTANTS[lower(value.text)]
    if base is None:  # a number value: a percentage is a fraction
        if value.kind == "percentage":
            return False, value.number / 100
        raise _Unknown
    length = _length(value, base) if value.kind in ("dimension", "percentage") else None
    if length is None:
        raise _Unknown
    return True, length


def _divide(left: float, right: float) -> float:
    if right != 0:
        return left / right
    if left == 0 or isnan(left):
        return nan
    return copysign(inf, left)


def _product(items: list[Value], base: _Lengths | None, depth: int) -> Typed:
    parts = _parts(tuple(items))
    if not parts or len(parts) % 2 == 0:
        raise _Unknown
    is_length, result = _leaf(parts[0], base, depth)
    for k in range(1, len(parts), 2):
        op = parts[k]
        other_length, other = _leaf(parts[k + 1], base, depth)
        if op == Token("delim", "*") and not (is_length and other_length):
            is_length, result = is_length or other_length, result * other
        elif op == Token("delim", "/") and not other_length:
            result = _divide(result, other)
        else:
            raise _Unknown
    return is_length, result


def _sum(items: tuple[Value, ...], base: _Lengths | None, depth: int) -> Typed:
    """A `calc()` sum: `+` and `-` need whitespace on both sides, as CSS requires."""
    terms: list[Typed] = []
    signs = [1.0]
    start = 0
    for k, item in enumerate(items):
        if item in (Token("delim", "+"), Token("delim", "-")):
            before, after = items[k - 1 : k], items[k + 1 : k + 2]
            if not (before and _is(before[0], "ws") and after and _is(after[0], "ws")):
                raise _Unknown
            terms.append(_product(list(items[start:k]), base, depth))
            signs.append(1.0 if item.text == "+" else -1.0)
            start = k + 1
    terms.append(_product(list(items[start:]), base, depth))
    if any(is_length != terms[0][0] for is_length, _ in terms):
        raise _Unknown
    return terms[0][0], sum(sign * v for sign, (_, v) in zip(signs, terms, strict=True))


def _arguments(items: tuple[Value, ...]) -> list[tuple[Value, ...]]:
    arguments: list[tuple[Value, ...]] = []
    start = 0
    for k, item in enumerate(items):
        if _is(item, ","):
            arguments.append(items[start:k])
            start = k + 1
    arguments.append(items[start:])
    return arguments


def _math(block: Block, base: _Lengths | None, depth: int) -> Typed:
    if block.name in ("min", "max", "clamp"):
        values = [_sum(argument, base, depth) for argument in _arguments(block.content)]
        if any(is_length != values[0][0] for is_length, _ in values):
            raise _Unknown
        numbers = [v for _, v in values]
        if any(isnan(v) for v in numbers):
            return values[0][0], nan
        if block.name == "clamp":
            if len(numbers) != 3:
                raise _Unknown
            low, middle, high = numbers
            return values[0][0], max(low, min(middle, high))
        return values[0][0], (min if block.name == "min" else max)(numbers)
    return _sum(block.content, base, depth)


def _too_long(block: Block) -> bool:
    """The math function holds more than `_MAX_MATH` component values; it stops counting there."""
    count = 0
    stack = [block.content]
    while stack:
        content = stack.pop()
        count += len(content)
        if count > _MAX_MATH:
            return True
        stack.extend(v.content for v in content if isinstance(v, Block))
    return False


def _computed(part: Value, base: _Lengths | None, want_length: bool) -> float | None:
    """A single component's value: a length in px (`want_length`) or a number. A math function
    Corelata cannot work out is zero; a value CSS drops is None. A math result is clamped to
    zero from below and NaN is zero, as CSS clamps a computed size or opacity."""
    if isinstance(part, Block):
        if part.kind != "function" or part.name not in _MATH:
            return None
        try:
            if part.name not in _EVALUATED_MATH or _too_long(part):
                raise _Unknown
            is_length, value = _math(part, base, 0)
        except _Unknown:
            return 0.0
        if is_length != want_length or isnan(value):
            return 0.0
        return max(value, 0.0)
    if base is None:
        if part.kind == "number":
            return part.number
        if part.kind == "percentage":
            return part.number / 100
        return None
    if part.kind not in ("dimension", "percentage", "number") or part.number < 0:
        return None
    return _length(part, base)


# --- the properties the screen reads ---------------------------------------------------------

_ABSOLUTE_SIZES = {
    "xx-small": 9.0,
    "x-small": 10.0,
    "small": 13.0,
    "medium": 16.0,
    "large": 18.0,
    "x-large": 24.0,
    "xx-large": 32.0,
    "xxx-large": 48.0,
}
_SYSTEM_FONTS = frozenset({"caption", "icon", "menu", "message-box", "small-caption", "status-bar"})
_FONT_STYLES = frozenset({"italic", "oblique"})
_FONT_WEIGHTS = frozenset({"bold", "bolder", "lighter"})
_FONT_STRETCHES = frozenset(
    {
        "ultra-condensed",
        "extra-condensed",
        "condensed",
        "semi-condensed",
        "semi-expanded",
        "expanded",
        "extra-expanded",
        "ultra-expanded",
    }
)
_ANGLE_UNITS = frozenset({"deg", "grad", "rad", "turn"})


def _font_size_value(part: Value, parent_px: float, root_px: float) -> float | None:
    """A `font-size` value in px, or None when CSS drops it. Every relative size (`em`, `%`,
    `smaller`, `larger`, `math`) is a multiple of the parent's, so it is zero under a zero size.
    A size in viewport or line-height units is the least it comes to over their samples."""
    keyword = lower(part.text) if _is(part, "ident") else None
    if keyword is None:
        sizes = [
            _computed(part, base, want_length=True)
            for base in _bases(part, parent_px, root_px, (parent_px,))
        ]
        return None if None in sizes else min(s for s in sizes if s is not None)
    if keyword in _ABSOLUTE_SIZES:
        return _ABSOLUTE_SIZES[keyword]
    return {"larger": parent_px * 1.2, "smaller": parent_px / 1.2, "math": parent_px}.get(keyword)


def _global_font_size(keyword: str | None, parent_px: float) -> float | None:
    """`initial` is `medium`; the others take the parent's size (`font-size` is inherited, and
    `revert` falls back to a user agent style that is the parent's or a multiple of it)."""
    if keyword == "initial":
        return _MEDIUM_PX
    return parent_px if keyword in _CSS_WIDE else None


def _family(parts: list[Value]) -> bool:
    """A `font-family` list: names (strings, or runs of identifiers that are not CSS-wide
    keywords) and generic families, separated by commas."""
    if not parts:
        return False
    name: list[Value] = []
    for part in [*parts, Token(",")]:
        if _is(part, ","):
            if not name or (len(name) > 1 and any(_is(p, "string") for p in name)):
                return False
            name = []
        elif _is(part, "string") or (_is(part, "ident") and lower(part.text) not in _NOT_FAMILIES):
            name.append(part)
        else:
            return False
    return True


def _line_height(part: Value) -> bool:
    if _is(part, "ident"):
        return lower(part.text) == "normal"
    if isinstance(part, Block):
        return part.kind == "function" and part.name in _MATH
    if part.kind == "number":
        return part.number >= 0
    return _computed(part, _Lengths(1.0, 1.0, 1.0), want_length=True) is not None


def _font_shorthand(parts: list[Value], parent_px: float, root_px: float) -> float | None:
    """The size a `font` shorthand sets, or None when CSS drops it: up to four style, variant,
    weight and stretch words in any order, each kind once (`normal` stands for any), then a
    size, an optional `/line-height`, and a family; or a system font or a CSS-wide keyword."""
    keyword = _keyword(parts)
    if keyword in _SYSTEM_FONTS:
        return _NOMINAL_PX  # the platform's size, not zero
    if keyword in _CSS_WIDE:
        return _global_font_size(keyword, parent_px)
    used: set[str] = set()
    words = 0
    i = 0
    while i < len(parts) and words < 4:
        part = parts[i]
        word = lower(part.text) if _is(part, "ident") else None
        kind = (
            "style"
            if word in _FONT_STYLES
            else "variant"
            if word == "small-caps"
            else "weight"
            if word in _FONT_WEIGHTS or (_is(part, "number") and 1 <= part.number <= 1000)
            else "stretch"
            if word in _FONT_STRETCHES
            else "normal"
            if word == "normal"
            else None
        )
        if kind is None or kind in used:
            break
        if kind != "normal":
            used.add(kind)
        words += 1
        i += 1
        angle = parts[i] if i < len(parts) else None
        if word == "oblique" and _is(angle, "dimension") and angle.text in _ANGLE_UNITS:
            i += 1
    if i >= len(parts) or _is(parts[i], "ident") and lower(parts[i].text) in _CSS_WIDE:
        return None
    size = _font_size_value(parts[i], parent_px, root_px)
    i += 1
    if i < len(parts) and parts[i] == Token("delim", "/"):
        if i + 1 >= len(parts) or not _line_height(parts[i + 1]):
            return None
        i += 2
    return size if _family(parts[i:]) else None


def font_sizes(style: Style, parent_px: float, root_px: float) -> list[tuple[float, bool]]:
    """The size, in px, that each `font` and `font-size` declaration CSS keeps would give the
    element, with its `!important`, in order. One that uses `var()` or the like is zero; none is
    more than `_MAX_PX`, so sizes measured in it stay finite."""
    sizes: list[tuple[float, bool]] = []
    for d in style.declarations:
        if d.name not in ("font", "font-size"):
            continue
        parts = _parts(d.value)
        size: float | None
        if substitutes(d.value):
            size = 0.0
        elif d.name == "font":
            size = _font_shorthand(parts, parent_px, root_px)
        elif len(parts) != 1:
            size = None
        else:
            keyword = _keyword(parts)
            size = _global_font_size(keyword, parent_px)
            if size is None:
                size = _font_size_value(parts[0], parent_px, root_px)
        if size is not None:
            sizes.append((min(size, _MAX_PX), d.important))
    return sizes


def cascade(sizes: list[tuple[float, bool]]) -> float | None:
    """The declaration that wins among one element's own: the last `!important` one, else the
    last one."""
    important = [size for size, is_important in sizes if is_important]
    if important:
        return important[-1]
    return sizes[-1][0] if sizes else None


_HEIGHTS = frozenset({"height", "max-height", "block-size", "max-block-size"})
_WIDTHS = frozenset({"width", "max-width", "inline-size", "max-inline-size"})
# Browsers ignore a table cell's `max-width`, so `max-width:0;overflow:hidden` truncates a cell's
# text with `text-overflow` rather than hiding it (CRL-248).
_CELL_WIDTHS = frozenset({"width", "inline-size"})
_Y_OVERFLOWS = frozenset({"overflow-y", "overflow-block"})
_X_OVERFLOWS = frozenset({"overflow-x", "overflow-inline"})
_OVERFLOW_PROPERTIES = _Y_OVERFLOWS | _X_OVERFLOWS | {"overflow"}
_OVERFLOWS = frozenset({"visible", "hidden", "clip", "scroll", "auto", "overlay"})


def _zero_size(d: Declaration, font_px: float, root_px: float) -> bool:
    """A zero height or width, whatever the containing block's size, the viewport and the line
    height are: a percentage of a block whose height is not set acts as `auto`, so
    `calc(100% - 120px)` is not zero, but `0%` and `calc(0% + 0px)` are."""
    if substitutes(d.value):
        return True
    parts = _parts(d.value)
    if len(parts) != 1:
        return False
    if _keyword(parts) == "inherit":
        return True  # the parent's size, which may be zero
    sizes = (
        _computed(parts[0], base, want_length=True)
        for base in _bases(parts[0], font_px, root_px, _PERCENT_SAMPLES)
    )
    return all(size is not None and size <= 0 for size in sizes)


def _clips(d: Declaration) -> tuple[bool, bool]:
    """Whether the declaration clips its element's content horizontally and vertically. One
    axis set to anything but `visible` or `clip` turns the other's `visible` into `auto`, which
    clips too; `inherit` and `revert` may clip."""
    if substitutes(d.value):
        return True, True
    words = [lower(p.text) if _is(p, "ident") else "" for p in _parts(d.value)]
    if len(words) == 1 and words[0] in ("inherit", "revert", "revert-layer"):
        return True, True
    if not words or len(words) > 2 or any(w not in _OVERFLOWS for w in words):
        return False, False
    if d.name == "overflow":
        x, y = words[0], words[-1]
    elif d.name in _Y_OVERFLOWS and len(words) == 1:
        x, y = "visible", words[0]
    elif len(words) == 1:
        x, y = words[0], "visible"
    else:
        return False, False
    return (
        x != "visible" or y not in ("visible", "clip"),
        y != "visible" or x not in ("visible", "clip"),
    )


def _zero_opacity(parts: list[Value]) -> bool:
    """An opacity of zero or below, which CSS clamps to zero."""
    opacity = _computed(parts[0], None, want_length=False) if len(parts) == 1 else None
    return opacity is not None and opacity <= 0


# --- what scales, clips or skips an element to nothing (CRL-248) -------------------------------

_FONT_METRICS = frozenset({"ex-height", "cap-height", "ch-width", "ic-width", "ic-height"})
_TRANSFORMS = frozenset(
    {"transform", "-webkit-transform", "-moz-transform", "-ms-transform", "-o-transform"}
)
_CLIP_PATHS = frozenset({"clip-path", "-webkit-clip-path"})
# What a clip-path percentage is of, the reference box's width or height: never zero, since a
# box of no size shows nothing anyway.
_BOX_SAMPLES = _PERCENT_SAMPLES[1:]
_SIDES = ((0, 0, 0, 0), (0, 1, 0, 1), (0, 1, 2, 1), (0, 1, 2, 3))  # `inset()`'s 1 to 4 offsets
_POLYGON_OPTIONS = frozenset({"nonzero", "evenodd", "round"})
# What `auto` stands for in `rect()`, edge by edge: top, right, bottom, left.
_PERCENT_AUTO = tuple(Token("percentage", "", n) for n in (0.0, 100.0, 100.0, 0.0))
_RECTANGLES = frozenset({"inset", "rect", "xywh"})
_SIDE_EXTENTS = frozenset({None, "closest-side", "farthest-side"})
_EXTENTS = _SIDE_EXTENTS | {"closest-corner", "farthest-corner"}
_CLOSEST_SIDE = Token("ident", "closest-side")
_CENTRE = Token("percentage", "", 50.0)
_X_KEYWORDS = {"left": 0.0, "center": 50.0, "right": 100.0}
_Y_KEYWORDS = {"top": 0.0, "center": 50.0, "bottom": 100.0}
_X_ONLY = frozenset({"left", "right"})
_Y_ONLY = frozenset({"top", "bottom"})
# Shapes Corelata does not work out, read as hiding like any value it cannot work out: an SVG
# `<clipPath>` (`url()`) can be empty, and so can a path.
_UNWORKED_SHAPES = frozenset({"url", "path", "shape"})
# A polygon is checked at a few boxes, each its (width, height, px per `1vw`, line height as a
# multiple of the font size), every one of them varied at once: points on one line whatever the
# box are on one line at each, and a polygon whose points meet a line only for some boxes is
# seldom so at all of them. A few samples keep a long polygon quick to check.
_POLYGON_BOXES = ((100.0, 300.0, 3.2, 1.2), (1e4, 1e4, 38.4, 0.0), (1.0, 7.0, 10.0, 1.2))


def _signed(part: Value, base: _Lengths | None) -> float | None:
    """A length in px (`base` given) or a number, unclamped, or None when CSS reads none in it.
    A math function Corelata cannot work out, or of the wrong type, is NaN, which the callers
    read as hiding."""
    if isinstance(part, Block):
        if part.kind != "function" or part.name not in _MATH:
            return None
        try:
            if part.name not in _EVALUATED_MATH or _too_long(part):
                raise _Unknown
            is_length, value = _math(part, base, 0)
        except _Unknown:
            return nan
        return value if is_length == (base is not None) else nan
    if base is None:
        if part.kind == "number":
            return part.number
        return part.number / 100 if part.kind == "percentage" else None
    return _length(part, base) if part.kind in ("dimension", "percentage", "number") else None


def _zero_font_adjust(parts: list[Value]) -> bool:
    """`font-size-adjust` with a zero number, which makes the used font size zero; a negative
    one is invalid, and a math function is clamped to zero from below."""
    if len(parts) == 2 and _is(parts[0], "ident") and lower(parts[0].text) in _FONT_METRICS:
        parts = parts[1:]
    if len(parts) != 1:
        return False
    if isinstance(parts[0], Block):
        value = _signed(parts[0], None)
        return value is not None and not value > 0
    return _is(parts[0], "number") and parts[0].number == 0


def _single_values(block: Block) -> list[Value] | None:
    """A function's comma-separated arguments, each a single component value, or None."""
    arguments = [_parts(argument) for argument in _arguments(block.content)]
    if any(len(argument) != 1 for argument in arguments):
        return None
    return [argument[0] for argument in arguments]


_DEGREES = {"deg": 1.0, "grad": 0.9, "rad": 180 / pi, "turn": 360.0}
# How near zero a rotated plane's determinant must be to count as edge-on: an angle in degrees
# leaves rounding of about 1e-16 (`cos(90deg)` is not exactly zero in floating point).
_EDGE_ON = 1e-9
_AXIS_WORDS = {"x": (1.0, 0.0, 0.0), "y": (0.0, 1.0, 0.0), "z": (0.0, 0.0, 1.0)}
_AXIS_ROTATIONS = {"rotatex": _AXIS_WORDS["x"], "rotatey": _AXIS_WORDS["y"]}
_MATRIX3D_PLANE = (0, 1, 3, 4, 5, 7, 12, 13, 15)  # where the plane z=0 goes, homogeneously


def _flat(determinant: float) -> bool:
    return determinant == 0 or isnan(determinant)


def _cosine(value: Value) -> float | None:
    """The cosine of an angle (a bare `0` included), or None when CSS reads no angle in it. A
    math function is NaN: Corelata does not work out angles in one, so it reads as hiding."""
    if isinstance(value, Block):
        return nan if value.kind == "function" and value.name in _MATH else None
    if value.kind == "number" and value.number == 0:
        return 1.0
    if value.kind != "dimension" or value.text not in _DEGREES:
        return None
    return cos(radians(value.number * _DEGREES[value.text] % 360))


def _edge_on(axis: Sequence[float | None], angle: Value) -> bool:
    """A rotation by `angle` about `axis` that turns the element's plane edge-on to the page, so
    it shows as a line: the plane's determinant after it, the cosine between its normal before
    and after, is zero (to rounding; a value Corelata cannot work out is NaN, which hides). An
    axis of zeros rotates nothing."""
    c = _cosine(angle)
    if c is None or None in axis:
        return False
    x, y, z = (v for v in axis if v is not None)
    length = x * x + y * y + z * z
    if length == 0:
        return False
    determinant = c + (1 - c) * z * z / length
    return isnan(determinant) or abs(determinant) < _EDGE_ON


def _edge_on_rotate(parts: list[Value]) -> bool:
    """A `rotate` property that turns the element edge-on: an axis (`x`, `y`, `z` or three
    numbers) and an angle, in either order. An angle alone turns it about `z`, in its plane."""
    if len(parts) == 2:
        word, angle = (parts[0], parts[1]) if _is(parts[0], "ident") else (parts[1], parts[0])
        axis = _AXIS_WORDS.get(lower(word.text)) if _is(word, "ident") else None
        return axis is not None and _edge_on(axis, angle)
    if len(parts) != 4:
        return False
    if _is(parts[0], "number"):
        return _edge_on([_signed(v, None) for v in parts[:3]], parts[3])
    return _edge_on([_signed(v, None) for v in parts[1:]], parts[0])


def _flattens(block: Block) -> bool:
    """A transform function that maps the plane of the element to a line or a point: its
    determinant on that plane is zero (or NaN, for a value Corelata cannot work out), or a
    rotation that turns it edge-on. An unknown function, or one with the wrong arguments,
    flattens nothing."""
    values = _single_values(block)
    if values is None:
        return False
    if block.name in _AXIS_ROTATIONS:
        axis = _AXIS_ROTATIONS[block.name]
        return len(values) == 1 and _edge_on(axis, values[0])
    if block.name == "rotate3d":
        if len(values) != 4:
            return False
        return _edge_on([_signed(v, None) for v in values[:3]], values[3])
    numbers = [_signed(v, None) for v in values]
    if None in numbers:
        return False
    n = [v for v in numbers if v is not None]
    count = {"scale": (1, 2), "scalex": (1,), "scaley": (1,), "scale3d": (3,), "matrix": (6,)}
    if block.name == "matrix3d" and len(n) == 16:
        a, b, c, d, e, f, g, h, i = (n[k] for k in _MATRIX3D_PLANE)
        determinant = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    elif len(n) not in count.get(block.name, ()):
        return False
    elif block.name == "matrix":
        determinant = n[0] * n[3] - n[1] * n[2]
    elif block.name in ("scale", "scale3d"):
        determinant = n[0] * n[-1] if block.name == "scale" else n[0] * n[1]
    else:
        determinant = n[0]
    return _flat(determinant)


def _flat_transform(d: Declaration, parts: list[Value]) -> bool:
    """A `transform` list with a function that flattens the element, a `scale` property whose
    x or y factor is zero, or a `rotate` property that turns it edge-on. Composing a flattening
    function with others leaves it flat (exactly so in 2D; in 3D a rotation after it can lift it
    again, which reads as hidden)."""
    if d.name == "rotate":
        return _edge_on_rotate(parts)
    if d.name == "scale":
        if not 1 <= len(parts) <= 3:
            return False
        factors = [_signed(p, None) for p in parts[:2]]
        if None in factors:
            return False
        x, y = factors[0], factors[-1]
        return x is not None and y is not None and _flat(x * y)
    return any(isinstance(p, Block) and p.kind == "function" and _flattens(p) for p in parts)


def _lengths(
    values: list[Value], font_px: float, root_px: float
) -> list[tuple[_Lengths, list[float]]] | None:
    """Each value in px for each sample of the reference box (and of the viewport and line
    height when a value uses them), or None when one is not a length or percentage."""
    together = Block("(", "", tuple(values))
    bases = [
        sampled._replace(percent_of=box)
        for sampled in _bases(together, font_px, root_px, _BOX_SAMPLES[:1])
        for box in _BOX_SAMPLES
    ]
    measured = []
    for base in bases:
        lengths = [_signed(v, base) for v in values]
        if None in lengths:
            return None
        measured.append((base, [v for v in lengths if v is not None]))
    return measured


def _before_round(content: list[Value]) -> list[Value]:
    """A shape's values before its `round <border-radius>`, which leaves its area as it is."""
    for k, v in enumerate(content):
        if _is(v, "ident") and lower(v.text) == "round":
            return content[:k]
    return content


def _no_area(edges: list[Value], font_px: float, root_px: float, kind: str) -> bool:
    """A rectangle that leaves no area of the box, for every box sampled: empty, or lying
    outside the box. It is given as `inset()`'s offsets (top, right, bottom and left, each from
    its own edge), `rect()`'s edges (top and bottom from the top, right and left from the left)
    or `xywh()`'s x, y, width and height. A value Corelata cannot work out hides."""
    measured = _lengths(edges, font_px, root_px)
    if measured is None:
        return False
    if any(isnan(v) for _, values in measured for v in values):
        return True
    for base, (a, b, c, d) in measured:
        box = base.percent_of
        if kind == "inset":
            top, right, bottom, left = a, box - b, box - c, d
        elif kind == "rect":
            top, right, bottom, left = a, b, c, d
        else:
            top, right, bottom, left = b, a + c, b + d, a
        if min(bottom, box) > max(top, 0.0) and min(right, box) > max(left, 0.0):
            return False
    return True


def _empty_rectangle(block: Block, font_px: float, root_px: float) -> bool:
    """`inset()`, `rect()` or `xywh()` that leaves no area of the box."""
    values = _before_round(_parts(block.content))
    if block.name == "inset":
        if not 1 <= len(values) <= 4:
            return False
        # One to four offsets, as `margin` takes them: top, right, bottom, left.
        return _no_area([values[k] for k in _SIDES[len(values) - 1]], font_px, root_px, "inset")
    if len(values) != 4:
        return False
    if block.name == "rect":  # `auto` is the box's own edge
        edges = [
            _PERCENT_AUTO[k] if _is(v, "ident") and lower(v.text) == "auto" else v
            for k, v in enumerate(values)
        ]
        return _no_area(edges, font_px, root_px, "rect")
    if any(isinstance(v, Token) and v.number < 0 for v in values[2:]):
        return False  # a negative width or height, which CSS drops
    return _no_area(values, font_px, root_px, "xywh")


def _axis(value: Value, keywords: dict[str, float]) -> Value | None:
    """One coordinate of a `<position>`: a keyword as the percentage it stands for, or the
    value itself (a length or percentage, checked when it is measured)."""
    if not _is(value, "ident"):
        return value
    percent = keywords.get(lower(value.text))
    return None if percent is None else Token("percentage", "", percent)


def _position(values: list[Value]) -> tuple[Value, bool, Value, bool] | None:
    """The centre `at` gives a `circle()` or `ellipse()`: its x and y, each with whether it is
    measured from the right or bottom edge, from a `<position>` of one, two or four values; or
    None when CSS reads none in it."""
    words = [lower(v.text) if _is(v, "ident") else "" for v in values]
    if len(values) == 1:
        if words[0] in ("top", "bottom"):
            values, words = [_CENTRE, values[0]], ["center", words[0]]
        else:
            values, words = [values[0], _CENTRE], [words[0], "center"]
    if len(values) == 2:
        if words[0] and words[1] and (words[0] in _Y_ONLY or words[1] in _X_ONLY):
            values = values[::-1]  # two keywords, in either order
        x, y = _axis(values[0], _X_KEYWORDS), _axis(values[1], _Y_KEYWORDS)
        return None if x is None or y is None else (x, False, y, False)
    if len(values) == 4 and not words[1] and not words[3]:
        if words[0] in _Y_ONLY:
            values, words = values[2:] + values[:2], words[2:] + words[:2]
        if words[0] in _X_ONLY and words[2] in _Y_ONLY:
            return values[1], words[0] == "right", values[3], words[2] == "bottom"
    return None


def _radius(radius: str | float, centre: tuple[float, ...], box: float, axes: int) -> float:
    """A radius in px: a length, or an extent keyword measured from the centre (x and y) to the
    sides or corners of a square box; `axes` says which distances count (1 for x, 2 for y, 3 for
    both, as a circle measures)."""
    if not isinstance(radius, str):
        return radius
    x, y = centre
    sides = [abs(x), abs(box - x)] * (axes & 1 > 0) + [abs(y), abs(box - y)] * (axes & 2 > 0)
    if radius.endswith("side"):
        return (min if radius == "closest-side" else max)(sides)
    corners = [hypot(dx, dy) for dx in (x, box - x) for dy in (y, box - y)]
    return (min if radius == "closest-corner" else max)(corners)


def _empty_round(content: list[Value], font_px: float, root_px: float, count: int) -> bool:
    """`circle()` (`count` 1) or `ellipse()` (2) that leaves no area of the box, for every box
    sampled: a zero radius (a math result below zero is clamped to zero), or one that does not
    reach the box from its centre. The radius is `closest-side` unless given, so a circle
    centred on the box's edge (`circle(at 0 0)`) has none. A negative radius, and an ellipse's
    corner keyword, are dropped by CSS and hide nothing; a value Corelata cannot work out
    hides."""
    at = [k for k, v in enumerate(content) if _is(v, "ident") and lower(v.text) == "at"]
    radii = content[: at[0]] if at else content
    position = _position(content[at[0] + 1 :]) if at else (_CENTRE, False, _CENTRE, False)
    extents = _EXTENTS if count == 1 else _SIDE_EXTENTS
    if not radii:
        radii = [_CLOSEST_SIDE] * count
    elif count == 2 and len(radii) == 1 and _is(radii[0], "ident"):
        radii = radii * 2  # one extent for both axes
    keywords = [lower(r.text) if _is(r, "ident") else None for r in radii]
    if position is None or len(radii) != count or any(k not in extents for k in keywords):
        return False
    if any(isinstance(r, Token) and r.kind != "ident" and r.number < 0 for r in radii):
        return False
    x, x_from_end, y, y_from_end = position
    lengths = [r for r, k in zip(radii, keywords, strict=True) if k is None]
    measured = _lengths([x, y, *lengths], font_px, root_px)
    if measured is None:
        return False
    for base, values in measured:
        if any(isnan(v) for v in values):
            return True
        box = base.percent_of
        cx = box - values[0] if x_from_end else values[0]
        cy = box - values[1] if y_from_end else values[1]
        sizes = iter(values[2:])
        given = [next(sizes) if k is None else k for k in keywords]
        rx = _radius(given[0], (cx, cy), box, 3 if count == 1 else 1)
        ry = _radius(given[-1], (cx, cy), box, 3 if count == 1 else 2)
        if rx > 0 and ry > 0:
            # Scaled to a unit circle, the box must come nearer the centre than 1.
            dx = max(-cx, 0.0, cx - box) / rx
            dy = max(-cy, 0.0, cy - box) / ry
            if dx * dx + dy * dy < 1:
                return False
    return True


def _collinear(points: list[tuple[float, float]]) -> bool:
    """The points lie on one line (or are one point), so the polygon has no area."""
    x0, y0 = points[0]
    direction = next(((x - x0, y - y0) for x, y in points if (x, y) != (x0, y0)), None)
    if direction is None:
        return True
    dx, dy = direction
    return all(dx * (y - y0) - dy * (x - x0) == 0 for x, y in points)


def _empty_polygon(block: Block, font_px: float, root_px: float) -> bool:
    """`polygon()` that leaves no area of the box: fewer than three points, or, for each box
    sampled, all on one line or all beyond one of the box's sides. A coordinate Corelata cannot
    work out hides."""
    arguments = [_parts(argument) for argument in _arguments(block.content)]
    first = arguments[0][:1]
    if first and _is(first[0], "ident") and lower(first[0].text) in _POLYGON_OPTIONS:
        arguments = arguments[1:]  # the fill rule, or CSS Shapes 2's `round <length>`
    if not arguments or any(len(argument) != 2 for argument in arguments):
        return False
    for width, height, viewport, line in _POLYGON_BOXES:
        across = _Lengths(font_px, root_px, width, viewport, line)
        down = across._replace(percent_of=height)
        measured = [
            _signed(v, down if k else across) for point in arguments for k, v in enumerate(point)
        ]
        if None in measured:
            return False
        coordinates = [c for c in measured if c is not None]
        if any(isnan(c) for c in coordinates):
            return True
        xs, ys = coordinates[0::2], coordinates[1::2]
        outside = max(xs) <= 0 or min(xs) >= width or max(ys) <= 0 or min(ys) >= height
        if not outside and not _collinear(list(zip(xs, ys, strict=True))):
            return False
    return True


def _clips_everything(parts: list[Value], font_px: float, root_px: float) -> bool:
    """A `clip-path` basic shape that leaves no area of the box: `inset()`, `rect()` or `xywh()`
    that is empty or outside the box, `circle()` or `ellipse()` with a zero radius, or a
    `polygon()` whose points lie on one line. `url()`, `path()` and `shape()` are not worked
    out, so they hide."""
    for part in parts:
        if _is(part, "url"):
            return True
        if not (isinstance(part, Block) and part.kind == "function"):
            continue
        if part.name in _UNWORKED_SHAPES:
            return True
        if part.name in _RECTANGLES:
            return _empty_rectangle(part, font_px, root_px)
        content = _parts(part.content)
        if part.name in ("circle", "ellipse"):
            return _empty_round(content, font_px, root_px, 1 if part.name == "circle" else 2)
        if part.name == "polygon":
            return _empty_polygon(part, font_px, root_px)
    return False


def hides(style: Style, font_px: float, root_px: float, table_cell: bool = False) -> bool:
    """A declaration hides the element and everything in it: `display:none`,
    `visibility:hidden` or `collapse`, an opacity of zero or below, `mso-hide:all`, a zero
    height or width with an overflow that clips on that axis; and (CRL-248) a zero
    `font-size-adjust`, `content-visibility:hidden`, a `transform` or `scale` that flattens the
    element to a line or a point, or a `clip-path` that leaves no area. A hiding property whose
    value uses `var()` hides, and so does a style too long to read. On a table cell
    (`table_cell`) a zero `max-width` hides nothing, since browsers ignore it there."""
    if style.overlong:
        return True
    widths = _CELL_WIDTHS if table_cell else _WIDTHS
    zero_height = zero_width = clipped_x = clipped_y = False
    for d in style.declarations:
        parts = _parts(d.value)
        keyword = _keyword(parts)
        unresolved = substitutes(d.value)
        if d.name == "display" and (unresolved or keyword == "none"):
            return True
        if d.name == "visibility" and (unresolved or keyword in ("hidden", "collapse")):
            return True
        if d.name == "mso-hide" and (unresolved or keyword == "all"):
            return True
        if d.name == "opacity" and (unresolved or _zero_opacity(parts)):
            return True
        if d.name == "font-size-adjust" and (unresolved or _zero_font_adjust(parts)):
            return True
        if d.name == "content-visibility" and (unresolved or keyword == "hidden"):
            return True
        if (d.name in _TRANSFORMS or d.name in ("scale", "rotate")) and (
            unresolved or _flat_transform(d, parts)
        ):
            return True
        if d.name in _CLIP_PATHS and (unresolved or _clips_everything(parts, font_px, root_px)):
            return True
        zero_height = zero_height or (d.name in _HEIGHTS and _zero_size(d, font_px, root_px))
        zero_width = zero_width or (d.name in widths and _zero_size(d, font_px, root_px))
        if d.name in _OVERFLOW_PROPERTIES:
            x, y = _clips(d)
            clipped_x, clipped_y = clipped_x or x, clipped_y or y
    return (zero_height and clipped_y) or (zero_width and clipped_x)
