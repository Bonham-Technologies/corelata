"""In-process Backend for tests: scripted faults first, synthetic answers otherwise."""

import json
from collections import defaultdict, deque

from corelata.llm.payload import parse_input
from corelata.llm.types import ChatRequest, ChatResponse, PermanentBackendError, ScoreRequest
from corelata.testing.synthetic import (
    capped_prompt_tokens,
    synthetic_embeddings,
    synthetic_rerank,
    synthetic_response,
    synthetic_window,
)

Scripted = str | BaseException


class FakeBackend:
    def __init__(
        self,
        name: str = "fake",
        models: tuple[str, ...] = ("fake-model",),
        *,
        truncate_at: int | None = None,
        reported_windows: dict[str, int] | None = None,
        cap_prompt_tokens: int | None = None,
    ) -> None:
        self.name = name
        self._models = list(models)
        # CRL-211: the window probe's prompt is cut silently past this many words, and these are
        # the windows the server reports, as `OpenAICompatBackend.reported_windows`
        self.truncate_at = truncate_at
        self.reported_windows = dict(reported_windows or {})
        # CRL-239: every other reply reports at most this many prompt tokens, as a server that
        # cuts a longer prompt without an error does
        self.cap_prompt_tokens = cap_prompt_tokens
        self._scripts: dict[str, deque[Scripted]] = defaultdict(deque)
        self.requests: list[ChatRequest] = []
        self.score_requests: list[tuple[str, ScoreRequest]] = []  # CRL-171: (endpoint, request)
        self.closed = False

    def script(self, task: str, *items: Scripted) -> None:
        """Queue raw replies (str) or exceptions to raise for the next calls of `task`."""
        self._scripts[task].extend(items)

    async def chat(self, request: ChatRequest) -> ChatResponse:
        self.requests.append(request)
        payload = parse_input([m.model_dump() for m in request.messages])
        texts = [m.content for m in request.messages]
        queue = self._scripts.get(payload["task"])
        if queue:
            item = queue.popleft()
            if isinstance(item, BaseException):
                raise item
            counted = capped_prompt_tokens(texts, self.cap_prompt_tokens)
            return ChatResponse(content=item, tokens_in=counted, tokens_out=1)
        if payload["task"] == "window":
            echo, counted = synthetic_window(texts, payload, self.truncate_at)
            return ChatResponse(content=json.dumps(echo), tokens_in=counted, tokens_out=10)
        content = json.dumps(synthetic_response(payload), ensure_ascii=False)
        counted = capped_prompt_tokens(texts, self.cap_prompt_tokens)
        return ChatResponse(content=content, tokens_in=counted, tokens_out=10)

    def _scripted(self, task: str) -> None:
        queue = self._scripts.get(task)
        if queue:
            item = queue.popleft()
            raise item if isinstance(item, BaseException) else PermanentBackendError(item)

    async def embeddings(self, request: ScoreRequest) -> list[list[float]]:
        """CRL-171: scripted faults (task `embeddings`), else the synthetic embeddings."""
        self.score_requests.append(("embeddings", request))
        self._scripted("embeddings")
        try:
            return synthetic_embeddings([request.query, *request.documents])
        except ValueError as e:
            raise PermanentBackendError(f"{self.name}: HTTP 400: {e}") from e

    async def rerank(self, request: ScoreRequest) -> list[float]:
        """CRL-171: scripted faults (task `rerank`), else the synthetic rerank scores."""
        self.score_requests.append(("rerank", request))
        self._scripted("rerank")
        try:
            return synthetic_rerank(request.query, request.documents)
        except ValueError as e:
            raise PermanentBackendError(f"{self.name}: HTTP 400: {e}") from e

    async def list_models(self) -> list[str]:
        return list(self._models)

    async def aclose(self) -> None:
        self.closed = True
