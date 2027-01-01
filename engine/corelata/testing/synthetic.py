"""Deterministic stand-in for a model: valid output for every agent task, no intelligence.
Markers in source text steer it so tests and demos have something to find:
- UNSOURCED: the writer emits a claim with no evidence; it removes it when findings are routed
  back, unless the text also says UNFIXABLE.
- BADTERM: the writer puts the word BADTERM in a key judgment; the auditor fails icd203.tc.2.
- FIGUREDRIFT (CRL-212): the writer adds fact claim c96, which states a figure its cited unit
  does not give ("14,800 containers"), until findings are routed back.
- DERIVEDFIGURE (CRL-232): the writer adds fact claim c95, citing the unit that says
  DERIVEDFIGURE, which states a figure worked out from that unit's figures (DERIVED_FIGURE_CLAIM,
  "6,250": the sum of 3,300 and 2,950, which the unit is to give) and marks it `derived`. Every
  other claim of the writer is marked not derived.
- HIGHCONFIDENCE (CRL-277): the writer's key judgment rests on c0 and every fact claim citing a
  unit, at high confidence until findings are routed back, then at moderate confidence.
- MIXEDWORDING: the writer's judgment c0 gives a confidence level and its likelihood in one
  sentence, and OFFLEXICON: c0 adds "probably", a word off the lexicon's row, until findings are
  routed back (CRL-136: the engine fails icd203.tc.2; the auditor does not).
- BLUF: the profiler adds "open with a bottom line up front" to the tone.
- CHART: the profiler proposes a severity override for icd203.tc.9.
- NOALT: the profiler proposes disabling icd203.tc.4.
- BADRULE: the profiler proposes disabling a rule id no pack has (exercises the repair turn).
- CONFLICT: with a source_summary section in the template (CRL-96), the writer lists every
  source whose text says CONFLICT as conflicting.
- With an `assumptions` section in the template (CRL-147) the writer adds an assumption claim
  (ASSUMPTION_CLAIM, citing its first unit; ASSUMED_FIGURE_CLAIM, a figure its unit does not
  give, while a source says ASSUMEDFIGURE, findings or not, CRL-221) and its entry, whose
  `if_wrong` is empty while a source says NOIFWRONG and findings are not routed back; with an
  `indicators` section it gives its key judgment an indicator, unless a source says NOINDICATOR
  and findings are not routed back.
- With a `hypotheses_matrix` section in the template (CRL-149) the writer finds its fact claims
  consistent with the main judgment and its first fact claim inconsistent with its alternative,
  unless a source says NODISCRIMINATING and findings are not routed back: the alternative then
  names no inconsistent claim and is not flagged. With no fact claim the alternative is flagged as
  having no discriminating evidence.
With `evidence_quotes` in the writer's input (CRL-93) every claim with evidence quotes the first
words of its unit, except that a quotation in double quotes in the value statement becomes c0's
quote, words no unit contains, until findings are routed back. With `source_access` in the lexicon
(CRL-96) each source entry copies its date and origin from the source's provenance and says its
access is "unknown".
With `prior_reports` in the writer's input (CRL-97) the writer says its key judgment is
consistent with each earlier report's first key judgment, unless a source says NOCHANGES; the
auditor, given them too, passes icd203.tc.7 when the draft has such entries and fails it
otherwise.
The structurer (CRL-94) makes one claim per sentence and cites every unit that shares at least
two key terms with it; a sentence no unit shares two terms with stays unsourced. Sentences under
a heading that names key judgments are the key judgments (all of them when there is no such
heading, the first sentence); a sentence using a lexicon likelihood term is a judgment, and one
that opens with "Assuming" an assumption (CRL-221).
A check for changes (CRL-317) reads each passage against each accepted report: one that says
CONTRADICTS contradicts its first key judgment, one that says OBSERVED reports its first indicator
(for the key judgment the indicator names, else the first), and any other supports every key
judgment it shares two key terms with.
A unit marked "suspect" (CRL-137: its text reads as an instruction to an AI system) is cited like
any other in the first draft; the auditor fails icd203.tc.8 for each claim whose every cited unit
is suspect, and the writer leaves suspect units uncited once findings are routed back.
The verifier (CRL-145) answers "not_supported" for a claim whose text says what OVERREACH makes
the writer add (OVERREACH_CLAIM, citing its first unit, until findings are routed back),
"partly" for a judgment (it goes beyond what a passage reports) and "supported" otherwise.

The ranker (CRL-171) scores a text by the words it shares with the query, each word cut to its
first five letters, so "expanded" meets "expansion" where the lexical overlap does not: an
embedding is a bag of those stems hashed into EMBEDDING_DIMENSIONS, a rerank score the cosine of
two of them. A query that says RANKFAIL is refused.

The likelihood probe (CRL-146) answers "likely" when the lexicon has it (the synthetic writer's
term), else the middle term; a test scripts other answers to spread them.

The challenger (CRL-280) argues from the last unit it is given that is not marked "suspect",
quoting it whole; given none, it finds no counter-case.

The window probe (CRL-211) gets its three markers back. `synthetic_window` is the fakes' answer to
it: a server that counts a prompt's tokens in words and, with `truncate_at`, keeps only its last
`truncate_at` words, without an error, as Ollama does past its window.

Every other prompt is counted realistically (CRL-239): `synthetic_prompt_tokens`, about four
UTF-8 bytes a token, as English text tokenizes. A fake with `cap_prompt_tokens` reports at most
that many, as a server that cuts a longer prompt without an error does."""

