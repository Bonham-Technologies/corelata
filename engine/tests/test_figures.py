"""CRL-212: the engine checks every figure and date in a claim against its cited evidence."""

import pytest

from corelata.bench import REAL_SCENARIOS_DIR
from corelata.figures import check_claim, claim_values, figure_checks, figure_problems
from corelata.ingest.pdf_tables import TableSearch
from corelata.ingest.units import UnitIndex, make_source
from corelata.quotes import quote_found
from corelata.scenarios import load_scenario, scenario_sources
from corelata.schema import Claim, ReportBody, Source
from corelata.testing.pdf import Table, make_pdf
from corelata.testing.sources import text_source
from tests.timing import GROWTH, grows_linearly

RAIL = scenario_sources(load_scenario(REAL_SCENARIOS_DIR / "conflicting-rail-figures.yaml"))


def _draft(*claims: dict) -> ReportBody:
    return ReportBody.model_validate(
        {
            "title": "t",
            "handling_marking": "UNCLASSIFIED",
            "key_judgments": [],
            "scope_note": "s",
            "sources": [],
            "analysis": [],
            "alternatives": [],
            "gaps_and_indicators": [],
            "claims": list(claims),
        }
    )


def _fact(cid: str, text: str, *evidence: str, kind: str = "fact", quotes=(), derived=None) -> dict:
    return {
        "id": cid,
        "text": text,
        "kind": kind,
        "evidence": list(evidence),
        "likelihood_term": "likely" if kind == "judgment" else None,
        "quotes": [{"ref": r, "text": t} for r, t in quotes],
        "derived": derived,
    }


def _unmatched(*claims: dict, sources=RAIL) -> dict[str, list[str]]:
    checks = figure_checks(_draft(*claims), UnitIndex.from_sources(sources))
    return {c.claim_id: c.unmatched_values for c in checks}


def test_conflicting_rail_figures_flags_the_operator_total_over_the_terminal_log():
    # the bench scenario's conflict: the operator's 14,800 containers is not the terminal's count
    claim = "The terminal received 14,800 containers from Tarvos in July."
    assert _unmatched(_fact("c1", claim, "src2/u1")) == {"c1": ["14,800"]}
    assert _unmatched(_fact("c1", claim.replace("July", "the period"), "src1/u1")) == {}
    assert _unmatched(_fact("c2", "Road arrivals from Tarvos rose 11% in July.", "src2/u2")) == {}
    assert _unmatched(_fact("c3", "6 July trains were cancelled.", "src2/u2")) == {}


def _values(text: str) -> list[str]:
    return [v.text for v in claim_values(text)]


@pytest.mark.parametrize(
    ("claim", "evidence"),
    [
        ("14,800 containers", "It carried 14.8 thousand containers."),
        ("14.8 thousand containers", "It carried 14,800 containers."),
        ("14.8k containers", "It carried 14,800 containers."),
        ("a $500m loan", "a loan of 500 million dollars"),
        ("a 500m runway", "a runway of 500 metres"),
        ("2.5bn euros", "2,500,000,000 euros"),
        ("rose 11 percent", "rose 11%"),
        ("rose 11%", "rose 11 per cent"),
        ("rose 11 per cent", "rose 11 percent"),
        ("on 2 May 2026", "began on May 2, 2026"),
        ("on May 2, 2026", "began 2026-05-02"),
        ("on 2026-05-02", "began on 2 May 2026"),
        ("on 2 May", "began on 2 May 2026"),
        ("on 2 May 2026", "In 2026 it began on 2 May."),
        ("in July 2026", "summary dated 14 July 2026"),
        ("in 2026", "summary dated 14 July 2026"),
        ("in 2026", "the 2026 figures"),
        ("about 15,000 containers", "14,800 containers"),
        ("more than 14,000 containers", "14,800 containers"),
        ("fewer than 15,000 containers", "14,800 containers"),
        ("6 trains were cancelled", "Six trains were cancelled."),
        ("weekly trains rose from 9 to 16", "trains rose from 9-16 a week"),
        ("2,950 containers", "Rail arrivals: 2,950."),
    ],
)
def test_a_figure_written_another_way_is_found(claim, evidence):
    src = text_source("src1", evidence)
    assert _unmatched(_fact("c1", claim, "src1/u1"), sources=[src]) == {}


@pytest.mark.parametrize(
    ("claim", "evidence"),
    [
        ("14,800 containers", "It carried 14,700 containers."),
        ("about 15,000 containers", "It carried 13,800 containers."),
        ("more than 15,000 containers", "14,800 containers"),
        ("less than 14,000 containers", "14,800 containers"),
        ("rose 12 percent", "rose 11%"),
        ("on 3 May 2026", "began on 2 May 2026"),
        ("in June 2026", "summary dated 14 July 2026"),
        ("in 2025", "summary dated 14 July 2026"),
        ("about 10 trains", "0 trains"),
        ("on 6 July", "trains ran in July"),
        # a hedge never reaches a year
        ("about 2,000 troops", "In 2024, 1,200 troops were deployed."),
        ("more than 500 casualties", "In 2025, 120 casualties were reported."),
    ],
)
def test_a_different_figure_is_not_found(claim, evidence):
    src = text_source("src1", evidence)
    assert list(_unmatched(_fact("c1", claim, "src1/u1"), sources=[src])) == ["c1"]


