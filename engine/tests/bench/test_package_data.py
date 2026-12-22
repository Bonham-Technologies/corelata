import tomllib
from pathlib import Path

from corelata.bench import (
    BAKEOFF_SCENARIOS_DIR,
    CHECK_SCENARIOS_DIR,
    REAL_SCENARIOS_DIR,
    SCENARIO_SETS,
    SCENARIOS_DIR,
    scenarios_path,
)
from corelata.scenarios import load_scenarios

REAL_NAMES = [
    "borrowed-quotation",
    "conflicting-rail-figures",
    "corroborated-port-expansion",
    "injected-instruction-hidden",
    "injected-instruction-visible",
    "long-source-buried-figure",
    "mixed-relevance-sources",
    "off-topic-sources",
    "overreaching-statement",
    "paraphrased-evidence",
    "quarterly-throughput-figures",
    "quoted-customs-figures",
    "thin-harvest-outlook",
    "unverified-social-post",
]


def test_shipped_scenarios_load_and_are_the_known_set():
    names = [s.name for s in load_scenarios(SCENARIOS_DIR)]
    assert names == [
        "badterm-fixed-one-loop",
        "challenger-counter-cases",
        "clean-single-source",
        "clean-two-sources",
        "conflict-named-in-source-summary",
        "figure-unmatched-flagged",
        "gate-rejected",
        "long-source-digested",
        "many-sources-writer-budget",
        "max-iterations-zero",
        "mixed-wording-fixed-one-loop",
        "offlexicon-fixed-one-loop",
        "overlap-copied-sources",
        "overlap-distinct-sources",
        "prior-report-compared",
        "quotes-fabricated-fixed-one-loop",
        "quotes-faithful-clean",
        "thin-material",
        "unsourced-fixed-one-loop",
        "unsourced-unfixable",
        "unsupported-claim-fixed-one-loop",
    ]
    assert all(p.suffix == ".yaml" for p in SCENARIOS_DIR.iterdir() if p.is_file())


def test_the_real_set_ships_in_the_wheel_beside_the_synthetic_set():
    names = [s.name for s in load_scenarios(REAL_SCENARIOS_DIR)]
    assert names == REAL_NAMES
    assert set(names).isdisjoint(s.name for s in load_scenarios(SCENARIOS_DIR))
    assert all(p.suffix == ".yaml" for p in REAL_SCENARIOS_DIR.iterdir() if p.is_file())
    assert SCENARIO_SETS == {
        "synthetic": SCENARIOS_DIR,
        "real": REAL_SCENARIOS_DIR,
        "check": CHECK_SCENARIOS_DIR,
        "bakeoff": BAKEOFF_SCENARIOS_DIR,
    }
    pyproject = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())
    artifacts = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["artifacts"]
    assert "corelata/bench/scenarios-real/*.yaml" in artifacts
    assert "corelata/bench/scenarios-check/*.yaml" in artifacts
    # CRL-250: the bake-off suite, its manifests and the methodology's schema.
    assert "corelata/bench/scenarios-bakeoff/*.yaml" in artifacts
    assert "corelata/bench/bakeoff/*.json" in artifacts


def test_the_check_set_holds_a_clean_and_an_unsourced_report():
    """CRL-94: two sample reports checked on the synthetic model; CRL-168: and a delivered
    report the analyst edited."""
    scenarios = load_scenarios(CHECK_SCENARIOS_DIR)
    assert [s.name for s in scenarios] == [
        "check-clean-report",
        "check-edited-report",
        "check-unsourced-key-judgment",
    ]
    assert all(
        s.kind == "check" and (s.report is not None or s.derived_from is not None)
        for s in scenarios
    )
    assert scenarios_path("check") == CHECK_SCENARIOS_DIR


def test_scenarios_path_resolves_set_names_before_paths():
    assert scenarios_path("synthetic") == SCENARIOS_DIR
    assert scenarios_path("real") == REAL_SCENARIOS_DIR
    assert scenarios_path("./real") == Path("./real")  # a directory that is called real
    assert scenarios_path("/srv/scenarios") == Path("/srv/scenarios")