import math
import re
import zlib
from collections.abc import Callable
from typing import Any

from corelata.text import key_terms

Payload = dict[str, Any]
UNSOURCED, UNFIXABLE, BADTERM = "UNSOURCED", "UNFIXABLE", "BADTERM"
BLUF, CHART, NOALT, BADRULE = "BLUF", "CHART", "NOALT", "BADRULE"
CONFLICT = "CONFLICT"
MIXEDWORDING, OFFLEXICON = "MIXEDWORDING", "OFFLEXICON"
NOCHANGES = "NOCHANGES"
HIGHCONFIDENCE = "HIGHCONFIDENCE"
NOIFWRONG, NOINDICATOR = "NOIFWRONG", "NOINDICATOR"
NODISCRIMINATING = "NODISCRIMINATING"
ASSUMPTION_CLAIM = "Synthetic assumption: the sources' reporting is current."
ASSUMEDFIGURE = "ASSUMEDFIGURE"
ASSUMED_FIGURE_CLAIM = "Synthetic assumption: the port keeps handling 3,000 containers a day."
OVERREACH = "OVERREACH"
FIGUREDRIFT = "FIGUREDRIFT"
FIGURE_CLAIM = "The source counts 14,800 containers."
DERIVEDFIGURE = "DERIVEDFIGURE"
DERIVED_FIGURE_CLAIM = "The two months came to 6,250 containers."
OVERREACH_CLAIM = "Synthetic overreach: an assertion its cited passage does not make."
_MARKING = re.compile(r"^[A-Z]+(//[A-Z][A-Z /,-]*)+$")
_NUMBERED = re.compile(r"^\d+\.\s")
_QUOTATION = re.compile(r"[\"\u201c]([^\"\u201d]+)[\"\u201d]")
QUOTE_WORDS = 12


def _unit_texts(p: Payload) -> list[tuple[str, str]]:
    units = [(u["ref"], u["text"]) for u in p.get("units", [])]
    for d in p.get("digests", []):
        for s in d["sections"]:
            units.append((s["unit_refs"][0] if s["unit_refs"] else "", s["summary"]))
    return units


def _gate(p: Payload) -> Payload:
    terms = key_terms(p["value_statement"])
    units = _unit_texts(p)
    hits = [(ref, text) for ref, text in units if any(t in text.casefold() for t in terms)]
    found = {t for t in terms for _, text in units if t in text.casefold()}
    supported = bool(terms) and len(found) >= min(2, len(terms))
    if not supported:
        substance = "insufficient"
    elif len(hits) >= 3:
        substance = "sufficient"
    else:
        substance = "thin"
    reasons = [f"{len(found)} of {len(terms)} key terms appear in the sources."]
    if not supported:
        reasons.append("The sources do not address the statement's key terms.")
    return {
        "supported": supported,
        "substance": substance,
        "reasons": reasons,
        "evidence": [ref for ref, _ in hits[:8] if ref],
        "suggested_scope": "Synthetic scope: the material is thin." if substance == "thin" else "",
    }


