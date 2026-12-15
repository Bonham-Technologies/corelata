"""Project groups (CRL-214): the groups a project is restricted to, and the groups the sign-in
proxy names for a caller in `auth.groups_header`. Names are matched exactly, case and inner spaces
included, as identity providers send them. Pure: no I/O."""

import unicodedata
from collections.abc import Iterable
from typing import Any

MAX_GROUPS = 50  # on one project
MAX_GROUP_LENGTH = 100  # characters, for a project's group or an admin group
_STRIP = " \t"


class GroupsError(ValueError):
    """A group name a project cannot be restricted to."""


def group_name_error(name: str, delimiter: str) -> str | None:
    """Why `name` cannot be a project's group or an admin group, or None when it can."""
    if not name:
        return "a group name is empty"
    if name != name.strip(_STRIP):
        return f"group {name!r} has a space or tab at either end"
    if any(unicodedata.category(c) == "Cc" for c in name):
        return f"group {name!r} has a control character"
    if delimiter in name:
        # the header would split it into two names that each match other groups
        return f"group {name!r} contains the delimiter {delimiter!r} (auth.groups_delimiter)"
    if len(name) > MAX_GROUP_LENGTH:
        return f"group {name[:20]!r}... is longer than {MAX_GROUP_LENGTH} characters"
    return None


def clean_groups(values: Iterable[str], delimiter: str) -> list[str]:
    """The groups to store on a project: each stripped of spaces and tabs, empties dropped,
    deduplicated and sorted. GroupsError for a name with a control character or the delimiter, a
    name over MAX_GROUP_LENGTH characters, or more than MAX_GROUPS groups."""
    cleaned: set[str] = set()
    for value in values:
        name = value.strip(_STRIP)
        if not name:
            continue
        if (error := group_name_error(name, delimiter)) is not None:
            raise GroupsError(error)
        cleaned.add(name)
    if len(cleaned) > MAX_GROUPS:
        raise GroupsError(f"a project has at most {MAX_GROUPS} groups, not {len(cleaned)}")
    return sorted(cleaned)


def parse_groups_header(lines: Iterable[str], delimiter: str) -> frozenset[str]:
    """The groups the proxy names for a caller: every header line (already decoded), split on the
    delimiter, each piece stripped of spaces and tabs, empties dropped. Never raises, and puts no
    limit on how many groups or how long a name: a name no project has simply matches nothing."""
    return frozenset(
        name for line in lines for piece in line.split(delimiter) if (name := piece.strip(_STRIP))
    )


def stored_groups(value: Any) -> frozenset[str] | None:
    """A project's stored `groups` as a set: empty for a project open to everyone (NULL or `[]`),
    None for a value that is not a list of non-empty strings. None fails closed: only admins read
    such a project, and a string is never read as its letters."""
    if value is None:
        return frozenset()
    if not isinstance(value, list) or not all(isinstance(g, str) and g for g in value):
        return None
    return frozenset(value)