@pytest.mark.parametrize(
    "text",
    [
        "as src2/u14 and c3 say",
        "under icd203.tc.8 and ICD 203",
        "section 3.2, paragraph 5, No. 5, Table 2, § 4 and §7",
        "the 1st and 2nd trains of the 21st century",
        "at 14:00",
        "COVID-19 and the F-16",
        "source 2, report 3, phase 1, option 2, hypothesis 1, judgment 2",
        "One alternative is that two sources agree",
        "a truncated 14,8",
        "clause 3.2.1",
    ],
)
def test_ordinals_section_numbers_and_ids_are_not_figures(text):
    assert _values(text) == []


def test_values_are_read_in_order_as_written():
    text = "From 9-16 trains, 2,950 containers. Up 11 per cent in July 2026, from 2 May."
    assert _values(text) == ["9", "16", "2,950", "11 per cent", "July 2026", "2 May"]


def test_a_month_without_its_year_takes_the_year_of_its_source():
    # src2/u2 says "July" and "Six"; its year is in src2/u1
    claim = "Six trains were cancelled in July 2026; 6 July trains in all."
    assert _unmatched(_fact("c1", claim, "src2/u2")) == {}
    dated = Source.model_validate(
        text_source("src1", "The July figures.").model_dump()
        | {"provenance": {"date": "2026-08-10"}}
    )
    assert _unmatched(_fact("c1", "in July 2026", "src1/u1"), sources=[dated]) == {}
    assert _unmatched(_fact("c1", "in July 2025", "src1/u1"), sources=[dated]) == {
        "c1": ["July 2025"]
    }


def test_a_quoted_claim_reads_its_quotes_and_the_units_it_does_not_quote():
    quotes = [("src2/u1", "41 trains and 2,950 containers in July")]
    # 3,300 is in the quoted unit but outside the quote
    claim = _fact("c1", "41 trains, 2,950 containers; June had 3,300.", "src2/u1", quotes=quotes)
    assert _unmatched(claim) == {"c1": ["3,300"]}
    # a second cited unit with no quote is read in full
    claim = _fact("c1", "2,950 containers; 11 percent more road arrivals.", "src2/u1", "src2/u2")
    claim["quotes"] = [{"ref": "src2/u1", "text": quotes[0][1]}]
    assert _unmatched(claim) == {}


def test_a_fuzzy_quote_does_not_lend_its_changed_figure():
    # at quote_match_threshold 0.8 this quote would pass; its 14,800 is still not in the unit
    quotes = [("src2/u1", "Rail arrivals from Tarvos: 41 trains and 14,800 containers in July")]
    claim = _fact("c1", "41 trains carried 14,800 containers.", "src2/u1", quotes=quotes)
    assert quote_found(quotes[0][1], RAIL[1].units[0].text, 0.8)
    assert _unmatched(claim) == {"c1": ["14,800"]}


# CRL-326: one unit, the figure in its second sentence
TERMINAL = (
    "A second grain terminal is planned for 2027. It will double the port's capacity from "
    "4 million to 8 million tonnes a year."
)
PLANNED = "A second grain terminal is planned for 2027."
RAISED = "A new terminal in 2027 will raise grain capacity to 8 million tonnes a year."


def _check(text: str, *quotes: str, unit: str = TERMINAL, refs=("src1/u1",), **fields):
    index = UnitIndex.from_sources([text_source("src1", unit, "Barley takes 14,800 wagons.")])
    claim = _fact("c1", text, *refs, quotes=[("src1/u1", q) for q in quotes], **fields)
    return check_claim(Claim.model_validate(claim), index)


def test_a_figure_outside_the_quoted_words_is_told_apart_from_one_found_nowhere():
    found = _check(RAISED, PLANNED)
    assert (found.unmatched_values, found.unquoted_values) == (["8 million"], ["8 million"])
    assert figure_problems([found]) == {"c1": ["figure outside the quoted words: 8 million (c1)"]}
    # quoting the sentence that gives it too, or nothing at all, leaves nothing to say
    assert _check(RAISED, PLANNED, TERMINAL[45:]) is None
    assert _check(RAISED) is None


def test_a_figure_in_no_cited_passage_reads_as_before():
    nowhere = _check(RAISED.replace("8 million", "9 million"), PLANNED)
    assert nowhere.unmatched_values == ["9 million"] and nowhere.unquoted_values == []
    assert "unquoted_values" not in nowhere.model_dump()
    assert figure_problems([nowhere]) == {"c1": ["figure not in cited evidence: 9 million (c1)"]}
    # the passage that gives it is in the source but not cited
    uncited = _check("The 2027 terminal needs 14,800 wagons.", PLANNED)
    assert (uncited.unmatched_values, uncited.unquoted_values) == (["14,800"], [])
    # cited and not quoted, that passage is read in full, as it always was
    assert _check("It needs 14,800 wagons.", PLANNED, refs=("src1/u1", "src1/u2")) is None


def test_a_claim_with_both_kinds_names_each_once_the_missing_first():
    both = _check("From 4 million, capacity reaches 8 million, then 9 million tonnes.", PLANNED)
    assert both.unmatched_values == ["4 million", "8 million", "9 million"]
    assert both.unquoted_values == ["4 million", "8 million"]
    assert figure_problems([both]) == {
        "c1": [
            "figure not in cited evidence: 9 million (c1)",
            "figure outside the quoted words: 4 million, 8 million (c1)",
        ]
    }


