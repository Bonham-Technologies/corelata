"""Fail fast on unusable prompts: test-render every prompt a run uses, before any model call."""

from jinja2 import TemplateError

from corelata.config import ConfigError, CorelataConfig
from corelata.prompts.library import PromptLibrary, PromptNotFoundError

_CHECKS: list[tuple[str, dict[str, object]]] = [
    ("gate", {"mode": "verify", "tone": ""}),
    ("gate", {"mode": "discover", "tone": "x"}),
    ("gate", {"mode": "verify", "tone": "", "source_overlap": True}),  # CRL-277
    ("discover", {"audience_hint": "", "tone": ""}),
    ("changes", {"tone": ""}),  # CRL-317
    ("changes", {"tone": "x"}),
    ("digest", {}),
    ("writer", {"tone": "", "section_order": ["title"], "iteration": 0, "extra_guidance": ""}),
    ("writer", {"tone": "x", "section_order": ["title"], "iteration": 1, "extra_guidance": "g"}),
    (
        "writer",
        {
            "tone": "",
            "section_order": ["title"],
            "iteration": 0,
            "extra_guidance": "",
            "evidence_quotes": "required",
        },
    ),
    (
        "writer",
        {
            "tone": "",
            "section_order": ["title"],
            "iteration": 0,
            "extra_guidance": "",
            "evidence_quotes": "off",
            "prior_reports": True,
        },
    ),
    (
        "writer",
        {
            "tone": "",
            "section_order": ["title", "sources", "source_summary"],
            "iteration": 0,
            "extra_guidance": "",
            "source_details": True,
            "source_summary": True,
        },
    ),
    (  # CRL-147
        "writer",
        {
            "tone": "",
            "section_order": ["title", "assumptions", "indicators"],
            "iteration": 0,
            "extra_guidance": "",
            "assumptions": True,
            "indicators": True,
        },
    ),
    (  # CRL-149
        "writer",
        {
            "tone": "",
            "section_order": ["title", "alternatives", "hypotheses_matrix"],
            "iteration": 0,
            "extra_guidance": "",
            "hypotheses_matrix": True,
        },
    ),
    (  # CRL-277
        "writer",
        {
            "tone": "",
            "section_order": ["title", "sources", "source_summary"],
            "iteration": 0,
            "extra_guidance": "",
            "source_summary": True,
            "source_overlap": True,
        },
    ),
    ("conveyor", {"tone": "", "heading_style": "plain", "findings": []}),
    (
        "conveyor",
        {
            "tone": "",
            "heading_style": "plain",
            "findings": [],
            "source_details": True,
            "source_summary": True,
        },
    ),
    (
        "conveyor",
        {"tone": "", "heading_style": "plain", "findings": [], "evidence_quotes": "optional"},
    ),
    (  # CRL-147
        "conveyor",
        {
            "tone": "",
            "heading_style": "plain",
            "findings": [],
            "assumptions": True,
            "indicators": True,
        },
    ),
    (  # CRL-149
        "conveyor",
        {"tone": "", "heading_style": "plain", "findings": [], "hypotheses_matrix": True},
    ),
    ("auditor", {}),
    ("auditor", {"evidence_quotes": "required"}),
    ("auditor", {"evidence_quotes": "off", "prior_reports": True}),
    ("auditor", {"evidence_quotes": "required", "source_overlap": True}),  # CRL-277
    ("auditor", {"evidence_quotes": "required", "checked_report": True}),
    (
        "auditor",
        {"evidence_quotes": "required", "checked_report": True, "edited_report": True},
    ),
    ("profiler", {}),
    ("structurer", {"section_order": ["title"], "evidence_quotes": "off"}),
    ("structurer", {"section_order": ["title"], "evidence_quotes": "required"}),
    ("structurer", {"section_order": ["title"], "evidence_quotes": "optional"}),
    ("verifier", {}),
    ("verifier", {"evidence_quotes": "required"}),
    ("likelihood_probe", {}),  # CRL-146
    ("challenger", {}),  # CRL-280
]


def run_prompt_ids(*, verifier: bool = False, challenger: bool = False) -> list[str]:
    """The prompts a report run uses, as its trace's `prompt_versions` lists them; `verifier`
    (CRL-145, `roles.verifier` set) adds the verifier's and `challenger` (CRL-280) the
    challenger's, so a run without them lists what it did."""
    return (
        ["gate", "discover", "digest", "writer", "conveyor", "auditor"]
        + (["verifier"] if verifier else [])
        + (["challenger"] if challenger else [])
    )


def probe_prompt_ids(samples: int) -> list[str]:
    """The likelihood probe's prompt (CRL-146), which a report run lists only with the probe on,
    so a run without it records the prompt versions it recorded before."""
    return ["likelihood_probe"] if samples else []


def check_prompt_ids() -> list[str]:
    """The prompts a check run uses (CRL-94), as its trace's `prompt_versions` lists them."""
    return ["digest", "structurer", "auditor"]


def validate_prompts(cfg: CorelataConfig, prompts: PromptLibrary) -> None:
    for prompt_id, variables in _CHECKS:
        try:
            prompts.render(prompt_id, **variables)
        except (PromptNotFoundError, TemplateError, OSError, UnicodeDecodeError) as e:
            raise ConfigError(f"prompt '{prompt_id}' is unusable: {e}") from e
