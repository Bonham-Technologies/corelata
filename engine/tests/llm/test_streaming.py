"""CRL-148: streamed replies. A backend opts in with `stream: true`; the client then assembles the
server-sent deltas into the reply a whole response would have carried, `timeout_s` is the longest
wait between chunks and `total_timeout_s` bounds the whole reply, and a cancel cuts the stage it
lands in and closes its connection. Off (the default), every request is the one sent before."""

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest
import yaml
from pydantic import ValidationError

from corelata.config import StructuredOutput, config_hash
from corelata.llm import openai_compat
from corelata.llm.openai_compat import OpenAICompatBackend
from corelata.llm.payload import parse_input, render_input
from corelata.llm.registry import build_backends
from corelata.llm.types import (
    ChatMessage,
    ChatRequest,
    ContextOverflowError,
    OutputTruncatedError,
    PermanentBackendError,
    TransientBackendError,
)
from corelata.testing.fake_openai import FAKE_REASONING, FakeOpenAIServer
from corelata.testing.synthetic import synthetic_prompt_tokens
from tests.conftest import BASE_CONFIG, build_config


def _streaming_cfg(**backend):
    return build_config(
        backends={"fake": {**BASE_CONFIG["backends"]["fake"], "stream": True, **backend}}
    )


def _req(content: str = render_input({"task": "ping"}), **kw) -> ChatRequest:
    return ChatRequest(
        model="fake-model",
        messages=[ChatMessage(role="user", content=content)],
        schema_name="Ping",
        json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        structured_output=StructuredOutput.JSON_SCHEMA,
        **kw,
    )


# --- config ----------------------------------------------------------------------------------


def test_streaming_is_off_by_default_and_leaves_the_dump(make_config):
    backend = make_config().backends["fake"]
    assert backend.stream is False and backend.total_timeout_s is None
    assert not {"stream", "total_timeout_s"} & backend.model_dump().keys()


def test_streaming_shapes_no_output(make_config):
    """A streamed run's trace equals the whole-reply run's, config hash included."""
    assert config_hash(_streaming_cfg(total_timeout_s=600)) == config_hash(make_config())
    assert config_hash(build_config(backends={"fake": {"base_url": "http://other:1/v1"}})) != (
        config_hash(make_config())
    )


def test_total_timeout_needs_streaming_and_must_be_positive():
    with pytest.raises(ValidationError, match="total_timeout_s applies only to a streamed"):
        build_config(backends={"fake": {"base_url": "http://x:1/v1", "total_timeout_s": 60}})
    with pytest.raises(ValidationError):
        _streaming_cfg(total_timeout_s=0)
    assert _streaming_cfg(total_timeout_s=None).backends["fake"].total_timeout_s is None


def test_the_registry_passes_the_streaming_settings_on():
    cfg = _streaming_cfg(timeout_s=7, total_timeout_s=90)
    backend = build_backends(cfg)["fake"]
    assert isinstance(backend, OpenAICompatBackend)
    assert backend.stream is True and backend.total_timeout_s == 90
    assert build_backends(build_config())["fake"].stream is False


def test_the_example_config_documents_the_keys():
    example = Path(__file__).parents[3] / "deploy" / "config" / "corelata.example.yaml"
    text = example.read_text(encoding="utf-8")
    assert "# stream: false" in text and "# total_timeout_s:" in text


# --- the request -----------------------------------------------------------------------------


def _sse(*chunks: object, done: bool = True) -> bytes:
    lines = [f"data: {c if isinstance(c, str) else json.dumps(c)}\n\n" for c in chunks]
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def _delta(finish: str | None = None, **delta: str) -> dict:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _streamed(handler, **kw) -> OpenAICompatBackend:
    return OpenAICompatBackend(
        "gpu-a", "http://x/v1", transport=httpx.MockTransport(handler), stream=True, **kw
    )