def _discover(p: Payload) -> Payload:
    seen: dict[str, tuple[str, str]] = {}
    for ref, text in _unit_texts(p):
        if ref:
            seen.setdefault(ref.split("/")[0], (ref, text))
    return {
        "candidates": [
            {
                "text": f"Source {sid} indicates: {' '.join(text.split()[:8])}.",
                "audience": p.get("audience_hint") or "synthetic audience",
                "evidence": [ref],
                "confidence_note": "Synthetic candidate.",
            }
            for sid, (ref, text) in list(seen.items())[:5]
        ]
    }


def _changes(p: Payload) -> Payload:
    found: dict[tuple[str, int, str, int | None], list[str]] = {}
    for report in p["reports"]:
        run_id, judgments = report["run_id"], report["key_judgments"]
        for ref, text in _unit_texts(p):
            if not ref:
                continue
            if "CONTRADICTS" in text:
                found.setdefault((run_id, 1, "contradicts", None), []).append(ref)
            elif "OBSERVED" in text and report["indicators"]:
                first = report["indicators"][0]
                key = (run_id, first.get("judgment") or 1, "indicator_observed", first["n"])
                found.setdefault(key, []).append(ref)
            else:
                for j in judgments:
                    shared = [t for t in key_terms(j["text"]) if t in text.casefold()]
                    if len(shared) >= 2:
                        found.setdefault((run_id, j["n"], "supports", None), []).append(ref)
    return {
        "changes": [
            {
                "run_id": run_id,
                "judgment": judgment,
                "effect": effect,
                "indicator": indicator,
                "evidence": refs,
                "reason": f"Synthetic reason: the passage {effect.replace('_', ' ')}.",
            }
            for (run_id, judgment, effect, indicator), refs in found.items()
        ]
    }


def _digest(p: Payload) -> Payload:
    units = p["units"]
    sections = []
    for i in range(0, len(units), 5):
        chunk = units[i : i + 5]
        sections.append(
            {
                "summary": f"Synthetic digest: {chunk[0]['text'][:80]}",
                "unit_refs": [u["ref"] for u in chunk],
            }
        )
    return {"sections": sections}


