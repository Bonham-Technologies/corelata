"""Every built-in writer and auditor version before CRL-206 renders, byte for byte, what it
rendered before CRL-206 (a trace names the version it ran with, so the old text stays the
record). The digests were taken on main before the cache-friendly versions were added."""

import hashlib
import itertools

import pytest

from tests.prompts.test_library import _render_version

_BASE = {"tone": "", "section_order": ["title"], "extra_guidance": ""}
# every switch a writer version reads, each on its own, then together
_WRITER_OPTIONS: list[dict[str, object]] = [
    {},
    {"tone": "x", "extra_guidance": "g"},
    {"evidence_quotes": "optional"},
    {"evidence_quotes": "required"},
    {"evidence_quotes": "off", "prior_reports": True},
    {"section_order": ["title", "sources", "source_summary"], "source_details": True},
    {"source_summary": True},
    {"assumptions": True, "indicators": True},
    {"assumptions": True},
    {"indicators": True},
    {"section_order": ["title", "alternatives", "hypotheses_matrix"], "hypotheses_matrix": True},
    {
        "tone": "x",
        "extra_guidance": "g",
        "evidence_quotes": "required",
        "prior_reports": True,
        "source_details": True,
        "source_summary": True,
        "assumptions": True,
        "indicators": True,
        "hypotheses_matrix": True,
    },
]
_AUDITOR_OPTIONS: list[dict[str, object]] = [
    {},
    {"evidence_quotes": "optional"},
    {"evidence_quotes": "required"},
    {"evidence_quotes": "off", "prior_reports": True},
    {"evidence_quotes": "required", "checked_report": True},
    {"evidence_quotes": "required", "checked_report": True, "edited_report": True},
    {"prior_reports": True, "edited_report": True},
]
OLD_VERSIONS = {"writer": 9, "auditor": 6}


def _variables(prompt_id: str) -> list[dict[str, object]]:
    if prompt_id == "auditor":
        return _AUDITOR_OPTIONS
    return [
        _BASE | options | {"iteration": iteration} | reviewer
        for options, iteration, reviewer in itertools.product(
            _WRITER_OPTIONS,
            (0, 1, 2),
            ({}, {"reviewer_findings": False}, {"reviewer_findings": True}),
        )
    ]


def _renders(prompt_id: str, version: int) -> str:
    """Every render of one version over the variables above, in order, NUL-separated."""
    return "\0".join(_render_version(prompt_id, version, **v) for v in _variables(prompt_id))


DIGESTS = {
    ("writer", 1): "50717205dba5569871b99ebfab570290b9cafa0e871d0757fd8cdd252d32719b",
    ("writer", 2): "6246a4e1a69be37de7b2db41b0965d8e6a3c011e5fbad844d21615a2f170b285",
    ("writer", 3): "13e6d882a88ecbd425d33d4071e12a8ce287fe0389138a14b0f631aba6ab5d8f",
    ("writer", 4): "b93db5dfee0c176135d7c053b162f15cd83afd192498691d898dba6616fc0aca",
    ("writer", 5): "946ecc00c0dd2d70de25d8837b86487b8e7a0914ac642c0c694e8e510b4129ba",
    ("writer", 6): "19c3fa5701bff467018a86858261704d33e87e8b53644a38ec7e7990d2955d46",
    ("writer", 7): "7ee6205d1ac125d790a3dfa0b9acbd014d65d7f79001fcc99278f36d84781f12",
    ("writer", 8): "f779ee399136daabaf4680ed508dfbf2c0d47e797a5a0a54c1a2f095ec3b1210",
    ("writer", 9): "3bb8a81b1e6213a990fc102bc99303ee3979899474839e1748230eb55c4e7c79",
    ("auditor", 1): "81ffab242d7ed62322925d219ef8c711ce1a75a957b15610b83288c63413550d",
    ("auditor", 2): "800428d2627aca064b4910dff996c338b863581819d81dbe5f8dfd7e76d566d4",
    ("auditor", 3): "d64d40a419824c613d7a241c076a671cc912a68d5f26f4d2abcc770a9cc5db29",
    ("auditor", 4): "da60fb08102ff67c89a7338a07837c10918a5b284c66cd590f4d205ff12f3949",
    ("auditor", 5): "7781b715a14aa4c99fa0bf912bfa555a5d90e0cda245531dcf596896f9cffc54",
    ("auditor", 6): "d6dd1dbe61566419f5cfd5cdebe8576a15dd628bc38c1a38123d6f891e3ec2d5",
}


@pytest.mark.parametrize(("prompt_id", "version"), sorted(DIGESTS))
def test_older_versions_render_as_before(prompt_id, version):
    text = _renders(prompt_id, version)
    assert hashlib.sha256(text.encode()).hexdigest() == DIGESTS[prompt_id, version]
