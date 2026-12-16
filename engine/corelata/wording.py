"""The engine's check of a judgment's uncertainty wording (CRL-136, ICD 203 D.6.e(2)(a)-(b)).

ICD 203's rules on expressing uncertainty are mechanical: use the terms of one row of the
likelihood table, and never put a confidence level and a degree of likelihood in the same
sentence. With the lexicon's `likelihood_alternates`, `unlisted_probability_words` or
`confidence_phrases` the engine checks every key judgment and every `judgment` claim, and
`audit.apply_engine_checks` fails icd203.tc.2 on what it finds.

Matching ignores case, treats any run of whitespace as one space and takes whole words only, so
"likely" is not found inside "unlikely". At each place in the text the longest listed phrase
wins, so "very likely" is one term, not "likely", and "almost certainly" is the lexicon's
"almost certain" rather than the unlisted "certainly". A band's synonym (CRL-173: the PHIA
Yardstick's "probable" for "likely") counts as its term. A likelihood term, synonym or alternate
also matches its adverb ("almost certain" -> "almost certainly", "probable" -> "probably"), the
"(ly)" forms of the ICD 203 table. A sentence ends at ".", "!" or "?" followed by whitespace,
except a period after an abbreviation followed by a lowercase word (CRL-159) or a capitalised one
that does not start sentences (CRL-180): single letters ("U.S.", "e.g.") or a short known one
("No.", "approx.", "St.", also before a number), so "high confidence that U.S. forces will likely
withdraw" and "... that U.S. Navy vessels ..." are one sentence; a title ("Gen. Smith") ends one
only before a word such as "It" or "We" that starts sentences. A claim's text is checked as
stored, one sentence or several."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from corelata.schema import ClaimKind, ReportBody
from corelata.standards.schema import Lexicon

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
# The word before a period that, followed by a lowercase word, does not end a sentence: single
# letters with periods between ("U.S", "e.g", "J") or a short abbreviation of the domain, which a
# number may follow too ("No. 5"). A title ("Gen. Smith") does not end one unless a word that
# starts sentences follows it.
_INITIALISM = re.compile(r"(?:[^\W\d_]\.)*[^\W\d_]")
_TITLES = frozenset(
    "adm brig capt cdr col cpl dr gen gov lt maj mr mrs ms pres pvt rep rev sen sgt".split()  # noqa: SIM905
)
# Words that start a sentence rather than follow a title: "promoted to Gen. It is likely ..."
# Words that start sentences and are rarely part of a name. A capitalised word after a period
# that is on this list starts a new sentence ("the U.S. However, ..."); one that is not carries the
# sentence on ("the U.S. Navy"). Text alone can't tell "U.S. Moscow" from "U.S. Navy", so a proper
# noun after a sentence-ending initialism still joins the two sentences (CRL-180). Given names
# ("Will", "May") and words that begin names after an initialism ("Under Secretary", "First
# Army", "One") stay off the list.
_OPENERS = frozenset(
    "a an he i in it its our she that the their there these they this those we"  # noqa: SIM905
    " additionally after again almost also although and another any as at because before both"
    " but by can consequently despite during each either even every few for from furthermore"
    " hence highly his how however if indeed instead is likely many meanwhile moreover most much"
    " neither nevertheless no none nonetheless nor not of on or otherwise overall perhaps"
    " possibly probably several should similarly since so some still such then therefore though"
    " thus unless unlikely until very was were what when whereas whether which while why with"
    " within without yet you".split()
)
_ABBREVIATIONS = _TITLES | frozenset(
    "approx cf dept est etc fig inc jr ltd mt no nos sr st vol vs"  # noqa: SIM905
    " jan feb mar apr jun jul aug sep sept oct nov dec".split()
)


def _continues(head: str, rest: str) -> bool:
    """Whether a sentence goes on past `head`, which ends at a period, into `rest`."""
    words = head[:-1].rsplit(None, 1)
    word = words[-1].lstrip("([{\"'\u201c\u2018").casefold() if words else ""
    following = rest[:1]
    # A lowercase word, or a capitalised one that does not start sentences ("U.S. Navy"):
    carries_on = following.islower() or (following.isupper() and _first_word(rest) not in _OPENERS)
    if word in _TITLES:  # unless a word that starts sentences follows ("Airport Dr. We ...")
        return not rest.strip() or _first_word(rest) not in _OPENERS
    if word in _ABBREVIATIONS:
        return carries_on or following.isdigit()  # "No. 5", "approx. 10", "St. Petersburg"
    return carries_on and bool(_INITIALISM.fullmatch(word))


def _first_word(text: str) -> str:
    return text.split(None, 1)[0].strip("\"'\u201c\u2018,;:").casefold()


def _sentences(text: str) -> list[str]:
    """`text` split into sentences, keeping an abbreviation's period inside its sentence."""
    out: list[str] = []
    start = 0
    for m in _SENTENCE_END.finditer(text):
        head = text[start : m.start()]
        if head.endswith(".") and _continues(head, text[m.end() :]):
            continue
        out.append(head)
        start = m.end()
    out.append(text[start:])
    return out


