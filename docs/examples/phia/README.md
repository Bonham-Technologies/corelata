# Worked example: a PHIA standards pack

`phia-base` replaces the ICD 203 base pack with the UK Professional Head of Intelligence
Assessment (PHIA) standards. It is an **unsupported worked example** of writing your own pack:
it is not in the release bundle, it carries no support promise, and its rule wording, severities
and evidence requirements are a starting point for a UK-aligned team to review, not a reading
endorsed by PHIA.

## Sources

Every rule's `text` quotes one of two publications, both published 24 March 2025, and its
`source` names the publication and section; each rule file starts with the page's address.

- PHIA Common Analytical Standards (the eight standards: Independent, Clear, Comprehensive,
  Auditable, Relevant, Rigorous, Objective, Timely):
  <https://www.gov.uk/government/publications/phia-common-analytical-standards/phia-common-analytical-standards>
- Explaining Uncertainty in UK Intelligence Assessment (the PHIA Probability Yardstick and the
  Analytical Confidence Rating framework):
  <https://www.gov.uk/government/publications/explaining-uncertainty-in-uk-intelligence-assessment/explaining-uncertainty-in-uk-intelligence-assessment>

The quoted text is from the two gov.uk publications above, © Crown copyright 2025. Contains
public sector information licensed under the Open Government Licence v3.0:
<https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/>

## Layout

```
docs/examples/phia/
  packs/phia-base/
    pack.yaml            name, version, description
    rules/phia.*.yaml    14 rules quoting the two publications
    template.yaml        the base pack's template: the same single report product
    lexicon.yaml         the Probability Yardstick, its wording lists, markings, source terms
    profiles/en-gb.yaml  a team profile: documents declare British English
  scenarios/             synthetic bench scenarios (the synthetic model plays them)
  scenarios-real/        a real-model bench scenario with PHIA rule ids
```

## Rules

| Rule                   | Standard                                                              | Checkability         |
| ---------------------- | --------------------------------------------------------------------- | -------------------- |
| `phia.independent`     | Independent                                                           | advisory             |
| `phia.clear.1`         | Clear: key judgements and coherent reasoning                          | verifiable           |
| `phia.clear.2`         | Clear: information and assumptions                                    | verifiable           |
| `phia.clear.3`         | Clear: uncertainty (use the Probability Yardstick)                    | verifiable, blocking |
| `phia.clear.4`         | Clear: explain change (verifiable once a project has earlier reports) | advisory             |
| `phia.comprehensive.1` | Comprehensive: all relevant sources, the critical gaps                | verifiable           |
| `phia.comprehensive.2` | Comprehensive: the assessment base's strengths and weaknesses         | verifiable           |
| `phia.auditable`       | Auditable                                                             | verifiable, blocking |
| `phia.relevant`        | Relevant                                                              | verifiable           |
| `phia.rigorous`        | Rigorous: differing hypotheses                                        | verifiable           |
| `phia.objective`       | Objective: falsifiable judgements                                     | verifiable           |
| `phia.timely`          | Timely                                                                | advisory             |
| `phia.yardstick`       | Probability Yardstick                                                 | verifiable           |
| `phia.ancr`            | Analytical Confidence Rating                                          | verifiable           |

## The Yardstick as a lexicon

The Yardstick's seven ranges leave gaps between them (`≈10% - ≈20%`, then `≈25% - ≈35%`), and
one range has two accepted terms, "Likely or Probable". The lexicon writes each range as a band
and gives the second term as a synonym:

```yaml
likelihood:
  - { term: likely, low: 55, high: 75, synonyms: [probable] }
```

A claim records the band's `term` (`likely`); its text may say "likely", "probable" or
"probably", and the engine's wording check reads all three as that band. A term or synonym names
one band only; `corelata pack validate` refuses a word that names two. A lexicon without
`synonyms` dumps and hashes as before.

`likelihood_alternates` lists the estimative terms of other scales, chiefly ICD 203's ("roughly
even chance", "very likely", "almost no chance"), and `unlisted_probability_words` the ICD 203
pack's list of wording on no scale. There is no `confidence_phrases` list: the PHIA standards do
not forbid a confidence rating and a likelihood in one sentence, as ICD 203 does. The confidence
definitions are this example's wording; the published framework names the three ratings (High,
Moderate, Low) and the categories that inform them, but does not define each one. The handling
marking is `OFFICIAL`; add the markings your team uses.

## Try it

From a checkout, in `engine/`:

```sh
uv run corelata pack validate ../docs/examples/phia/packs/phia-base
uv run corelata pack show phia-base --packs-dir ../docs/examples/phia/packs
uv run corelata pack diff icd203-base ../docs/examples/phia/packs/phia-base
```

Four rules (`phia.auditable`, `phia.relevant`, `phia.rigorous` and `phia.yardstick`) carry labelled
examples. With an auditor model configured, `uv run corelata pack test
../docs/examples/phia/packs/phia-base` shows whether it gives them the expected verdicts.

`pack diff` exits 3 (the packs differ) and lists every ICD 203 rule removed, every PHIA rule
added and each lexicon change, band by band. To run reports under the pack, copy
`packs/phia-base` into your packs directory (`config/packs/` on a deployment) and set
`standards.default_pack: phia-base` in `corelata.yaml`. To bench it, with that configuration:

```sh
uv run corelata bench --config corelata.yaml --scenarios ../docs/examples/phia/scenarios
uv run corelata bench --config corelata.yaml --scenarios ../docs/examples/phia/scenarios-real
```

The shipped `real` set names ICD 203 rule ids, so under this pack it reports "not in pack"
mismatches; `scenarios-real/` holds one scenario written for it.

## Limits

The engine's own checks, which a lenient model cannot waive, report as findings on rules with
fixed ICD 203 ids: unsourced claims, misquotes, claims the verifier finds unsupported and figures
the evidence does not give on `icd203.tc.8` and `icd206.src.2`, uncertainty wording on
`icd203.tc.2`, missing assumption entries, indicators and untested alternatives on `icd203.tc.3`
and `icd203.tc.4`. This pack has none of those ids, so under it those checks raise no finding:
the auditor's reading of `phia.auditable`, `phia.clear.3` and `phia.rigorous` is all that holds
a draft to them. The built-in auditor prompt also names those ICD 203 ids as examples. A rule's
own `engine_check` does run under any rule id, so a `forbidden_terms` check on `phia.yardstick`
could hold the report's prose to the Yardstick without the auditor; it matches only the words
listed (no "-ly" forms) and does not read claims, so it is narrower than the built-in wording
check, and this example leaves it out. Until a pack can say which of its rules carries each
engine check, treat this pack as a demonstration of what a pack can express, not as a
replacement with the base pack's guarantees.
