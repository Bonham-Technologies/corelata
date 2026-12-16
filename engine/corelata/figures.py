"""The engine's check of the figures and dates in a claim against its cited evidence (CRL-212).

A claim can quote the right passage and still state a figure the passage does not give ("14,800
containers" over a log that says 2,950). For each claim with evidence the engine reads the
numbers (with their percent and magnitude words), dates and years in its text and looks for each
in its evidence: the claim's quotes (a quoted value counts only if its unit says it too, since a
fuzzy quote match tolerates a changed figure) and the full text of each cited unit the claim does
not quote. A value found nowhere is `unmatched`.

Reading. "14,800", "14.8 thousand" and "14.8k" are 14800; "500m" is 500 or 500 million (both are
tried); "11 percent", "11 per cent" and "11%" are 11. "2 May 2026", "May 2, 2026" and
"2026-05-02" are one date, "July 2026" a month, a bare 1900-2100 integer a year. In the evidence
the number words zero to twenty count too ("Six trains"), and a month named without its year
("July") matches the claim's month when the year appears anywhere in the cited sources or their
date. A hedge ("about 15,000") lets the evidence round to the claim's significant figures, and a
magnitude word to every digit it writes ("10 million" is 10.4 million, not 14 million);
"more than"/"over" and "less than"/"under" take any value on that side. A year of the evidence is
never such a value ("about 2,000" is not "In 2024"). Both texts are read under NFKC (CRL-222), so
full-width "１４，８００" is 14,800; superscripts, fractions and circled numbers stay as written.

Not read, so never flagged: a number touching a letter, "_" or "/" (src2/u14, c3, icd203, 1st),
part of a dotted chain or a time (3.2.1, tc.8, 14:00), cut by a comma (a truncated "14,8"), after a
hyphen that follows a letter (COVID-19, F-16, mid-1), except a year after "mid", "pre", "post",
"early", "late" or "end" ("mid-2025" is read), or, in a claim, after a label word (section 3, No. 5,
ICD 203, Table 2; "source 2", "report 3", "claim 4" and "figure 5" only for a plain number of two
digits at most and only as a noun, which is anywhere but after a subject: "they report 12 deaths",
"officials also claim 40", "they didn't report 12" and "reports 14,800" are figures, while "but
source 2" and "the latest report 3" are labels; an irregular plural is no subject, so "police
report 12" stays a label, as "the police report 2" must). The evidence is read without the label
rule, and number words are read only there: "two sources agree" is no figure in a claim, "Six
trains" is one in evidence.

Soft values never fail a rule and are worded more gently on the Claims tab: every unmatched value
of a `judgment` claim, every unmatched value of an `assumption` claim (CRL-221: an assumption may
state its own premise, "assuming throughput stays near 3,000 a day", and a value at odds with its
evidence is recorded for the reviewer like any other, since the check cannot tell a premise from
a misread figure), and `derived` values, a number the claim works out from two of its
evidence's numbers (sum, difference, ratio as a percent, percent change) at the precision it
writes. Whether a claim works a figure out is the writer's answer (`Claim.derived`, CRL-232): a
claim marked true has its figure taken as derived only when the arithmetic checks out, else the
figure is unmatched like any other; a claim marked false never derives one, whatever its
wording. A claim with no answer (a record from before the marker, a claim the structurer of a
check mapped, an edited sentence) is read as before: derived when it says so with a word such as
"fewer", "rose", "total" or "percent"."""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import permutations

from corelata.ingest.units import UnitIndex
from corelata.schema import Claim, ClaimKind, FigureCheck, ReportBody, Source