def test_two_quotes_of_one_unit_with_the_figure_in_neither():
    found = _check(RAISED, PLANNED, "It will double the port's capacity")
    assert found.unquoted_values == ["8 million"]


@pytest.mark.parametrize("kind", ["judgment", "assumption"])
def test_a_soft_claims_figure_outside_the_quoted_words_is_recorded_and_fails_nothing(kind):
    found = _check(RAISED, PLANNED, kind=kind)
    assert found.unquoted_values == ["8 million"] and figure_problems([found]) == {}


def test_a_derived_figure_is_not_also_outside_the_quoted_words():
    unit = "June had 3,300 and July 2,950. The two months came to 6,250 containers."
    found = _check("Both came to 6,250.", "June had 3,300 and July 2,950", unit=unit, derived=True)
    assert (found.derived_values, found.unquoted_values) == (["6,250"], [])


def test_a_quote_that_miscopies_the_figure_leaves_it_outside_the_quoted_words():
    unit = "The port handled 41 trains and 3,300 containers in June, its best month."
    quote = unit.replace("3,300", "3,800")
    assert quote_found(quote, unit, 0.8)
    assert _check("It took 3,300 containers.", quote, unit=unit).unquoted_values == ["3,300"]
    assert _check("It took 3,800 containers.", quote, unit=unit).unquoted_values == []


def test_known_limit_a_hedge_reads_the_whole_passage_as_loosely_as_an_unquoted_one():
    unit = "The port is busy. It took 9,000 tonnes of salt."
    hedged = _check("More than 500 ships called.", "The port is busy.", unit=unit)
    assert hedged.unquoted_values == hedged.unmatched_values
    assert _check("More than 500 ships called.", unit=unit) is None  # unquoted, it is "found"


def test_judgments_and_derived_figures_are_soft():
    index = UnitIndex.from_sources(RAIL)
    claims = [
        _fact("c1", "July had 350 fewer containers than June, a fall of 10.6 percent.", "src2/u1"),
        _fact("c2", "It is likely that volumes reach 20,000 in 2027.", "src2/u1", kind="judgment"),
        _fact("c3", "July had 350 containers.", "src2/u1"),  # no cue: not derived
        _fact("c4", "Total of 6,250 containers in 2026 over two months.", "src2/u1"),
    ]
    checks = {c.claim_id: c for c in figure_checks(_draft(*claims), index)}
    assert checks["c1"].unmatched_values == checks["c1"].derived_values == ["350", "10.6 percent"]
    assert checks["c2"].judgment and checks["c2"].unmatched_values == ["20,000", "2027"]
    assert checks["c3"].derived_values == []
    assert checks["c4"].derived_values == ["6,250"]
    assert figure_problems(list(checks.values())) == {
        "c3": ["figure not in cited evidence: 350 (c3)"]
    }


def test_the_writers_marker_decides_whether_a_figure_is_derived():
    """CRL-232: a claim the writer marked `derived` gets the soft wording when the arithmetic
    checks out (3,300 + 2,950); one marked false never derives, cue word or not; a claim with no
    marker (an older record, a structured or edited sentence) keeps the cue-word inference."""
    sum_of_months = "The two months came to 6,250 containers."
    claims = [
        _fact("c1", sum_of_months, "src2/u1", derived=True),
        _fact("c2", sum_of_months, "src2/u1"),  # no marker, no cue word: not derived
        _fact("c3", "July had 350 fewer containers than June.", "src2/u1", derived=False),
        # a wrong figure that happens to equal a sum escapes on its cue word alone, unmarked
        _fact("c4", "July had 6,250 containers, up on June.", "src2/u1", derived=False),
        _fact("c5", "July had 6,250 containers, up on June.", "src2/u1"),
        # marked, but no two of the evidence's numbers make it
        _fact("c6", "The two months came to 7,000 containers.", "src2/u1", derived=True),
    ]
    checks = {c.claim_id: c for c in figure_checks(_draft(*claims), UnitIndex.from_sources(RAIL))}
    assert checks["c1"].derived_values == ["6,250"]
    assert checks["c2"].derived_values == [] and checks["c2"].unmatched_values == ["6,250"]
    assert checks["c3"].derived_values == []
    assert checks["c4"].derived_values == []
    assert checks["c5"].derived_values == ["6,250"]
    assert checks["c6"].derived_values == []
    assert figure_problems(list(checks.values())) == {
        "c2": ["figure not in cited evidence: 6,250 (c2)"],
        "c3": ["figure not in cited evidence: 350 (c3)"],
        "c4": ["figure not in cited evidence: 6,250 (c4)"],
        "c6": ["figure not in cited evidence: 7,000 (c6)"],
    }