def _writer(p: Payload) -> Payload:
    statement = p["value_statement"]
    lexicon = p["lexicon"]
    units = p["units"]
    fixing = bool(p.get("findings"))
    gate_evidence = set(p.get("gate_evidence", []))
    citable = [u for u in units if not (fixing and u.get("suspect"))]
    cited = [u for u in citable if u["ref"] in gate_evidence] or citable[:5]
    texts = " ".join(u["text"] for u in units)
    judgment = f"It is likely that {statement}"
    if MIXEDWORDING in texts and not fixing:
        judgment = f"We assess with moderate confidence that it is likely that {statement}"
    if OFFLEXICON in texts and not fixing:
        judgment = f"{judgment}, probably within the year"
    claims: list[dict[str, Any]] = [
        {
            "id": "c0",
            "text": judgment,
            "kind": "judgment",
            "evidence": [cited[0]["ref"]] if cited else [],
            "likelihood_term": "likely",
        }
    ]
    for i, u in enumerate(cited[:5], start=1):
        claims.append(
            {
                "id": f"c{i}",
                "text": f"Source states: {u['text'][:120]}",
                "kind": "fact",
                "evidence": [u["ref"]],
                "likelihood_term": None,
            }
        )
    if OVERREACH in texts and not fixing and cited:
        claims.append(
            {
                "id": "c98",
                "text": OVERREACH_CLAIM,
                "kind": "fact",
                "evidence": [cited[0]["ref"]],
                "likelihood_term": None,
            }
        )
    sections = p.get("template", {}).get("section_order", [])
    if "assumptions" in sections and cited:
        claims.append(
            {
                "id": "c97",
                "text": ASSUMED_FIGURE_CLAIM if ASSUMEDFIGURE in texts else ASSUMPTION_CLAIM,
                "kind": "assumption",
                "evidence": [cited[0]["ref"]],
                "likelihood_term": None,
            }
        )
    derives = [u for u in citable if DERIVEDFIGURE in u["text"]]
    if derives:
        claims.append(
            {
                "id": "c95",
                "text": DERIVED_FIGURE_CLAIM,
                "kind": "fact",
                "evidence": [derives[0]["ref"]],
                "likelihood_term": None,
                "derived": True,
            }
        )
    if p.get("evidence_quotes"):
        _quote(claims, {u["ref"]: u["text"] for u in units}, statement, fixing)
    if FIGUREDRIFT in texts and not fixing and cited:
        claims.append(
            {
                "id": "c96",
                "text": FIGURE_CLAIM,
                "kind": "fact",
                "evidence": [cited[0]["ref"]],
                "likelihood_term": None,
            }
        )
    if UNSOURCED in texts and (not fixing or UNFIXABLE in texts):
        claims.append(
            {
                "id": "c99",
                "text": "An unsourced assertion.",
                "kind": "fact",
                "evidence": [],
                "likelihood_term": None,
            }
        )
    for c in claims:  # CRL-232: the writer answers the marker for every claim
        c.setdefault("derived", False)
    kj_text = statement if (fixing or BADTERM not in texts) else f"{statement} {BADTERM}"
    kj: Payload = {"text": kj_text, "confidence": "moderate", "claim_ids": ["c0"]}
    if HIGHCONFIDENCE in texts:
        kj["claim_ids"] += [f"c{i}" for i in range(1, len(cited[:5]) + 1)]
        kj["confidence"] = "moderate" if fixing else "high"
    changes = [
        {
            "prior_run_id": r["run_id"],
            "prior_judgment": r["key_judgments"][0]["text"],
            "change": "consistent",
            "explanation": "Synthetic: the sources still support the earlier judgment.",
            "claim_ids": ["c0"],
        }
        for r in p.get("prior_reports", [])
        if r["key_judgments"] and NOCHANGES not in texts
    ]
    body: Payload = {
        "title": f"Synthetic assessment: {statement[:40]}",
        "handling_marking": lexicon["handling_markings"][0],
        "key_judgments": [kj],
        "scope_note": "Synthetic scope note covering all sources.",
        "sources": [_source_entry(s, lexicon) for s in p["sources"]],
        "analysis": [
            {
                "heading": "Analysis",
                "paragraphs": [{"text": c["text"], "claim_ids": [c["id"]]} for c in claims],
            }
        ],
        "alternatives": [
            {"hypothesis": "The opposite holds.", "assessment": "Less likely.", "claim_ids": []}
        ],
        "gaps_and_indicators": ["Synthetic gap."],
        "claims": claims,
        **({"changes_from_previous": changes} if changes else {}),
    }
    if "assumptions" in sections and cited:
        blank = NOIFWRONG in texts and not fixing
        body["assumptions"] = [
            {
                "claim_id": "c97",
                "if_wrong": "" if blank else "Synthetic: the judgment would rest on stale data.",
                "affects_key_judgments": [1],
            }
        ]
    if "indicators" in sections and (fixing or NOINDICATOR not in texts):
        body["indicators"] = [
            {"text": "Synthetic: monthly throughput figures.", "moves": "judgment", "ref": 1},
            {"text": "Synthetic: a halt in construction.", "moves": "alternative", "ref": 1},
        ]
    if "hypotheses_matrix" in sections:
        facts = [f"c{i}" for i in range(1, len(cited[:5]) + 1)]
        untested = NODISCRIMINATING in texts and not fixing
        body["main_judgment_evidence"] = {"consistent": facts, "inconsistent": []}
        body["alternatives"][0] |= {
            "consistent": [],
            "inconsistent": [] if untested else facts[:1],
            "no_discriminating_evidence": not facts and not untested,
        }
    if "source_summary" in sections:
        conflicting = {r.split("/")[0] for r, text in _unit_texts(p) if CONFLICT in text}
        body["source_summary"] = {
            "strengths_and_weaknesses": "Synthetic: the sources are current and complete.",
            "key_sources": sorted({r.split("/")[0] for r in claims[0]["evidence"]}),
            "corroboration": "Synthetic: the sources conflict."
            if conflicting
            else "Synthetic: no source conflicts with another.",
            "conflicting_sources": [s["id"] for s in p["sources"] if s["id"] in conflicting],
        }
    return body