_MONTHS = {
    name: n
    for n, names in enumerate(
        (
            ("January", "Jan"),
            ("February", "Feb"),
            ("March", "Mar"),
            ("April", "Apr"),
            ("May",),
            ("June", "Jun"),
            ("July", "Jul"),
            ("August", "Aug"),
            ("September", "Sep", "Sept"),
            ("October", "Oct"),
            ("November", "Nov"),
            ("December", "Dec"),
        ),
        start=1,
    )
    for name in names
}
# Capitalised only, so the verb "may" is no month.
_MONTH = rf"(?P<month>{'|'.join(sorted(_MONTHS, key=len, reverse=True))})\.?"
_YEAR = r"(?P<year>(?:19|20)\d\d|2100)"
_DAY = r"(?P<day>[0-3]?\d)(?:st|nd|rd|th)?"
_DATES = [
    re.compile(r"(?<![\w/.\-])(?P<year>\d{4})-(?P<m>\d{2})-(?P<day>\d{2})(?![\w/]|[.,]\d)"),
    re.compile(rf"(?<![\w/.\-]){_DAY}\s+{_MONTH}(?:,?\s+{_YEAR})?(?![\w/])"),
    re.compile(rf"(?<![\w/]){_MONTH}\s+{_DAY}(?:,?\s+{_YEAR})?(?![\w/]|[.,]\d)"),
    re.compile(rf"(?<![\w/]){_MONTH}\s+{_YEAR}(?![\w/]|[.,]\d)"),
]
_MONTH_NAME = re.compile(rf"(?<![\w/]){_MONTH}(?!\w)")
_NUMBER = re.compile(
    r"(?<![\w/.:§,])(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<dec>\d+))?"
    r"(?P<suffix>[kK]|[mM][nN]?|[bB][nN])?(?![\w/]|[.,:]\d)"
)
_PERCENT = re.compile(r"\s*(?:%|percent\b|per\s+cent\b)", re.IGNORECASE)
_MAGNITUDE = re.compile(r"\s+(?P<word>thousand|million|billion|trillion)\b", re.IGNORECASE)
_SCALE = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12}
_SUFFIX = {"k": (1e3,), "m": (1.0, 1e6), "mn": (1e6,), "bn": (1e9,)}
_WORD = re.compile(r"[^\W\d_]+|§")
# Words that number what follows them in a claim ("section 3", "ICD 203"): the number is a label,
# not a figure. Singular only: "sections 3 and 4" is rare, and plurals are reporting verbs too
# ("the operator reports 14,800").
_LABEL_WORDS = (
    "§ annex app appendix art article ch chap chapter clause fig hypothesis icd item judgment"
    " no nos option p page para paragraph phase pp resolution rule sec section step table"
    " tier version vol volume"
)
_LABELS = frozenset(_LABEL_WORDS.split())
# Also verbs ("they claim 300", "the operator reports ..."): a label only before a plain number
# of at most two digits ("source 2", "report 3", "claim 4", "figure 5").
_SHORT_LABELS = frozenset(["claim", "figure", "report", "source"])
# ... and only where it is a noun. It is a verb, and its number is read, only after a subject:
# a pronoun or an auxiliary from the list below ("they report 12 deaths", "did not report 12")
# or a plural ("officials claim 40", "Reuters report 12"), with an adverb between them allowed
# ("they also report 12"). Anywhere else ("but source 2", "also source 2", "the latest report 3",
# "the UN's report 3") it stays a label (CRL-222).
_VERB_CONTEXT_WORDS = (
    "i we you they who did do does may might can cannot could will would should must"
)
_VERB_CONTEXT = frozenset(_VERB_CONTEXT_WORDS.split())
# A contracted auxiliary is one too ("didn't", "can't", "they'd", "they'll") (CRL-261)
_CONTRACTED = re.compile(r"(?:n['’]t|['’](?:d|ll))$", re.IGNORECASE)
# Adverbs between a subject and its verb: the subject is the word before them ("they also
# report 12"; "also source 2" has none). None is an adjective ("the agencies' quarterly report
# 3", "their first report 3"), so a possessive before one still makes a label (CRL-261).
_ADVERB_WORDS = (
    "also still now often not never again already always usually both each jointly"
    " independently separately repeatedly reportedly"
)
_ADVERBS = frozenset(_ADVERB_WORDS.split())
# Words ending in "s" that are no plural subject
_S_WORDS_TEXT = (
    "as has was is its his this thus plus perhaps unless whereas across besides always"
    " sometimes ours yours theirs hers"
)
_S_WORDS = frozenset(_S_WORDS_TEXT.split())
_LAST_WORD = re.compile(r"[^\W\d_]+$")
# A year after a hyphen that follows one of these is read ("mid-2025", "pre-2020"); any other
# number after a hyphen that follows a letter is part of a name (COVID-19, F-16, mid-1) (CRL-222).
_HYPHEN_PREFIXES = frozenset(["mid", "pre", "post", "early", "late", "end"])
# How far back a number's label, hedge or hyphen is looked for (keeps a parse linear).
_LOOKBACK = 60
_APPROX_WORDS = "about around roughly approximately approx nearly almost some circa c estimated"
_APPROX = frozenset(_APPROX_WORDS.split())
_AT_LEAST = tuple(
    f" {p}" for p in ("more than", "over", "at least", "above", "upwards of", "in excess of")
)
_AT_MOST = tuple(f" {p}" for p in ("less than", "fewer than", "under", "up to", "at most", "below"))
_NUMBER_WORDS = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen"
    " fourteen fifteen sixteen seventeen eighteen nineteen twenty"
)
_WORDS = {w: n for n, w in enumerate(_NUMBER_WORDS.split())}
_NUMBER_WORD = re.compile(rf"\b(?:{'|'.join(_WORDS)})\b", re.IGNORECASE)
_CUE_WORDS = (
    "fewer more less rose rise rises risen rising fell fall falls fallen falling drop"
    " drops dropped increase increased increases decrease decreased decreases decline"
    " declined declines grew grow grows growth gain gained lost loss up down total totals"
    " totalled totaled combined together sum share difference gap change changed compared"
    " higher lower percent cent net ratio average"
)
_CUES = frozenset(_CUE_WORDS.split())
_ANY_YEAR = re.compile(r"(?<!\d)((?:19|20)\d\d|2100)(?!\d)")
# Above this many numbers in a claim's evidence the engine looks for no derived value.
DERIVED_LIMIT = 40