async def test_a_streamed_request_is_the_whole_reply_request_plus_the_stream_keys():
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        if json.loads(request.content).get("stream"):
            return httpx.Response(200, content=_sse(_delta(content="{}"), _delta("stop")))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    request = _req(max_tokens=64, extra={"chat_template_kwargs": {"enable_thinking": False}})
    plain = OpenAICompatBackend("gpu-a", "http://x/v1", transport=httpx.MockTransport(handler))
    await plain.chat(request)
    await _streamed(handler).chat(request)
    whole, streamed = (json.loads(body) for body in seen)
    assert list(streamed) == [
        "model",
        "messages",
        "temperature",
        "max_tokens",
        "response_format",
        "stream",
        "stream_options",
        "chat_template_kwargs",  # request_extra still comes last
    ]
    assert streamed.pop("stream") is True
    assert streamed.pop("stream_options") == {"include_usage": True}
    assert streamed == whole
    assert "stream" not in whole


async def test_the_client_assembles_content_reasoning_and_usage_from_the_chunks():
    body = _sse(
        _delta(role="assistant", content=""),
        _delta(reasoning="weighing "),
        _delta(reasoning="the units"),
        _delta(content='{"ok"'),
        {"choices": [{"index": 0, "delta": {"content": ": true}"}, "finish_reason": None}]},
        _delta("stop"),
        {"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 4}},
    )
    body = b": a comment servers send to keep the connection open\nevent: message\n\n" + body
    resp = await _streamed(lambda r: httpx.Response(200, content=body)).chat(_req())
    assert resp.content == '{"ok": true}'
    assert resp.reasoning == "weighing the units"
    assert (resp.tokens_in, resp.tokens_out) == (11, 4)


async def test_reasoning_content_deltas_are_read_too():
    body = _sse(_delta(reasoning_content="hmm"), _delta(content="{}"), _delta("stop"))
    resp = await _streamed(lambda r: httpx.Response(200, content=body)).chat(_req())
    assert resp.reasoning == "hmm" and resp.content == "{}"


async def test_a_server_that_sends_no_usage_leaves_the_counts_unknown():
    body = _sse(_delta(content="{}"), _delta("stop"), done=False)  # no [DONE] either
    resp = await _streamed(lambda r: httpx.Response(200, content=body)).chat(_req())
    assert resp.content == "{}" and resp.tokens_in is None and resp.tokens_out is None


async def test_a_streamed_reply_cut_at_the_output_limit_is_truncated():
    body = _sse(_delta(content='{"ok": tr'), _delta("length"))
    with pytest.raises(OutputTruncatedError, match="finish_reason=length"):
        await _streamed(lambda r: httpx.Response(200, content=body)).chat(_req())


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(503, text="busy"), TransientBackendError),
        (httpx.Response(400, text="maximum context length is 4096"), ContextOverflowError),
        (httpx.Response(400, text="bad"), PermanentBackendError),
    ],
)
async def test_a_streamed_request_fails_as_a_whole_one_does(response, error):
    with pytest.raises(error, match="HTTP"):
        await _streamed(lambda r: response).chat(_req())


@pytest.mark.parametrize(
    ("body", "error", "match"),
    [
        (_sse("not json"), PermanentBackendError, "malformed stream chunk"),
        (_sse([1, 2]), PermanentBackendError, "malformed stream chunk"),
        (_sse({"choices": "x"}), PermanentBackendError, "malformed stream chunk"),
        (_sse(_delta(content="{")), None, None),  # [DONE] without a finish reason: it stands
        (_sse(_delta(content="{"), done=False), TransientBackendError, "ended before"),
        (_sse({"usage": {}}), PermanentBackendError, "no text content"),
        (
            _sse(_delta(content="{"), {"error": {"message": "engine died"}}),
            TransientBackendError,
            "engine died",
        ),
        (
            _sse({"error": {"message": "maximum context length is 4096"}}),
            ContextOverflowError,
            "maximum context",
        ),
        (  # CRL-240: llama.cpp's wording, sent inside the stream once it has answered 200
            _sse(
                {
                    "error": {
                        "code": 400,
                        "message": "the request exceeds the available context size, try "
                        "increasing it",
                        "type": "exceed_context_size_error",
                    }
                }
            ),
            ContextOverflowError,
            "available context size",
        ),
    ],
)
async def test_malformed_or_broken_streams(body, error, match):
    backend = _streamed(lambda r: httpx.Response(200, content=body))
    if match is None:  # a server that sends [DONE] without a finish reason: the reply stands
        assert (await backend.chat(_req())).content == "{"
        return
    with pytest.raises(error, match=match):
        await backend.chat(_req())