def test_an_assumptions_own_figures_are_soft_even_against_its_evidence():
    """CRL-221: an assumption may state its premise's figure; one absent from its evidence and
    one at odds with it (July's 3,000 containers over the log's 2,950) are both recorded, and
    neither is a problem, while a fact stating the same figure is."""
    claims = [
        _fact(
            "c1", "Assuming July's 3,000 containers hold into 2027.", "src2/u1", kind="assumption"
        ),
        _fact("c2", "Assuming a third daily path adds 120 trains.", "src1/u2", kind="assumption"),
        _fact("c3", "July had 3,000 containers.", "src2/u1"),
    ]
    checks = {c.claim_id: c for c in figure_checks(_draft(*claims), UnitIndex.from_sources(RAIL))}
    assert checks["c1"].unmatched_values == ["3,000", "2027"]
    assert checks["c2"].unmatched_values == ["120"]
    assert checks["c1"].assumption and checks["c2"].assumption and not checks["c1"].judgment
    assert not checks["c3"].assumption
    assert "assumption" not in checks["c3"].model_dump()  # serialised as before the change
    assert figure_problems(list(checks.values())) == {
        "c3": ["figure not in cited evidence: 3,000 (c3)"]
    }


def test_years_are_no_operands_and_a_long_unit_is_not_searched_for_derived_values():
    src = text_source("src1", "Between 2020 and 2026 it rose.")
    assert _unmatched(_fact("c1", "It rose by 6 in total.", "src1/u1"), sources=[src]) == {
        "c1": ["6"]
    }
    many = text_source("src1", " ".join(f"{n * 7} units" for n in range(1, 50)))
    check = check_claim(
        Claim.model_validate(_fact("c1", "a total of 3 units", "src1/u1")),
        UnitIndex.from_sources([many]),
    )
    assert check is not None and check.derived_values == []


def test_a_claim_without_evidence_the_run_holds_is_not_checked():
    assert _unmatched(_fact("c1", "14,800 containers", "src9/u1"), _fact("c2", "2,950")) == {}


def test_a_year_and_a_number_match_either_way():
    src = text_source("src1", "It had 2026 wagons in the year 2,000.")
    assert (
        _unmatched(_fact("c1", "In 2026 there were 2000 wagons.", "src1/u1"), sources=[src]) == {}
    )


def test_an_impossible_date_is_read_as_numbers():
    assert _values("on 2026-13-40") == ["2026", "13", "40"]


def test_derived_values_allow_a_hedge_and_a_zero_operand():
    src = text_source("src1", "It had 0 spare, 3,300 in June and 2,950 in July.")
    claim = _fact("c1", "About 400 fewer in July.", "src1/u1")
    [check] = figure_checks(_draft(claim), UnitIndex.from_sources([src]))
    assert check.derived_values == ["400"]


def test_a_quote_from_a_unit_the_run_does_not_hold_lends_nothing():
    claim = _fact("c1", "41 trains", "src2/u2", quotes=[("src9/u1", "41 trains")])
    assert _unmatched(claim) == {"c1": ["41"]}


@pytest.mark.parametrize(
    ("claim", "evidence", "unmatched"),
    [
        # a reporting verb before a figure: read in the claim, and in the evidence
        (
            "The operator reports 14,800 containers.",
            "The terminal log counts 2,950 containers.",
            {"c1": ["14,800"]},
        ),
        (
            "The terminal handled 14,800 containers.",
            "The operator reports 14,800 containers handled.",
            {},
        ),
        ("Casualties were 3,000.", "The ministry claims 3,000 casualties.", {}),
        ("The ministry claims 300 casualties.", "It counted 250 casualties.", {"c1": ["300"]}),
        ("Figures show 40 percent more.", "Traffic rose 30 percent.", {"c1": ["40 percent"]}),
        # a label in the evidence is read as a number too, which only clears flags
        ("The plan has 3 phases.", "See phase 3 of the plan.", {}),
        # whole words: "turnover 5,000" is no "over 5,000"
        ("A turnover 5,000 strong.", "A turnover of 6,000.", {"c1": ["5,000"]}),
    ],
)
def test_reporting_verbs_are_no_labels_and_evidence_is_read_whole(claim, evidence, unmatched):
    src = text_source("src1", evidence)
    assert _unmatched(_fact("c1", claim, "src1/u1"), sources=[src]) == unmatched


@pytest.mark.parametrize(
    "text",
    ["as sources 2 and 3 say", "in reports 12-14", "rules 4 and 5", "sections 3 and 4"],
)
def test_a_plural_word_before_a_number_is_no_label(text):
    # plurals are reporting verbs too ("reports 14,800"), so their numbers are read; a claim
    # citing "sources 2 and 3" gets a reviewer's note at worst, never a missed figure
    assert _values(text) != []


def test_a_long_unit_of_numbers_parses_in_linear_time():
    # a 1.1 MB unit: about a second; reading back from each number's start took ten
    def parse(step: int) -> None:
        text = " ".join(f"{n:,}" for n in range(1000, 160000, step))
        assert len(claim_values(text, labels=False)) == 159000 // step

    assert grows_linearly(lambda: parse(GROWTH), lambda: parse(1))


