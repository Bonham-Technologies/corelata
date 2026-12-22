"""The exact checks a standards owner adds to a pack's rules (CRL-217, `Rule.engine_check`).

Six kinds. Five read the report over a scope: every key judgment, each analysis section with a
given heading, or the whole report. `forbidden_terms` and `pattern` fail a sentence that uses a
listed term or matches the pattern, `max_sentence_words` one that is too long, `required_terms`
a key judgment, section or report that does not use every listed term, and `section_required` an
analysis without the section. The sixth, `processing_statement` (CRL-278), reads the run's
sources instead and fails one whose text a tool made that its processing statement does not name
(`corelata.processing`). Terms match whole words, ignoring case and treating any run of
whitespace as one space, as the wording check does (`corelata.wording`, CRL-136), and text is
split into sentences the same way. A pattern is matched sentence by sentence, never against the
whole report, so its cost stays linear (`corelata.standards.patterns`), and it reads at most
`MAX_SENTENCE` characters of each (CRL-256): `pattern_cut_lines` names each check that found
nothing in a sentence it did not read to the end, a degradation of the delivered report.

`stages.audit.apply_engine_checks` fails each rule whose check finds a problem, with the rule's
severity and route, whatever the auditor said, and `engine_only_findings` does so when the audit
is incomplete; a check run applies the same functions."""

import re
from collections.abc import Callable
from dataclasses import dataclass

from corelata.assumptions import Problems
from corelata.processing import names_tool
from corelata.schema import ReportBody, Source
from corelata.standards.patterns import MAX_SENTENCE
from corelata.standards.schema import (
    ForbiddenTerms,
    MaxSentenceWords,
    PatternCheck,
    ProcessingStatement,
    RequiredTerms,
    ResolvedPack,
    SectionRequired,
    SectionScope,
)
from corelata.wording import _sentences

# How a degradation line for a pattern check cut short starts (CRL-256)
PATTERN_CUT = "pattern check cut short"


@dataclass(frozen=True)
class _Unit:
    where: str  # how a finding names it: "key judgment 2", "section 'Outlook'", "the title"
    text: str
    claim_ids: tuple[str, ...] = ()


def _ids(units: list[_Unit]) -> tuple[str, ...]:
    return tuple(c for u in units for c in u.claim_ids)


def _heading(text: str) -> str:
    return " ".join(text.casefold().split())


def _judgments(draft: ReportBody) -> list[_Unit]:
    return [
        _Unit(f"key judgment {n}", kj.text, tuple(kj.claim_ids))
        for n, kj in enumerate(draft.key_judgments, start=1)
    ]


def _sections(draft: ReportBody, heading: str | None = None) -> list[tuple[str, list[_Unit]]]:
    """Each analysis section's name and paragraphs, or only the sections headed `heading`."""
    out = []
    for s in draft.analysis:
        if heading is None or _heading(s.heading) == _heading(heading):
            where = f"section '{' '.join(s.heading.split())}'"
            out.append((where, [_Unit(where, p.text, tuple(p.claim_ids)) for p in s.paragraphs]))
    return out


def _report(draft: ReportBody) -> list[_Unit]:
    """The report's prose, piece by piece, in reading order."""
    units = [_Unit("the title", draft.title), *_judgments(draft)]
    units.append(_Unit("the scope note", draft.scope_note))
    units += [u for _, paragraphs in _sections(draft) for u in paragraphs]
    for n, alt in enumerate(draft.alternatives, start=1):
        for text in (alt.hypothesis, alt.assessment):
            units.append(_Unit(f"alternative {n}", text, tuple(alt.claim_ids)))
    units += [
        _Unit(f"gaps and indicators item {n}", text)
        for n, text in enumerate(draft.gaps_and_indicators, start=1)
    ]
    summary = draft.source_summary
    if summary is not None:
        for text in (summary.strengths_and_weaknesses, summary.corroboration):
            units.append(_Unit("the source summary", text))
    units += [
        _Unit(f"the assumption entry for {a.claim_id}", a.if_wrong, (a.claim_id,))
        for a in draft.assumptions
    ]
    units += [_Unit(f"indicator {n}", i.text) for n, i in enumerate(draft.indicators, start=1)]
    return [u for u in units if u.text.strip()]


