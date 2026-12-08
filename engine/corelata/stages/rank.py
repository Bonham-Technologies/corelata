"""The optional ranker role (CRL-171): the run's own units scored against the value statement by
the customer's embeddings or rerank server, so the gate reads the passages that matter even when
they use other words, and the writer reads a digested source's best passages in full.

Only the run's own sources are scored, once per run, and nothing is kept between runs: Corelata is
not a search engine over the customer's holdings (spec §2.3). A ranker that fails or times out
(after the run's retry policy) leaves the run on a BM25-style lexical weighting of the same
units, recorded as a degradation; the run still delivers."""

import asyncio
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from corelata.config import CorelataConfig, ModelConfig, ModelKind
from corelata.llm.retry import RetryPolicy, call_with_retry
from corelata.llm.types import Backend, PermanentBackendError, ScoreRequest
from corelata.schema import Source
from corelata.schema.ranking import RankingOutput
from corelata.stages.context import estimate_tokens
from corelata.text import key_terms

# BM25's usual constants: term-frequency saturation and length normalisation.
BM25_K1 = 1.2
BM25_B = 0.75
# Tokens kept free of a document's text for the query and the server's own framing.
QUERY_MARGIN_TOKENS = 64
MIN_DOCUMENT_BYTES = 256
_WORDS = re.compile(r"\w+")


@dataclass
class Ranking:
    """Every unit's score for this run, keyed by ref; higher is more relevant."""

    model: str
    kind: Literal["embeddings", "rerank"]
    method: Literal["ranker", "lexical"]
    scores: dict[str, float] = field(default_factory=dict)
    error: str | None = None

    def output(self) -> RankingOutput:
        return RankingOutput(
            model=self.model,
            kind=self.kind,
            method=self.method,
            units=len(self.scores),
            error=self.error,
        )


def lexical_scores(statement: str, texts: dict[str, str]) -> dict[str, float]:
    """A BM25-style weighting of each text against the statement's key terms (`text.key_terms`),
    over the run's own units as the corpus. A term counts where the unit's casefolded text
    contains it, as the default overlap does, so `sanction` still finds `sanctions`."""
    terms = key_terms(statement)
    folded = {ref: text.casefold() for ref, text in texts.items()}
    lengths = {ref: max(1, len(_WORDS.findall(text))) for ref, text in folded.items()}
    n = len(folded)
    average = sum(lengths.values()) / n if n else 1.0
    idf = {}
    for term in terms:
        having = sum(1 for text in folded.values() if term in text)
        idf[term] = math.log(1 + (n - having + 0.5) / (having + 0.5))
    scores: dict[str, float] = {}
    for ref, text in folded.items():
        norm = BM25_K1 * (1 - BM25_B + BM25_B * lengths[ref] / average)
        score = 0.0
        for term in terms:
            tf = text.count(term)
            if tf:
                score += idf[term] * tf * (BM25_K1 + 1) / (tf + norm)
        scores[ref] = score
    return scores