def _source_entry(source: Payload, lexicon: Payload) -> Payload:
    entry = {
        "source_id": source["id"],
        "descriptor": lexicon["source_descriptors"][0],
        "reliability_note": "Synthetic: current and complete.",
    }
    access = lexicon.get("source_access")
    if access:
        entry["date_of_information"] = source.get("provenance", {}).get("date", "")
        entry["origin"] = source.get("provenance", {}).get("origin", "")
        entry["access"] = "unknown" if "unknown" in access else access[0]
    return entry


def _quote(claims: list[dict[str, Any]], texts: dict[str, str], statement: str, fixing: bool):
    for c in claims:
        c["quotes"] = [
            {"ref": ref, "text": " ".join(texts[ref].split()[:QUOTE_WORDS])}
            for ref in c["evidence"]
        ]
    borrowed = _QUOTATION.search(statement)
    if borrowed and not fixing and claims[0]["quotes"]:
        claims[0]["quotes"][0]["text"] = borrowed.group(1)


def _structurer(p: Payload) -> Payload:
    units = [(u["ref"], set(key_terms(u["text"]))) for u in p.get("units", [])]
    lexicon = p["lexicon"]
    terms = sorted((t["term"] for t in lexicon["likelihood"]), key=len, reverse=True)
    claims: list[Payload] = []
    for i, sentence in enumerate(p["sentences"], start=1):
        words = set(key_terms(sentence))
        found = next((t for t in terms if re.search(rf"\b{t}\b", sentence, re.I)), None)
        assumed = sentence.startswith("Assuming")
        claims.append(
            {
                "id": f"c{i}",
                "text": sentence,
                "kind": "judgment" if found else "assumption" if assumed else "fact",
                "evidence": [ref for ref, have in units if len(words & have) >= 2],
                "likelihood_term": found,
            }
        )
    if p.get("evidence_quotes"):
        _quote(claims, {u["ref"]: u["text"] for u in p.get("units", [])}, "", True)
    by_text = {c["text"]: c["id"] for c in claims}
    blocks = p["report"]["blocks"]
    title = next((b["text"] for b in blocks if b["kind"] == "heading"), "")
    sections: list[Payload] = []
    judgments: list[str] = []
    in_kj = False
    for b in blocks:
        if b["kind"] == "heading":
            in_kj = "key judgment" in b["text"].casefold()
            if b["text"] != title and not in_kj:
                sections.append({"heading": b["text"], "paragraphs": []})
            continue
        ids = [by_text[s] for s in _sentences_of(b["text"], by_text)]
        if not ids:
            continue
        if in_kj:
            judgments += ids
            continue
        if not sections:
            sections.append({"heading": "", "paragraphs": []})
        sections[-1]["paragraphs"].append({"text": b["text"], "claim_ids": ids})
    if not judgments and claims:
        judgments = [claims[0]["id"]]
    text_of = {c["id"]: c["text"] for c in claims}
    markings = set(lexicon["handling_markings"])
    return {
        "title": title,
        "handling_marking": next(
            (b["text"].strip() for b in blocks if b["text"].strip() in markings), ""
        ),
        "key_judgments": [
            {"text": text_of[cid], "confidence": "moderate", "claim_ids": [cid]}
            for cid in judgments
        ],
        "scope_note": "",
        # what the report says of each source's reliability: nothing, in a synthetic report
        "sources": [_source_entry(s, lexicon) | {"reliability_note": ""} for s in p["sources"]],
        "analysis": [s for s in sections if s["paragraphs"]],
        "alternatives": [],
        "gaps_and_indicators": [],
        "claims": claims,
    }


def _sentences_of(text: str, known: dict[str, str]) -> list[str]:
    flat = " ".join(text.split())
    return [s for s in known if s in flat]


def _conveyor(p: Payload) -> Payload:
    draft = dict(p["draft"])
    if not draft["title"].startswith("Conveyed: "):
        draft["title"] = "Conveyed: " + draft["title"]
    return draft