@dataclass(frozen=True)
class Value:
    """One figure as written: a number (its possible readings), a year or a date."""

    text: str
    kind: str  # "number", "year" or "date"
    numbers: tuple[float, ...] = ()
    decimals: int = 0
    sig: int | None = None  # rounding to this many significant figures is allowed
    side: int = 0  # 1: "more than" (any larger value), -1: "less than" (any smaller one)
    date: tuple[int | None, int | None, int | None] = (None, None, None)  # year, month, day


def _normal(text: str) -> str:
    """`text` under NFKC, so full-width "１４，８００" reads as "14,800" (CRL-222). A numeric
    character that is no decimal digit (a superscript, a fraction, a circled number) is kept as
    written: NFKC would make "10²" read as 102 and a footnote "14,800¹" as 14,8001."""
    if text.isascii():
        return text
    keep = "".join(c for c in set(text) if c.isnumeric() and not c.isdecimal())
    if not keep:
        return unicodedata.normalize("NFKC", text)
    parts = re.split(f"([{re.escape(keep)}])", text)
    return "".join(p if i % 2 else unicodedata.normalize("NFKC", p) for i, p in enumerate(parts))


def _previous_words(head: str, n: int = 3) -> list[str]:
    return [w.casefold() for w in _WORD.findall(head)][-n:]