@pytest.mark.parametrize(
    ("claim", "evidence", "unmatched"),
    [
        # CRL-222: a year after "mid-", "pre-" and their like is read, so it is checked
        ("Output fell in mid-2025.", "Output fell in 2025.", {}),
        ("Output stayed at pre-2020 levels.", "Levels were last seen in 2020.", {}),
        ("Output fell in mid-2025.", "Output fell in 2024.", {"c1": ["2025"]}),
        ("Output fell in early–2025.", "Output fell in 2024.", {"c1": ["2025"]}),
        ("Output stayed at pre-2020 levels.", "Levels were last seen in 2019.", {"c1": ["2020"]}),
        # full-width digits and separators read as their ASCII forms, in a claim and its evidence
        ("１４，８００ containers", "14,800 containers", {}),
        ("14,800 containers", "１４，８００ containers", {}),
        ("１．５ million euros", "1.5 million euros", {}),
        ("a rise of １１％ in ２０２６", "a rise of 11% in 2026", {}),
        ("１４，８００ containers", "14,700 containers", {"c1": ["14,800"]}),
        # "report", "source", "claim" and "figure" after a subject are verbs: the number is read
        ("They report 12 deaths.", "It counted 9 deaths.", {"c1": ["12"]}),
        ("Officials claim 40 died.", "Officials put the toll at 40.", {}),
        ("Officials claim 40 died.", "Officials put the toll at 30.", {"c1": ["40"]}),
        ("Reuters report 12 deaths.", "It counted 9 deaths.", {"c1": ["12"]}),
        ("They also report 12 deaths.", "It counted 9 deaths.", {"c1": ["12"]}),
        ("They did not report 12 deaths.", "It counted 9 deaths.", {"c1": ["12"]}),
        # a magnitude keeps every digit written: "10 million" is not "14 million"
        ("10 million people", "14 million people", {"c1": ["10 million"]}),
        ("a $500m loan", "a loan of 520 million dollars", {"c1": ["500m"]}),
        ("10 million people", "10.4 million people", {}),
        # a hedge still rounds a magnitude loosely
        ("about 10 million people", "9.6 million people", {}),
    ],
)
def test_hyphenated_years_full_width_digits_verbs_and_magnitudes_are_checked(
    claim, evidence, unmatched
):
    src = text_source("src1", evidence)
    assert _unmatched(_fact("c1", claim, "src1/u1"), sources=[src]) == unmatched


@pytest.mark.parametrize(
    "text",
    [
        "Source 2 says so",
        "as source 2 says",
        "in report 3 and see figure 5",
        "(claim 4)",
        "per source 12, and the report 3",
        # a noun after a conjunction, an adverb or an adjective is still a label
        "but source 2 disputes this",
        "while source 3 says so",
        "both source 2 and source 3 agree",
        "the earlier report 3 says",
        "the latest report 3",
        "the police report 2 states",
        "which figure 5 shows",
        "unlike source 2, it",
        "only source 2 gives it",
        "because source 2 is weak",
        "if report 3 holds",
        "also source 2",
        "the UN's report 3",
        # "mid-" and its like before a number that is no year: part of a name
        "the mid-1 phase",
        # NFKC keeps superscripts, fractions and circled numbers as written: no "102" or "14,8001"
        "10² km² and a footnote 14,800¹",
        "½ and ① and ⑵",
        "the Su-35 and the MiG-29",
    ],
)
def test_short_labels_as_nouns_and_numeric_signs_are_not_figures(text):
    assert _values(text) == []


def test_a_full_width_figure_is_shown_in_ascii():
    assert _values("１４，８００ containers in ２０２６ and ｍｉｄ-２０２５") == [
        "14,800",
        "2026",
        "2025",
    ]


# CRL-261: the verb reading of "report", "source", "claim" and "figure" (CRL-222), widened where a
# claim states a figure the check missed, and its known limits pinned


@pytest.mark.parametrize(
    "claim",
    [
        # a negated or contracted auxiliary is a subject's verb, as "did not" is
        "They didn't report 12 deaths.",
        "They don't report 12 deaths.",
        "The ministry doesn't report 12 deaths.",
        "They can't report 12 deaths.",
        "They cannot report 12 deaths.",
        "They won't report 12 deaths.",
        "They wouldn’t report 12 deaths.",
        "They'd report 12 deaths.",
        "They'll report 12 deaths.",
        # an adverb that is no adjective, between the subject and its verb
        "They again report 12 deaths.",
        "They already report 12 deaths.",
        "They always report 12 deaths.",
        "They usually report 12 deaths.",
        "They both report 12 deaths.",
        "They each report 12 deaths.",
        "Officials jointly report 12 deaths.",
        "Officials independently report 12 deaths.",
        "Officials separately report 12 deaths.",
        "Officials repeatedly claim 12 died.",
        "Officials reportedly claim 12 died.",
        "They didn't also report 12 deaths.",
    ],
)
def test_a_verb_after_a_contraction_or_an_adverb_states_a_figure(claim):
    src = text_source("src1", "It counted 9 deaths.")
    assert _unmatched(_fact("c1", claim, "src1/u1"), sources=[src]) == {"c1": ["12"]}


@pytest.mark.parametrize(
    "text",
    [
        # with no subject before them, the new adverbs leave a noun a label
        "both report 3 and report 4 agree",
        "each source 2 says so",
        "again, source 2 says so",
        "already in report 3",
        # a possessive before the adverb is no subject
        "the agencies' again report 3",
        "the UN's already source 2",
        # an adjective is no adverb: these stay labels ...
        "the agencies' quarterly report 3",
        "the agencies' first report 3",
        "the agencies' only report 3",
        # ... so a subject before one is no verb either (a known limit, below)
        "They first report 12 deaths.",
        "They only report 12 deaths.",
        # known limit: an irregular plural is no subject, since "the police report 2 states" is a
        # label; "people", "men" and "children" are read the same way
        "Police report 12 deaths.",
        "People report 12 deaths.",
        "Men claim 40 died.",
        "Children report 12 deaths.",
    ],
)
def test_nouns_and_the_known_limits_of_the_verb_reading_state_no_figure(text):
    assert _values(text) == []


