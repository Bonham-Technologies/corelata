import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from corelata.config import StructuredOutput
from corelata.llm.openai_compat import OpenAICompatBackend, retry_after
from corelata.llm.types import (
    ChatMessage,
    ChatRequest,
    ContextOverflowError,
    OutputTruncatedError,
    PermanentBackendError,
    ScoreRequest,
    TransientBackendError,
)

_SCHEMA = {
    "type": "object",
    "properties": {"a": {"type": "integer"}, "b": {"type": "string", "default": "x"}},
    "required": ["a"],
}


def _req(mode: StructuredOutput = StructuredOutput.JSON_SCHEMA, max_tokens=None) -> ChatRequest:
    return ChatRequest(
        model="m1",
        messages=[ChatMessage(role="user", content="hi")],
        schema_name="Out",
        json_schema=_SCHEMA,
        structured_output=mode,
        max_tokens=max_tokens,
    )


def _ok(content="{}", finish="stop", usage=True) -> httpx.Response:
    body = {
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}]
    }
    if usage:
        body["usage"] = {"prompt_tokens": 5, "completion_tokens": 7}
    return httpx.Response(200, json=body)


def _backend(handler, **kw) -> OpenAICompatBackend:
    return OpenAICompatBackend("gpu-a", "http://x/v1", transport=httpx.MockTransport(handler), **kw)


async def test_chat_posts_openai_payload_with_json_schema():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return _ok('{"a": 1}')

    backend = _backend(handler, api_key="k")
    resp = await backend.chat(_req(max_tokens=64))
    assert seen["url"] == "http://x/v1/chat/completions"
    assert seen["auth"] == "Bearer k"
    assert seen["body"]["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "Out",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"a": {"type": "integer"}, "b": {"type": "string"}},
                "required": ["a", "b"],
                "additionalProperties": False,
            },
        },
    }
    sent = seen["body"]["response_format"]["json_schema"]["schema"]
    assert sent["required"] == ["a", "b"]
    assert "default" not in sent["properties"]["b"]
    assert seen["body"]["max_tokens"] == 64
    assert resp.content == '{"a": 1}'
    assert (resp.tokens_in, resp.tokens_out) == (5, 7)
    await backend.aclose()


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(StructuredOutput.JSON_OBJECT, {"type": "json_object"}), (StructuredOutput.NONE, None)],
)
async def test_chat_response_format_modes(mode, expected):
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return _ok(usage=False)

    resp = await _backend(handler).chat(_req(mode))
    assert seen["body"].get("response_format") == expected
    assert "max_tokens" not in seen["body"]
    assert resp.tokens_in is None


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_retryable_statuses_are_transient(status):
    backend = _backend(lambda r: httpx.Response(status, text="busy"))
    with pytest.raises(TransientBackendError, match=f"HTTP {status}"):
        await backend.chat(_req())


@pytest.mark.parametrize(
    "message",
    [
        "This model's maximum context length is 8192 tokens",
        # CRL-240: llama.cpp's wording, which a run now also takes for an overflow
        "the request exceeds the available context size, try increasing it",
    ],
)
async def test_context_overflow_is_detected(message):
    msg = {"error": {"message": message}}
    backend = _backend(lambda r: httpx.Response(400, json=msg))
    with pytest.raises(ContextOverflowError):
        await backend.chat(_req())


async def test_other_client_errors_are_permanent():
    backend = _backend(lambda r: httpx.Response(404, text="model not found"))
    with pytest.raises(PermanentBackendError, match="HTTP 404"):
        await backend.chat(_req())