def _dates(text: str) -> tuple[list[tuple[int, Value]], str]:
    """The dates in `text` with where each starts, and the text with them blanked out."""
    found: list[tuple[int, Value]] = []
    chars = list(text)
    for pattern in _DATES:
        for m in pattern.finditer("".join(chars)):
            groups = m.groupdict()
            month = int(groups["m"]) if groups.get("m") else _MONTHS[groups["month"]]
            day = int(groups["day"]) if groups.get("day") else None
            year = int(groups["year"]) if groups.get("year") else None
            if not 1 <= month <= 12 or (day is not None and not 1 <= day <= 31):
                continue
            found.append(
                (m.start(), Value(m.group().strip().rstrip("."), "date", date=(year, month, day)))
            )
            chars[m.start() : m.end()] = " " * (m.end() - m.start())
    return found, "".join(chars)


def _significant(digits: str, decimals: str, *, zeros: bool = False) -> int:
    """The significant figures written; `zeros` counts an integer's trailing zeros too, as in
    "10 million", which is not "14 million" (CRL-222)."""
    whole = (digits + decimals).lstrip("0")
    if not decimals and not zeros:
        whole = whole.rstrip("0")
    return max(1, len(whole))


def _labelled(words: list[str], head: str, digits: str, plain: bool) -> bool:
    """The number is a label's ("section 3", "source 2"), not a figure."""
    touching = head.rstrip(" .")[-1:]
    if not words or not (touching.isalpha() or touching == "§"):
        return False
    if words[-1] in _LABELS:
        return True
    if words[-1] not in _SHORT_LABELS or not plain or len(digits) > 2:
        return False
    # the text before the label word, and before an adverb there: only a subject makes it a verb
    before = _LAST_WORD.sub("", head.rstrip(" .")).rstrip()
    adverb = _LAST_WORD.search(before)
    if adverb and adverb.group().casefold() in _ADVERBS:
        before = before[: adverb.start()].rstrip()
    if _CONTRACTED.search(before):
        return False
    if not before[-1:].isalpha() or before.endswith(("'s", "’s")):
        return True
    w = _previous_words(before, 1)[0]
    plural = w.endswith("s") and not w.endswith(("ss", "us", "is")) and w not in _S_WORDS
    return not (w in _VERB_CONTEXT or plural)


def _numbers(blanked: str, labels: bool) -> list[tuple[int, Value]]:
    found: list[tuple[int, Value]] = []
    for m in _NUMBER.finditer(blanked):
        start, end = m.span()
        head = blanked[max(0, start - _LOOKBACK) : start]
        before = head.rstrip()
        digits, dec, suffix = (
            m.group("int").replace(",", ""),
            m.group("dec") or "",
            m.group("suffix"),
        )
        hyphenated = before[-1:] in "-–" and before[-2:-1].isalpha()
        words = _previous_words(head)
        value = float(f"{digits}.{dec}" if dec else digits)
        scales: tuple[float, ...] = (1.0,)
        rounded = False  # a magnitude rounds to the digits written ("10 million": 2 figures)
        written = m.group()
        if suffix:
            scales, rounded = _SUFFIX[suffix.casefold()], True
        elif mag := _MAGNITUDE.match(blanked, end):
            scales, rounded = (_SCALE[mag.group("word").casefold()],), True
            written += mag.group()
        elif pct := _PERCENT.match(blanked, end):
            written += pct.group()
        plain = written == m.group() and "," not in digits and not dec and not suffix
        if hyphenated and not (
            plain and len(digits) == 4 and _previous_words(before, 1)[0] in _HYPHEN_PREFIXES
        ):
            continue  # COVID-19, F-16, mid-1; "mid-2025" is read
        if labels and _labelled(words, head, digits, plain):
            continue
        lead = " " + " ".join(words[-2:])  # whole words: "turnover 5,000" is not "over 5,000"
        side = 1 if lead.endswith(_AT_LEAST) else -1 if lead.endswith(_AT_MOST) else 0
        hedged = bool(words and words[-1] in _APPROX)
        year = plain and len(digits) == 4 and 1900 <= int(digits) <= 2100
        found.append(
            (
                start,
                Value(
                    text=written.strip(),
                    kind="year" if year else "number",
                    numbers=tuple(value * s for s in scales),
                    decimals=len(dec),
                    sig=(
                        _significant(digits, dec, zeros=not hedged) if rounded or hedged else None
                    ),
                    side=side,
                ),
            )
        )
    return found