def test_known_limit_a_singular_in_s_before_a_label_reads_as_a_plural_subject():
    # "news" ends in "s" and is on no list of the words that are no plural, so "news report 3"
    # reads as a verb and its 3 as a figure, which the evidence must then hold
    assert _values("the news report 3 says so") == ["3"]


@pytest.mark.parametrize(
    ("claim", "evidence", "unmatched"),
    [
        # known limit: a magnitude rounds to the digits it writes, so one digit rounds loosely:
        # "1 million" is 1.4 million, while "10 million" is not 14 million
        ("1 million people", "1.4 million people", {}),
        ("1 million people", "1.6 million people", {"c1": ["1 million"]}),
        # known limit: a value exactly half-way rounds to the even digit, so "10 million" is 10.5
        # million and "11 million" is flagged against it, hedged or not
        ("10 million people", "10.5 million people", {}),
        ("11 million people", "10.5 million people", {"c1": ["11 million"]}),
        ("about 11 million people", "10.5 million people", {"c1": ["11 million"]}),
        ("12 million people", "12.5 million people", {}),
        ("13 million people", "12.5 million people", {"c1": ["13 million"]}),
    ],
)
def test_known_limits_of_magnitude_rounding(claim, evidence, unmatched):
    src = text_source("src1", evidence)
    assert _unmatched(_fact("c1", claim, "src1/u1"), sources=[src]) == unmatched


# CRL-289: figures the evidence spells out, groups with a space or a dot, or joins to a unit


@pytest.mark.parametrize(
    ("claim", "evidence"),
    [
        # number words: tens, hundred, thousand, million and billion compounds, "a dozen"
        ("2 million people", "Two million people fled."),
        ("30 trucks", "Thirty trucks crossed."),
        ("35 trucks", "Thirty-five trucks crossed."),
        ("35 trucks", "thirty five trucks crossed."),
        ("99 trucks", "ninety–nine trucks crossed."),
        ("2,000 troops", "two thousand troops"),
        ("300 troops", "three hundred troops"),
        ("250 troops", "two hundred and fifty troops"),
        ("250,000 troops", "two hundred and fifty thousand troops"),
        ("2,500,000 euros", "two million five hundred thousand euros"),
        ("2,500 troops", "twenty-five hundred troops"),
        ("1.5 billion euros", "one billion five hundred million euros"),
        ("100 troops", "a hundred troops"),
        ("12 drones", "A dozen drones were seen."),
        ("24 drones", "two dozen drones were seen."),
        ("about 2,000 troops", "nearly two thousand troops"),
        # thousands grouped by a space, NBSP, thin space, narrow NBSP or dot
        ("14,800 containers", "14 800 containers"),
        ("14,800 containers", "14\u00a0800 containers"),
        ("14,800 containers", "14\u2009800 containers"),
        ("14,800 containers", "14\u202f800 containers"),
        ("14,800 containers", "14.800 containers"),
        ("1,234,567 euros", "1.234.567 euros"),
        ("1,234,567 euros", "1 234 567 euros"),
        ("14 800 containers", "14,800 containers"),
        # "14.800" is 14.8 too
        ("14.8 tonnes", "14.800 tonnes"),
        # a number joined to a unit of up to three letters, in claim and evidence
        ("300 km", "a 300km range"),
        ("300km range", "a range of 300 km"),
        ("300km/h", "300 km/h"),
        ("9mm rounds", "9 mm rounds"),
        ("20GB of data", "20 GB of data"),
        ("5kg", "5 kg"),
        # a leading point, and "bn"/"mn" after a space
        ("0.5 percent", "a rise of .5 percent"),
        (".5 percent", "a rise of 0.5 percent"),
        ("5 bn", "a $5 billion fund"),
        ("5 mn", "5 million"),
        ("$5 billion", "5 bn dollars"),
        # a space-grouped figure is also its parts: "3 100-tonne barges" are three barges
        ("3 100-tonne barges", "three 100-tonne barges"),
        ("In week 12 300 trucks", "In week 12 there were 300 trucks."),
        ("600 trucks", "five hundred six hundred trucks"),
        ("2 billion euros", "one million two billion euros"),
        ("1 million euros", "one million two billion euros"),
        ("0 trucks", "zero hundred trucks"),
        ("2 billion euros", "two thousand million euros"),
        ("40 and 500 trucks", "between forty and five hundred trucks"),
        ("$5B fund", "a $5 billion fund"),
        ("a 70B model", "a 70 billion parameter model"),
        ("5B", "5B"),
        ("about 300 troops", "Region 250 310 400"),
    ],
)
def test_crl289_a_figure_spelled_grouped_or_joined_to_its_unit_is_found(claim, evidence):
    src = text_source("src1", evidence)
    assert _unmatched(_fact("c1", claim, "src1/u1"), sources=[src]) == {}


