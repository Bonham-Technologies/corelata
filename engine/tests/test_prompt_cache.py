"""CRL-206: a revision's requests share their first bytes with the first draft's, so a server
that caches prompt prefixes (vLLM prefix caching, llama.cpp `cache_prompt`) reuses the stable
content (the prompt's rules, the pack's rules and lexicon, the sources) instead of reading it
again. Every per-iteration value comes after that content. CRL-247 gives the conveyor the same
order, and moves the schema a `json_object` or `none` server is shown to after the input, so the
auditor's by-rule schema, which names the draft's claims and units, no longer splits its passes
inside the system prompt."""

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
PER_ITERATION = {
    "writer": ["prior_draft", "findings", "iteration"],
    "auditor": ["draft"],
    "conveyor": ["draft", "findings", "iteration"],
}
STABLE = {
    "writer": ["template", "rules", "lexicon", "digests", "units", "sources"],
    "auditor": ["rules", "lexicon", "value_statement"],
    "conveyor": ["template", "rules", "tone"],
}
MODES = ["json_schema", "json_object", "none"]
SPELLED = "Respond with one JSON object that matches this JSON Schema:"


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


@pytest.mark.parametrize("mode", MODES)
async def test_a_revision_shares_the_first_drafts_stable_prefix(
    run, fake_backend, make_config, mode
):
    first, revision = await _requests(run, fake_backend, make_config, mode, "writer")
    _assert_stable_prefix(first, revision, "writer", mode)


@pytest.mark.parametrize("mode", MODES)
async def test_a_second_audit_pass_shares_the_first_ones_stable_prefix(
    run, fake_backend, make_config, mode
):
    """With `json_schema` the schema travels in `response_format`, after the messages. The
    by-rule schema names the draft's claims and cited units, so with `json_object` or `none`,
    which spell it out, it follows the input: before CRL-247 it ended the system prompt, and two
    passes differed there."""
    first, second = await _requests(run, fake_backend, make_config, mode, "auditor")
    _assert_stable_prefix(first, second, "auditor", mode)


@pytest.mark.parametrize("mode", MODES)
async def test_a_second_conveyor_pass_shares_the_first_ones_stable_prefix(
    run, fake_backend, make_config, mode
):
    """CRL-247: the conveyor's payload puts the template, the rules and the tone before the
    draft, and its prompt is the same on every pass."""
    first, second = await _requests(run, fake_backend, make_config, mode, "conveyor")
    _assert_stable_prefix(first, second, "conveyor", mode)


def _assert_stable_prefix(first, later, role: str, mode: str) -> None:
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
        # no audit finding need be routed to the conveyor, on either pass
        assert payload[k] != later_payload[k] or (role, k) == ("conveyor", "findings")
        assert b.index(f'\\"{k}\\": ') >= n
    # a schema the server does not enforce is spelled out after the input, never in the prompt
    assert (SPELLED in a) is (mode != "json_schema")
    if mode != "json_schema":
        assert SPELLED not in first.messages[0].content
        assert a.index(SPELLED) > max(a.index(f'\\"{k}\\": ') for k in PER_ITERATION[role])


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


_CONVEYOR_CASES = [v for pid, v in _CHECKS if pid == "conveyor"]


@pytest.mark.parametrize("variables", _CONVEYOR_CASES)
def test_the_conveyor_prompt_is_the_same_on_every_pass(variables):
    """CRL-247: the latest conveyor prompt reads the same with findings and without them, so a
    pass that has audit findings to resolve shares its prompt with one that has none."""
    lib = PromptLibrary()
    texts = {
        lib.render("conveyor", **(variables | {"findings": findings})).text
        for findings in ([], [{"rule_id": "icd203.tc.4"}])
    }
    assert len(texts) == 1
    assert "INPUT_JSON.findings" in texts.pop()