async def test_a_chunk_without_a_delta_adds_nothing():
    body = _sse({"choices": [{"index": 0, "delta": None}]}, _delta("stop", content="{}"))
    resp = await _streamed(lambda r: httpx.Response(200, content=body)).chat(_req())
    assert resp.content == "{}"


async def test_a_server_that_answers_a_streamed_request_whole_is_named_in_the_error():
    """A server that ignores `stream: true` and answers with one JSON body: say so, rather than
    that the reply had no text."""
    whole = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}
    backend = _streamed(lambda r: httpx.Response(200, json=whole))
    with pytest.raises(PermanentBackendError, match="answered a streamed request with one JSON"):
        await backend.chat(_req())


@pytest.mark.parametrize(
    "body", [b"", b": keep-alive\n\n: keep-alive\n\n", _sse({"usage": {}}, done=False)]
)
async def test_a_stream_that_ends_before_its_first_chunk_is_transient(body):
    """CRL-227: a proxy closing early is a retryable failure, not a reply with no text."""
    backend = _streamed(lambda r: httpx.Response(200, content=body))
    with pytest.raises(TransientBackendError, match="ended early"):
        await backend.chat(_req())


async def test_a_200_that_is_not_an_event_stream_names_its_content_type():
    page = httpx.Response(
        200, content=b"<html>bad gateway</html>", headers={"content-type": "text/html"}
    )
    with pytest.raises(TransientBackendError, match="text/html"):
        await _streamed(lambda r: page).chat(_req())


@pytest.mark.parametrize("kind", ["Application/JSON", "application/json; charset=utf-8"])
async def test_a_json_answer_is_named_whatever_its_content_type_spelling(kind):
    whole = b'{"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}'
    page = httpx.Response(200, content=whole, headers={"content-type": kind})
    with pytest.raises(PermanentBackendError, match="answered a streamed request with one JSON"):
        await _streamed(lambda r: page).chat(_req())


async def test_an_event_stream_with_parameters_and_capitals_is_read():
    body = _sse(_delta(content="{}"), _delta("stop"))
    sse = {"content-type": "Text/Event-Stream; charset=utf-8"}
    resp = await _streamed(lambda r: httpx.Response(200, content=body, headers=sse)).chat(_req())
    assert resp.content == "{}"


async def test_done_without_any_choice_stays_permanent():
    backend = _streamed(lambda r: httpx.Response(200, content=_sse()))
    with pytest.raises(PermanentBackendError, match="no text content"):
        await backend.chat(_req())


async def test_a_timeout_error_that_is_not_the_total_timeout_is_not_renamed():
    def handler(request: httpx.Request) -> httpx.Response:
        raise TimeoutError("from somewhere else")

    with pytest.raises(TimeoutError, match="from somewhere else"):
        await _streamed(handler).chat(_req())


async def test_an_unreachable_streamed_server_is_named_in_the_error():
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(TransientBackendError, match=r"model server unreachable \(http://x/v1\)"):
        await _streamed(refuse).chat(_req())


