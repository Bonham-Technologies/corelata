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
from corelata.schema.challenge import CHALLENGER_ROLE

# The degradation line's prefix (`metadata.degradations`, docs/trace-format.md).
PROMPT_CUT = "prompt cut by the model server"
BYTES_PER_TOKEN = 4
FLOOR_TOKENS = 2048
CAP_BAND = 0.05
CUT_RATIO = 0.5


def estimated_tokens(prompt_bytes: int) -> int:
    return math.ceil(prompt_bytes / BYTES_PER_TOKEN)


def _plateaus(sizes: Iterable[PromptSize]) -> dict[tuple[str, str], str]:
    """The line of each (model, backend) whose counts form a plateau."""
    counted: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for s in sizes:
        if s.tokens_in is not None and s.tokens_in > 0:
            key = (s.model, s.backend)
            counted.setdefault(key, []).append((s.tokens_in, estimated_tokens(s.prompt_bytes)))
    lines: dict[tuple[str, str], str] = {}
    for (model, backend), calls in counted.items():
        top = max(n for n, _ in calls)
        plateau = [
            est
            for n, est in calls
            if est >= FLOOR_TOKENS and n >= (1 - CAP_BAND) * top and n < CUT_RATIO * est
        ]
        if len(plateau) >= 2:
            lines[model, backend] = (
                f"{PROMPT_CUT}: {model} counted ~{top} tokens on {len(plateau)} prompts of "
                f"{min(plateau)}+ tokens; raise the server's context length"
            )
    return lines


def cut_servers(
    sizes: Iterable[PromptSize], stored: Iterable[PromptSize] = ()
) -> dict[tuple[str, str], str]:
    """The line of each (model, backend) that cut this run's prompts, or those behind the
    summaries it read from an earlier run (`stored`, CRL-338). The run's own calls are judged
    alone first: a stored count from before a server's context length was lowered would raise the
    largest count and hide the plateau. The challenger's prompts are left out, since nothing it
    does changes the report (CRL-280)."""
    own = [s for s in sizes if s.role != CHALLENGER_ROLE]
    earlier = list(stored)
    return _plateaus([*own, *earlier]) | _plateaus(earlier) | _plateaus(own)


def prompt_cut_lines(sizes: Iterable[PromptSize], stored: Iterable[PromptSize] = ()) -> list[str]:
    """`cut_servers`' lines, sorted by model, then backend."""
    return [line for _, line in sorted(cut_servers(sizes, stored).items())]