@pytest.mark.parametrize(
    ("claim", "evidence", "unmatched"),
    [
        # a compound is one value: "two thousand" gives no 2, "two million" no 2
        ("2 troops", "two thousand troops", ["2"]),
        ("2 people", "Two million people fled.", ["2"]),
        ("30 trucks", "Thirty-five trucks crossed.", ["30"]),
        ("5 trucks", "Thirty-five trucks crossed.", ["5"]),
        # plurals are no figures
        ("100 trucks", "hundreds of trucks", ["100"]),
        ("1,000 trucks", "thousands of trucks", ["1,000"]),
        ("12 trucks", "dozens of trucks", ["12"]),
        # a list of words is several numbers, not their sum
        ("6 trucks", "one two three trucks", ["6"]),
        ("40 years", "twenty twenty years", ["40"]),
        # grouped figures still have to be the right one
        ("14 800 containers", "14,700 containers", ["14 800"]),
        ("14,800 containers", "14 700 containers", ["14,800"]),
        ("14,800 containers", "14.700 containers", ["14,800"]),
        ("300km", "a 250 km range", ["300km"]),
        ("5 bn", "5 million", ["5 bn"]),
        # a space-grouped figure whose parts are not both in the evidence
        ("3 100-tonne barges", "four 100-tonne barges", ["3 100"]),
        # a group that starts with a zero is no number of its own
        ("1 000 trucks", "1 truck and 0 others", ["1 000"]),
        # a year never leads a group: "2026 300" is a year and a number
        ("in 2026 300 trucks", "in 2026 250 trucks", ["300"]),
        # a magnitude no smaller number word can take ends the number before it
        ("1,000 trucks", "the thousand trucks", ["1,000"]),
        ("506 trucks", "five hundred six hundred trucks", ["506"]),
        ("1,000,002 euros", "one million two billion euros", ["1,000,002"]),
        # the long scale's "thousand million" is a billion, never 2,000
        ("2,000 euros", "two thousand million euros", ["2,000"]),
        # "half a million" and "a quarter of a million" are no million
        ("1 million people", "half a million people", ["1 million"]),
        ("1 million people", "a quarter of a million people", ["1 million"]),
        ("6 eggs", "half a dozen eggs", ["6"]),
        # "and" joins only after a hundred or a magnitude
        ("4,500 trucks", "between forty and five hundred trucks", ["4,500"]),
        ("24 trucks", "twenty and four trucks", ["24"]),
        # in a claim a dot with three decimals is a decimal point
        ("14.800 containers", "14,800 containers", ["14.800"]),
        ("2.125 percent", "2,125 respondents", ["2.125 percent"]),
        ("5B", "5 million", ["5B"]),
    ],
)
def test_crl289_a_different_or_partial_figure_is_still_flagged(claim, evidence, unmatched):
    src = text_source("src1", evidence)
    assert _unmatched(_fact("c1", claim, "src1/u1"), sources=[src]) == {"c1": unmatched}


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("300km", ["300km"]),
        ("a 300km/h train", ["300km/h"]),
        ("14 800 containers", ["14 800"]),
        ("14.800 containers", ["14.800"]),
        ("1.234.567 euros", ["1.234.567"]),
        ("a .5 percent rise", [".5 percent"]),
        ("5 bn and 4 mn", ["5 bn", "4 mn"]),
        # a "b" is a magnitude or a unit, never a label's: "figure 3b" stays a label
        ("as figure 3b shows, $5B", ["5B"]),
        # a 4-digit year leads no group; the 3-digit groups need 1-3 leading digits
        ("in 2026 300 trucks", ["2026", "300"]),
        ("in 1000 300 trucks", ["1000", "300"]),
        # a leading zero is no thousands group: "0.500" is a decimal
        ("0.500 and 0 500", ["0.500", "0", "500"]),
        # a group of more or fewer than three digits ends the figure
        ("14 8000 and 14 80", ["14", "8000", "14", "80"]),
        # a label or a hyphenated name before a space-grouped figure keeps its own number out
        ("section 3 200 troops", ["200"]),
        ("the F-16 300 jets", ["300"]),
        ("Table 2 300 trucks", ["300"]),
        ("source 2 300 trucks", ["300"]),
        # known limit: an IP address of 3-digit groups reads as one dot-grouped number, which
        # the same address in the evidence matches
        ("at 192.168.100.200", ["192.168.100.200"]),
    ],
)
def test_crl289_how_grouped_and_unit_figures_are_written(text, values):
    assert _values(text) == values


@pytest.mark.parametrize(
    "text",
    [
        # dates and versions with dots are no dot-grouped thousands
        "on 12.05.2026",
        "version 1.2.3 and v2.100.3",
        "release 1.200.3",
        # ordinals, decades, times and generation or dimension names are no number with a unit
        "the 1st, 2nd, 3rd, 4th, 11th, 21st and 103rd",
        "the 1990s and the 80s",
        "at 3pm, at 10am and at 9PM",
        "5G masts and 3D printers",
        # still not read: names, ids and refs
        "COVID-19 and the F-16",
        "as src2/u14 and c3 say",
        "under icd203.tc.8",
        "10km² and 10²",
        # a dot after a letter or a digit is no leading point
        "tc.5 and 3.2.5 and ...5",
    ],
)
def test_crl289_dates_versions_ordinals_and_names_are_not_figures(text):
    assert _values(text) == []


def test_crl289_number_words_are_read_only_in_the_evidence():
    # claims read no number words, as before; the evidence reads compounds whole
    assert _values("Two million people and a dozen drones") == []
    src = text_source("src1", "Thirty trucks and two hundred and five drones.")
    assert _unmatched(_fact("c1", "30 trucks and 205 drones", "src1/u1"), sources=[src]) == {}


