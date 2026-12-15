import json

import pytest

from corelata.config import StructuredOutput
from corelata.llm.payload import render_input
from corelata.llm.types import ChatMessage, ChatRequest, TransientBackendError
from corelata.testing.fake_backend import FakeBackend
from corelata.testing.synthetic import synthetic_prompt_tokens, synthetic_response

PING = {"task": "ping"}


def _req(payload: dict) -> ChatRequest:
    return ChatRequest(
        model="fake-model",
        messages=[
            ChatMessage(role="system", content="s"),
            ChatMessage(role="user", content=render_input(payload)),
        ],
        schema_name="X",
        json_schema={},
        structured_output=StructuredOutput.JSON_SCHEMA,
    )


async def test_answers_synthetically_and_records_requests():
    backend = FakeBackend()
    resp = await backend.chat(_req(PING))
    assert json.loads(resp.content) == {"ok": True}
    assert len(backend.requests) == 1
    assert await backend.list_models() == ["fake-model"]


async def test_scripted_items_are_consumed_in_order_per_task():
    backend = FakeBackend()
    backend.script("ping", "not json", TransientBackendError("busy"))
    assert (await backend.chat(_req(PING))).content == "not json"
    with pytest.raises(TransientBackendError):
        await backend.chat(_req(PING))
    # script exhausted -> synthetic again
    assert json.loads((await backend.chat(_req(PING))).content) == {"ok": True}


async def test_aclose_marks_closed():
    backend = FakeBackend()
    await backend.aclose()
    assert backend.closed is True


def test_synthetic_unknown_task():
    with pytest.raises(ValueError, match="unknown task 'nope'"):
        synthetic_response({"task": "nope"})


async def test_the_fake_backend_can_cut_the_window_probe_and_report_windows():
    """CRL-211: the fake server's window handling, in process."""
    payload = {
        "task": "window",
        "start": "S-1",
        "filler_a": "the " * 50,
        "middle": "M-2",
        "filler_b": "of " * 50,
        "end": "E-3",
    }
    backend = FakeBackend(truncate_at=40, reported_windows={"fake-model": 4096})
    assert backend.reported_windows == {"fake-model": 4096}
    reply = await backend.chat(_req(payload))
    assert json.loads(reply.content) == {"start": "", "middle": "", "end": "E-3"}
    assert reply.tokens_in == 40
    whole = await FakeBackend().chat(_req(payload))
    assert json.loads(whole.content) == {"start": "S-1", "middle": "M-2", "end": "E-3"}
    assert whole.tokens_in > 100 and FakeBackend().reported_windows == {}


def _count(request: ChatRequest) -> int:
    return synthetic_prompt_tokens([m.content for m in request.messages])


def test_synthetic_prompt_tokens_count_utf8_bytes_four_to_a_token():
    """CRL-239: about 4 bytes a token, as English text tokenizes; the same bytes a run sizes."""
    assert synthetic_prompt_tokens([]) == 0
    assert synthetic_prompt_tokens(["abcd", "e"]) == 2  # 5 bytes, rounded up
    assert synthetic_prompt_tokens(["Варна"]) == 3  # 10 bytes, not 5 characters


async def test_the_fake_backend_counts_prompts_realistically():
    """CRL-239: synthetic and scripted replies both report the prompt's realistic count."""
    backend = FakeBackend()
    backend.script("ping", "not json")
    request = _req({"task": "ping", "filler": "word " * 400})
    scripted = await backend.chat(request)
    synthetic = await backend.chat(request)
    assert scripted.tokens_in == synthetic.tokens_in == _count(request) > 500


async def test_the_fake_backend_can_cap_prompts_silently():
    """CRL-239: `cap_prompt_tokens` reports every count at most the cap, as a server that cuts
    a longer prompt without an error does; the window probe keeps its own count."""
    backend = FakeBackend(cap_prompt_tokens=100)
    big, small = _req({"task": "ping", "filler": "word " * 400}), _req(PING)
    backend.script("ping", "not json")
    assert (await backend.chat(big)).tokens_in == 100
    assert (await backend.chat(big)).tokens_in == 100
    assert (await backend.chat(small)).tokens_in == _count(small) < 100
    window = {"task": "window", "start": "S", "filler_a": "the " * 300, "middle": "M"}
    window |= {"filler_b": "", "end": "E"}
    assert (await backend.chat(_req(window))).tokens_in > 300  # words, uncapped
