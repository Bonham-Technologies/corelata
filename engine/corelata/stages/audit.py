"""The compliance auditor (spec §8.2) and the engine-owned loop decision (spec §6.2, §7.3).
The auditor returns findings only; severity and routing come from the rule, never the model. The
one finding whose severity is not its rule's is the engine's own: under a profile's
`overlap_check: warn` (CRL-277) the source-overlap check fails icd206.src.1 at minor, so the
Audit tab shows it and it sends nothing back to the writer."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from corelata.assumptions import (
    ASSUMPTIONS_FIX,
    ASSUMPTIONS_RULE,
    INDICATORS_FIX,
    INDICATORS_RULE,
    Problems,
    assumption_problems,
    indicator_problems,
)
from corelata.checks import checked_rules, engine_check_problems
from corelata.config import EvidenceQuotes
from corelata.figures import UNQUOTED_PROBLEM
from corelata.hypotheses import HYPOTHESES_FIX, hypothesis_problems
from corelata.overlap import OVERLAP_FIX, OVERLAP_RULE, OverlapFinding
from corelata.quotes import QuoteCheck, quote_problems
from corelata.schema import AuditOutput, Finding, ReportBody, Source, Verdict
from corelata.stages.audit_schema import audit_output_type, to_audit_output
from corelata.stages.context import StageContext, unit_flags
from corelata.stages.verify import verifier_problems
from corelata.stages.write import prior_reports_payload
from corelata.standards.schema import Checkability, ResolvedPack, Severity
from corelata.wording import wording_problems

# How an engine-owned finding's evidence starts (R-M11-6); the bench reads it to recognise an
# iteration whose only findings are the engine's, a degraded audit (R-M12-5).
ENGINE_CHECK = "engine check: "
# CRL-250: the evidence of an auditor's failure that gave none, so the engine's problems added to
# it never make the finding read as the engine's alone (`ENGINE_CHECK` first)
NO_EVIDENCE = "The auditor failed this rule without giving evidence."

LOOPING = {Severity.BLOCKING.value, Severity.MAJOR.value}
Next = Literal["drafting", "conveying", "rendering"]


def audit_validator(ctx: StageContext) -> Callable[[AuditOutput], list[str]]:
    """The backstop for servers that do not enforce the schema (R-M11-1); every message tells the
    model what to write (R-M11-3)."""
    rules = {r.id: r for r in ctx.pack.rules}
    known = ", ".join(rules)

    def validate(out: AuditOutput) -> list[str]:
        errors: list[str] = []
        seen: set[str] = set()
        for f in out.findings:
            rule = rules.get(f.rule_id)
            if rule is None:
                errors.append(
                    f"'{f.rule_id}' is not a rule in this pack; the rule ids are: {known}"
                )
                continue
            if f.rule_id in seen:
                errors.append(f"give exactly one finding for rule '{f.rule_id}'")
            seen.add(f.rule_id)
            if rule.checkability is Checkability.VERIFIABLE and f.verdict is Verdict.ATTESTED:
                errors.append(
                    f"rule '{f.rule_id}' is verifiable: set its verdict to 'pass', 'fail' or "
                    "'not_applicable', not 'attested'"
                )
            advisory = rule.checkability is Checkability.ADVISORY
            if advisory and f.verdict in (Verdict.PASS, Verdict.FAIL):
                errors.append(
                    f"rule '{f.rule_id}' is advisory: set its verdict to 'attested' (or "
                    f"'not_applicable'), not '{f.verdict.value}'"
                )
            errors += ctx.check_refs(f.cited_units)
        errors += [f"missing a finding for rule '{rid}'" for rid in rules if rid not in seen]
        return errors

    return validate


@dataclass
class AuditOutcome:
    findings: list[Finding]
    summary: str


UNSOURCED_FIX = "Cite a source unit for each claim or remove it."
QUOTE_FIX = (
    "Copy each quote word for word from the unit it cites, quoting every unit the claim cites, "
    "or cite the unit that says it."
)
WORDING_FIX = (
    "Use only the lexicon's likelihood terms, write each judgment's likelihood term in its text, "
    "and state confidence in a sentence of its own, apart from the likelihood."
)
WORDING_RULE = "icd203.tc.2"
# the rules the engine fails on its own problems, whatever the pack's checks say
ENGINE_RULES = ("icd203.tc.8", "icd206.src.2", WORDING_RULE, ASSUMPTIONS_RULE, INDICATORS_RULE)
BOTH_FIX = (
    "Cite a source unit for each claim and copy each quote word for word from the unit it "
    "cites, or remove the claim."
)
VERIFIER_FIX = (
    "Revise each claim the verifier found not supported so it says only what its cited "
    "passages say, cite the passages that do support it, or remove it."
)
FIGURES_FIX = (
    "Write each figure and date as its cited passages give it, cite or quote the passage that "
    "gives it, or remove it."
)
UNQUOTED_FIX = (
    "For each figure outside the quoted words, also quote the text of the cited passage that "
    "gives it, or remove it."
)


def _engine_evidence(
    unsourced: list[str],
    quoted: dict[str, list[str]],
    unsupported: dict[str, list[str]] | None = None,
    figures: dict[str, list[str]] | None = None,
) -> tuple[str, str]:
    """A failing engine finding's evidence and recommendation. Unsourced claims alone read as
    they did before quotes existed (R-M11-6); the verifier's problems (CRL-145), then the
    figures the evidence does not give (CRL-212), come last."""
    unsupported = unsupported or {}
    figures = figures or {}
    parts = [f"claims without evidence: {', '.join(unsourced)}"] if unsourced else []
    parts += [p for problems in quoted.values() for p in problems]
    parts += [p for problems in unsupported.values() for p in problems]
    parts += [p for problems in figures.values() for p in problems]
    fixes = [BOTH_FIX if unsourced and quoted else QUOTE_FIX] if quoted else []
    fixes += [UNSOURCED_FIX] if unsourced and not quoted else []
    fixes += [VERIFIER_FIX] if unsupported else []
    unquoted = [p.startswith(UNQUOTED_PROBLEM) for found in figures.values() for p in found]
    fixes += [FIGURES_FIX] if not all(unquoted) else []
    fixes += [UNQUOTED_FIX] if any(unquoted) else []
    return f"{ENGINE_CHECK}{'; '.join(parts)}", " ".join(fixes) or UNSOURCED_FIX


def apply_engine_checks(
    draft: ReportBody,
    findings: list[Finding],
    pack: ResolvedPack,
    quotes: QuoteCheck | None = None,
    unsupported: dict[str, list[str]] | None = None,
    figures: dict[str, list[str]] | None = None,
    overlap: OverlapFinding | None = None,
    sources: list[Source] | None = None,
) -> list[Finding]:
    """Engine-owned checks that a lenient model cannot waive (spec §8.4 invariant 1): any
    unsourced claim fails icd203.tc.8, and one cited by a key judgment fails icd206.src.2. With
    `quotes` (CRL-93, `pipeline.evidence_quotes` not `off`) a quote missing from the unit it
    cites, or with `required` a cited unit the claim does not quote, fails them the same way.
    With the lexicon's wording lists (CRL-136, `corelata.wording`) a key judgment or judgment
    claim whose uncertainty wording breaks ICD 203 D.6.e(2) fails icd203.tc.2. With
    `unsupported` (CRL-145, `stages.verify.verifier_problems`) each claim the verifier found
    `not_supported` fails icd203.tc.8 the same way, and so (CRL-212, `corelata.figures`, with
    the profile's `figure_check: fail`) does each claim in `figures`. With the template's
    `assumptions` section (CRL-147, `corelata.assumptions`) an assumption claim without an
    entry saying what changes if it is wrong fails icd203.tc.3, and with its `indicators`
    section a key judgment below high confidence without an indicator fails icd203.tc.4. With
    its `hypotheses_matrix` section (CRL-149, `corelata.hypotheses`) an alternative with no
    inconsistent claim and no "no discriminating evidence" flag fails icd203.tc.4 too, in the
    same finding. With `overlap` (CRL-277, `corelata.overlap`) a key judgment at high
    confidence resting only on sources that repeat each other's passages fails icd206.src.1: at
    minor under the profile's `overlap_check: warn` (unless the rule's own engine check fails it
    too), at the rule's severity under `fail`. A rule with an engine check (CRL-217,
    `corelata.checks`) fails on what its check finds, in `sources` for the processing check
    (CRL-278). A rule the auditor already failed keeps the
    auditor's finding, with any quote, verifier, figure, wording, assumption, indicator,
    hypotheses, overlap or check problems added to its evidence."""
    unsourced = [c.id for c in draft.unsourced_claims()]
    quoted = quote_problems(draft, quotes) if quotes is not None else {}
    in_judgments = {cid for kj in draft.key_judgments for cid in kj.claim_ids}
    order = [c.id for c in draft.claims]
    overrides = {
        "icd203.tc.8": (unsourced, quoted, unsupported or {}, figures or {}),
        "icd206.src.2": (
            [cid for cid in unsourced if cid in in_judgments],
            {cid: p for cid, p in quoted.items() if cid in in_judgments},
            {},
            {},
        ),
    }
    known = set(pack.rule_ids())
    wording = wording_problems(draft, pack.lexicon)
    own = {
        WORDING_RULE: (Problems(wording.problems, wording.claim_ids), WORDING_FIX),
        ASSUMPTIONS_RULE: (assumption_problems(pack, draft), ASSUMPTIONS_FIX),
        INDICATORS_RULE: _tc4_problems(pack, draft),
    }
    if overlap is not None:
        own[OVERLAP_RULE] = (overlap.found, OVERLAP_FIX)
    pack_checked: set[str] = set()
    for rule_id, (found, fix) in engine_check_problems(pack, draft, sources).items():
        if found.problems:  # CRL-217: the pack's own checks, beside the engine's
            pack_checked.add(rule_id)
            have, have_fix = own.get(rule_id, (Problems(), ""))
            if have.problems:
                ids = have.claim_ids + [c for c in found.claim_ids if c not in have.claim_ids]
                found = Problems(have.problems + found.problems, ids)
                fix = f"{have_fix} {fix}"
            own[rule_id] = (found, fix)
    out: list[Finding] = []
    for f in findings:
        bad_unsourced, bad_quotes, bad_support, bad_figures = overrides.get(
            f.rule_id, ([], {}, {}, {})
        )
        failing = bad_unsourced or bad_quotes or bad_support or bad_figures
        if failing and f.rule_id in known and f.verdict is not Verdict.FAIL:
            evidence, fix = _engine_evidence(bad_unsourced, bad_quotes, bad_support, bad_figures)
            ids = set(bad_unsourced) | set(bad_quotes) | set(bad_support) | set(bad_figures)
            f = f.model_copy(
                update={
                    "verdict": Verdict.FAIL,
                    "evidence": evidence,
                    "claim_ids": [cid for cid in order if cid in ids],
                    "recommendation": fix,
                }
            )
        elif (bad_quotes or bad_support or bad_figures) and f.rule_id in known:
            # The auditor failed the rule too: its finding stands, and the engine's quote,
            # verifier and figure problems are added to it so a misquote, an unsupported claim or
            # a figure the evidence does not give is never hidden behind the auditor's text.
            ids = set(f.claim_ids) | set(bad_quotes) | set(bad_support) | set(bad_figures)
            added = [*bad_quotes.values(), *bad_support.values(), *bad_figures.values()]
            # a check of an edited report (CRL-168) runs these checks twice, on the analyst's
            # sentences and then on the whole report: a problem already named is not named again
            problems = "; ".join(p for found in added for p in found if p not in f.evidence)
            evidence = f.evidence
            if problems:
                evidence = (
                    f"{evidence}; {ENGINE_CHECK}{problems}"
                    if evidence
                    else f"{ENGINE_CHECK}{problems}"
                )
            f = f.model_copy(
                update={"evidence": evidence, "claim_ids": [cid for cid in order if cid in ids]}
            )
        # the engine's own problems on the rule, and then (CRL-217) its check's: a check on
        # icd203.tc.8 or icd206.src.2 adds to their failure and never hides it
        mine, own_fix = own.get(f.rule_id, (Problems(), ""))
        if mine.problems:
            warned = (  # CRL-277: the overlap alone fails it, under `warn`
                overlap is not None
                and overlap.minor
                and f.rule_id == OVERLAP_RULE
                and f.verdict is not Verdict.FAIL
                and f.rule_id not in pack_checked
            )
            f = _own_finding(f, mine, order, own_fix)
            if warned:
                f = f.model_copy(update={"severity": Severity.MINOR.value})
        out.append(f)
    return out


def _tc4_problems(pack: ResolvedPack, draft: ReportBody) -> tuple[Problems, str]:
    """icd203.tc.4's engine problems: key judgments no indicator moves (CRL-147) and alternatives
    never tested against the evidence (CRL-149), with the fix for each kind found."""
    found = Problems()
    fixes: list[str] = []
    for problems, fix in (
        (indicator_problems(pack, draft), INDICATORS_FIX),
        (hypothesis_problems(pack, draft), HYPOTHESES_FIX),
    ):
        if problems.problems:
            found.problems += problems.problems
            found.claim_ids += [c for c in problems.claim_ids if c not in found.claim_ids]
            fixes.append(fix)
    return found, " ".join(fixes)


def _own_finding(f: Finding, found: Problems, order: list[str], fix: str) -> Finding:
    """A rule with the engine's own problems: icd203.tc.2 with its wording problems (CRL-136),
    icd203.tc.3 and tc.4 with its assumption and indicator problems (CRL-147), and a rule with
    an engine check with the check's (CRL-217). Failed with them as its evidence, or, when the
    auditor already failed it, its finding with them appended. A check of an edited report
    (CRL-168) runs these checks twice, on the analyst's sentences and then on the whole report:
    a problem the finding already names is not named again (CRL-231): one it names as a whole,
    not as part of a longer problem whose passage holds this one's text (CRL-256)."""
    problems, ids = found.problems, found.claim_ids
    if f.verdict is not Verdict.FAIL:
        return f.model_copy(
            update={
                "verdict": Verdict.FAIL,
                "evidence": f"{ENGINE_CHECK}{'; '.join(problems)}",
                "claim_ids": [cid for cid in order if cid in ids],
                "recommendation": fix,
            }
        )
    named = set(f.claim_ids) | set(ids)
    text = "; ".join(p for p in problems if not _names(f.evidence, p))
    evidence = f.evidence
    if text:
        evidence = f"{evidence}; {ENGINE_CHECK}{text}" if evidence else f"{ENGINE_CHECK}{text}"
    return f.model_copy(
        update={"evidence": evidence, "claim_ids": [cid for cid in order if cid in named]}
    )


