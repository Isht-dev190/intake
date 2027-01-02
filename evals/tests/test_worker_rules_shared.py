"""Rules the eval shares with the extract worker by importing them, not by keeping a copy:
the cut-reply rule (follow-up 258: `intake_api.extract.context_full`, `CONTEXT_FULL_SHARE`,
`OUTPUT_LIMIT_REASONS`) and the Ollama URL rule (follow-up 218:
`intake_api.providers.ollama_url_problem`, a `ProviderSettings` validator). Synthetic values
only."""

from __future__ import annotations

from decimal import Decimal

import pytest

from intake_api import extract, providers
from intake_api.providers import Completion
from intake_evals import adapters


def _output(input_tokens: int | None, output_tokens: int | None) -> adapters.CachedOutput:
    return adapters.CachedOutput(
        adapters.FIRST,
        "0" * 64,
        "2026-12-29",
        0.1,
        "{}",
        "stop",
        None,
        "m",
        None,
        input_tokens,
        output_tokens,
        "0",
    )


def _completion(input_tokens: int | None, output_tokens: int | None) -> Completion:
    return Completion(
        text="{}",
        data={},
        model_requested="m",
        model_served="m",
        model_digest=None,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=1,
        cost_usd=Decimal(0),
    )


def test_the_eval_uses_the_workers_constants() -> None:
    assert adapters.CONTEXT_FULL_SHARE is extract.CONTEXT_FULL_SHARE
    assert adapters._OUTPUT_LIMIT_REASONS is extract.OUTPUT_LIMIT_REASONS


@pytest.mark.parametrize(
    ("input_tokens", "output_tokens", "context"),
    [
        (7700, 83, 8192),  # 7783 >= 0.95 * 8192 (7782.4): cut
        (7700, 82, 8192),  # 7782, one token short: not cut (the negative case)
        (8192, None, 8192),
        (None, 9000, 8192),  # no prompt count: never flagged
        (9000, 9000, None),  # no context window sent: never flagged
        (10, 10, 8192),
    ],
)
def test_the_eval_and_the_worker_flag_the_same_replies(
    input_tokens: int | None, output_tokens: int | None, context: int | None
) -> None:
    worker = extract.context_full(_completion(input_tokens, output_tokens), context)
    assert adapters._context_full(_output(input_tokens, output_tokens), context) is worker


def test_a_reply_below_the_share_is_not_cut() -> None:
    """Negative: well below the share, neither flags it."""
    assert not adapters._context_full(_output(100, 100), 8192)
    assert not extract.context_full(_completion(100, 100), 8192)


def test_a_failed_call_is_never_cut() -> None:
    failed = adapters.CachedOutput.failed(adapters.FIRST, "0" * 64, "2026-12-29", 0.1, "X")
    assert not adapters._context_full(failed, 8192)


@pytest.mark.parametrize(
    "url",
    [
        "http://100.64.0.1:11434",
        "http://localhost:11434",
        "http://192.168.7.7:11434",
        "http://[fd7a:115c:a1e0::1]:11434",
        "http://gpu.tail1234.ts.net:11434",
        "http://100.64.0.1:11434/x",
        None,
    ],
)
def test_the_eval_and_the_worker_take_the_same_ollama_urls(url: str | None) -> None:
    assert adapters.TAILSCALE_IPV4 is providers.TAILSCALE_IPV4
    assert adapters._ollama_url_problem(url) == providers.ollama_url_problem(url)
    refused = providers.ollama_url_problem(url) is not None
    if refused:
        with pytest.raises(adapters.OllamaUrlRefused):
            adapters.check_ollama_url(url)
    else:
        adapters.check_ollama_url(url)
