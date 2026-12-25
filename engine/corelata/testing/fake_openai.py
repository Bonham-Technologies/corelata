"""A tiny OpenAI-compatible HTTP server (stdlib only) answering with the synthetic responder.
Used by integration tests, by `corelata fake-openai`, and by the demo stack (compose.demo.yaml),
which keeps no request log."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal

from corelata.llm.payload import parse_input
from corelata.testing.synthetic import (
    capped_prompt_tokens,
    chat_completion,
    synthetic_embeddings,
    synthetic_rerank,
    synthetic_response,
    synthetic_window,
)

# CRL-171: the ranker's endpoints, as vLLM (`/v1/embeddings`, `/rerank`, `/v1/rerank`,
# `/v2/rerank`) and llama.cpp (`/reranking`) serve them
_EMBEDDINGS = ("/embeddings",)
_RERANK = ("/rerank", "/reranking")

# CRL-140: how a reasoning model's server returns its reasoning. `reasoning` (vLLM now) and
# `reasoning_content` (vLLM before, DeepSeek's API) are fields beside the content; `think` is a
# leading <think> block in the content, as a server without a reasoning parser sends it.
ReasoningMode = Literal["reasoning", "reasoning_content", "think"]
REASONING_MODES: tuple[ReasoningMode, ...] = ("reasoning", "reasoning_content", "think")
# braces on purpose: a reply whose <think> block holds some must still parse at the first turn
FAKE_REASONING = 'The units support the statement; reply as {"verdict": ...}, nothing else {}.'
# CRL-148: a streamed reply's text arrives in pieces of this many characters
CHUNK_CHARS = 16


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    models: list[str]
    context_window: int | None
    truncate_at: int | None
    reported_window: int | None
    cap_prompt_tokens: int | None
    fail_status: int | None
    fail_after: int
    outage_s: float
    outage_after: int
    outage_status: int | None
    outage_retry_after: str | None
    outage_from: float | None
    posts: int
    refused: int
    chats: int
    requests: list[dict[str, Any]]
    keep_requests: bool
    delay_s: float
    needs_repair: bool
    reasoning: ReasoningMode | None
    chunk_delay_s: float
    chunk_chars: int
    disconnects: int
    lock: threading.Lock
    in_flight: int
    max_in_flight: int


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path.rstrip("/").endswith("/models"):
            data: list[dict[str, Any]] = [{"id": m, "object": "model"} for m in self.server.models]
            if self.server.reported_window is not None:  # CRL-211: as vLLM lists it
                for entry in data:
                    entry["max_model_len"] = self.server.reported_window
            self._send(200, {"object": "list", "data": data})
        else:
            self._send(404, {"error": {"message": f"no route {self.path}"}})

    def do_POST(self) -> None:
        path = self.path.rstrip("/")
        if not path.endswith(("/chat/completions", *_EMBEDDINGS, *_RERANK)):
            self._send(404, {"error": {"message": f"no route {self.path}"}})
            return
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        if self._down():
            self._refuse()
            return
        if not path.endswith("/chat/completions"):
            with self.server.lock:
                if self.server.keep_requests:
                    self.server.requests.append(body)
            self._score(path, body)
            return
        with self.server.lock:
            if self.server.keep_requests:
                self.server.requests.append(body)
            self.server.in_flight += 1
            self.server.max_in_flight = max(self.server.max_in_flight, self.server.in_flight)
        try:
            if self.server.delay_s:
                time.sleep(self.server.delay_s)
            self._reply(body)
        finally:
            with self.server.lock:
                self.server.in_flight -= 1

    def _down(self) -> bool:
        """CRL-314: whether the rehearsed outage is on. It starts with the first request after
        `outage_after` answered ones and is over `outage_s` seconds later, for good."""
        with self.server.lock:
            self.server.posts += 1
            if not self.server.outage_s or self.server.posts <= self.server.outage_after:
                return False
            now = time.monotonic()
            if self.server.outage_from is None:
                self.server.outage_from = now
            down = now < self.server.outage_from + self.server.outage_s
            self.server.refused += down
            return down

    def _refuse(self) -> None:
        """The outage's answer: `outage_status` with its `Retry-After`, or no answer at all, the
        connection closed as by a server that is being restarted."""
        if self.server.outage_status is None:
            self.close_connection = True
            return
        headers = {}
        if self.server.outage_retry_after is not None:
            headers["Retry-After"] = self.server.outage_retry_after
        message = "fake: the model is loading"
        self._send(self.server.outage_status, {"error": {"message": message}}, headers)

    def _reply(self, body: dict[str, Any]) -> None:
        with self.server.lock:
            self.server.chats += 1
            failing = (
                self.server.fail_status is not None and self.server.chats > self.server.fail_after
            )
        if failing:  # CRL-250: a key that is refused, or whose credit runs out
            message = "fake: this key cannot pay for more requests"
            self._send(self.server.fail_status or 0, {"error": {"message": message}})
            return
        window = self.server.context_window
        chars = sum(len(m.get("content") or "") for m in body.get("messages", []))
        if window is not None and chars / 2 > window:
            self._send(
                400,
                {"error": {"message": f"This model's maximum context length is {window} tokens"}},
            )
            return
        texts = [m.get("content") or "" for m in body.get("messages", [])]
        # CRL-239: the prompt's realistic count, at most `cap_prompt_tokens`; the window probe
        # counts in words (CRL-211)
        counted = capped_prompt_tokens(texts, self.server.cap_prompt_tokens)
        try:
            payload = parse_input(body["messages"])
            if payload.get("task") == "window":
                echo, counted = synthetic_window(texts, payload, self.server.truncate_at)
            else:
                echo = synthetic_response(payload)
            content = json.dumps(echo, ensure_ascii=False)
        except (ValueError, KeyError) as e:
            self._send(400, {"error": {"message": str(e)}})
            return
        first_turn = not any(m.get("role") == "assistant" for m in body["messages"])
        task = payload.get("task")
        if self.server.needs_repair and first_turn and task not in ("ping", "window"):
            # R-M15-5 rehearsal: a model whose first reply never parses and whose repaired one
            # does; `{}` lacks a required field of every structured output
            content = "{}"
        reason = "length" if body.get("max_tokens") == 1 else "stop"
        mode = self.server.reasoning
        template = body.get("chat_template_kwargs")
        if isinstance(template, dict) and template.get("enable_thinking") is False:
            mode = None  # Qwen3's switch, sent through models.<key>.request_extra
        if mode == "think":
            content = f"<think>\n{FAKE_REASONING}\n</think>\n\n{content}"
        completion = chat_completion(content, finish_reason=reason, prompt_tokens=counted)
        if mode in ("reasoning", "reasoning_content"):
            completion["choices"][0]["message"][mode] = FAKE_REASONING
        if body.get("stream") is True:
            self._stream(completion, body)
        else:
            self._send(200, completion)

    def _stream(self, completion: dict[str, Any], body: dict[str, Any]) -> None:
        """The completion as server-sent events, as vLLM sends them (CRL-148): a role chunk,
        the reasoning and then the content in pieces, a finish chunk, the usage when the request
        asks `stream_options.include_usage`, and `[DONE]`. A client that hangs up mid-stream
        is counted in `disconnects`."""
        choice = completion["choices"][0]
        message = choice["message"]
        base = {"id": completion["id"], "object": "chat.completion.chunk", "model": body["model"]}
        deltas: list[dict[str, Any]] = [{"role": "assistant", "content": ""}]
        for field in ("reasoning", "reasoning_content", "content"):
            text = message.get(field) or ""
            size = self.server.chunk_chars
            deltas += [{field: text[i : i + size]} for i in range(0, len(text), size)]
        chunks = [
            {**base, "choices": [{"index": 0, "delta": d, "finish_reason": None}]} for d in deltas
        ]
        finish = {"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}
        chunks.append({**base, "choices": [finish]})
        options = body.get("stream_options")
        if isinstance(options, dict) and options.get("include_usage") is True:
            chunks.append({**base, "choices": [], "usage": completion["usage"]})
        events = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
        events.append("data: [DONE]\n\n")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            for event in events:
                if self.server.chunk_delay_s:
                    time.sleep(self.server.chunk_delay_s)
                self.wfile.write(event.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            with self.server.lock:
                self.server.disconnects += 1
            self.close_connection = True

    def _score(self, path: str, body: dict[str, Any]) -> None:
        """CRL-171: OpenAI's embeddings shape, or the Cohere rerank shape vLLM and llama.cpp
        share, from the synthetic ranker."""
        try:
            if path.endswith(_EMBEDDINGS):
                inputs = body["input"]
                texts = [inputs] if isinstance(inputs, str) else list(inputs)
                data = [
                    {"object": "embedding", "index": i, "embedding": v}
                    for i, v in enumerate(synthetic_embeddings(texts))
                ]
                reply: dict[str, Any] = {"object": "list", "data": data}
            else:
                scores = synthetic_rerank(body["query"], list(body["documents"]))
                top = body.get("top_n") or len(scores)
                order = sorted(range(len(scores)), key=lambda i: -scores[i])[:top]
                reply = {"results": [{"index": i, "relevance_score": scores[i]} for i in order]}
        except (ValueError, KeyError, TypeError) as e:
            self._send(400, {"error": {"message": str(e)}})
            return
        reply["usage"] = {"prompt_tokens": 10, "total_tokens": 10}
        self._send(200, reply)

    def _send(
        self, status: int, obj: dict[str, Any], headers: dict[str, str] | None = None
    ) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class FakeOpenAIServer:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        models: tuple[str, ...] = ("fake-model",),
        context_window: int | None = None,
        delay_s: float = 0.0,
        keep_requests: bool = True,
        needs_repair: bool = False,
        reasoning: ReasoningMode | None = None,
        chunk_delay_s: float = 0.0,
        chunk_chars: int = CHUNK_CHARS,
        truncate_at: int | None = None,
        reported_window: int | None = None,
        cap_prompt_tokens: int | None = None,
        fail_status: int | None = None,
        fail_after: int = 0,
        outage_s: float = 0.0,
        outage_after: int = 0,
        outage_status: int | None = None,
        outage_retry_after: str | None = None,
    ) -> None:
        self._server = _Server((host, port), _Handler)
        self._server.models = list(models)
        self._server.context_window = context_window
        # CRL-211: cut the window probe's prompt to its last `truncate_at` words without an
        # error (Ollama past its window), and list `max_model_len` (vLLM's reported window)
        self._server.truncate_at = truncate_at
        self._server.reported_window = reported_window
        # CRL-239: report at most this many prompt tokens, as a server that cuts a longer prompt
        # without an error does (the window probe excepted)
        self._server.cap_prompt_tokens = cap_prompt_tokens
        # CRL-250: answer every chat request after the first `fail_after` with this HTTP status
        # (401 a refused key, 402 a spent credit), as a capped bake-off key does
        self._server.fail_status = fail_status
        self._server.fail_after = fail_after
        # CRL-314: be down for `outage_s` seconds from the first request after `outage_after`
        # answered ones: drop the connection, or answer `outage_status` (429, 503) with
        # `outage_retry_after` as its `Retry-After`; then answer again
        self._server.outage_s = outage_s
        self._server.outage_after = outage_after
        self._server.outage_status = outage_status
        self._server.outage_retry_after = outage_retry_after
        self._server.outage_from = None
        self._server.posts = 0
        self._server.refused = 0
        self._server.chats = 0
        self._server.requests = []
        self._server.keep_requests = keep_requests
        self._server.delay_s = delay_s
        self._server.needs_repair = needs_repair
        self._server.reasoning = reasoning
        self._server.chunk_delay_s = chunk_delay_s
        self._server.chunk_chars = chunk_chars
        self._server.disconnects = 0
        self._server.lock = threading.Lock()
        self._server.in_flight = 0
        self._server.max_in_flight = 0
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self._server.requests

    @property
    def refused(self) -> int:
        """How many requests the rehearsed outage turned away (CRL-314)."""
        return self._server.refused

    @property
    def cap_prompt_tokens(self) -> int | None:
        return self._server.cap_prompt_tokens

    @property
    def max_in_flight(self) -> int:
        """The most chat requests the server has handled at the same time."""
        return self._server.max_in_flight

    @property
    def chunk_delay_s(self) -> float:
        """The wait before each chunk of a streamed reply (CRL-148)."""
        return self._server.chunk_delay_s

    @property
    def chunk_chars(self) -> int:
        return self._server.chunk_chars

    @property
    def disconnects(self) -> int:
        """How many clients hung up while their streamed reply was being sent (CRL-148)."""
        return self._server.disconnects

    def start(self) -> "FakeOpenAIServer":
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def serve_forever(self) -> None:  # pragma: no cover - blocks until interrupted (CLI only)
        """Blocking variant for the CLI."""
        self._server.serve_forever()

    def stop(self) -> None:
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join()
            self._thread = None
        self._server.server_close()  # also releases the socket when never started (CLI path)

    def __enter__(self) -> "FakeOpenAIServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
