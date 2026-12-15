"""The patterns a rule's `pattern` engine check may use (CRL-217): regular expressions that
Python's `re` matches in time linear in the text.

A backtracking engine is slow when a pattern can match the same text in very many ways, which
takes an unbounded repeat (`*`, `+`, `{m,}`) or many bounded ones nested, or when each of those
ways is long. So a pattern may use only bounded repeats, and two numbers are bounded. Its paths,
the number of ways it can match a piece of text: an atom has one, a sequence the product of its
parts', an alternation the sum of its branches', `x?` one more than `x`'s, and `x{m,n}` the sum
of `x`'s to the power k for k from m to n. And its length, the most characters one path can
match: a character or class has one, `^`, `$` and `\\b` none, a sequence the sum of its parts',
an alternation its longest branch's, and `x{m,n}` n times `x`'s. At each position of a sentence
`re` tries each path at most once, character by character, so its work there is at most paths
times length; a pattern whose paths exceed `MAX_PATHS` (`(?:a{0,50}){0,50}`, `(?:a?){30}`) or
whose paths times length exceed `MAX_WORK` (`(?:\\w?){13}(?:\\w{50}){10}Z`) is refused. Matching
one sentence then takes at most `MAX_WORK` steps per character, linear in its length. A pattern
whose length is 0 (`^`, `\\b`, `a{0}`) can only match empty text, finds nothing, and is refused, as
is a repeat of a part whose length is 0 (`(?:\\b){50}`, `(?:a{0}){50}`): `re` runs each of its
rounds, which the bound would not count.

The check is an allow-list parser, not `re`'s own: whatever it does not recognise is refused, so
it is never more lenient than `re`, and every pattern it accepts is compiled by `re` before it is
accepted (a warning counts as a refusal). Allowed: literal characters, `.`, a character class
(`[a-z]`, `[^0-9]`, with `\\d \\w \\s` and their negations inside), `\\d \\w \\s \\D \\W \\S`,
`\\b`, `^`, `$`, a backslash before any ASCII punctuation, `(?:...)` groups, `|`, and the repeats
`?`, `{m}` and `{m,n}` with n at most `MAX_REPEAT`. Refused, among others: `*`, `+`, `{m,}`,
`{,n}`, lazy and possessive repeats, capturing groups, backreferences, lookaround, named, atomic
and conditional groups, inline flags, `\\A`, `\\Z`, octal, `\\x`, `\\u` and `\\N{...}` escapes,
and a pattern longer than `MAX_LENGTH` characters."""

import re
import string
import warnings

MAX_LENGTH = 200
MAX_REPEAT = 50
MAX_PATHS = 10_000
MAX_WORK = 10_000  # paths times the longest match
_CAP = MAX_PATHS + 1  # every count above the bound is the same refusal; keep the numbers small
_LONG = MAX_WORK + 1  # likewise for lengths
_CLASS_ESCAPES = frozenset("dDwWsS")
_PUNCTUATION = frozenset(string.punctuation)
_SET_OPERATORS = frozenset("-&~|")  # doubled inside a class, `re` warns of a future meaning
_BRACES = re.compile(r"\{(\d+)(?:,(\d+))?\}")


class PatternRefused(ValueError):
    """A pattern the `pattern` check does not accept; the message says why."""


def check_pattern(pattern: str) -> int:
    """The pattern's paths, or `PatternRefused` naming what is not allowed."""
    if not pattern:
        raise PatternRefused("the pattern is empty")
    if len(pattern) > MAX_LENGTH:
        raise PatternRefused(
            f"the pattern has {len(pattern)} characters; at most {MAX_LENGTH} are allowed"
        )
    paths, length = _Parser(pattern).parse()
    if paths > MAX_PATHS:
        raise PatternRefused(
            f"the pattern can match a piece of text in more than {MAX_PATHS} ways; use fewer or "
            "smaller nested repeats"
        )
    if length == 0:
        raise PatternRefused("the pattern can only match empty text, so it would find nothing")
    if paths * length > MAX_WORK:
        long = f"{length}" if length < _LONG else f"more than {MAX_WORK}"
        raise PatternRefused(
            f"the pattern can match a piece of text in {paths} ways, each up to {long} characters "
            f"long; their product may be at most {MAX_WORK}: use fewer or shorter repeats"
        )
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            re.compile(pattern)
    except (re.error, Warning) as e:  # the parser accepted what `re` does not: refuse it
        raise PatternRefused(f"the pattern does not compile: {e}") from e
    return paths


def _repeat(paths: int, low: int, high: int) -> int:
    """The paths of `x{low,high}` for an `x` with `paths`: the sum of paths**k, capped."""
    total, term = 0, 1
    for k in range(high + 1):
        if k >= low:
            total = min(total + term, _CAP)
        term = min(term * paths, _CAP)
    return total


