# CRL-173 follow-ups: a PHIA standards pack as a worked example

Rulings made while building the PHIA pack, and what was left for later. The owner chose option B:
ship `phia-base` under `docs/examples/phia/` as an unsupported worked example of replacing the
pack, not in the bundle; a supported bundled pack waits for a UK-aligned customer.

## Rulings

- **R-CRL173-1 (synonyms, not more terms).** A likelihood band takes `synonyms`, other words a
  judgment may use for it ("probable" for "likely"). A claim still records the band's `term`, so
  the writer's validator, the likelihood probe's enum and every reader of `likelihood_term` see
  one word per band; the writer gets a repair message naming the term when it records a synonym.
  The wording check and the probe's masking read a synonym, and its adverb, as its band's term.
  Empty `synonyms` is left out of every dump: the ICD 203 base pack's resolved dump and hash
  (`746210afa5d4919a`, pinned in `test_builtin_pack.py`) are unchanged.
- **R-CRL173-2 (one band per word).** A lexicon with synonyms is refused when a term or synonym,
  ignoring case and spacing, names two bands. A lexicon without synonyms is not checked, so every
  existing lexicon loads as before.
- **R-CRL173-3 (gaps are allowed).** The Yardstick's ranges leave gaps (`≈10% - ≈20%`, then
  `≈25% - ≈35%`). Nothing required contiguous bands; the probe orders rows by band, so a gap does
  not change what "more than one row apart" means.
- **R-CRL173-4 (only what the standards say).** Rule texts quote the two gov.uk publications
  word for word. Where the standards say nothing (each confidence level's definition, the
  marking), the lexicon says the wording is the example's own. The pack has no
  `confidence_phrases`: PHIA does not forbid a confidence rating and a likelihood in one sentence.

## Later

- The engine's own checks report on fixed ICD 203 rule ids (`icd203.tc.8`, `icd206.src.2`,
  `icd203.tc.2`, `icd203.tc.3`, `icd203.tc.4`; `stages/audit.py`, `assumptions.py`,
  `hypotheses.py`), and the built-in auditor prompt names them. Under a pack without those ids,
  such as `phia-base`, an unsourced claim or off-Yardstick wording raises no engine finding, so
  spec §8.4 invariant 1 holds only through the auditor. A pack needs a way to name the rule that
  carries each engine check before a replacement pack has the base pack's guarantees. Related to,
  but not the same as, rule-level custom checks (CRL-217).
- Operator guide: a "write your own pack" section that walks through this example.
