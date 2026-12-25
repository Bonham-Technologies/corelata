import asyncio
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from corelata.config import StructuredOutput
from corelata.llm.openai_compat import OpenAICompatBackend
from corelata.llm.payload import render_input
from corelata.llm.types import (
    ChatMessage,
    ChatRequest,
    ContextOverflowError,
    OutputTruncatedError,
    PermanentBackendError,
    TransientBackendError,
)
from corelata.testing.fake_openai import FakeOpenAIServer
from corelata.testing.synthetic import synthetic_prompt_tokens

PING = {"task": "ping"}


def _req(content: str) -> ChatRequest:
    return ChatRequest(
        model="fake-model",
        messages=[ChatMessage(role="user", content=content)],
        schema_name="X",
        json_schema={},
        structured_output=StructuredOutput.JSON_SCHEMA,
    )


async def test_chat_and_models_over_http():
    with FakeOpenAIServer(models=("m1", "m2")) as server:
        backend = OpenAICompatBackend("fake", server.base_url)
        resp = await backend.chat(_req(render_input(PING)))
        assert json.loads(resp.content) == {"ok": True}
        assert await backend.list_models() == ["m1", "m2"]
        assert server.requests[0]["model"] == "fake-model"
        await backend.aclose()


async def test_bad_requests_get_400_and_unknown_paths_404():
    with FakeOpenAIServer() as server:
        backend = OpenAICompatBackend("fake", server.base_url)
        with pytest.raises(PermanentBackendError, match="HTTP 400"):
            await backend.chat(_req("no marker here"))
        await backend.aclose()
        async with httpx.AsyncClient() as client:
            assert (await client.get(server.base_url + "/nope")).status_code == 404
            assert (await client.post(server.base_url + "/nope", json={})).status_code == 404


def test_start_stop_idempotent():
    server = FakeOpenAIServer().start()
    assert server.base_url.startswith("http://127.0.0.1:")
    server.stop()
    server.stop()


async def test_context_window_ping_probe_and_length_finish():
    with FakeOpenAIServer(context_window=100) as server:
        backend = OpenAICompatBackend("fake", server.base_url)
        ping = await backend.chat(_req(render_input(PING)))
        assert json.loads(ping.content) == {"ok": True}
        with pytest.raises(ContextOverflowError, match="maximum context length"):
            await backend.chat(_req(render_input({"task": "probe", "filler": "a " * 200})))
        one = _req(render_input(PING)).model_copy(update={"max_tokens": 1})
        with pytest.raises(OutputTruncatedError):
            await backend.chat(one)
        await backend.aclose()


def _window(words: int) -> str:
    return render_input(
        {
            "task": "window",
            "start": "START-A1",
            "filler_a": "the " * words,
            "middle": "MIDDLE-B2",
            "filler_b": "of " * words,
            "end": "END-C3",
        }
    )


async def test_the_fake_server_can_cut_the_window_probe_silently_and_report_a_window():
    """CRL-211: `truncate_at` keeps the prompt's last words, as Ollama does past its window, and
    counts what it kept; `reported_window` is listed as vLLM lists `max_model_len`."""
    with FakeOpenAIServer(truncate_at=50, reported_window=4096) as server:
        async with httpx.AsyncClient() as client:
            models = (await client.get(server.base_url + "/models")).json()["data"]
        assert models == [{"id": "fake-model", "object": "model", "max_model_len": 4096}]
        backend = OpenAICompatBackend("fake", server.base_url)
        cut = await backend.chat(_req(_window(100)))
        assert json.loads(cut.content) == {"start": "", "middle": "", "end": "END-C3"}
        assert cut.tokens_in == 50
        whole = await backend.chat(_req(_window(10)))
        assert json.loads(whole.content) == {
            "start": "START-A1",
            "middle": "MIDDLE-B2",
            "end": "END-C3",
        }
        assert whole.tokens_in == len(_window(10).split())  # the fake counts words
        ping = await backend.chat(_req(render_input(PING)))  # other tasks: as before
        assert json.loads(ping.content) == {"ok": True}
        assert ping.tokens_in == synthetic_prompt_tokens([render_input(PING)])
        await backend.aclose()