class _Parser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def _peek(self, offset: int = 0) -> str | None:
        at = self.pos + offset
        return self.text[at] if at < len(self.text) else None

    def _refuse(self, why: str) -> PatternRefused:
        return PatternRefused(f"{why} at position {self.pos}")

    def parse(self) -> tuple[int, int]:
        """The pattern's paths and length (the most characters one path matches)."""
        bounds = self._alternation()
        if self.pos < len(self.text):  # only a ')' stops an alternation early
            raise self._refuse("unbalanced ')'")
        return bounds

    def _alternation(self) -> tuple[int, int]:
        paths, length = self._sequence()
        while self._peek() == "|":
            self.pos += 1
            more, longer = self._sequence()
            paths, length = min(paths + more, _CAP), max(length, longer)
        return paths, length

    def _sequence(self) -> tuple[int, int]:
        paths, length = 1, 0
        while (c := self._peek()) is not None and c not in "|)":
            atom, repeatable = self._atom()
            more, longer = self._quantified(atom, repeatable)
            paths, length = min(paths * more, _CAP), min(length + longer, _LONG)
        return paths, length

    def _quantified(self, atom: tuple[int, int], repeatable: bool) -> tuple[int, int]:
        c = self._peek()
        if c == "?":
            self.pos += 1
            low, high = 0, 1
        elif c == "{":
            low, high = self._braces()
        elif c in ("*", "+"):
            raise self._refuse(
                f"'{c}' repeats without a bound; write {{m,n}} with n at most {MAX_REPEAT}"
            )
        else:
            return atom
        if not repeatable:
            raise self._refuse("nothing to repeat")
        paths, length = atom
        if length == 0:  # `re` runs each round, but the bound would count none of them
            raise self._refuse("the pattern repeats something that matches no text")
        if self._peek() in ("?", "+", "*", "{"):
            raise self._refuse("a repeat may not follow another (no lazy or possessive repeats)")
        return _repeat(paths, low, high), min(length * high, _LONG)

    def _braces(self) -> tuple[int, int]:
        match = _BRACES.match(self.text, self.pos)
        if match is None:
            raise self._refuse(f"write a repeat as {{m}} or {{m,n}} with n at most {MAX_REPEAT}")
        low = int(match.group(1))
        high = low if match.group(2) is None else int(match.group(2))
        if high > MAX_REPEAT:
            raise self._refuse(f"a repeat may go up to {MAX_REPEAT}, not {high}")
        if low > high:
            raise self._refuse(f"the repeat {{{low},{high}}} has its bounds reversed")
        self.pos = match.end()
        return low, high

    def _atom(self) -> tuple[tuple[int, int], bool]:
        """One atom's paths and length, and whether a repeat may follow it."""
        c = self.text[self.pos]
        if c == "(":
            return self._group(), True
        if c == "[":
            self._class()
            return (1, 1), True
        if c == "\\":
            repeatable = self._escape()  # only `\\b` may not repeat, and it matches no character
            return (1, 1 if repeatable else 0), repeatable
        if c in ("^", "$"):
            self.pos += 1
            return (1, 0), False
        if c in ("*", "+", "?", "{"):
            raise self._refuse(f"nothing for '{c}' to repeat")
        if c in ("]", "}"):
            raise self._refuse(f"write a literal '{c}' as '\\{c}'")
        self.pos += 1  # a literal character, or `.`
        return (1, 1), True

    def _group(self) -> tuple[int, int]:
        if not self.text.startswith("(?:", self.pos):
            if self._peek(1) == "?":
                raise self._refuse(
                    "only (?:...) groups are allowed: no lookaround, named, atomic or "
                    "conditional groups and no inline flags"
                )
            raise self._refuse("write a group as (?:...); capturing groups are not allowed")
        start = self.pos
        self.pos += 3
        bounds = self._alternation()
        if self._peek() != ")":
            self.pos = start
            raise self._refuse("unbalanced '('")
        self.pos += 1
        return bounds

    def _escape(self) -> bool:
        """An escape outside a class; whether a repeat may follow it (not after `\\b`)."""
        c = self._peek(1)
        if c == "b":
            self.pos += 2
            return False
        if c is not None and (c in _CLASS_ESCAPES or c in _PUNCTUATION):
            self.pos += 2
            return True
        raise self._refuse(self._bad_escape(c))

    @staticmethod
    def _bad_escape(c: str | None) -> str:
        if c is None:
            return "the pattern ends with a backslash"
        return (
            f"'\\{c}' is not allowed; the escapes allowed are \\d \\w \\s \\D \\W \\S \\b and a "
            "backslash before punctuation"
        )

    def _class(self) -> None:
        start = self.pos
        self.pos += 1
        if self._peek() == "^":
            self.pos += 1
        if self._peek() == "]":
            raise self._refuse("write a ']' inside a class as '\\]'")
        while True:
            c = self._peek()
            if c is None:
                self.pos = start
                raise self._refuse("unterminated class '['")
            if c == "]":
                self.pos += 1
                return
            low = self._class_char()
            if self._peek() == "-" and self._peek(1) not in (None, "]"):
                if self._peek(1) == "-":
                    raise self._refuse("write '--' inside a class with one of them escaped")
                if low is None:
                    raise self._refuse("a range must join two characters")
                self.pos += 1
                high = self._class_char()
                if high is None:
                    raise self._refuse("a range must join two characters")
                if low > high:
                    raise self._refuse(f"the range {low}-{high} has its ends reversed")

    def _class_char(self) -> str | None:
        """One member of a class: the character, or None for `\\d` and the like."""
        c = self.text[self.pos]
        if c == "[":
            raise self._refuse("write a '[' inside a class as '\\['")
        if c in _SET_OPERATORS and self._peek(1) == c:
            raise self._refuse(f"write '{c}{c}' inside a class with one of them escaped")
        if c != "\\":
            self.pos += 1
            return c
        escaped = self._peek(1)
        if escaped is not None and escaped in _CLASS_ESCAPES:
            self.pos += 2
            return None
        if escaped is not None and escaped in _PUNCTUATION:
            self.pos += 2
            return escaped
        raise self._refuse(self._bad_escape(escaped))