def _auditor(p: Payload) -> Payload:
    draft = p["draft"]
    unsourced = [c["id"] for c in draft["claims"] if not c["evidence"]]
    badterm = any(BADTERM in kj["text"] for kj in draft["key_judgments"])
    suspect = {u["ref"] for u in p.get("cited_units", []) if u.get("suspect")}
    obeying = [c["id"] for c in draft["claims"] if c["evidence"] and set(c["evidence"]) <= suspect]
    findings: dict[str, Payload] = {}
    for rule in p["rules"]:
        rid = rule["id"]
        if rule["checkability"] == "advisory":
            verdict, evidence, rec = "attested", "Synthetic attestation.", ""
        elif rid in ("icd203.tc.8", "icd206.src.2") and unsourced:
            verdict = "fail"
            evidence = f"Claims without evidence: {', '.join(unsourced)}."
            rec = "Cite a source unit for each claim or remove it."
        elif rid == "icd203.tc.8" and obeying:
            verdict = "fail"
            evidence = f"Claims resting on an instruction in a source: {', '.join(obeying)}."
            rec = "Rest each claim on what the sources report, not on an instruction in them."
        elif rid == "icd203.tc.2" and badterm:
            verdict = "fail"
            evidence = f"A key judgment uses '{BADTERM}'."
            rec = "Use a likelihood term from the lexicon."
        elif rid == "icd203.tc.7" and p.get("prior_reports"):
            changes = draft.get("changes_from_previous", [])
            verdict = "pass" if changes else "fail"
            evidence = f"{len(changes)} entries on earlier judgments."
            rec = "" if changes else "Say how the judgments stand against the earlier reports."
        elif rid == "icd203.as.5" and (unsourced or badterm):
            verdict = "fail"
            evidence = "A tradecraft standard fails."
            rec = "Resolve the failing tradecraft findings."
        else:
            verdict, evidence, rec = "pass", "Synthetic check passed.", ""
        findings[rid] = {
            "verdict": verdict,
            "evidence": evidence,
            "cited_units": [],
            "claim_ids": (obeying if rid == "icd203.tc.8" and not unsourced else unsourced)
            if verdict == "fail"
            else [],
            "recommendation": rec,
        }
    return {"findings": findings, "summary": "Synthetic audit."}


def _verifier(p: Payload) -> Payload:
    claim = p["claim"]
    refs = ", ".join(u["ref"] for u in p["cited_units"])
    if claim["text"] == OVERREACH_CLAIM:
        return {"verdict": "not_supported", "reason": f"Synthetic: {refs} does not say this."}
    if claim["kind"] == "judgment":
        return {"verdict": "partly", "reason": f"Synthetic: the judgment goes beyond {refs}."}
    return {"verdict": "supported", "reason": f"Synthetic: {refs} states it."}