async def test_timeout_and_connection_errors_are_transient():
    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    def refused(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(TransientBackendError, match="timeout"):
        await _backend(timeout).chat(_req())
    with pytest.raises(TransientBackendError, match="ConnectError"):
        await _backend(refused).chat(_req())


async def test_an_unreachable_server_is_named_in_the_error():
    """What a run's error says when the model server is down (CRL-1 D2)."""

    def unresolved(request):
        raise httpx.ConnectError("[Errno -3] Temporary failure in name resolution", request=request)

    backend = OpenAICompatBackend(
        "demo",
        "http://user:secret@fake-openai:8000/v1/",
        transport=httpx.MockTransport(unresolved),
    )
    with pytest.raises(TransientBackendError) as raised:
        await backend.chat(_req())
    assert str(raised.value) == (
        "demo: model server unreachable (http://fake-openai:8000/v1): "
        "ConnectError: [Errno -3] Temporary failure in name resolution"
    )
    with pytest.raises(TransientBackendError, match=r"^demo: model server unreachable \("):
        await backend.list_models()  # every request through the backend names it

    def reset(request):  # another transport error keeps its plain message
        raise httpx.ReadError("connection reset", request=request)

    with pytest.raises(TransientBackendError) as raised:
        await _backend(reset).chat(_req())
    assert str(raised.value) == "gpu-a: ReadError: connection reset"


@pytest.mark.parametrize(
    ("base_url", "shown"),
    [
        ("http://user:secret@fake-openai:8000/v1/", "http://fake-openai:8000/v1"),
        ("http://h/v1?key=abc", "http://h/v1"),
        ("http://h/v1/?key=abc#frag", "http://h/v1"),
        ("http://h:8000", "http://h:8000"),
    ],
)
async def test_the_shown_server_has_no_credentials_query_fragment_or_slash(base_url, shown):
    def unresolved(request):
        raise httpx.ConnectError("refused", request=request)

    backend = OpenAICompatBackend("demo", base_url, transport=httpx.MockTransport(unresolved))
    with pytest.raises(TransientBackendError) as raised:
        await backend.chat(_req())
    assert str(raised.value) == f"demo: model server unreachable ({shown}): ConnectError: refused"
    await backend.aclose()


async def test_truncated_output_raises():
    with pytest.raises(OutputTruncatedError):
        await _backend(lambda r: _ok(finish="length")).chat(_req())


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [{"message": {"content": None}}]}),
    ],
)
async def test_malformed_responses_are_permanent(response):
    with pytest.raises(PermanentBackendError):
        await _backend(lambda r: response).chat(_req())


async def test_list_models():
    def handler(request):
        assert request.url.path == "/v1/models"
        return httpx.Response(200, json={"data": [{"id": "a"}, {"id": "b"}]})

    assert await _backend(handler).list_models() == ["a", "b"]


async def test_list_models_keeps_the_windows_servers_report():
    """CRL-211: vLLM and SGLang list `max_model_len`, OpenRouter `context_length`; anything that
    is not a whole number is ignored, and llama.cpp's `n_ctx_train` (the model's training length,
    not the server's window) is never read."""
    data = [
        {"id": "vllm", "max_model_len": 32768},
        {"id": "openrouter", "context_length": 128000},
        {"id": "flag", "max_model_len": True},
        {"id": "text", "context_length": "8192"},
        {"id": "zero", "max_model_len": 0},
        {"id": "llamacpp", "meta": {"n_ctx_train": 131072}},
        {"id": "plain"},
    ]
    backend = _backend(lambda r: httpx.Response(200, json={"data": data}))
    assert backend.reported_windows == {}  # until the models are listed
    assert await backend.list_models() == [m["id"] for m in data]
    assert backend.reported_windows == {"vllm": 32768, "openrouter": 128000}


async def test_list_models_malformed_and_errors():
    with pytest.raises(PermanentBackendError):
        await _backend(lambda r: httpx.Response(200, json={"nope": 1})).list_models()
    with pytest.raises(TransientBackendError):
        await _backend(lambda r: httpx.Response(502, text="bad gateway")).list_models()


async def test_concurrency_is_limited():
    active = 0
    peak = 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return _ok()

    backend = _backend(handler, max_concurrency=2)
    await asyncio.gather(*(backend.chat(_req()) for _ in range(6)))
    assert peak == 2


@pytest.mark.parametrize(
    "usage",
    [
        "oops",
        ["x"],
        {"prompt_tokens": "5", "completion_tokens": None},
        {"prompt_tokens": True, "completion_tokens": 1.5},
    ],
)
async def test_malformed_usage_becomes_none(usage):
    body = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}], "usage": usage}
    resp = await _backend(lambda r: httpx.Response(200, json=body)).chat(_req())
    assert resp.tokens_in is None and resp.tokens_out is None


def _score_request(**extra) -> ScoreRequest:
    return ScoreRequest(model="r1", query="q", documents=["a", "b"], extra=extra)