async def test_a_connection_lost_mid_stream_is_transient():
    async def broken():
        yield b'data: {"choices": [{"index": 0, "delta": {"content": "{"}}]}\n\n'
        raise httpx.ReadError("connection reset")

    backend = _streamed(lambda r: httpx.Response(200, content=broken()))
    with pytest.raises(TransientBackendError, match="ReadError: connection reset"):
        await backend.chat(_req())


# --- against the synthetic model over HTTP ---------------------------------------------------


@pytest.mark.parametrize("mode", [None, "reasoning", "reasoning_content", "think"])
async def test_the_synthetic_model_streams_the_reply_it_would_send_whole(mode):
    """Acceptance 1, the reply: the streamed reply is the whole one, reasoning included."""
    with FakeOpenAIServer(reasoning=mode, chunk_chars=5) as server:
        whole = OpenAICompatBackend("fake", server.base_url)
        streamed = OpenAICompatBackend("fake", server.base_url, stream=True)
        a, b = await whole.chat(_req()), await streamed.chat(_req())
        await whole.aclose()
        await streamed.aclose()
    assert b.model_copy(update={"latency_ms": 0}) == a.model_copy(update={"latency_ms": 0})
    assert [r.get("stream") for r in server.requests] == [None, True]
    if mode == "reasoning":
        assert b.reasoning == FAKE_REASONING


async def test_the_synthetic_model_sends_usage_only_when_asked():
    with FakeOpenAIServer() as server:
        async with httpx.AsyncClient(base_url=server.base_url + "/") as client:
            body = {"model": "fake-model", "messages": [m.model_dump() for m in _req().messages]}
            plain = await client.post("chat/completions", json={**body, "stream": True})
            usage = await client.post(
                "chat/completions",
                json={**body, "stream": True, "stream_options": {"include_usage": True}},
            )
    assert plain.headers["content-type"] == "text/event-stream"
    assert '"usage"' not in plain.text and plain.text.endswith("data: [DONE]\n\n")
    counted = synthetic_prompt_tokens([m.content for m in _req().messages])
    assert f'"usage": {{"prompt_tokens": {counted},' in usage.text


async def test_a_streamed_ping_cut_at_max_tokens_is_truncated():
    with FakeOpenAIServer() as server:
        backend = OpenAICompatBackend("fake", server.base_url, stream=True)
        with pytest.raises(OutputTruncatedError):
            await backend.chat(_req(max_tokens=1))
        await backend.aclose()


async def test_a_reply_slower_than_timeout_s_succeeds_while_no_gap_exceeds_it():
    """Acceptance 2: `timeout_s` is the longest wait between chunks, not the whole reply's."""
    with FakeOpenAIServer(chunk_delay_s=0.25, chunk_chars=4) as server:
        backend = OpenAICompatBackend("fake", server.base_url, stream=True, timeout_s=1.0)
        started = time.monotonic()
        resp = await backend.chat(_req())
        took = time.monotonic() - started
        await backend.aclose()
    assert json.loads(resp.content) == {"ok": True}
    assert took > 1.0  # longer in total than timeout_s


async def test_a_gap_longer_than_timeout_s_fails_the_call_as_transient():
    with FakeOpenAIServer(chunk_delay_s=1.0) as server:
        backend = OpenAICompatBackend("fake", server.base_url, stream=True, timeout_s=0.2)
        with pytest.raises(TransientBackendError, match=r"no data for 0\.2 s"):
            await backend.chat(_req())
        await backend.aclose()


async def test_total_timeout_s_bounds_the_whole_streamed_reply():
    with FakeOpenAIServer(chunk_delay_s=0.2) as server:
        backend = OpenAICompatBackend(
            "fake", server.base_url, stream=True, timeout_s=5, total_timeout_s=0.3
        )
        with pytest.raises(TransientBackendError, match=r"total_timeout_s \(0\.3 s\)"):
            await backend.chat(_req())
        await backend.aclose()


