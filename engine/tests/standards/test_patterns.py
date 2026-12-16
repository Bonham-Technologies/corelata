"""CRL-217: the linear-time patterns a rule's `pattern` engine check may use."""

import re
import time
import warnings
from types import SimpleNamespace

import pytest

from corelata.standards import patterns
from corelata.standards.patterns import (
    MAX_LENGTH,
    MAX_PATHS,
    MAX_SENTENCE,
    MAX_WORK,
    PatternRefused,
    check_pattern,
)

BACKSLASH = "\\"  # spelled out where an escape would read as a Python one

ACCEPTED = [
    (r"\bprobably\b", 1),
    (r"[A-Z]{2,5}-\d{1,6}", 4 * 6),
    (r"(?:a|b)?c", 3),
    (r"(?:a|)", 2),
    (r"colou?r", 2),
    (r"a{0,50}", 51),
    (r"a{3}", 1),
    (r"(?:a?){9}", 2**9),
    (r"(?:a|b|c){2}", 9),
    (r"^The\b", 1),
    (r"x$", 1),
    (r"\.\$\(\)\{\}\[\]\|\?\*\+\^\\\-", 1),
    (r"[^\s]", 1),
    (r"[a-z\-]", 1),
    (r"[-a]", 1),
    (r"[a-]", 1),
    (r"[\d\w\s\D\W\S.\]]", 1),
    (r"\d\w\s\D\W\S", 1),
    (r"(?:(?:a|b)c|d)", 3),
    ("é{2} – ok", 1),
    ("a" * MAX_LENGTH, 1),
]


@pytest.mark.parametrize(("pattern", "paths"), ACCEPTED)
def test_an_accepted_pattern_has_its_path_bound_and_compiles(pattern, paths):
    assert check_pattern(pattern) == paths
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        re.compile(pattern)