async def test_embeddings_post_the_query_and_documents_in_one_request():
    """CRL-171: OpenAI's embeddings shape; vectors come back in index order, the query's first."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        data = [{"index": i, "embedding": [float(i), 1.0]} for i in (2, 0, 1)]
        return httpx.Response(200, json={"data": data})

    vectors = await _backend(handler).embeddings(_score_request(truncate_prompt_tokens=512))
    assert seen["url"] == "http://x/v1/embeddings"
    assert seen["body"] == {"model": "r1", "input": ["q", "a", "b"], "truncate_prompt_tokens": 512}
    assert vectors == [[0.0, 1.0], [1.0, 1.0], [2.0, 1.0]]


async def test_rerank_posts_the_cohere_shape_and_scores_every_document():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        results = [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}]
        return httpx.Response(200, json={"results": results})

    scores = await _backend(handler).rerank(_score_request(model="ignored"))
    assert seen["url"] == "http://x/v1/rerank"
    assert seen["body"] == {"model": "r1", "query": "q", "documents": ["a", "b"], "top_n": 2}
    assert scores == [0.1, 0.9]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"data": [{"index": 0}]}, "malformed embeddings response"),
        ({"data": [{"index": 0, "embedding": [1.0]}]}, "has 1 vectors for 3 inputs"),
    ],
)
async def test_a_bad_embeddings_response_is_permanent(body, message):
    backend = _backend(lambda r: httpx.Response(200, json=body))
    with pytest.raises(PermanentBackendError, match=message):
        await backend.embeddings(_score_request())


@pytest.mark.parametrize(
    ("results", "message"),
    [
        ([{"index": 0}], "malformed rerank response"),
        ([{"index": -1, "relevance_score": 1}], "malformed rerank response"),
        ([{"index": 5, "relevance_score": 1}], "malformed rerank response"),
        ([{"index": 0, "relevance_score": 1}], "leaves documents unscored"),
    ],
)
async def test_a_bad_rerank_response_is_permanent(results, message):
    backend = _backend(lambda r: httpx.Response(200, json={"results": results}))
    with pytest.raises(PermanentBackendError, match=message):
        await backend.rerank(_score_request())


async def test_a_ranker_error_status_is_classified_like_a_chat_one():
    backend = _backend(lambda r: httpx.Response(503, text="busy"))
    with pytest.raises(TransientBackendError):
        await backend.rerank(_score_request())


# --- model-server outages (CRL-314) ----------------------------------------------------------

NOON = datetime(2026, 12, 25, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("120", 120.0),
        (" 0 ", 0.0),
        ("Fri, 25 Dec 2026 12:01:30 GMT", 90.0),
        ("Fri, 25 Dec 2026 12:01:30 -0000", 90.0),
        ("Fri, 25 Dec 2026 11:00:00 GMT", 0.0),  # past: now
        ("9999999999", None),  # no wait anyone meant
        ("-5", None),
        ("1.5", None),
        ("\u0663", None),  # a digit, but not HTTP's
        ("soon", None),
        ("", None),
        (None, None),
    ],
)
def test_retry_after_reads_seconds_and_http_dates(value, seconds):
    assert retry_after(value, NOON) == seconds


def test_retry_after_reads_the_clock_by_itself():
    assert retry_after("Fri, 25 Dec 2020 12:00:00 GMT") == 0.0


@pytest.mark.parametrize(
    ("status", "asked"), [(429, 7.0), (503, 7.0), (500, None), (502, None), (504, None)]
)
async def test_only_a_429_and_a_503_say_when_to_come_back(status, asked):
    headers = {"Retry-After": "7"}
    backend = _backend(lambda r: httpx.Response(status, text="busy", headers=headers))
    with pytest.raises(TransientBackendError) as raised:
        await backend.chat(_req())
    assert raised.value.outage and raised.value.retry_after_s == asked


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadError, httpx.ReadTimeout])
@pytest.mark.parametrize("stream", [False, True])
async def test_a_server_that_is_down_is_an_outage(error, stream):
    def down(request):
        raise error("down", request=request)

    with pytest.raises(TransientBackendError) as raised:
        await _backend(down, stream=stream).chat(_req())
    assert raised.value.outage and raised.value.retry_after_s is None


async def test_a_streamed_reply_that_breaks_off_is_no_outage():
    def cut(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=": hi\n\n")

    with pytest.raises(TransientBackendError, match="ended early") as raised:
        await _backend(cut, stream=True).chat(_req())
    assert not raised.value.outage