async def test_a_cancelled_call_closes_its_connection_and_the_server_sees_it():
    with FakeOpenAIServer(chunk_delay_s=0.1, chunk_chars=1) as server:
        backend = OpenAICompatBackend("fake", server.base_url, stream=True)
        call = asyncio.create_task(backend.chat(_req()))
        deadline = time.monotonic() + 3
        while not server.requests and time.monotonic() < deadline:  # the call is on the wire
            await asyncio.sleep(0.01)
        assert server.requests and not call.done()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        deadline = time.monotonic() + 3
        while server.disconnects == 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        await backend.aclose()
    assert server.disconnects == 1


def test_whole_replies_keep_the_one_timeout(monkeypatch):
    """Off, the client is built exactly as before: one timeout for every phase of a request."""
    seen = {}
    real = httpx.AsyncClient

    def spy(**kw):
        seen.update(kw)
        return real(**kw)

    monkeypatch.setattr(openai_compat.httpx, "AsyncClient", spy)
    OpenAICompatBackend("b", "http://x/v1", timeout_s=30)
    assert seen["timeout"] == 30


def test_fake_openai_cli_takes_the_streaming_flags(monkeypatch):
    from corelata.cli import main

    seen = []
    monkeypatch.setattr(FakeOpenAIServer, "serve_forever", lambda self: seen.append(self))
    assert main(["fake-openai", "--port", "0", "--chunk-delay", "0.5", "--chunk-chars", "3"]) == 0
    assert seen[0].chunk_delay_s == 0.5 and seen[0].chunk_chars == 3


def test_the_operator_guide_documents_the_keys():
    guide = (Path(__file__).parents[3] / "docs" / "operator-guide.md").read_text(encoding="utf-8")
    assert "total_timeout_s" in guide and "stream: true" in guide
    data = yaml.safe_load(
        (Path(__file__).parents[3] / "deploy" / "config" / "corelata.example.yaml").read_text()
    )
    assert "stream" not in data["backends"]["local"]  # off unless the operator opts in


# --- a run -----------------------------------------------------------------------------------


def _volatile_out(trace: dict) -> dict:
    """A run's trace without what differs between any two runs: its id and clock readings."""

    def scrub(node):
        if isinstance(node, dict):
            return {
                k: scrub(v)
                for k, v in node.items()
                if k not in {"run_id", "created_at", "started_at", "finished_at", "latency_ms"}
            }
        if isinstance(node, list):
            return [scrub(v) for v in node]
        return node

    return scrub(trace)


def test_a_streamed_run_stores_the_reply_and_trace_a_whole_reply_run_does(tmp_path):
    """Acceptance 1: the same run through `corelata run`, streamed and not."""
    from corelata.cli import main
    from tests.stages.conftest import PORT

    source = tmp_path / "a.txt"
    source.write_text("\n\n".join(PORT), encoding="utf-8")
    outs = {}
    with FakeOpenAIServer(reasoning="think", chunk_chars=7) as server:
        for streamed in (False, True):
            backend = {"base_url": server.base_url, "stream": streamed}
            data = {**BASE_CONFIG, "backends": {"fake": backend}}
            path = tmp_path / f"corelata-{streamed}.yaml"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")
            out = outs[streamed] = tmp_path / f"out-{streamed}"
            statement = "Varna port capacity expansion matters to shippers"
            argv = ["run", str(source), "--statement", statement, "--config", str(path)]
            assert main([*argv, "--out", str(out)]) == 0
        sent = [r.get("stream") for r in server.requests]
    half = len(sent) // 2
    assert sent == [None] * half + [True] * half  # every call of the second run streamed
    whole, streamed_ = (json.loads((outs[s] / "trace.json").read_text()) for s in (False, True))
    assert whole["llm_calls"] and whole["config_hash"] == streamed_["config_hash"]
    assert _volatile_out(streamed_) == _volatile_out(whole)
    reports = [json.loads((outs[s] / "report.json").read_text()) for s in (False, True)]
    assert _volatile_out(reports[1]) == _volatile_out(reports[0])


