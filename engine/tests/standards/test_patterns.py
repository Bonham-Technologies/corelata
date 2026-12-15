"""CRL-217: the linear-time patterns a rule's `pattern` engine check may use."""

import re
import time
import warnings
from types import SimpleNamespace

import pytest

from corelata.standards import patterns
from corelata.standards.patterns import MAX_LENGTH, MAX_PATHS, PatternRefused, check_pattern

BACKSLASH = "\\"  # spelled out where an escape would read as a Python one

ACCEPTED = [
    (r"\bprobably\b", 1),
    (r"[A-Z]{2,5}-\d{1,6}", 4 * 6),
    (r"(?:a|b)?c", 3),
    (r"(?:a|)", 2),
    (r"colou?r", 2),
    (r"a{0,50}", 51),
    (r"a{3}", 1),
    (r"a{0}", 1),
    (r"(?:a?){13}", 2**13),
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
    (r"(?:)", 1),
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


def test_the_bound_is_exactly_the_limit():
    ten = "(?:" + "|".join("abcdefghij") + ")"
    assert check_pattern(ten * 4) == MAX_PATHS
    with pytest.raises(PatternRefused, match="more than 10000 ways"):
        check_pattern(ten * 4 + "(?:a|b)")
    assert check_pattern("(?:x|y)" * 13) == 2**13
    with pytest.raises(PatternRefused):
        check_pattern("(?:x|y)" * 14)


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


def test_the_worst_accepted_pattern_matches_a_long_sentence_quickly():
    worst = "(?:a?){13}b"
    assert check_pattern(worst) <= MAX_PATHS
    sentence = "a" * 5000
    started = time.perf_counter()
    assert re.search(worst, sentence) is None
    assert time.perf_counter() - started < 2
