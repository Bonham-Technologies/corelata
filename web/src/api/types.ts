import type { components } from "./schema";

type S = components["schemas"];

export type SystemInfo = S["SystemInfo"];
export type DoctorReport = S["DoctorReport"];
export type DoctorCheck = S["DoctorCheck"];
/** `change_check` (CRL-317) as the server sends it: left out when false. */
export type ProjectView = Omit<S["ProjectView"], "change_check"> & { change_check?: boolean };
export type LatestRun = S["LatestRun"];
/** `stated` (CRL-138) as the server sends it: absent, or only the fields stated. */
export type SourceView = Omit<S["SourceView"], "stated"> & { stated?: SourceStatement };
export type SourceKind = S["SourceKind"];
export type RunProgress = S["RunProgress"];
export type RunSummary = S["RunSummary"];
export type RunPage = S["RunPage"];
export type RunState = S["RunState"];
export type ReportStatus = S["ReportStatus"];
export type StageResult = S["StageResult"];
export type Usage = S["Usage"];
export type CreateRun = S["CreateRun"];
export type ReviewAction = S["ReviewAction"];
export type ReviewResult = S["ReviewResult"];
export type ReviewState = S["ReviewState"];
export type ReviewDecision = S["ReviewDecision"];
export type ReviewMarks = S["ReviewMarks"];
export type ReviewMark = S["ReviewMark"];
export type ClaimMark = S["ClaimMark"];
/** `kind` as the server sends it: left out for `statements` (CRL-317). */
export type DiscoveryView = Omit<S["DiscoveryView"], "kind"> & { kind?: S["DiscoveryKind"] };
export type ChangeCheck = S["ChangeCheckResult"]; // CRL-317
export type ChangeEffect = S["ChangeEffect"];
export type CheckedReport = S["CheckedReport"];
export type JudgmentChange = S["JudgmentChangeFound"];
export type DiscoveryState = S["DiscoveryState"];
export type CandidateStatement = S["CandidateStatement"];
export type PackSummary = S["PackSummary"];
export type ProfileSummary = S["ProfileSummary"];
export type ResolvedPack = S["ResolvedPack"];
export type Rule = S["Rule"];
export type RunTrace = S["RunTrace"];
export type TraceSummary = S["TraceSummary"];
export type StageLine = S["StageLine"];
export type SourceSummary = S["SourceSummary"];
export type IterationFindings = S["IterationFindings"];
export type DraftStep = S["DraftStep"];
export type PriorReport = S["PriorReport"];
export type ReusedSummary = S["ReusedSummary"];
export type DraftChanges = S["DraftChanges"];
export type CallSummary = S["CallSummary"];
export type Finding = S["Finding"];
export type Verdict = S["Verdict"];
export type Severity = S["Severity"];
export type ClaimProvenance = S["ClaimProvenance"];
export type EvidenceUnit = S["EvidenceUnit"];
export type Claim = S["Claim"];
export type Quote = S["Quote"];
export type ClaimKind = S["ClaimKind"];
export type GateVerdict = S["GateVerdict"];
export type ErrorBody = S["ErrorBody"];
export type LikelihoodProbe = S["LikelihoodProbe"]; // CRL-146
export type Challenge = S["Challenge"]; // CRL-280
export type RankingSummary = S["RankingSummary"]; // CRL-171

export type ReportFormat = "json" | "md" | "html" | "docx" | "pdf";
export type ExportName =
  | "trace.json"
  | "gate.json"
  | "report.json"
  | "report.md"
  | "report.html"
  | "report.docx"
  | "report.pdf"
  | "findings.csv";

/** A source's entry in the delivered report (the engine's `SourceEntry`). */
export type ReportSourceEntry = {
  source_id: string;
  descriptor: string;
  reliability_note: string;
  date_of_information?: string;
  origin?: string;
  access?: string;
};

/** What the analyst states about a source (CRL-138). The server leaves out a field that is not
 * stated, which the generated type, read from the model's defaults, does not say. */
export type SourceStatement = Partial<S["SourceStatement"]>;

/** How the engine set a report's handling marking from its sources' (CRL-169, the engine's
 * `MarkingBasis`): the marking, the source whose stated marking decided it, the rule, the stated
 * marking of each source of the run and the marking of each earlier report the writer read. When
 * no source carries the marking, `source_id` is null and `prior_report_id` names the earlier
 * report that decided it. On a return's rerun the returned report's id and marking are counted
 * too; when neither a source nor an earlier report carries the marking, that report decided it. */