@pytest.mark.parametrize(
    ("pattern", "why"),
    [
        (r"(?:a{0,50}){0,50}", "more than 10000 ways"),
        (r"(?:a?){30}", "more than 10000 ways"),
        (r"(?:a?){50}a{50}", "more than 10000 ways"),
        (r"(?:a|a){14}", "more than 10000 ways"),
        (r"(?:a{0,9}){0,9}", "more than 10000 ways"),
        (r"(?:a?){13}", "their product may be at most 10000"),
        (r"(?:\w?){13}(?:\w{50}){10}Z", "their product may be at most 10000"),
        (r"(?:\w?){6}(?:\w{50}){6}Z", "their product may be at most 10000"),
        (r"(?:(?:\w{50}){50}){5}", "their product may be at most 10000"),
        (r"^", "can only match empty text"),
        (r"$", "can only match empty text"),
        (r"\b", "can only match empty text"),
        (r"a{0}", "a repeat of none is pointless"),
        (r"ab{0,0}", "a repeat of none is pointless"),
        (r"(?:ab){0}c", "a repeat of none is pointless"),
        (r"(?:)", "can only match empty text"),
        (r"^(?:\b|$){3}", "repeats something that matches no text"),
        (r"(?:(?:(?:\b){50}){50}){50}Z", "repeats something that matches no text"),
        (r"(?:(?:(?:(?:\b){50}){50}){50}){50}Z", "repeats something that matches no text"),
        (r"(?:(?:(?:(?:){50}){50}){50}){50}Z", "repeats something that matches no text"),
        (r"(?:(?:(?:(?:a{0}){50}){50}){50}){50}Z", "a repeat of none is pointless"),
        (r"(?:a(?:(?:(?:\b){50}){50}){50}){2}Z", "repeats something that matches no text"),
        (r"(?:^)?a", "repeats something that matches no text"),
        (r"(?:\b$){2}a", "repeats something that matches no text"),
        # zero-width parts in sequence inside a repeated group that matches text: each is a step
        ("(?:(?:" + "a{0}" * 45 + ".){50}){50}Z", "a repeat of none is pointless"),
        ("(?:(?:(?:" + "a{0}" * 40 + ".){50}){50}){3}Z", "a repeat of none is pointless"),
        ("(?:(?:(?:" + "\\b" * 87 + ".){50}){50}){3}Z", "their product may be at most 10000"),
        ("(?:(?:" + "\\b" * 3 + ".){50}){50}Z", "their product may be at most 10000"),
        ("(?:(?:" + "^$\\b" * 10 + ".){50}){10}Z", "their product may be at most 10000"),
        ("(?:(?:(?:\\b|$)(?:\\b|^)\\b.){50}){50}Z", "more than 10000 ways"),
        ("(?:(?:\\b(?:\\b\\b|.)\\b.){1}){50}Z", "more than 10000 ways"),
        ("(?:(?:\\b\\b\\b\\b.){50}){50}Z", "their product may be at most 10000"),
        (r"(a+)+$", "capturing groups are not allowed"),
        (r".*", "'*' repeats without a bound"),
        (r"a+", "'+' repeats without a bound"),
        (r"^*", "'*' repeats without a bound"),
        (r"a{1,}", "write a repeat as {m} or {m,n}"),
        (r"a{,3}", "write a repeat as {m} or {m,n}"),
        (r"a{", "write a repeat as {m} or {m,n}"),
        (r"a{51}", "may go up to 50, not 51"),
        (r"a{3,2}", "bounds reversed"),
        (r"{", "nothing for '{' to repeat"),
        (r"?a", "nothing for '?' to repeat"),
        (r"a}", "write a literal '}'"),
        (r"a]", "write a literal ']'"),
        (r"a??", "may not follow another"),
        (r"a?+", "may not follow another"),
        (r"a{2}{3}", "may not follow another"),
        (r"^?", "nothing to repeat"),
        (r"\b?", "nothing to repeat"),
        (r"(?=x)", "only (?:...) groups"),
        (r"(?!x)", "only (?:...) groups"),
        (r"(?<=x)a", "only (?:...) groups"),
        (r"(?P<n>a)", "only (?:...) groups"),
        (r"(?>a)", "only (?:...) groups"),
        (r"(?(1)a|b)", "only (?:...) groups"),
        (r"(?i)a", "only (?:...) groups"),
        (r"(?i:a)", "only (?:...) groups"),
        (r"(a)\1", "capturing groups are not allowed"),
        (r"\1", r"'\1' is not allowed"),
        (r"\101", r"'\1' is not allowed"),
        (r"\0", r"'\0' is not allowed"),
        (r"\N{EM DASH}", r"'\N' is not allowed"),
        (BACKSLASH + "x41", r"'\x' is not allowed"),
        (BACKSLASH + "u0041", r"'\u' is not allowed"),
        (r"\A", r"'\A' is not allowed"),
        (r"\Z", r"'\Z' is not allowed"),
        (r"\B", r"'\B' is not allowed"),
        (r"\n", r"'\n' is not allowed"),
        (r"\q", r"'\q' is not allowed"),
        ("a\\", "ends with a backslash"),
        (r"(?:a", "unbalanced '('"),
        (r"a)", "unbalanced ')'"),
        (r"[a", "unterminated class"),
        (r"[]a]", "write a ']' inside a class"),
        (r"[^]a]", "write a ']' inside a class"),
        (r"[[a]", "write a '[' inside a class"),
        (r"[a--b]", "write '--' inside a class"),
        (r"[--a]", "write '--' inside a class"),
        (r"[a&&b]", "write '&&' inside a class"),
        (r"[a~~b]", "write '~~' inside a class"),
        (r"[a||b]", "write '||' inside a class"),
        (r"[z-a]", "range z-a has its ends reversed"),
        (r"[\d-z]", "a range must join two characters"),
        (r"[a-\d]", "a range must join two characters"),
        (r"[\q]", r"'\q' is not allowed"),
        (r"[\b]", r"'\b' is not allowed"),
        ("[a\\", "ends with a backslash"),
        ("", "the pattern is empty"),
        ("a" * (MAX_LENGTH + 1), f"at most {MAX_LENGTH} are allowed"),
    ],
)
def test_a_pattern_outside_the_allow_list_is_refused(pattern, why):
    with pytest.raises(PatternRefused, match=re.escape(why)):
        check_pattern(pattern)


