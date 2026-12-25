"""Adapter for any OpenAI-compatible server: vLLM, Ollama, TGI, llama.cpp, LM Studio."""

import asyncio
import json
import ssl
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from corelata.config import StructuredOutput
from corelata.llm.schema import strict_json_schema
from corelata.llm.types import (
    ChatRequest,
    ChatResponse,
    ContextOverflowError,
    OutputTruncatedError,
    PermanentBackendError,
    ScoreRequest,
    TransientBackendError,
)
from corelata.tls import client_cert_refused, trust_failure, trust_hint

_RETRY_AFTER_DIGITS = 9  # about 30 years; a longer number is no wait anyone meant
_OVERFLOW_MARKERS = (
    "context length",
    "context_length",
    "maximum context",
    "context window",
    "too many tokens",
    "prompt is too long",
    # CRL-240: llama.cpp's "the request exceeds the available context size", which it also sends
    # inside a stream once it has answered 200
    "context size",
)


class OpenAICompatBackend:
    def __init__(
        self,
        name: str,
        base_url: str,
        *,
        api_key: str | None = None,
        max_concurrency: int = 4,
        timeout_s: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        stream: bool = False,
        total_timeout_s: float | None = None,
        verify: ssl.SSLContext | None = None,
    ) -> None:
        self.name = name
        # CRL-148: a streamed backend reads the reply chunk by chunk; httpx's read timeout
        # (`timeout_s`) is then the longest wait between chunks, `total_timeout_s` the whole's
        self.stream = stream
        self.timeout_s = timeout_s
        self.total_timeout_s = total_timeout_s
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers=headers,
            timeout=timeout_s,
            transport=transport,
            # CRL-276: the context registry builds (public CAs, tls.ca_file, the backend's own
            # ca_file and client certificate); None, httpx's default. Never False.
            verify=verify if verify is not None else True,
        )
        self._sem = asyncio.Semaphore(max_concurrency)
        # CRL-211: the context window the server reports per served id, from the last
        # `list_models`; `corelata doctor` compares it with each model's `context_window`
        self.reported_windows: dict[str, int] = {}

    async def chat(self, request: ChatRequest) -> ChatResponse:
        if self.stream:
            return await self._chat_streamed(request)
        async with self._sem:
            started = time.monotonic()
            resp = await self._send("POST", "chat/completions", json=_payload(request))
            latency_ms = int((time.monotonic() - started) * 1000)
        return _parse_chat(self.name, resp, latency_ms)

    async def _chat_streamed(self, request: ChatRequest) -> ChatResponse:
        """The reply as server-sent events, assembled into the response a whole reply would
        have carried (CRL-148). A cancel of the awaiting task leaves the `stream` block, which
        closes the connection, so the server can stop generating."""
        payload = _payload(request, stream=True)
        reply = _Assembled()
        async with self._sem:
            started = time.monotonic()
            try:
                async with asyncio.timeout(self.total_timeout_s):
                    await self._read_stream(payload, reply)
            except TimeoutError as e:
                if self.total_timeout_s is None:
                    raise
                raise TransientBackendError(
                    f"{self.name}: the streamed reply took longer than total_timeout_s "
                    f"({self.total_timeout_s:g} s)"
                ) from e
            latency_ms = int((time.monotonic() - started) * 1000)
        return reply.response(self.name, latency_ms)

    async def _read_stream(self, payload: dict[str, Any], reply: "_Assembled") -> None:
        path = "chat/completions"
        try:
            async with self._client.stream("POST", path, json=payload) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    _raise_for_status(self.name, resp)
                kind = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                if kind == "application/json":
                    raise PermanentBackendError(
                        f"{self.name}: the server answered a streamed request with one JSON "
                        "body, not server-sent events: it does not stream; set stream: false"
                    )
                if kind and kind != "text/event-stream":
                    # CRL-227: a gateway's error page on a 200; a proxy problem, so worth a retry
                    raise TransientBackendError(
                        f"{self.name}: the server answered a streamed request with content type "
                        f"{kind!r}, not text/event-stream (a proxy or gateway in the way?)"
                    )
                async for line in resp.aiter_lines():
                    if reply.read_line(self.name, line):
                        return
        except httpx.TimeoutException as e:
            raise TransientBackendError(
                f"{self.name}: no data for {self.timeout_s:g} s while streaming {path} "
                "(timeout_s is the longest wait between chunks)",
                outage=True,
            ) from e
        except (httpx.TransportError, ssl.SSLError) as e:
            # an alert at the first read reaches us as ssl.SSLError, which httpx does not wrap
            raise self._transport_error(e) from e

    async def embeddings(self, request: ScoreRequest) -> list[list[float]]:
        """CRL-171: `POST embeddings` (OpenAI's shape, vLLM's `/v1/embeddings`) for the query and
        every document in one request; the query's vector first."""
        body = request.extra | {
            "model": request.model,
            "input": [request.query, *request.documents],
        }
        async with self._sem:
            resp = await self._send("POST", "embeddings", json=body)
        try:
            rows = sorted(resp.json()["data"], key=lambda row: row["index"])
            vectors = [[float(x) for x in row["embedding"]] for row in rows]
        except (ValueError, KeyError, TypeError) as e:
            raise PermanentBackendError(f"{self.name}: malformed embeddings response") from e
        if len(vectors) != len(request.documents) + 1:
            raise PermanentBackendError(
                f"{self.name}: embeddings response has {len(vectors)} vectors for "
                f"{len(request.documents) + 1} inputs"
            )
        return vectors

    async def rerank(self, request: ScoreRequest) -> list[float]:
        """CRL-171: `POST rerank` in the Cohere shape (vLLM's `/v1/rerank`, llama.cpp's `/v1/rerank`
        alias of `/reranking`): `{model, query, documents, top_n}` to `{results: [{index,
        relevance_score}]}`, every document scored."""
        body = request.extra | {
            "model": request.model,
            "query": request.query,
            "documents": request.documents,
            "top_n": len(request.documents),
        }
        async with self._sem:
            resp = await self._send("POST", "rerank", json=body)
        scores: list[float | None] = [None] * len(request.documents)
        try:
            for row in resp.json()["results"]:
                index = int(row["index"])
                if index < 0:
                    raise IndexError(index)
                scores[index] = float(row["relevance_score"])
        except (ValueError, KeyError, TypeError, IndexError) as e:
            raise PermanentBackendError(f"{self.name}: malformed rerank response") from e
        if any(s is None for s in scores):
            raise PermanentBackendError(f"{self.name}: rerank response leaves documents unscored")
        return [s for s in scores if s is not None]

    async def list_models(self) -> list[str]:
        resp = await self._send("GET", "models")
        try:
            data = resp.json()["data"]
            ids = [m["id"] for m in data]
        except (ValueError, KeyError, TypeError) as e:
            raise PermanentBackendError(f"{self.name}: malformed /models response") from e
        self.reported_windows = {  # every entry is a mapping: each has an `id`
            m["id"]: window for m in data if (window := _reported_window(m)) is not None
        }
        return ids

    async def aclose(self) -> None:
        await self._client.aclose()

    def _transport_error(self, e: Exception) -> Exception:
        """What a failed connection raises. A failed certificate check (CRL-276), the server's or
        ours, is permanent, since a retry meets the same certificate; a server that is down, not
        listening or a name that does not resolve is worth a retry, and the message says which
        server (CRL-1 D2)."""
        url = _shown(self._client.base_url)
        if (failure := trust_failure(e)) is not None:
            settings = f"tls.ca_file or backends.{self.name}.ca_file"
            return PermanentBackendError(f"{self.name}: {trust_hint(failure, url, settings)}")
        if client_cert_refused(e):
            return PermanentBackendError(
                f"{self.name}: the server refused the connection for want of a client certificate "
                f"it accepts ({url}): set backends.{self.name}.client_cert and client_key"
            )
        if isinstance(e, httpx.ConnectError):
            return TransientBackendError(
                f"{self.name}: model server unreachable ({url}): {type(e).__name__}: {e}",
                outage=True,
            )
        return TransientBackendError(f"{self.name}: {type(e).__name__}: {e}", outage=True)

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._client.request(method, path, **kwargs)
        except httpx.TimeoutException as e:
            raise TransientBackendError(f"{self.name}: timeout calling {path}", outage=True) from e
        except (httpx.TransportError, ssl.SSLError) as e:
            # an alert at the first read reaches us as ssl.SSLError, which httpx does not wrap
            raise self._transport_error(e) from e
        _raise_for_status(self.name, resp)
        return resp