export type MarkingBasis = {
  marking: string;
  source_id: string | null;
  rule: string;
  sources: Record<string, string>;
  prior_reports?: Record<string, string>;
  prior_report_id?: string;
  returned_report_id?: string;
  returned_report_marking?: string;
};

/** Who wrote a sentence of a report the analyst edited after delivery (CRL-168; the engine's
 * `SentenceOrigin`, in `schema/report.schema.json`). */
export type SentenceOrigin = "model" | "analyst_edited" | "analyst_added";

/** How a report the analyst edited after delivery differs from the delivered one (CRL-168; the
 * engine's `ReportEdits`). */
export type ReportEdits = {
  unchanged: number;
  edited: number;
  added: number;
  removed: number;
  sentences: {
    text: string;
    origin: SentenceOrigin;
    claim_id?: string | null;
    parent_claim_id?: string | null;
  }[];
  removed_claims?: { claim_id: string; text: string; key_judgment: boolean }[];
};

/** How the claims bear on one hypothesis (CRL-149, the engine's `HypothesisEvidence`): the ids
 * of the claims consistent with it and of those inconsistent with it. */
export type HypothesisEvidence = { consistent: string[]; inconsistent: string[] };

/** An alternative hypothesis as the delivered report has it (the engine's `Alternative`). Its
 * column of the hypotheses matrix (CRL-149) is absent when empty: a pack without the
 * `hypotheses_matrix` section, and every report before it. */
export type ReportAlternative = {
  hypothesis: string;
  assessment: string;
  claim_ids?: string[];
  consistent?: string[];
  inconsistent?: string[];
  no_discriminating_evidence?: boolean;
};

/** The delivered report as `report.json` serves it (the engine's `Report`; not in the OpenAPI
 * document because the route returns bytes). Only the fields the review screen reads. */
export type ReportJson = {
  title: string;
  claims: Claim[];
  /** Each source's entry; the details are absent when blank (CRL-96). */
  sources?: ReportSourceEntry[];
  key_judgments?: { text: string; confidence: string; claim_ids: string[] }[];
  alternatives?: ReportAlternative[];
  /** The main judgment's column of the hypotheses matrix (CRL-149); absent without it. */
  main_judgment_evidence?: HypothesisEvidence;
  metadata: {
    run_id: string;
    pack_name: string;
    pack_hash: string;
    profile: string | null;
    iteration: number;
    status: ReportStatus;
    open_findings: string[];
    /** Stages the report was delivered without (R-M11-2); absent before M11. */
    degradations?: string[];
    /** How the engine set the handling marking (CRL-169); absent when the model chose it. */
    marking?: MarkingBasis;
    /** A check of a report the analyst edited after delivery (CRL-168); absent otherwise. */
    edits?: ReportEdits;
    /** The verifier's verdicts on the delivered claims (CRL-145); absent without a verifier. */
    verifications?: ClaimVerification[];
    /** Claims stating figures their cited evidence does not give (CRL-212); absent when none
     * does, and in every report from before the check. */
    figures?: FigureCheck[];
  };
};

/** CRL-212: one claim's figures and dates its cited evidence does not give, as the delivered
 * report's `metadata.figures` carries them (the engine's `FigureCheck`). `derived_values` are
 * those of `unmatched_values` the claim works out from its evidence; a `judgment` claim's are
 * all estimates, and an `assumption` claim's (CRL-221) its own premise. All of these fail no
 * rule. `unquoted_values` (CRL-326) are those a passage it cites gives outside the quoted words:
 * under `figure_check: fail` a fact claim's fail as a missing figure does. */
export type FigureCheck = {
  claim_id: string;
  unmatched_values: string[];
  derived_values?: string[];
  unquoted_values?: string[];
  judgment?: boolean;
  assumption?: boolean;
};

/** CRL-145: whether a claim's cited passages support it, as the verifier judged. */
export type SupportVerdict = "supported" | "partly" | "not_supported";

/** One verdict as the delivered report's `metadata.verifications` carries it (the engine's
 * `ClaimVerification`; report.json is not in the OpenAPI document). */
export type ClaimVerification = {
  claim_id: string;
  verdict: SupportVerdict;
  reason: string;
  cited_units: string[];
  iteration: number;
  prompt_id: string;
  prompt_version: number;
  model: string;
};
/** CRL-213: a source's passage coverage, and one page of its uncited passages. */
export type CoverageCounts = S["CoverageCounts"];
export type SourcePassages = S["SourcePassages"];
export type PassageView = S["PassageView"];
/** CRL-315: the passages around a cited one. */
export type PassageContext = S["PassageContext"];
export type ContextPassage = S["ContextPassage"];