class _Observer:
    def __init__(self) -> None:
        self.cancel = False
        self.polls = 0

    async def state_changed(self, record) -> None:
        return None

    async def stage_recorded(self, record, result) -> None:
        return None

    async def cancel_requested(self) -> bool:
        self.polls += 1
        return self.cancel


def _writer_cancels(fake_backend, observer, *, hang: bool, swallow: bool = False):
    """The writer's call sets the cancel flag, then hangs (`hang`) or answers after a while.
    `swallow`: a hanging call that turns its cancellation into a backend error."""
    real = fake_backend.chat
    seen = {"cancelled": False}

    async def chat(request):
        if parse_input([m.model_dump() for m in request.messages])["task"] == "writer":
            observer.cancel = True
            try:
                await asyncio.sleep(3600 if hang else 0.1)
            except asyncio.CancelledError:
                seen["cancelled"] = True
                if swallow:
                    raise PermanentBackendError("gave up") from None
                raise
        return await real(request)

    fake_backend.chat = chat
    return seen


async def test_with_a_streamed_backend_a_cancel_cuts_the_stage_it_lands_in(
    run, fake_backend, monkeypatch
):
    from corelata import pipeline
    from corelata.schema import RunState

    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)
    observer = _Observer()
    seen = _writer_cancels(fake_backend, observer, hang=True)
    started = time.monotonic()
    rec = await asyncio.wait_for(run(cfg=_streaming_cfg(), observer=observer), 5)
    assert time.monotonic() - started < 2
    assert rec.state is RunState.CANCELLED and seen["cancelled"]
    assert [(s.stage, s.error) for s in rec.stages[-2:]] == [
        ("gating", None),
        ("drafting", pipeline.CANCELLED_IN_STAGE),
    ]
    assert [c.role for c in rec.llm_calls] == ["gate"]  # the cut call is not recorded


def _hangs_on(fake_backend, observer, task: str, *, after: int = 0):
    """Each call of `task` past the first `after` sets the cancel flag and hangs until cut;
    `cut` counts the hung calls that were cancelled."""
    real = fake_backend.chat
    seen = {"calls": 0, "cancelled": False, "cut": 0}

    async def chat(request):
        if parse_input([m.model_dump() for m in request.messages])["task"] == task:
            seen["calls"] += 1
            if seen["calls"] > after:
                observer.cancel = True
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    seen["cancelled"] = True
                    seen["cut"] += 1
                    raise
        return await real(request)

    fake_backend.chat = chat
    return seen


async def test_with_a_streamed_backend_a_cancel_cuts_the_likelihood_probe(
    run, fake_backend, monkeypatch
):
    """The probe is cut like any other stage, and its cut row is not read as the run's probe."""
    from corelata import pipeline
    from corelata.schema import RunState
    from corelata.schema.probe import PROBE_STAGE, probe_of

    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)
    observer = _Observer()
    seen = _hangs_on(fake_backend, observer, "likelihood_probe")
    cfg = build_config(
        backends={"fake": {**BASE_CONFIG["backends"]["fake"], "stream": True}},
        pipeline={"likelihood_probe": {"samples": 10}},
    )
    started = time.monotonic()
    rec = await asyncio.wait_for(run(cfg=cfg, observer=observer), 5)
    assert time.monotonic() - started < 2
    assert rec.state is RunState.CANCELLED and seen["cancelled"]
    # CRL-228: the samples are requested together, the backend's max_concurrency (4) at a time,
    # and the cancel cuts every one of them
    assert seen["calls"] == seen["cut"] == 4
    last = rec.stages[-1]
    assert (last.stage, last.ok, last.error) == (PROBE_STAGE, False, pipeline.CANCELLED_IN_STAGE)
    assert probe_of(rec.stages) is None