def _names(evidence: str, problem: str) -> bool:
    """Whether `evidence` names `problem` as one of the engine's: the whole problem, after
    `ENGINE_CHECK` or the "; " between two problems and before another or the end (CRL-256)."""
    at = evidence.find(problem)
    while at != -1:
        end = at + len(problem)
        after = end == len(evidence) or evidence.startswith("; ", end)
        if evidence.endswith(("; ", ENGINE_CHECK), 0, at) and after:
            return True
        at = evidence.find(problem, at + 1)
    return False


def engine_only_findings(
    draft: ReportBody,
    pack: ResolvedPack,
    iteration: int,
    quotes: QuoteCheck | None = None,
    unsupported: dict[str, list[str]] | None = None,
    figures: dict[str, list[str]] | None = None,
    overlap: OverlapFinding | None = None,
    sources: list[Source] | None = None,
) -> list[Finding]:
    """Spec §8.4 invariant 1 without an auditor (R-M11-6): the engine fails icd203.tc.8 on every
    unsourced or misquoted claim and icd206.src.2 on one a key judgment cites, and (CRL-136)
    icd203.tc.2 on a judgment's uncertainty wording, (CRL-145) icd203.tc.8 on a claim the
    verifier found not supported or (CRL-212) that states a figure its evidence does not give,
    (CRL-147) icd203.tc.3 and tc.4 on missing assumption entries and indicators, and (CRL-149)
    icd203.tc.4 on an alternative never tested against the evidence, (CRL-277) icd206.src.1 on
    a key judgment at high confidence resting on one overlap group, and (CRL-217) each rule
    with an engine check on what its check finds; it asserts nothing else."""
    rules = {r.id: r for r in pack.rules}
    seeds = [
        Finding(
            rule_id=rid,
            verdict=Verdict.PASS,
            evidence="",
            severity=rules[rid].severity.value,
            route_to=rules[rid].route_to.value,
            iteration=iteration,
        )
        for rid in dict.fromkeys(
            (*ENGINE_RULES, *([OVERLAP_RULE] if overlap else []), *checked_rules(pack))
        )
        if rid in rules
    ]
    checked = apply_engine_checks(
        draft, seeds, pack, quotes, unsupported, figures, overlap, sources
    )
    return [f for f in checked if f.verdict is Verdict.FAIL]