def _units(scope: str | SectionScope, draft: ReportBody) -> list[_Unit]:
    if isinstance(scope, SectionScope):
        return [u for _, paragraphs in _sections(draft, scope.section) for u in paragraphs]
    return _judgments(draft) if scope == "key_judgments" else _report(draft)


def _terms_pattern(terms: list[str]) -> re.Pattern[str]:
    """One whole-word, longest-first pattern for `terms`, ignoring case and spacing."""
    phrases = sorted({" ".join(t.split()) for t in terms}, key=lambda t: (-len(t), t))
    alternatives = [r"\s+".join(map(re.escape, p.split())) for p in phrases]
    return re.compile(rf"(?<!\w)(?:{'|'.join(alternatives)})(?!\w)", re.IGNORECASE)


class _Found:
    def __init__(self) -> None:
        self.problems: list[str] = []
        self.claim_ids: list[str] = []

    def add(self, problem: str, claim_ids: tuple[str, ...] = ()) -> None:
        if problem not in self.problems:
            self.problems.append(problem)
        self.claim_ids += [c for c in claim_ids if c not in self.claim_ids]

    def result(self) -> Problems:
        return Problems(self.problems, self.claim_ids)


def _by_sentence(units: list[_Unit], found: _Found, test: Callable[[str], str]) -> None:
    """`test` each sentence of each unit; what it returns names the sentence's problem."""
    for unit in units:
        for sentence in _sentences(unit.text):
            problem = test(sentence.strip())
            if problem:
                found.add(f"{unit.where} {problem}", unit.claim_ids)


def _forbidden(check: ForbiddenTerms, draft: ReportBody, found: _Found) -> str:
    terms = _terms_pattern(check.terms)

    def test(sentence: str) -> str:
        used = list(dict.fromkeys(m.group() for m in terms.finditer(sentence)))
        quoted = ", ".join(f"'{u}'" for u in used)
        return f'uses {quoted} in "{sentence}"' if used else ""

    _by_sentence(_units(check.scope, draft), found, test)
    return "Reword each sentence named without the term it uses."


def _compiled(check: PatternCheck) -> re.Pattern[str]:
    return re.compile(check.pattern, 0 if check.case_sensitive else re.IGNORECASE)


def _first_match(pattern: re.Pattern[str], sentence: str) -> tuple[re.Match[str] | None, bool]:
    """The first match with text in what the check reads of `sentence` (an empty match is no
    text to name), and whether it read only part of it: the first `MAX_SENTENCE` characters
    (CRL-256). There `$` and `\\b` at the last characters read would test the cut, not the
    sentence, so a match that reaches them does not count."""
    if len(sentence) <= MAX_SENTENCE:
        return next((m for m in pattern.finditer(sentence) if m.group()), None), False
    read = pattern.finditer(sentence[:MAX_SENTENCE])
    return next((m for m in read if m.group() and m.end() <= MAX_SENTENCE - 2), None), True


def _pattern(check: PatternCheck, draft: ReportBody, found: _Found) -> str:
    pattern = _compiled(check)

    def test(sentence: str) -> str:
        match, _ = _first_match(pattern, sentence)
        return f"matches the pattern with '{match.group()}' in \"{sentence}\"" if match else ""

    _by_sentence(_units(check.scope, draft), found, test)
    return "Reword each sentence named so it no longer matches the rule's pattern."


def _max_words(check: MaxSentenceWords, draft: ReportBody, found: _Found) -> str:
    def test(sentence: str) -> str:
        words = len(sentence.split())
        if words <= check.max:
            return ""
        return f'has a sentence of {words} words, more than {check.max}: "{sentence}"'

    _by_sentence(_units(check.scope, draft), found, test)
    return f"Split or shorten each sentence named to at most {check.max} words."