async def test_with_a_streamed_backend_a_cancel_cuts_the_challenger(run, fake_backend, monkeypatch):
    """CRL-280: cut like any other stage, and its cut row is not read as the run's challenge."""
    from corelata import pipeline
    from corelata.schema import RunState
    from corelata.schema.challenge import CHALLENGE_STAGE, challenge_of

    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)
    observer = _Observer()
    seen = _hangs_on(fake_backend, observer, "challenger")
    cfg = build_config(
        backends={"fake": {**BASE_CONFIG["backends"]["fake"], "stream": True}},
        roles={**BASE_CONFIG["roles"], "challenger": {"model": "model-a"}},
    )
    rec = await asyncio.wait_for(run(cfg=cfg, observer=observer), 5)
    assert rec.state is RunState.CANCELLED and rec.report is None
    assert seen["calls"] == seen["cut"] == 1  # the draft has one key judgment
    last = rec.stages[-1]
    assert (last.stage, last.ok, last.error) == (
        CHALLENGE_STAGE,
        False,
        pipeline.CANCELLED_IN_STAGE,
    )
    assert last.iteration == rec.iterations and challenge_of(rec.stages) is None


async def test_with_a_streamed_backend_a_cancel_cuts_the_oversize_redigest(
    run, fake_backend, monkeypatch
):
    """The re-digest an oversize reply sets off inside a stage is cut like the stage itself."""
    from corelata import pipeline
    from corelata.schema import RunState
    from corelata.testing.sources import text_source

    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)
    observer = _Observer()
    cfg = build_config(
        backends={"fake": {**BASE_CONFIG["backends"]["fake"], "stream": True}},
        pipeline={"digest_threshold_tokens": 1000, "digest_chunk_tokens": 1000},
    )
    big = text_source(
        "src1", *[f"Paragraph {i} on Varna port capacity for shippers." for i in range(60)]
    )
    fake_backend.script("gate", ContextOverflowError("too long"))
    seen = _hangs_on(fake_backend, observer, "digest", after=2)  # the first pass: 2 chunks
    started = time.monotonic()
    rec = await asyncio.wait_for(run(big, cfg=cfg, observer=observer), 5)
    assert time.monotonic() - started < 2
    # The re-digest requests its chunks concurrently (CRL-170), so more than one hangs: every
    # one of them was cancelled before the run ended, and no digest request was left running
    hung = seen["calls"] - 2
    assert rec.state is RunState.CANCELLED and hung > 1 and seen["cut"] == hung
    assert [(s.stage, s.error) for s in rec.stages[-2:]] == [
        ("gating", "too long"),
        ("gating", pipeline.CANCELLED_IN_STAGE),
    ]


async def test_a_cancel_poll_that_fails_does_not_cut_the_stage(
    run, fake_backend, monkeypatch, caplog
):
    """A poll that raises (the database briefly unreachable) reads as not cancelled: the stage
    goes on, the failure is logged, and the run ends as it would have."""
    from corelata import pipeline
    from corelata.schema import RunState

    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)

    class Flaky(_Observer):
        def __init__(self) -> None:
            super().__init__()
            self.down = False
            self.failed = 0

        async def cancel_requested(self) -> bool:
            if self.down:
                self.failed += 1
                raise OSError("database unreachable")
            return await super().cancel_requested()

    observer = Flaky()
    real = fake_backend.chat

    async def chat(request):
        if parse_input([m.model_dump() for m in request.messages])["task"] == "writer":
            observer.down = True
            await asyncio.sleep(0.1)
            observer.down = False
        return await real(request)

    fake_backend.chat = chat
    with caplog.at_level("WARNING", logger="corelata.pipeline"):
        rec = await run(cfg=_streaming_cfg(), observer=observer)
    assert rec.state is RunState.COMPLETED and rec.error is None
    assert observer.failed >= 2 and all(s.ok for s in rec.stages)
    assert "database unreachable" in caplog.text