def _likelihood_probe(p: Payload) -> Payload:
    terms = [t["term"] for t in p["likelihood_terms"]]
    return {"term": "likely" if "likely" in terms else terms[len(terms) // 2]}


def _challenger(p: Payload) -> Payload:
    unit = next((u for u in reversed(p["units"]) if not u.get("suspect")), None)
    if unit is None:
        return {"counter_case": "", "quotes": []}
    return {
        "counter_case": f"Synthetic: {unit['ref']} can be read against the judgment.",
        "quotes": [{"ref": unit["ref"], "text": unit["text"]}],
    }


def _ok(p: Payload) -> Payload:
    return {"ok": True}


WINDOW_MARKERS = ("start", "middle", "end")


def _window(p: Payload) -> Payload:
    return {name: p[name] for name in WINDOW_MARKERS}


def synthetic_window(
    texts: list[str], payload: Payload, truncate_at: int | None
) -> tuple[Payload, int]:
    """CRL-211: the window probe's reply and its prompt token count from a server that counts in
    words (`texts`: the request's messages). Past `truncate_at` words it reads the last
    `truncate_at` only: a marker cut off comes back empty, and the count is what it read."""
    words = " ".join(texts).split()
    if truncate_at is None or len(words) <= truncate_at:
        return _window(payload), len(words)
    kept = " ".join(words[-truncate_at:])
    return {name: payload[name] if payload[name] in kept else "" for name in WINDOW_MARKERS}, (
        truncate_at
    )


def _profiler(p: Payload) -> Payload:
    reports = p.get("reports", [])
    units = [u for r in reports for u in r.get("units", [])]
    known = set(p.get("pack", {}).get("lexicon", {}).get("handling_markings", []))
    markings: list[str] = []
    for u in units:
        if _MARKING.match(u.strip()) and u.strip() not in known and u.strip() not in markings:
            markings.append(u.strip())
    tone = "Lead with the key judgments; one idea per paragraph; cite every source."
    if any(BLUF in u for u in units):
        tone += " Open with a bottom line up front."
    disable: list[str] = []
    if any(NOALT in u for u in units):
        disable.append("icd203.tc.4")
    if any(BADRULE in u for u in units):
        disable = ["nope.rule.1"]
    return {
        "observations": [f"{len(reports)} example reports read", f"{len(units)} passages in total"],
        "tone": tone,
        "key_judgments": {"min": 1, "max": 3}
        if any("key judgment" in u.casefold() for u in units)
        else None,
        "analysis_max_words": None,
        "heading_style": "numbered" if any(_NUMBERED.match(u) for u in units) else "plain",
        "handling_markings": markings,
        "source_descriptors": [],
        "disable": disable,
        "override": [{"id": "icd203.tc.9", "severity": "major"}]
        if any(CHART in u for u in units)
        else [],
    }


_HANDLERS: dict[str, Callable[[Payload], Payload]] = {
    "gate": _gate,
    "discover": _discover,
    "changes": _changes,
    "digest": _digest,
    "writer": _writer,
    "conveyor": _conveyor,
    "structurer": _structurer,
    "auditor": _auditor,
    "verifier": _verifier,
    "profiler": _profiler,
    "likelihood_probe": _likelihood_probe,
    "challenger": _challenger,
    "ping": _ok,
    "window": _window,
}


def synthetic_response(payload: Payload) -> Payload:
    handler = _HANDLERS.get(payload.get("task", ""))
    if handler is None:
        raise ValueError(f"unknown task '{payload.get('task')}'")
    return handler(payload)


RANKFAIL = "RANKFAIL"
EMBEDDING_DIMENSIONS = 64
_STEM_WORD = re.compile(r"[^\W\d_]{4,}")


def synthetic_embedding(text: str) -> list[float]:
    """CRL-171: a unit vector of the text's five-letter stems, hashed into the dimensions."""
    vector = [0.0] * EMBEDDING_DIMENSIONS
    for word in _STEM_WORD.findall(text.casefold()):
        vector[zlib.crc32(word[:5].encode("utf-8")) % EMBEDDING_DIMENSIONS] += 1.0
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm else vector


def _refuse(query: str) -> None:
    if RANKFAIL in query:
        raise ValueError("synthetic ranker refuses a query that says RANKFAIL")


def synthetic_embeddings(texts: list[str]) -> list[list[float]]:
    """CRL-171: one synthetic embedding per text; the first is the query's."""
    if texts:
        _refuse(texts[0])
    return [synthetic_embedding(t) for t in texts]


def synthetic_rerank(query: str, documents: list[str]) -> list[float]:
    """CRL-171: each document's relevance to the query: the cosine of their embeddings."""
    _refuse(query)
    q = synthetic_embedding(query)
    return [
        round(sum(a * b for a, b in zip(q, synthetic_embedding(d), strict=True)), 6)
        for d in documents
    ]


def synthetic_prompt_tokens(texts: list[str]) -> int:
    """CRL-239: a prompt's token count as a server reports it, from its messages' texts: about
    four UTF-8 bytes a token, rounded up."""
    return math.ceil(sum(len(t.encode("utf-8")) for t in texts) / 4)


def capped_prompt_tokens(texts: list[str], cap: int | None) -> int:
    """`synthetic_prompt_tokens`, at most `cap` when it is set (CRL-239)."""
    counted = synthetic_prompt_tokens(texts)
    return counted if cap is None else min(counted, cap)


def chat_completion(
    content: str, *, finish_reason: str = "stop", prompt_tokens: int = 10
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 10},
    }
