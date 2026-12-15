"""CRL-239: a model server that cuts prompts without an error, seen from a run's own calls.

A server whose context length is below the configured `context_window` (Ollama's default, a
llama.cpp `-c` lower than configured) reads only part of a long prompt and reports the tokens it
read. A model is flagged on a plateau: two or more of its calls whose prompts are estimated at
`FLOOR_TOKENS` or more (a generous `BYTES_PER_TOKEN`) and whose reported counts sit within
`CAP_BAND` of the model's largest count and under `CUT_RATIO` of their estimate (R-CRL239-1).
Missing and zero counts never count; warm-cache counts vary, so they do not form a plateau."""

import math
from collections.abc import Iterable

from corelata.llm.agent import PromptSize

# The degradation line's prefix (`metadata.degradations`, docs/trace-format.md).
PROMPT_CUT = "prompt cut by the model server"
BYTES_PER_TOKEN = 4
FLOOR_TOKENS = 2048
CAP_BAND = 0.05
CUT_RATIO = 0.5


def estimated_tokens(prompt_bytes: int) -> int:
    return math.ceil(prompt_bytes / BYTES_PER_TOKEN)


def prompt_cut_lines(sizes: Iterable[PromptSize]) -> list[str]:
    """One line per (backend, model) whose counts form a plateau, sorted by model, then
    backend."""
    counted: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for s in sizes:
        if s.tokens_in is not None and s.tokens_in > 0:
            key = (s.model, s.backend)
            counted.setdefault(key, []).append((s.tokens_in, estimated_tokens(s.prompt_bytes)))
    lines = []
    for (model, _), calls in sorted(counted.items()):
        top = max(n for n, _ in calls)
        plateau = [
            est
            for n, est in calls
            if est >= FLOOR_TOKENS and n >= (1 - CAP_BAND) * top and n < CUT_RATIO * est
        ]
        if len(plateau) >= 2:
            lines.append(
                f"{PROMPT_CUT}: {model} counted ~{top} tokens on {len(plateau)} prompts of "
                f"{min(plateau)}+ tokens; raise the server's context length"
            )
    return lines