def test_the_bounds_are_exactly_the_limits():
    """Paths times the most steps one path takes is the work bound: 50 paths of up to 200
    steps, a step being one character or one zero-width test such as `\\b`."""
    assert MAX_WORK == MAX_PATHS == 10_000
    assert check_pattern(r"\w{0,49}(?:\w{50}){3}Z") == 50
    with pytest.raises(PatternRefused, match="in 50 ways of up to 201 steps each"):
        check_pattern(r"\w{0,49}(?:\w{50}){3}\wZ")
    ten = "(?:" + "|".join("abcdefghij") + ")"
    with pytest.raises(PatternRefused, match="in 10000 ways of up to 4 steps each"):
        check_pattern(ten * 4)
    with pytest.raises(PatternRefused, match="more than 10000 ways"):
        check_pattern(ten * 4 + "(?:a|b)")
    assert check_pattern("(?:x|y)" * 9) == 2**9  # 512 paths of 9 steps
    assert check_pattern(r"(?:\b\w){50}(?:\w{50}){2}Z") == 1  # 251 steps, 151 of them characters
    assert check_pattern(r"\w{0,48}\b(?:\w{50}){3}Z") == 49  # 49 paths of up to 200 steps
    with pytest.raises(PatternRefused, match="in 50 ways of up to 201 steps each"):
        check_pattern(r"\w{0,49}\b(?:\w{50}){3}Z")  # the \b is a step
    with pytest.raises(PatternRefused):
        check_pattern("(?:x|y)" * 10)


@pytest.mark.parametrize("error", [re.error("refused by re"), FutureWarning("refused by re")])
def test_a_pattern_re_refuses_is_refused_whatever_the_parser_says(monkeypatch, error):
    """Never more lenient than `re`: a pattern `re` refuses, or warns about, is refused."""

    def compile_(pattern):
        if isinstance(error, Warning):
            warnings.warn(error, stacklevel=1)
        raise error

    monkeypatch.setattr(patterns, "re", SimpleNamespace(compile=compile_, error=re.error))
    with pytest.raises(PatternRefused, match="does not compile: refused by re"):
        check_pattern("abc")


# What a clock may add to a fast measurement on a busy runner, in seconds
NOISE = 0.005


def _took(pattern: re.Pattern[str], sentence: str, clock) -> float:
    """The fastest of three searches of `sentence`, as the check searches it."""
    best = float("inf")
    for _ in range(3):
        started = clock()
        next((m for m in pattern.finditer(sentence) if m.group()), None)
        best = min(best, clock() - started)
    return best


def _linear(pattern: re.Pattern[str], clock=time.perf_counter) -> bool:
    """Whether searching a sentence of `MAX_SENTENCE` characters, the most the check reads, takes
    at most ten times as long as one a quarter as long. Linear work takes four times as long, or
    a little more where a long pattern runs into the end of the shorter sentence, and quadratic
    work sixteen. Each sentence is the other's baseline on the same runner, so a slow one, or
    coverage tracing, slows both alike (CRL-256)."""
    for unit in ("a", "a ", "ab", "a-"):
        short = unit * (MAX_SENTENCE // 4 // len(unit))
        long = unit * (MAX_SENTENCE // len(unit))
        if _took(pattern, long, clock) > 10 * _took(pattern, short, clock) + NOISE:
            return False
    return True


WORST = [
    r"(?:\w?){4}(?:\w{50}){10}Z",  # few paths, each as long as a sentence
    r"(?:\w?){8}(?:\w{19})Z",  # many paths of middling length
    r"\w{0,49}(?:\w{50}){3}Z",  # at the bound exactly
    r"(?:\w?){9}Z",  # many short paths
    r"(?:\b\w\b){50}Z",  # zero-width steps between the characters it matches
    "(?:(?:" + "\\b" * 47 + ".){10}){20}Z",  # mostly zero-width steps, near the bound
    r"(?:\b|$|^|\w){4}(?:\b\w){7}Z",  # zero-width alternatives, many paths
]


@pytest.mark.parametrize("worst", WORST)
def test_the_worst_accepted_patterns_match_a_long_sentence_in_linear_time(worst):
    """Paths times the longest match bounds the work at each position of the sentence, so
    matching stays linear in its length (CRL-217)."""
    check_pattern(worst)
    assert _linear(re.compile(worst, re.IGNORECASE))  # as the check matches (`corelata.checks`)


def test_the_linear_time_test_holds_on_a_slow_runner():
    """CRL-256: a runner twenty times slower, as a clock twenty times faster shows it, still
    passes: no bound in seconds that a slow runner or coverage tracing could cross."""
    fast_clock = lambda: 20 * time.perf_counter()  # noqa: E731
    assert _linear(re.compile(WORST[1], re.IGNORECASE), fast_clock)


def test_the_linear_time_test_fails_quadratic_work():
    """A pattern outside the allow-list whose work grows with the square of the sentence's
    length fails it, so the test still tells linear from not."""
    with pytest.raises(PatternRefused):
        check_pattern(r"\w*Z")
    assert not _linear(re.compile(r"\w*Z", re.IGNORECASE))