class WordKind(StrEnum):
    TERM = "term"  # a likelihood term of the lexicon
    ALTERNATE = "alternate"
    UNLISTED = "unlisted"
    CONFIDENCE = "confidence"


def _norm(text: str) -> str:
    return " ".join(text.casefold().split())


def _adverb(term: str) -> str | None:
    """The "-ly" form ICD 203's table writes as "(ly)"; None when the term already is one."""
    if term.endswith("ly"):
        return None
    return term[:-1] + "y" if term.endswith("ble") else term + "ly"


@dataclass(frozen=True)
class Found:
    kind: WordKind
    phrase: str  # the listed phrase, normalised (a term's adverb is reported as the term)
    band: str = ""  # a TERM's likelihood term, normalised: the term itself, or its synonym's


class WordingCheck:
    """The lexicon's listed wording, compiled into one whole-word, longest-first pattern."""

    def __init__(self, lexicon: Lexicon) -> None:
        forms: dict[str, Found] = {}
        bands = [(w, t.term) for t in lexicon.likelihood for w in (t.term, *t.synonyms)]
        listed = [
            (WordKind.TERM, bands, True),
            (WordKind.ALTERNATE, [(w, "") for w in lexicon.likelihood_alternates], True),
            (WordKind.UNLISTED, [(w, "") for w in lexicon.unlisted_probability_words], False),
            (WordKind.CONFIDENCE, [(w, "") for w in lexicon.confidence_phrases], False),
        ]
        for kind, phrases, with_adverb in listed:  # earlier lists win a phrase listed twice
            for listed_phrase, band in phrases:
                phrase = _norm(listed_phrase)
                adverb = _adverb(phrase) if with_adverb else None
                for form in (phrase, adverb):
                    if form:
                        forms.setdefault(form, Found(kind, phrase, _norm(band)))
        self.forms = forms
        alternatives = [
            r"\s+".join(map(re.escape, form.split()))
            for form in sorted(forms, key=lambda f: (-len(f), f))
        ]
        # Matched against casefolded text, not with re.IGNORECASE: that also matches "ı" and "İ"
        # to "i", which casefold does not, so the match would have no entry in `forms`.
        self.pattern = re.compile(rf"(?<!\w)(?:{'|'.join(alternatives)})(?!\w)")

    def find(self, text: str) -> list[Found]:
        """The listed wording in `text`, in order, each place matched once."""
        return [self.forms[_norm(m.group())] for m in self.pattern.finditer(text.casefold())]

    def problems(self, text: str, likelihood_term: str | None = None) -> list[str]:
        """What is wrong with one judgment's wording, each problem a phrase completing its name:
        a confidence phrase in a sentence with a likelihood, wording off the lexicon's row, and
        (for a claim) a likelihood term its text does not use."""
        out: list[str] = []
        for sentence in _sentences(text):
            found = self.find(sentence)
            confidence = _unique(f.phrase for f in found if f.kind is WordKind.CONFIDENCE)
            likelihood = _unique(f.phrase for f in found if f.kind is not WordKind.CONFIDENCE)
            if confidence and likelihood:
                out.append(
                    "puts a confidence level and a likelihood in one sentence "
                    f"({_quoted(confidence + likelihood)})"
                )
        found = self.find(text)
        off = _unique(f.phrase for f in found if f.kind in (WordKind.ALTERNATE, WordKind.UNLISTED))
        if off:
            out.append(f"uses probability wording outside the lexicon ({_quoted(off)})")
        terms = {f.band for f in found if f.kind is WordKind.TERM}
        if likelihood_term is not None and _norm(likelihood_term) not in terms:
            out.append(f"does not use its likelihood term '{likelihood_term}' in its text")
        return out


def _unique(phrases: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(phrases))


def _quoted(phrases: list[str]) -> str:
    return ", ".join(f"'{p}'" for p in phrases)


@dataclass
class WordingProblems:
    problems: list[str]  # "key judgment 1 ..." or "c3 ...", in report order
    claim_ids: list[str]  # the claims named, in report order


def wording_problems(draft: ReportBody, lexicon: Lexicon) -> WordingProblems:
    """Every key judgment's and `judgment` claim's wording problems (CRL-136); none for a
    lexicon without the wording lists, which the engine does not check."""
    if not lexicon.checks_wording:
        return WordingProblems([], [])
    check = WordingCheck(lexicon)
    problems: list[str] = []
    for n, kj in enumerate(draft.key_judgments, start=1):
        problems += [f"key judgment {n} {p}" for p in check.problems(kj.text)]
    claim_ids: list[str] = []
    for c in draft.claims:
        if c.kind is not ClaimKind.JUDGMENT:
            continue
        found = check.problems(c.text, c.likelihood_term)
        if found:
            claim_ids.append(c.id)
            problems += [f"{c.id} {p}" for p in found]
    return WordingProblems(problems, claim_ids)