async def test_the_window_probe_needs_no_repair_turn_on_the_fake():
    with FakeOpenAIServer(needs_repair=True) as server:
        backend = OpenAICompatBackend("fake", server.base_url)
        reply = await backend.chat(_req(_window(5)))
        assert json.loads(reply.content)["start"] == "START-A1"
        await backend.aclose()


def _post(url: str) -> None:
    httpx.post(
        f"{url}/chat/completions",
        json={
            "model": "fake-model",
            "messages": [{"role": "user", "content": render_input(PING)}],
        },
        timeout=10,
    ).raise_for_status()


def test_max_in_flight_counts_concurrent_requests():
    with FakeOpenAIServer(delay_s=0.3) as server:
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda _: _post(server.base_url), range(3)))
        assert server.max_in_flight == 3


def test_max_in_flight_is_one_for_sequential_requests():
    with FakeOpenAIServer(delay_s=0.01) as server:
        for _ in range(3):
            _post(server.base_url)
        assert server.max_in_flight == 1


def test_the_fake_openai_server_can_forget_requests():
    server = FakeOpenAIServer(keep_requests=False).start()
    try:
        body = {
            "model": "fake-model",
            "messages": [{"role": "user", "content": render_input(PING)}],
        }
        with httpx.Client() as client:
            assert client.post(f"{server.base_url}/chat/completions", json=body).status_code == 200
        assert server.requests == []
    finally:
        server.stop()


async def test_the_fake_server_counts_prompts_realistically_and_can_cap_them():
    """CRL-239: `usage.prompt_tokens` is the prompt's realistic count, streamed or whole; with
    `cap_prompt_tokens` it is at most the cap (a server that cuts without an error), and the
    window probe keeps its own word count."""
    big = render_input({"task": "ping", "filler": "Варна " * 300})
    count = synthetic_prompt_tokens([big])
    with FakeOpenAIServer() as server:
        backend = OpenAICompatBackend("fake", server.base_url)
        assert (await backend.chat(_req(big))).tokens_in == count > 600
        await backend.aclose()
    with FakeOpenAIServer(cap_prompt_tokens=100) as server:
        assert server.cap_prompt_tokens == 100
        whole = OpenAICompatBackend("fake", server.base_url)
        streamed = OpenAICompatBackend("fake", server.base_url, stream=True)
        assert (await whole.chat(_req(big))).tokens_in == 100
        assert (await streamed.chat(_req(big))).tokens_in == 100
        small = render_input(PING)
        assert (await whole.chat(_req(small))).tokens_in == synthetic_prompt_tokens([small])
        assert (await whole.chat(_req(_window(200)))).tokens_in == len(_window(200).split())
        await whole.aclose()
        await streamed.aclose()


async def test_a_rehearsed_outage_drops_connections_then_ends():
    """CRL-314: N requests answered, then down for a while, then up for good."""
    with FakeOpenAIServer(outage_s=0.3, outage_after=1) as server:
        backend = OpenAICompatBackend("fake", server.base_url)
        ping = _req(render_input(PING))
        await backend.chat(ping)
        for _ in range(2):
            with pytest.raises(TransientBackendError) as raised:
                await backend.chat(ping)
            assert raised.value.outage
        await asyncio.sleep(0.35)
        assert json.loads((await backend.chat(ping)).content) == {"ok": True}
        assert server.refused == 2 and len(server.requests) == 2
        await backend.aclose()


@pytest.mark.parametrize(("retry_after", "asked"), [("3", 3.0), (None, None)])
async def test_a_rehearsed_outage_can_answer_a_status(retry_after, asked):
    with FakeOpenAIServer(outage_s=60, outage_status=503, outage_retry_after=retry_after) as server:
        backend = OpenAICompatBackend("fake", server.base_url)
        with pytest.raises(TransientBackendError, match="HTTP 503.*loading") as raised:
            await backend.chat(_req(render_input(PING)))
        assert raised.value.retry_after_s == asked
        await backend.aclose()
