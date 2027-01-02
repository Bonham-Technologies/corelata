"""CRL-239: a model whose server counts every large prompt at the same cap is flagged."""

import pytest

from corelata.llm.agent import PromptSize
from corelata.llm.prompt_cut import (
    BYTES_PER_TOKEN,
    FLOOR_TOKENS,
    PROMPT_CUT,
    cut_servers,
    estimated_tokens,
    prompt_cut_lines,
)

EST = 10000 * BYTES_PER_TOKEN  # the bytes of a prompt estimated at 10000 tokens


def _size(tokens_in, prompt_bytes=EST, *, model="m", backend="b", role="writer"):
    return PromptSize(
        backend=backend, model=model, role=role, prompt_bytes=prompt_bytes, tokens_in=tokens_in
    )


def _line(model: str, top: int, n: int, est: int) -> str:
    return (
        f"{PROMPT_CUT}: {model} counted ~{top} tokens on {n} prompts of {est}+ tokens; "
        "raise the server's context length"
    )


@pytest.mark.parametrize(
    ("sizes", "expected"),
    [
        pytest.param(
            [_size(4096), _size(4090), _size(4100)], [_line("m", 4100, 3, 10000)], id="plateau"
        ),
        pytest.param([_size(4096)], [], id="one-capped-call"),
        pytest.param(
            [_size(500, 4000), _size(500, 4000), _size(500, 4000)], [], id="under-the-floor"
        ),
        pytest.param([_size(300), _size(1500), _size(2900)], [], id="all-warm-varied"),
        pytest.param([_size(4096), _size(40)], [], id="cold-then-tiny-repair"),
        pytest.param([_size(None), _size(None), _size(0), _size(0)], [], id="none-and-zero"),
        pytest.param(
            [_size(9900), _size(10000), _size(10010)], [], id="counted-about-the-estimate"
        ),
        pytest.param(
            [_size(4096), _size(4096), _size(9000, model="n"), _size(8800, model="n")],
            [_line("m", 4096, 2, 10000)],
            id="two-models-one-cut",
        ),
        pytest.param(
            [_size(4096, backend="b"), _size(4096, backend="c")],
            [],
            id="same-name-two-backends-apart",
        ),
        pytest.param(
            [_size(4096, role="writer"), _size(4096, role="auditor")],
            [_line("m", 4096, 2, 10000)],
            id="one-line-across-roles",
        ),
        pytest.param(
            [_size(4096), _size(4096), _size(4096, EST * 5)],
            [_line("m", 4096, 3, 10000)],
            id="smallest-estimate-named",
        ),
        pytest.param(
            # the zero and None counts are dropped before the top is taken
            [_size(None), _size(0), _size(1000), _size(990)],
            [_line("m", 1000, 2, 10000)],
            id="dropped-counts-ignored",
        ),
    ],
)
def test_prompt_cut_lines(sizes, expected):
    assert prompt_cut_lines(sizes) == expected


def test_a_plateau_in_the_band_of_the_top_count_only():
    """Two calls at the cap and a warm one a little lower: only those within 5% of the top."""
    sizes = [_size(4000), _size(3801), _size(3799)]
    assert prompt_cut_lines(sizes) == [_line("m", 4000, 2, 10000)]


def test_a_count_of_half_the_estimate_is_not_a_cut():
    est_8000 = 8000 * BYTES_PER_TOKEN
    assert prompt_cut_lines([_size(4000, est_8000), _size(4000, est_8000)]) == []
    halved = [_size(3999, est_8000), _size(3999, est_8000)]
    assert prompt_cut_lines(halved) == [_line("m", 3999, 2, 8000)]


def test_the_floor_counts_four_bytes_a_token_rounded_up():
    assert estimated_tokens(FLOOR_TOKENS * 4) == FLOOR_TOKENS
    assert estimated_tokens(FLOOR_TOKENS * 4 - 3) == FLOOR_TOKENS  # rounds up
    assert estimated_tokens(FLOOR_TOKENS * 4 - 4) == FLOOR_TOKENS - 1
    at_floor = [_size(100, FLOOR_TOKENS * 4 - 3), _size(100, FLOOR_TOKENS * 4 - 3)]
    under = [_size(100, FLOOR_TOKENS * 4 - 4), _size(100, FLOOR_TOKENS * 4 - 4)]
    assert prompt_cut_lines(at_floor) == [_line("m", 100, 2, FLOOR_TOKENS)]
    assert prompt_cut_lines(under) == []


def test_lines_are_sorted_by_model_then_backend():
    sizes = [
        _size(1000, model="zeta", backend="a"),
        _size(1000, model="zeta", backend="a"),
        _size(1000, model="alpha", backend="z"),
        _size(1000, model="alpha", backend="z"),
        _size(1000, model="alpha", backend="b"),
        _size(1000, model="alpha", backend="b"),
    ]
    lines = prompt_cut_lines(sizes)
    assert lines == [
        _line("alpha", 1000, 2, 10000),
        _line("alpha", 1000, 2, 10000),
        _line("zeta", 1000, 2, 10000),
    ]


def test_no_sizes_no_lines():
    assert prompt_cut_lines([]) == []


@pytest.mark.parametrize(
    ("own", "stored", "expected"),
    [
        pytest.param([], [_size(4096)] * 2, [_line("m", 4096, 2, 10000)], id="only-the-stored"),
        pytest.param(
            [_size(4096)] * 2, [_size(9000)] * 2, [_line("m", 4096, 2, 10000)], id="cut-since"
        ),
        pytest.param(
            [_size(9000)] * 2, [_size(4096)] * 2, [_line("m", 4096, 2, 10000)], id="cut-before"
        ),
        pytest.param([_size(4096)], [_size(4096)], [_line("m", 4096, 2, 10000)], id="together"),
        pytest.param([_size(9000)] * 2, [_size(9100)] * 2, [], id="neither"),
        pytest.param([_size(4096)], [_size(4096, model="n")], [], id="another-model"),
    ],
)
def test_the_counts_behind_reused_summaries_are_judged_too(own, stored, expected):
    """CRL-338: alone, with the run's own and apart from them, so neither side hides the other's
    cut; the run's own line wins."""
    assert prompt_cut_lines(own, stored) == expected
    assert list(cut_servers(own, stored).values()) == expected


def test_the_challengers_prompts_raise_no_line():
    assert prompt_cut_lines([_size(4096, role="challenger")] * 3) == []