def _required(check: RequiredTerms, draft: ReportBody, found: _Found) -> str:
    # each whole the scope names, with its parts: a term is used when one part uses it, so a
    # phrase is never found across the end of one part and the start of the next
    scope = check.scope
    if isinstance(scope, SectionScope):
        sections = _sections(draft, scope.section)
        if not sections:
            found.add(f"the analysis has no section headed '{scope.section}'")
        wholes = [(where, units, _ids(units)) for where, units in sections]
    elif scope == "key_judgments":
        wholes = [(u.where, [u], u.claim_ids) for u in _judgments(draft)]
    else:
        wholes = [("the report", _report(draft), ())]
    for where, parts, claim_ids in wholes:
        for term in dict.fromkeys(" ".join(t.split()) for t in check.terms):
            pattern = _terms_pattern([term])
            if not any(pattern.search(part.text) for part in parts):
                found.add(f"{where} does not use '{term}'", claim_ids)
    return "Use each term named where the rule asks for it."


def _section(check: SectionRequired, draft: ReportBody, found: _Found) -> str:
    name = check.scope.section
    sections = _sections(draft, name)
    if not sections:
        found.add(f"the analysis has no section headed '{name}'")
    elif not any(u.text.strip() for _, units in sections for u in units):
        found.add(f"the analysis section headed '{name}' has no text")
    return f"Add an analysis section headed '{name}' and write it."


def _processing(sources: list[Source], found: _Found) -> str:
    for s in sources:
        if not names_tool(s):
            found.add(
                f"source {s.id} ({' '.join(s.name.split())}) has no processing statement naming "
                "the tool that transcribed it"
            )
    return (
        "State the source's processing (the tool that transcribed it) where its details are "
        "stated, then start a new run."
    )


_KINDS = {
    "forbidden_terms": _forbidden,
    "required_terms": _required,
    "pattern": _pattern,
    "max_sentence_words": _max_words,
    "section_required": _section,
}


def checked_rules(pack: ResolvedPack) -> list[str]:
    """The ids of the rules with an engine check."""
    return [r.id for r in pack.rules if r.engine_check is not None]


def engine_check_problems(
    pack: ResolvedPack, draft: ReportBody, sources: list[Source] | None = None
) -> dict[str, tuple[Problems, str]]:
    """Each checked rule's problems on `draft` (none when its check passes) and the fix the
    finding recommends: the check's own `fix`, or its kind's. `sources` are the run's, for the
    processing check, which finds nothing without them (`StageContext.processing_sources`)."""
    out: dict[str, tuple[Problems, str]] = {}
    for rule in pack.rules:
        check = rule.engine_check
        if check is None:
            continue
        found = _Found()
        if isinstance(check, ProcessingStatement):
            fix = _processing(sources or [], found)
        else:
            fix = _KINDS[check.kind](check, draft, found)
        out[rule.id] = (found.result(), check.fix or fix)
    return out


def pattern_cut_lines(pack: ResolvedPack, draft: ReportBody) -> list[str]:
    """A degradation line for each rule whose pattern check read only part of a sentence and
    found nothing in it (CRL-256), naming where the sentences are; a sentence it failed is
    named in the rule's finding instead."""
    lines = []
    for rule in pack.rules:
        check = rule.engine_check
        if not isinstance(check, PatternCheck):
            continue
        pattern = _compiled(check)
        places: list[str] = []
        for unit in _units(check.scope, draft):
            for sentence in _sentences(unit.text):
                sentence = sentence.strip()
                cut = len(sentence) > MAX_SENTENCE and unit.where not in places
                if cut and _first_match(pattern, sentence)[0] is None:
                    places.append(unit.where)
        if places:
            lines.append(
                f"{PATTERN_CUT}: rule {rule.id} read only the first {MAX_SENTENCE} characters "
                f"of a sentence in {', '.join(places)}"
            )
    return lines
