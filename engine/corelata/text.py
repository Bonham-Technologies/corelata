"""Text helpers. `clean_text` (text every layer can store and export: XML 1.0 and Postgres
refuse some characters) lives in bonham-keel (CRL-3): change it there, not here."""

import re

from bonham_keel.text import clean_text

__all__ = ["clean_text", "key_terms"]

_WORD = re.compile(r"[A-Za-z][A-Za-z\-']{3,}")


def key_terms(statement: str) -> list[str]:
    """Distinct casefolded words of four letters or more, in order of first appearance."""
    seen: dict[str, None] = {}
    for w in _WORD.findall(statement):
        seen.setdefault(w.casefold(), None)
    return list(seen)