def test_crl289_long_runs_of_grouped_figures_and_number_words_parse_in_linear_time():
    def parse(k: int) -> None:
        # space-grouped runs, dot-grouped runs that end in a bad group, number words and units
        chunk = "1 234 567 890 and 1.234.567.89 and two hundred and fifty thousand and 300km "
        text = chunk * (10_000 // k)
        claim_values(text, labels=False)
        _unmatched(_fact("c1", "1 trucks", "src1/u1"), sources=[text_source("src1", text)])

    parse(50)  # warm up
    assert grows_linearly(lambda: parse(GROWTH), lambda: parse(1))


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("two hundred and five", [205.0]),
        ("two thousand and twenty", [2020.0]),
        ("between forty and five hundred", [40.0, 500.0]),
        ("twenty and four", [20.0, 4.0]),
        ("half a million or a quarter of a million", []),
        ("a thousand million", [1e9]),
        ("two thousand billion", [2e12]),
        ("one million two thousand million", [1_002_000.0]),
        ("two thousand million five hundred thousand", [2_000_500_000.0]),
    ],
)
def test_crl289_how_number_words_compound(text, values):
    from corelata.figures import _spelled

    assert _spelled(text) == values


def test_crl289_a_space_grouped_figure_s_parts_are_derived_operands():
    # a table row extracted as "250 300 400": each cell is still a number to work from
    index = UnitIndex.from_sources([text_source("src1", "Region 250 300 400")])
    claim = _fact("c1", "a total of 550 troops", "src1/u1", derived=True)
    [check] = figure_checks(_draft(claim), index)
    assert check.derived_values == ["550"]


# QC at 16352b2: "Bn" and "MN" name units as well as magnitudes, and a space-grouped figure with a
# decimal or a scale is still its leading groups and its tail as numbers of their own


@pytest.mark.parametrize(
    ("claim", "evidence"),
    [
        # "Bn" is a battalion too: a magnitude word after a space is the plain number as well
        ("3 battalions moved", "Elements of 3 Bn moved north."),
        ("2 battalions", "2 Bn, 5th Marines"),
        ("5 companies", "5 MN National Guard companies"),
        ("3 Bn moved", "three battalions moved"),
        # a grouped figure's tail keeps its decimal or its scale; the leading groups stay numbers
        ("500 million dollars", "Phase 2 500 million dollars"),
        ("120.5 tonnes", "Row 3 120.5 tonnes"),
        ("100.5", "12 100.5 37.2"),
        ("300k rounds", "Unit 2 300k rounds"),
        ("3 companies", "Company 3 250.5 tonnes"),
        ("2 brigades and 400 million", "2 400 million"),
        ("2 and 500 million", "2 500 million"),
        # and a claim written the same way is its parts too, as before CRL-289
        ("In week 2 500 million dollars", "In week 2, 500 million dollars"),
    ],
)
def test_crl289_qc_a_magnitude_or_a_grouped_tail_keeps_the_plain_numbers(claim, evidence):
    src = text_source("src1", evidence)
    assert _unmatched(_fact("c1", claim, "src1/u1"), sources=[src]) == {}


@pytest.mark.parametrize(
    ("claim", "evidence", "unmatched"),
    [
        # still the right figure: the plain reading adds 3, not 3 billion's neighbours
        ("4 battalions", "3 Bn moved", ["4"]),
        ("5 bn", "5 million", ["5 bn"]),
        # the parts are each needed: a claim's grouped tail with its scale is no bare 500
        ("In week 2 500 million dollars", "In week 2, 500 dollars", ["2 500 million"]),
        ("500 tonnes", "Row 3 120.5 tonnes", ["500"]),
        # a group starting with a zero still makes no parts
        ("5 tonnes", "1 005.5 tonnes", ["5"]),
    ],
)
def test_crl289_qc_the_plain_numbers_are_still_checked(claim, evidence, unmatched):
    src = text_source("src1", evidence)
    assert _unmatched(_fact("c1", claim, "src1/u1"), sources=[src]) == {"c1": unmatched}


def test_crl289_qc_a_time_zone_letter_is_no_unit():
    assert _values("at 1400Z and 0600UTC, then 9 GMT") == ["9"]


@pytest.mark.parametrize("ruled", [True, False])
def test_a_claim_that_cites_a_pdf_tables_row_finds_its_figures(tmp_path, monkeypatch, ruled):
    """CRL-279: read as paragraphs, the passage that names the port holds none of its figures."""
    rows = (("Port", "Tonnes", "Ships"), ("Varna", "1,200", "31"), ("Burgas", "900", "24"))
    path = tmp_path / "ports.pdf"
    path.write_bytes(make_pdf([["Arrivals by port.", Table(rows, ruled=ruled)]]))

    def unmatched(claim):
        source = make_source("src1", path)
        (unit,) = (u for u in source.units if "Varna" in u.text)
        return _unmatched(_fact("c1", claim, f"src1/{unit.id}"), sources=[source])

    claim = "Varna handled 1,200 tonnes from 31 ships."
    assert unmatched(claim) == {}
    assert unmatched(claim.replace("1,200", "900")) == {"c1": ["900"]}  # another row's figure
    monkeypatch.setattr(TableSearch, "tables", lambda *args: [])  # as read before CRL-279
    assert unmatched(claim) == {"c1": ["1,200", "31"]}
