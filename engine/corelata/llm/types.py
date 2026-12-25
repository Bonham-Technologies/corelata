"""The Backend protocol: the only way Corelata talks to models."""

from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from corelata.config import StructuredOutput


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    model: str
    messages: list[ChatMessage]
    schema_name: str
    json_schema: dict[str, Any]
    structured_output: StructuredOutput
    temperature: float = 0.2
    max_tokens: int | None = None
    # the model's `request_extra`, merged into the request body as given (CRL-140)
    extra: dict[str, Any] = Field(default_factory=dict)


class ChatResponse(BaseModel):
    content: str
    tokens_in: int | None = None
    tokens_out: int | None = None
    latency_ms: int = 0
    # what the server returned beside the content as the model's reasoning (CRL-140)
    reasoning: str | None = None


class BackendError(Exception):
    """A model call failed."""


class TransientBackendError(BackendError):
    """Worth retrying: timeouts, connection failures, HTTP 429 and 5xx, and a reply that broke
    off. `outage` (CRL-314): the server is down or busy (all but the last), so
    `retry.outage_wait_s` applies. `retry_after_s`: the seconds a 429 or 503 asked the caller to
    wait (`Retry-After`), when it did."""

    def __init__(
        self, message: str, *, outage: bool = False, retry_after_s: float | None = None
    ) -> None:
        super().__init__(message)
        self.outage = outage
        self.retry_after_s = retry_after_s


class PermanentBackendError(BackendError):
    """Retrying the same request will not help."""


class ContextOverflowError(PermanentBackendError):
    """The prompt exceeded the model's context window."""


class OutputTruncatedError(PermanentBackendError):
    """The model stopped because it hit its output token limit."""


class Backend(Protocol):
    name: str

    async def chat(self, request: ChatRequest) -> ChatResponse: ...

    async def list_models(self) -> list[str]: ...

    async def aclose(self) -> None: ...


class ScoreRequest(BaseModel):
    """One request of the optional ranker role (CRL-171): `query` (the value statement) against
    `documents` (unit texts), to an embeddings or a rerank endpoint. `extra` is the model's
    `request_extra`, merged into the body under Corelata's own keys."""

    model: str
    query: str
    documents: list[str]
    extra: dict[str, Any] = Field(default_factory=dict)


class RankingBackend(Protocol):
    """What a backend needs for the ranker role (CRL-171), beside `Backend`. The OpenAI-compatible
    backend has both; a plugin kind without them cannot serve a ranker, and a run falls back to
    lexical weighting."""

    async def embeddings(self, request: ScoreRequest) -> list[list[float]]:
        """The query's vector first, then one per document, in order."""
        ...

    async def rerank(self, request: ScoreRequest) -> list[float]:
        """One relevance score per document, in document order."""
        ...


# The request was too big for the model: the caller should send less (spec §7.2).
OVERSIZE_ERRORS: tuple[type[Exception], ...] = (ContextOverflowError, OutputTruncatedError)