def claim_values(text: str, *, labels: bool = True) -> list[Value]:
    """The figures a claim states, in order (module docstring). `labels=False` (the evidence)
    reads a number after a label word too: an extra evidence value can only clear a flag."""
    dates, blanked = _dates(_normal(text))
    return [v for _, v in sorted(dates + _numbers(blanked, labels), key=lambda p: p[0])]


@dataclass
class _Evidence:
    numbers: list[float] = field(default_factory=list)  # every number, year and number word
    counted: list[float] = field(default_factory=list)  # numbers proper: derived operands
    words: list[float] = field(default_factory=list)  # number words ("Six")
    dates: list[tuple[int | None, int | None, int | None]] = field(default_factory=list)
    months: set[int] = field(default_factory=set)  # months named, with or without a year
    years: set[int] = field(default_factory=set)  # of the evidence and the cited sources

    @property
    def amounts(self) -> list[float]:
        """The values a hedge ("about", "more than") may match: never a year, so "about 2,000
        troops" is not found in "In 2024, 1,200 troops"."""
        return self.counted + self.words

    def add(self, text: str) -> None:
        text = _normal(text)
        values = claim_values(text, labels=False)
        for v in values:
            self.numbers += v.numbers
            if v.kind == "number":
                self.counted += v.numbers
            if v.kind == "year":
                self.years.add(int(v.numbers[0]))
            if v.kind == "date":
                self.dates.append(v.date)
                if v.date[0] is not None:
                    self.years.add(v.date[0])
        words = [float(_WORDS[w.group().casefold()]) for w in _NUMBER_WORD.finditer(text)]
        self.words += words
        self.numbers += words
        self.months |= {_MONTHS[m.group("month")] for m in _MONTH_NAME.finditer(text)}


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))


def _round_sig(x: float, sig: int) -> float:
    if x == 0:
        return 0.0
    return float(f"{x:.{sig - 1}e}")


def _number_found(v: Value, numbers: Iterable[float], amounts: Iterable[float] = ()) -> bool:
    """`v` is one of `numbers`, or within what its hedge allows of one of `amounts`."""
    if any(_same(c, e) for e in numbers for c in v.numbers):
        return True
    for e in amounts:
        for c in v.numbers:
            if (v.side > 0 and e >= c) or (v.side < 0 and e <= c):
                return True
            if v.sig is not None and _same(_round_sig(e, v.sig), _round_sig(c, v.sig)):
                return True
    return False


def _found(v: Value, ev: _Evidence) -> bool:
    if v.kind == "number":
        return _number_found(v, ev.numbers, ev.amounts)
    if v.kind == "year":
        return _number_found(v, ev.numbers, ev.amounts) or int(v.numbers[0]) in ev.years
    year, month, day = v.date
    for y, m, d in ev.dates:
        same_day = m == month and (day is None or d == day)
        if same_day and (year is None or y == year or (y is None and year in ev.years)):
            return True
    if day is None:
        return month in ev.months and year in ev.years
    # "6 July trains" reads as a date; the evidence may say "Six ... July trains"
    return (
        year is None
        and month in ev.months
        and _number_found(Value("", "number", (day,)), ev.numbers)
    )


def _derived(v: Value, ev: _Evidence, allowed: bool) -> bool:
    """`v` is worked out from two of the evidence's numbers at the precision it is written;
    never unless `allowed` (the claim is marked derived, or unmarked and cued)."""
    if v.kind != "number" or not allowed or len(ev.counted) > DERIVED_LIMIT:
        return False
    for a, b in permutations(dict.fromkeys(ev.counted), 2):
        results = [a + b, abs(a - b)]
        if b:
            results += [a / b * 100, abs(a - b) / b * 100]
        for x in results:
            for c in v.numbers:
                if _same(round(x, v.decimals), c):
                    return True
                if v.sig is not None and _same(_round_sig(x, v.sig), _round_sig(c, v.sig)):
                    return True
    return False


