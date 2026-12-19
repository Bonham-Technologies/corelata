"""Every built-in writer, auditor and gate version before the latest (CRL-277's) and every
conveyor version before CRL-247's renders, byte for byte, what it rendered before (a trace names
the version it ran with, so the old text stays the record). Each digest was taken on main before
the version after it was added."""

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
_CONVEYOR_BASE = {"tone": "", "heading_style": "plain"}
# every switch a conveyor version reads, each on its own, then together
_CONVEYOR_OPTIONS: list[dict[str, object]] = [
    {},
    {"tone": "x", "heading_style": "sentence case"},
    {"evidence_quotes": "optional"},
    {"evidence_quotes": "off"},
    {"source_details": True},
    {"source_summary": True},
    {"assumptions": True, "indicators": True},
    {"assumptions": True},
    {"indicators": True},
    {"hypotheses_matrix": True},
    {
        "tone": "x",
        "evidence_quotes": "required",
        "source_details": True,
        "source_summary": True,
        "assumptions": True,
        "indicators": True,
        "hypotheses_matrix": True,
    },
]
_GATE_OPTIONS: list[dict[str, object]] = [
    {"mode": "verify", "tone": ""},
    {"mode": "verify", "tone": "x"},
    {"mode": "discover", "tone": "x"},
]
OLD_VERSIONS = {"writer": 11, "auditor": 7, "conveyor": 5, "gate": 2}


def _variables(prompt_id: str) -> list[dict[str, object]]:
    if prompt_id == "auditor":
        return _AUDITOR_OPTIONS
    if prompt_id == "gate":
        return _GATE_OPTIONS
    if prompt_id == "conveyor":
        return [
            _CONVEYOR_BASE | options | {"findings": findings}
            for options, findings in itertools.product(_CONVEYOR_OPTIONS, ([], [{"rule_id": "r"}]))
        ]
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
    ("writer", 10): "ff91a02e6ca26373bb7f684b5c5bddeb15e006872076e85e723e25646ba97af1",
    ("writer", 11): "a6f1fb1cab11358a9b5e5363b2ced920a5130315d517ffab2bf0050f926a3376",
    ("auditor", 1): "81ffab242d7ed62322925d219ef8c711ce1a75a957b15610b83288c63413550d",
    ("auditor", 2): "800428d2627aca064b4910dff996c338b863581819d81dbe5f8dfd7e76d566d4",
    ("auditor", 3): "d64d40a419824c613d7a241c076a671cc912a68d5f26f4d2abcc770a9cc5db29",
    ("auditor", 4): "da60fb08102ff67c89a7338a07837c10918a5b284c66cd590f4d205ff12f3949",
    ("auditor", 5): "7781b715a14aa4c99fa0bf912bfa555a5d90e0cda245531dcf596896f9cffc54",
    ("auditor", 6): "d6dd1dbe61566419f5cfd5cdebe8576a15dd628bc38c1a38123d6f891e3ec2d5",
    ("auditor", 7): "091c31eba0c042cf6dc1383e5f246bf5ebe904cdc21065a97b383d5945c25d6f",
    ("conveyor", 1): "43fedeef4e57e3341a24da1383961f6e8f6cfeb697fd133fb72a3305d0b7580d",
    ("conveyor", 2): "7f5d66d78f8dad7ae57c517eb7c21a1d4383e45286ff9997f1de48f60ea3d13b",
    ("conveyor", 3): "71c420fb546c42a1b58e3547e03a76ddee805785ea0cee4f6d9a1b56f7ca92b0",
    ("conveyor", 4): "f5c5e6cd157e4bc0a1d20024aedc52c9bdf132af6210657c6b59175a083faa3b",
    ("conveyor", 5): "8097ed44f0299b6412c02c6ea4b6b8e3253cd6d551c4aac45353d5fb2d783adc",
    ("gate", 1): "f3ae7df9f0d864aa25c5357bd4ae5e22e98531c12e1da3770001330c17916194",
    ("gate", 2): "b8c9c236546d4972d3d7960d362df8a26aabac9ef3b524f86719d5cf61d74ef3",
}


@pytest.mark.parametrize(("prompt_id", "version"), sorted(DIGESTS))
def test_older_versions_render_as_before(prompt_id, version):
    text = _renders(prompt_id, version)
    assert hashlib.sha256(text.encode()).hexdigest() == DIGESTS[prompt_id, version]


def test_every_older_version_is_pinned():
    assert set(DIGESTS) == {
        (prompt_id, version)
        for prompt_id, latest in OLD_VERSIONS.items()
        for version in range(1, latest + 1)
    }