def clip(text: str, max_bytes: int) -> str:
    """`text` cut to at most `max_bytes` of UTF-8, never inside a character."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", errors="ignore")


def document_bytes(model: ModelConfig, query: str) -> int:
    """How much of a unit's text one request may carry: the model's window, less the query and a
    margin, at the model's bytes per token. A longer unit is scored on its beginning, so a long
    paragraph cannot make the server refuse the batch."""
    query_tokens = estimate_tokens(query, model.bytes_per_token)
    tokens = model.context_window - query_tokens - QUERY_MARGIN_TOKENS
    return max(MIN_DOCUMENT_BYTES, int(tokens * model.bytes_per_token))


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        raise PermanentBackendError("embeddings of different lengths")
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return 0.0 if norm == 0 else sum(x * y for x, y in zip(a, b, strict=True)) / norm


async def score_batch(
    backend: Backend, model_key: str, model: ModelConfig, query: str, documents: list[str]
) -> list[float]:
    """One embeddings or rerank request for `documents`, one score each, in order. `corelata
    doctor` probes the ranker with this call, so the probe sends what a run sends."""
    method = "embeddings" if model.kind is ModelKind.EMBEDDINGS else "rerank"
    call = getattr(backend, method, None)
    if call is None:
        raise PermanentBackendError(f"{backend.name}: this backend kind cannot serve {method}")
    limit = document_bytes(model, query)
    request = ScoreRequest(
        model=model.name or model_key,
        query=query,
        documents=[clip(d, limit) for d in documents],
        extra=dict(model.request_extra),
    )
    if model.kind is ModelKind.EMBEDDINGS:
        vectors = await call(request)
        scores = [cosine(vectors[0], v) for v in vectors[1:]]
    else:
        scores = await call(request)
    if len(scores) != len(documents):
        raise PermanentBackendError(
            f"{backend.name}: {method} returned {len(scores)} scores for {len(documents)} documents"
        )
    if not all(math.isfinite(s) for s in scores):
        raise PermanentBackendError(f"{backend.name}: {method} returned a score that is not finite")
    return scores


async def rank_units(
    cfg: CorelataConfig,
    backends: dict[str, Backend],
    statement: str,
    sources: list[Source],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Ranking:
    """Every unit of `sources` (the text the models may read: hidden units are not among them)
    scored by `roles.ranker`, in batches of `pipeline.ranking.batch_units` sent concurrently up to
    the backend's `max_concurrency`. Any batch that still fails after the retry policy, or a
    backend that cannot score, leaves every unit on `lexical_scores` with the error recorded."""
    assert cfg.roles.ranker is not None
    key = cfg.roles.ranker.model
    model = cfg.models[key]
    kind: Literal["embeddings", "rerank"] = (
        "embeddings" if model.kind is ModelKind.EMBEDDINGS else "rerank"
    )
    texts = {ref: unit.text for s in sources for ref, unit in zip(s.refs(), s.units, strict=True)}
    refs = list(texts)
    size = cfg.pipeline.ranking.batch_units
    batches = [refs[i : i + size] for i in range(0, len(refs), size)]
    policy = RetryPolicy.from_config(cfg.retry)
    model_id = model.name or key
    tasks: list[asyncio.Task[list[float]]] = []
    try:
        backend = backends[model.backend]

        async def one(batch: list[str]) -> list[float]:
            return await call_with_retry(
                lambda: score_batch(backend, key, model, statement, [texts[r] for r in batch]),
                policy,
                sleep=sleep,
            )

        # The first batch that fails decides the fallback, so the rest are cancelled at once
        # instead of each spending the retry policy on a dead server. Not a task group: on
        # Python 3.12 one cancels the run's own task when a batch fails, which can turn a cancel
        # of the run into a fallback and leaves a cancel request on the run's task.
        tasks = [asyncio.ensure_future(one(b)) for b in batches]
        try:
            if tasks:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        finally:
            await _settle(tasks)
        if (failure := _first_failure(tasks)) is not None:
            raise failure
    except Exception as e:  # noqa: BLE001 - whatever the ranker did, the run goes on (CRL-171)
        return Ranking(
            model=model_id,
            kind=kind,
            method="lexical",
            scores=lexical_scores(statement, texts),
            error=str(e) or type(e).__name__,
        )
    scores: dict[str, float] = {}
    for batch, task in zip(batches, tasks, strict=True):
        scores.update(zip(batch, task.result(), strict=True))
    return Ranking(model=model_id, kind=kind, method="ranker", scores=scores)


async def _settle(tasks: list[asyncio.Task[list[float]]]) -> None:
    """Cancel the batches still running and wait until every one has ended, through a cancel of
    the run too, so no request outlives the stage; such a cancel is raised once they have ended."""
    for task in tasks:
        task.cancel()
    cancelled: asyncio.CancelledError | None = None
    while not all(task.done() for task in tasks):
        try:
            await asyncio.wait(tasks)
        except asyncio.CancelledError as e:
            cancelled = e
    if cancelled is not None:
        raise cancelled


def _first_failure(tasks: list[asyncio.Task[list[float]]]) -> BaseException | None:
    """The error of the first batch in document order that failed, if one did; every task has
    ended, and those cancelled have none. Every error is read, so none is reported unretrieved."""
    errors = [t.exception() for t in tasks if not t.cancelled()]
    return next((e for e in errors if e is not None), None)