# CRL-211: where a server lists a model's context window on /models: vLLM and SGLang
# `max_model_len`, OpenRouter `context_length`. llama.cpp's `meta.n_ctx_train` is the length the
# model was trained on, not the server's window (`-c`), so it is not read.
_WINDOW_FIELDS = ("max_model_len", "context_length")


def _reported_window(model: dict[str, Any]) -> int | None:
    """The window a /models entry reports, when one of its fields is a positive whole number."""
    for name in _WINDOW_FIELDS:
        value = model.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _shown(url: httpx.URL) -> str:
    """The server's URL for an error message: no credentials, query, fragment or trailing slash."""
    bare = url.copy_with(username=None, password=None, query=None, fragment=None)
    return str(bare).rstrip("/")


def _payload(request: ChatRequest, *, stream: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": request.model,
        "messages": [m.model_dump() for m in request.messages],
        "temperature": request.temperature,
    }
    if request.max_tokens is not None:
        payload["max_tokens"] = request.max_tokens
    if request.structured_output is StructuredOutput.JSON_SCHEMA:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": request.schema_name,
                "strict": True,
                "schema": strict_json_schema(request.json_schema),
            },
        }
    elif request.structured_output is StructuredOutput.JSON_OBJECT:
        payload["response_format"] = {"type": "json_object"}
    if stream:  # CRL-148: usage comes in a last chunk, on servers that send it
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
    # CRL-140: the model's request_extra, after Corelata's own keys, which it cannot name
    payload.update(request.extra)
    return payload


def retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """The seconds a `Retry-After` header asks for (CRL-314): a whole number of seconds or an
    HTTP date, a past one meaning now. None for no header and for one that is neither."""
    text = (value or "").strip()
    if text.isascii() and text.isdigit():
        return float(text) if len(text) <= _RETRY_AFTER_DIGITS else None
    try:
        at = parsedate_to_datetime(text)
    except ValueError:
        return None
    if at.tzinfo is None:  # an HTTP date is always GMT; `-0000` parses as naive
        at = at.replace(tzinfo=UTC)
    return max(0.0, (at - (now or datetime.now(UTC))).total_seconds())


def _raise_for_status(name: str, resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    body = resp.text[:500]
    message = f"{name}: HTTP {resp.status_code}: {body}"
    if resp.status_code == 429 or resp.status_code >= 500:
        asked = resp.headers.get("retry-after") if resp.status_code in (429, 503) else None
        raise TransientBackendError(message, outage=True, retry_after_s=retry_after(asked))
    if any(marker in body.lower() for marker in _OVERFLOW_MARKERS):
        raise ContextOverflowError(message)
    raise PermanentBackendError(message)


class _Assembled:
    """A streamed reply as its chunks arrive (CRL-148): the first choice's content and reasoning
    deltas joined, its finish reason and the usage of the last chunk that carries them."""

    def __init__(self) -> None:
        self.content: list[str] = []
        self.reasoning: dict[str, list[str]] = {field: [] for field in _REASONING_FIELDS}
        self.choice_seen = False
        self.finish_reason: str | None = None
        self.usage: dict[str, Any] = {}
        self.done = False

    def read_line(self, name: str, line: str) -> bool:
        """Take one line of the event stream; True once the server said `[DONE]`."""
        if not line.startswith("data:"):
            return False  # blank separators, comments (`: ...`), `event:` and `id:` lines
        data = line[len("data:") :].strip()
        if data == "[DONE]":
            self.done = True
            return True
        try:
            chunk = json.loads(data)
            if not isinstance(chunk, dict):
                raise TypeError("not an object")
            if isinstance(chunk.get("error"), dict):
                _raise_stream_error(name, chunk["error"])
            if isinstance(chunk.get("usage"), dict):
                self.usage = chunk["usage"]
            choices = chunk.get("choices") or []
            choice = next(c for c in choices if c.get("index", 0) == 0) if choices else None
        except (ValueError, TypeError, AttributeError, StopIteration) as e:
            raise PermanentBackendError(f"{name}: malformed stream chunk: {data[:200]}") from e
        if choice is None:
            return False
        self.choice_seen = True
        delta = choice.get("delta")
        if isinstance(delta, dict):
            if isinstance(delta.get("content"), str):
                self.content.append(delta["content"])
            for field in _REASONING_FIELDS:
                if isinstance(delta.get(field), str):
                    self.reasoning[field].append(delta[field])
        if choice.get("finish_reason") is not None:
            self.finish_reason = choice["finish_reason"]
        return False

    def response(self, name: str, latency_ms: int) -> ChatResponse:
        """What `_parse_chat` makes of a whole reply, from the chunks."""
        if not self.choice_seen:
            if not self.done:  # CRL-227: cut before any choice, as a proxy does; worth a retry
                raise TransientBackendError(
                    f"{name}: the streamed reply ended early, before its first chunk"
                )
            raise PermanentBackendError(f"{name}: chat completion has no text content")
        if self.finish_reason == "length":
            raise OutputTruncatedError(f"{name}: output truncated (finish_reason=length)")
        if not self.done and self.finish_reason is None:
            raise TransientBackendError(f"{name}: the streamed reply ended before it finished")
        return ChatResponse(
            content="".join(self.content),
            tokens_in=_count(self.usage.get("prompt_tokens")),
            tokens_out=_count(self.usage.get("completion_tokens")),
            latency_ms=latency_ms,
            reasoning=_reasoning({f: "".join(parts) for f, parts in self.reasoning.items()}),
        )


def _raise_stream_error(name: str, error: dict[str, Any]) -> None:
    """An error a server sends inside the stream (vLLM does once it has answered 200): an
    overflow as for a whole reply, anything else a server-side failure worth retrying."""
    message = f"{name}: error in the streamed reply: {str(error.get('message'))[:500]}"
    if any(marker in message.lower() for marker in _OVERFLOW_MARKERS):
        raise ContextOverflowError(message)
    raise TransientBackendError(message)


def _parse_chat(name: str, resp: httpx.Response, latency_ms: int) -> ChatResponse:
    try:
        data = resp.json()
        choice = data["choices"][0]
        content = choice["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise PermanentBackendError(f"{name}: malformed chat completion response") from e
    if choice.get("finish_reason") == "length":
        raise OutputTruncatedError(f"{name}: output truncated (finish_reason=length)")
    if not isinstance(content, str):
        raise PermanentBackendError(f"{name}: chat completion has no text content")
    usage = data.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    return ChatResponse(
        content=content,
        tokens_in=_count(usage.get("prompt_tokens")),
        tokens_out=_count(usage.get("completion_tokens")),
        latency_ms=latency_ms,
        reasoning=_reasoning(choice["message"]),
    )


# vLLM names the field `reasoning` (formerly `reasoning_content`, as DeepSeek's API and others do)
_REASONING_FIELDS = ("reasoning", "reasoning_content")


def _reasoning(message: dict[str, Any]) -> str | None:
    """The reasoning a server returned beside the content, or None (CRL-140)."""
    for name in _REASONING_FIELDS:
        value = message.get(name)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _count(value: object) -> int | None:
    """A token count, or None when a server reports something that is not an integer."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None