def _source_years(s: Source) -> set[int]:
    texts = [u.text for u in s.units]
    texts += [str(s.provenance.get("date") or ""), s.stated.date_of_information]
    return {int(y) for t in texts for y in _ANY_YEAR.findall(_normal(t))}


def _evidence(claim: Claim, index: UnitIndex, years: dict[str, set[int]]) -> _Evidence | None:
    refs = [r for r in dict.fromkeys(claim.evidence) if index.has(r)]
    if not refs:
        return None
    ev = _Evidence()
    for source in {s.id: s for s, _ in map(index.get, refs)}.values():
        # a source's years once per check, however many of its units the claims cite
        if source.id not in years:
            years[source.id] = _source_years(source)
        ev.years |= years[source.id]
    quoted = {q.ref for q in claim.quotes if index.has(q.ref)}
    for q in claim.quotes:
        if q.ref not in quoted:
            continue
        unit = _Evidence()
        unit.add(index.text(q.ref))
        mine = _Evidence()
        mine.add(q.text)
        # a quoted figure counts only where its unit gives it too (a fuzzy quote may change it)
        ev.numbers += [n for n in mine.numbers if any(_same(n, u) for u in unit.numbers)]
        ev.counted += [n for n in mine.counted if any(_same(n, u) for u in unit.counted)]
        ev.words += [n for n in mine.words if any(_same(n, u) for u in unit.words)]
        ev.dates += [d for d in mine.dates if d in unit.dates]
        ev.months |= mine.months & unit.months
        ev.years |= mine.years & unit.years
    for ref in refs:
        if ref not in quoted:
            ev.add(index.text(ref))
    return ev


def check_claim(
    claim: Claim, index: UnitIndex, years: dict[str, set[int]] | None = None
) -> FigureCheck | None:
    """The claim's unmatched figures; None when it has none or no evidence the run holds.
    `years` keeps each source's years from one claim to the next."""
    ev = _evidence(claim, index, {} if years is None else years)
    if ev is None:
        return None
    text = _normal(claim.text)
    words = {w.casefold() for w in _WORD.findall(text)}
    cued = bool(words & _CUES) or "%" in text
    # CRL-232: the writer's marker decides; only a claim without one falls back on its wording
    allowed = cued if claim.derived is None else claim.derived
    unmatched: list[str] = []
    derived: list[str] = []
    for v in claim_values(claim.text):
        if v.text in unmatched or _found(v, ev):
            continue
        unmatched.append(v.text)
        if _derived(v, ev, allowed):
            derived.append(v.text)
    if not unmatched:
        return None
    return FigureCheck(
        claim_id=claim.id,
        unmatched_values=unmatched,
        derived_values=derived,
        judgment=claim.kind is ClaimKind.JUDGMENT,
        assumption=claim.kind is ClaimKind.ASSUMPTION,
    )


def figure_checks(draft: ReportBody, index: UnitIndex) -> list[FigureCheck]:
    """Every claim's unmatched figures, in claim order; claims with none are left out."""
    years: dict[str, set[int]] = {}
    checks = (check_claim(claim, index, years) for claim in draft.claims)
    return [c for c in checks if c is not None]


def figure_problems(checks: list[FigureCheck]) -> dict[str, list[str]]:
    """With the profile's `figure_check: fail`, the engine's `icd203.tc.8` evidence for each
    claim with a figure that is neither soft (a judgment's or an assumption's) nor derived:
    "figure not in cited evidence: 14,800 (c3)"."""
    out: dict[str, list[str]] = {}
    for c in checks:
        hard = [v for v in c.unmatched_values if v not in c.derived_values]
        if hard and not (c.judgment or c.assumption):
            out[c.claim_id] = [f"figure not in cited evidence: {', '.join(hard)} ({c.claim_id})"]
    return out
