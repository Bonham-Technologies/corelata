"""CRL-206: a revision's requests share their first bytes with the first draft's, so a server
that caches prompt prefixes (vLLM prefix caching, llama.cpp `cache_prompt`) reuses the stable
content (the prompt's rules, the pack's rules and lexicon, the sources) instead of reading it
again. Every per-iteration value comes after that content."""

import json
import os

import pytest

from corelata.llm.openai_compat import _payload
from corelata.llm.payload import parse_input
from corelata.prompts.check import _CHECKS
from corelata.prompts.library import PromptLibrary
from corelata.testing.sources import text_source
from tests.stages.conftest import PORT

# what differs between the first draft and a revision, or between two audit passes, and what
# does not (every other key of the payload is the stage's and never changes within a run)
PER_ITERATION = {"writer": ["prior_draft", "findings", "iteration"], "auditor": ["draft"]}
STABLE = {
    "writer": ["template", "rules", "lexicon", "digests", "units", "sources"],
    "auditor": ["rules", "lexicon", "value_statement"],
}


def _sent(request) -> str:
    """The request body as the OpenAI-compatible client sends it (its messages first after the
    model, so the bytes a server tokenises appear in this order)."""
    return json.dumps(_payload(request), ensure_ascii=False)


def _common_prefix(a: str, b: str) -> int:
    return len(os.path.commonprefix([a, b]))


async def _requests(run, fake_backend, make_config, mode: str, role: str):
    cfg = make_config(
        models={
            "model-a": {"backend": "fake", "context_window": 32768, "structured_output": mode},
            "model-b": {"backend": "fake", "context_window": 32768, "structured_output": mode},
        }
    )
    rec = await run(
        text_source("src1", *PORT, "UNSOURCED detail on Varna."),
        cfg=cfg,
        extra_guidance="Lead with the financing.",
    )
    assert rec.iterations == 1  # a first draft, one revision
    found = [r for r in fake_backend.requests if parse_input(_messages(r))["task"] == role]
    assert len(found) == 2
    return found


def _messages(request) -> list[dict]:
    return [m.model_dump() for m in request.messages]


@pytest.mark.parametrize("mode", ["json_schema", "json_object", "none"])
async def test_a_revision_shares_the_first_drafts_stable_prefix(
    run, fake_backend, make_config, mode
):
    first, revision = await _requests(run, fake_backend, make_config, mode, "writer")
    _assert_stable_prefix(first, revision, "writer")


async def test_a_second_audit_pass_shares_the_first_ones_stable_prefix(
    run, fake_backend, make_config
):
    """With `json_schema` the schema travels in `response_format`, after the messages; the
    by-rule schema names the draft's claims and cited units, so with `json_object` or `none`,
    which spell it in the system prompt, the passes differ there (docs/crl-206-followups.md)."""
    first, second = await _requests(run, fake_backend, make_config, "json_schema", "auditor")
    _assert_stable_prefix(first, second, "auditor")


def _assert_stable_prefix(first, later, role: str) -> None:
    a, b = _sent(first), _sent(later)
    payload = parse_input(_messages(first))
    keys = list(payload)
    # in the payload, every stable key comes before every per-iteration one
    assert max(keys.index(k) for k in STABLE[role]) < min(
        keys.index(k) for k in PER_ITERATION[role]
    )
    # N: where the first per-iteration value starts in the bytes sent; everything before it is
    # the model, the system prompt and the stable content, and the two requests agree on it all
    n = min(a.index(f'\\"{k}\\": ') for k in PER_ITERATION[role])
    stable_end = max(a.index(f'\\"{k}\\": ') for k in STABLE[role])
    assert stable_end < n
    assert _common_prefix(a, b) >= n
    assert first.messages[0] == later.messages[0]  # the system prompt, byte for byte
    # and the per-iteration values appear only after it
    later_payload = parse_input(_messages(later))
    for k in PER_ITERATION[role]:
        assert payload[k] != later_payload[k]
        assert b.index(f'\\"{k}\\": ') >= n


_WRITER_CASES = [v for pid, v in _CHECKS if pid == "writer"]


@pytest.mark.parametrize("variables", _WRITER_CASES)
@pytest.mark.parametrize("reviewer_findings", [False, True])
def test_the_writer_prompt_is_the_same_at_every_iteration(variables, reviewer_findings):
    """The latest writer prompt names no iteration: whatever differs between a first draft and a
    revision reaches the writer in its payload, after the stable content."""
    lib = PromptLibrary()
    texts = {
        lib.render(
            "writer", **(variables | {"iteration": i, "reviewer_findings": reviewer_findings})
        ).text
        for i in (0, 1, 2)
    }
    assert len(texts) == 1
    assert "Iteration" not in texts.pop()
