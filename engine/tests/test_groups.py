"""CRL-214: the groups a project is restricted to, and those the sign-in proxy names for a
caller."""

import pytest

from corelata.groups import (
    MAX_GROUP_LENGTH,
    MAX_GROUPS,
    GroupsError,
    clean_groups,
    parse_groups_header,
    stored_groups,
)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ([], []),
        (["red"], ["red"]),
        ([" red ", "\tblue", "red"], ["blue", "red"]),  # stripped, deduplicated, sorted
        (["red", "", "  "], ["red"]),  # empties dropped
        (["Red", "red"], ["Red", "red"]),  # case-sensitive, as identity providers send them
        (["équipe nord", "отдел"], ["équipe nord", "отдел"]),  # spaces inside a name stay
        (["x" * MAX_GROUP_LENGTH], ["x" * MAX_GROUP_LENGTH]),
        ([f"g{i}" for i in range(MAX_GROUPS)], sorted(f"g{i}" for i in range(MAX_GROUPS))),
    ],
)
def test_clean_groups(given, expected):
    assert clean_groups(given, ",") == expected


@pytest.mark.parametrize(
    ("given", "delimiter", "message"),
    [
        (["red,blue"], ",", "contains the delimiter ','"),
        (["red;blue"], ";", "contains the delimiter ';'"),
        (["red\x00"], ",", "control character"),
        (["re\nd"], ",", "control character"),
        (["red\x7f"], ",", "control character"),
        (["x" * (MAX_GROUP_LENGTH + 1)], ",", f"longer than {MAX_GROUP_LENGTH} characters"),
        ([f"g{i}" for i in range(MAX_GROUPS + 1)], ",", f"at most {MAX_GROUPS} groups"),
    ],
)
def test_clean_groups_refuses(given, delimiter, message):
    with pytest.raises(GroupsError, match=message):
        clean_groups(given, delimiter)


def test_a_comma_is_a_name_character_under_another_delimiter():
    assert clean_groups(["red,blue"], ";") == ["red,blue"]


@pytest.mark.parametrize(
    ("lines", "delimiter", "expected"),
    [
        ([], ",", set()),  # no header: no groups
        ([""], ",", set()),  # an empty header: no groups
        ([" , ,\t, "], ",", set()),  # only delimiters and spaces
        (["red, blue ,,"], ",", {"red", "blue"}),
        (["red", "blue"], ",", {"red", "blue"}),  # two header lines
        (["red", "red"], ",", {"red"}),  # the same group on two lines
        (["red; blue"], ";", {"red", "blue"}),
        (["red, blue"], ";", {"red, blue"}),  # not this deployment's delimiter: one name
        (["équipe nord,отдел"], ",", {"équipe nord", "отдел"}),
        (["Red"], ",", {"Red"}),  # case kept: `Red` is not `red`
        # no limit on a caller's groups, nor on a name's length: a long one matches nothing
        ([",".join(f"g{i}" for i in range(500))], ",", {f"g{i}" for i in range(500)}),
        (["x" * 1000], ",", {"x" * 1000}),
    ],
)
def test_parse_groups_header(lines, delimiter, expected):
    assert parse_groups_header(lines, delimiter) == frozenset(expected)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, frozenset()),  # open
        ([], frozenset()),  # open
        (["red"], frozenset({"red"})),
        (["red", "blue"], frozenset({"red", "blue"})),
        # anything else fails closed: None means "admins only", never open, and a string is
        # never read as its letters
        ("red", None),
        ([""], None),
        (["red", ""], None),
        (["red", 1], None),
        ([["red"]], None),
        ({"red": True}, None),
        (7, None),
        (True, None),
    ],
)
def test_stored_groups_fails_closed(value, expected):
    assert stored_groups(value) == expected
