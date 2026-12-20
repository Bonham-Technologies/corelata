"""`corelata bench` (spec §13, §14 M6): the shipped scenario sets and the runner that plays them
against real models. Only the data paths live here; the runner is `corelata.bench.run`, the
result schema `corelata.bench.schema`, so importing the package never imports the pipeline.
Four sets ship (R-M12-4): `synthetic`, written for the synthetic model's markers and the one CI
runs, `real`, written for real models, `check` (CRL-94), check runs of two sample reports on
the synthetic model, and `bakeoff` (CRL-250), the model bake-off suite: the `real` set and the
bake-off's own scenarios (`corelata.bench.bakeoff`)."""

from pathlib import Path

SCENARIOS_DIR = Path(__file__).parent / "scenarios"
REAL_SCENARIOS_DIR = Path(__file__).parent / "scenarios-real"
# CRL-94: check runs (audit a finished report) on the synthetic model
CHECK_SCENARIOS_DIR = Path(__file__).parent / "scenarios-check"
# CRL-250: the bake-off's own drafting and auditing scenarios, played after the real set
BAKEOFF_SCENARIOS_DIR = Path(__file__).parent / "scenarios-bakeoff"
SCENARIO_SETS: dict[str, Path] = {
    "synthetic": SCENARIOS_DIR,
    "real": REAL_SCENARIOS_DIR,
    "check": CHECK_SCENARIOS_DIR,
    "bakeoff": BAKEOFF_SCENARIOS_DIR,
}
# CRL-250: a set that plays more than its own directory, the others first, in this order
SET_INCLUDES: dict[Path, tuple[Path, ...]] = {
    BAKEOFF_SCENARIOS_DIR: (REAL_SCENARIOS_DIR, BAKEOFF_SCENARIOS_DIR),
}


def scenarios_path(value: str) -> Path:
    """`--scenarios`: a shipped set by name, else a directory path (write `./real` for a
    directory that happens to be called `real`)."""
    return SCENARIO_SETS.get(value, Path(value))


def scenario_dirs(path: Path) -> tuple[Path, ...]:
    """The directories a `--scenarios` path plays, in order: a shipped set's includes, else the
    path alone."""
    return SET_INCLUDES.get(path, (path,))