async def test_without_one_a_cancel_waits_for_the_stage_to_end(run, fake_backend, monkeypatch):
    from corelata import pipeline
    from corelata.schema import RunState

    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)
    observer = _Observer()
    _writer_cancels(fake_backend, observer, hang=False)
    rec = await run(observer=observer)
    assert rec.state is RunState.CANCELLED
    assert observer.polls == len(rec.stages) + 1  # only before each stage, as before CRL-148
    assert [s.stage for s in rec.stages][-1] == "drafting" and all(s.ok for s in rec.stages)


async def test_a_stage_that_ends_while_it_is_cut_is_still_cancelled(run, fake_backend, monkeypatch):
    """The cancel wins over what the stage's task ends with as it is cancelled."""
    from corelata import pipeline
    from corelata.schema import RunState

    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)
    observer = _Observer()
    seen = _writer_cancels(fake_backend, observer, hang=True, swallow=True)
    rec = await run(cfg=_streaming_cfg(), observer=observer)
    assert seen["cancelled"] and rec.state is RunState.CANCELLED and rec.error is None


@pytest.mark.parametrize("swallow", [False, True])
async def test_a_run_cancelled_from_outside_waits_for_its_cut_stage_to_unwind(
    run, fake_backend, monkeypatch, swallow
):
    """When the run's own task is cancelled (a worker stopping), the stage's task is cancelled
    and awaited, so its model call has closed its connection before the run's task ends.
    `swallow`: the call turns its cancellation into a backend error; the run is still cancelled."""
    from corelata import pipeline

    monkeypatch.setattr(pipeline, "CANCEL_POLL_S", 0.01)
    real = fake_backend.chat
    seen = {"in_flight": asyncio.Event(), "unwound": False}

    async def chat(request):
        if parse_input([m.model_dump() for m in request.messages])["task"] == "writer":
            seen["in_flight"].set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)  # closing a connection takes awaits
                seen["unwound"] = True
                if swallow:
                    raise PermanentBackendError("gave up") from None
                raise
        return await real(request)

    fake_backend.chat = chat
    task = asyncio.create_task(run(cfg=_streaming_cfg(), observer=_Observer()))
    await asyncio.wait_for(seen["in_flight"].wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen["unwound"]


async def test_doctor_sends_what_a_run_sends_streamed_or_not(tmp_path, monkeypatch):
    """Acceptance 5: doctor's probes go through the backend a run builds, so they stream when
    the backend does, and their bodies are otherwise the ones a whole-reply probe sends."""
    from corelata.doctor import run_doctor

    monkeypatch.delenv("CORELATA_DATABASE_URL", raising=False)
    # CRL-211: the window probe's markers are fresh each run; fixed here, so the bodies compare
    fixed = {"start": "START-1", "middle": "MIDDLE-2", "end": "END-3"}
    monkeypatch.setattr("corelata.doctor.window_markers", lambda: fixed)
    bodies = {}
    for streamed in (False, True):
        with FakeOpenAIServer() as server:
            backend = {"base_url": server.base_url, "timeout_s": 5, "stream": streamed}
            cfg = {
                "backends": {"local": backend},
                "models": {"fake-model": {"backend": "local", "context_window": 4096}},
                "roles": {r: {"model": "fake-model"} for r in ("gate", "writer", "conveyor")}
                | {"auditor": {"model": "fake-model"}},
                "storage": {"path": str(tmp_path / "files")},
            }
            path = tmp_path / f"doctor-{streamed}.yaml"
            path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
            report = await run_doctor(path)
            statuses = {c.name: c.status.value for c in report.checks}
            assert statuses["model fake-model"] == "pass"
            assert statuses["model fake-model context window"] == "pass"  # usage when streamed
            bodies[streamed] = list(server.requests)
    assert bodies[True] and len(bodies[True]) == len(bodies[False])
    for whole, streamed in zip(bodies[False], bodies[True], strict=True):
        assert streamed.pop("stream") is True
        assert streamed.pop("stream_options") == {"include_usage": True}
        assert streamed == whole and "stream" not in whole