def merge_engine_findings(previous: list[Finding], engine: list[Finding]) -> list[Finding]:
    """The findings a report delivered without its last audit carries (R-M11-6, CRL-30): the
    last completed audit's findings, with the engine's rules replaced by the engine's results on
    the delivered draft. An earlier iteration's engine-check failure the engine no longer
    reproduces is dropped: the revision fixed the claim. The auditor's own findings stay, on the
    engine's rules as well; they are the best information available about the draft."""
    replaced = {f.rule_id for f in engine}
    kept = [
        f for f in previous if f.rule_id not in replaced and not f.evidence.startswith(ENGINE_CHECK)
    ]
    return kept + engine


def auditor_payload(
    pack: ResolvedPack,
    draft: ReportBody,
    cited_units: list[dict[str, Any]],
    value_statement: str,
    prior: dict[str, Any] | None = None,
    overlap: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The auditor's input: the draft, every rule of the pack, the lexicon and the units the
    draft cites (`cited_unit_payload`), and with `prior` (`write.prior_reports_payload`, CRL-97)
    the earlier accepted reports the writer read, and with `overlap`
    (`StageContext.overlap_payload`, CRL-277) the sources that repeat each other's passages.
    `corelata doctor`'s auditor probe sends the same shape (R-M13-1). What is the same in every
    audit pass of a run comes first and the draft and its cited units last, so a server that
    caches prompt prefixes reuses the rules and the lexicon from one pass to the next (CRL-206)."""
    return {
        "task": "auditor",
        "rules": [
            {
                "id": r.id,
                "title": r.title,
                "text": r.text,
                "severity": r.severity.value,
                "checkability": r.checkability.value,
                "evidence_required": r.evidence_required,
            }
            for r in pack.rules
        ],
        "lexicon": pack.lexicon.model_view(),
        "value_statement": value_statement,
        **(prior or {}),
        **(overlap or {}),
        "draft": draft.model_dump(),
        "cited_units": cited_units,
    }


INITIAL_COVERAGE = (
    "initial coverage: this project has no earlier accepted report whose judgments this report "
    "could be consistent with or change"
)


def apply_initial_coverage(findings: list[Finding], rule_ids: list[str]) -> list[Finding]:
    """CRL-97: a rule that judges a report against the project's earlier accepted reports
    (`with_prior_reports`) is `not_applicable` when the project has none. The engine records it,
    whatever the auditor said, which was asked the rule as written."""
    return [
        f.model_copy(
            update={
                "verdict": Verdict.NOT_APPLICABLE,
                "evidence": INITIAL_COVERAGE,
                "cited_units": [],
                "claim_ids": [],
                "recommendation": "",
            }
        )
        if f.rule_id in rule_ids
        else f
        for f in findings
    ]


def cited_unit_payload(ctx: StageContext, draft: ReportBody) -> list[dict[str, Any]]:
    """The units the draft cites, `{"ref", "text"}` each, and `ocr`, `ocr_confidence` for text
    OCR read (CRL-95) and `suspect` for text that reads as an instruction (CRL-137). With
    `evidence_quotes` on (CRL-93) each also carries `quotes`: what the draft's claims quote from
    it, `{"claim_id", "text"}`, so the auditor reads a quote next to its unit."""
    cited = sorted({r for c in draft.claims for r in c.evidence if ctx.index.has(r)})
    units: list[dict[str, Any]] = [
        {"ref": r, "text": ctx.index.text(r)} | unit_flags(ctx.index.get(r)[1]) for r in cited
    ]
    if ctx.evidence_quotes is EvidenceQuotes.OFF:
        return units
    for unit in units:
        unit["quotes"] = [
            {"claim_id": c.id, "text": q.text}
            for c in draft.claims
            for q in c.quotes
            if q.ref == unit["ref"]
        ]
    return units


async def ask_auditor(
    ctx: StageContext,
    draft: ReportBody,
    *,
    suspect_claims: list[str] | None = None,
    edited_report: bool = False,
) -> AuditOutput:
    """The auditor's own answer on `draft`, before the engine adds its checks. `run_auditor` and
    `corelata pack test` (CRL-316) both ask it here, so they send the same request.

    `suspect_claims` marks a check run (CRL-94, R-CRL94-10): the ids of the claims whose
    sentences come from a passage of the checked report that reads as an instruction. Given, the
    prompt says the draft is untrusted text from the party being judged and the payload lists
    them; None (a report run) leaves the request exactly as before. `edited_report` (CRL-168):
    the draft holds only the sentences an analyst edited or added after delivery, and the prompt
    says so."""
    check = {} if suspect_claims is None else {"checked_report": True}
    if edited_report:
        check["edited_report"] = True
    units = cited_unit_payload(ctx, draft)
    cited = [u["ref"] for u in units]
    output_type = audit_output_type(ctx.pack, cited, [c.id for c in draft.claims])
    backstop = audit_validator(ctx)
    parsed = await ctx.runner.run(
        role="auditor",
        model_key=ctx.model_key("auditor"),
        prompt_id="auditor",
        prompt_vars={
            "evidence_quotes": ctx.evidence_quotes.value,
            "prior_reports": bool(ctx.prior_reports),
            "source_overlap": bool(ctx.overlap_payload()),
            **check,
        },
        payload=auditor_payload(
            ctx.pack,
            draft,
            units,
            ctx.value_statement,
            prior_reports_payload(ctx),
            ctx.overlap_payload(),
        )
        | ({} if suspect_claims is None else {"suspect_claims": suspect_claims}),
        output_type=output_type,
        validate=lambda o: backstop(to_audit_output(o, ctx.pack)),
    )
    ctx.read_refs.update(cited)  # CRL-213: only once the auditor answered
    return to_audit_output(parsed, ctx.pack)


async def run_auditor(
    ctx: StageContext,
    *,
    iteration: int,
    draft: ReportBody,
    suspect_claims: list[str] | None = None,
    edited_report: bool = False,
) -> AuditOutcome:
    """One audit pass: `ask_auditor`'s findings with the engine's checks applied. The key
    judgments of an `edited_report` keep only the edited sentences' claims, so the source overlap
    check (CRL-277) is not made on it but on the whole edited report, after the merge
    (`pipeline._execute_edited`)."""
    out = await ask_auditor(ctx, draft, suspect_claims=suspect_claims, edited_report=edited_report)
    by_id = {f.rule_id: f for f in out.findings}
    findings = [
        Finding(
            **by_id[r.id].model_dump(),
            severity=r.severity.value,
            route_to=r.route_to.value,
            iteration=iteration,
        )
        for r in ctx.pack.rules
    ]
    findings = [
        f.model_copy(update={"evidence": NO_EVIDENCE})
        if f.verdict is Verdict.FAIL and not f.evidence.strip()
        else f
        for f in findings
    ]
    findings = apply_initial_coverage(findings, ctx.initial_coverage)
    unsupported = verifier_problems(ctx.verifications)
    return AuditOutcome(
        apply_engine_checks(
            draft,
            findings,
            ctx.pack,
            ctx.quote_check(),
            unsupported,
            ctx.figure_problems(draft),
            None if edited_report else ctx.overlap_problems(draft),
            None if edited_report else ctx.processing_sources(),
        ),
        out.summary,
    )


def open_findings(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.verdict is Verdict.FAIL and f.severity in LOOPING]


def decide_next(findings: list[Finding], iteration: int, max_iterations: int) -> Next:
    """Spec §6.2 and §7.3: blocking and major failures loop while budget remains; the writer
    is re-run if any failure is routed to it, else only the conveyor."""
    open_ = open_findings(findings)
    if not open_ or iteration >= max_iterations:
        return "rendering"
    if any(f.route_to == "writer" for f in open_):
        return "drafting"
    return "conveying"
