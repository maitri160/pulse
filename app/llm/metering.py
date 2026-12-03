"""Measure every LLM call: tokens, latency, model, estimated cost.

MeteredProvider wraps any provider and is itself a provider (same `complete` method), so
the retry loop and the summariser don't change at all; they just get wrapped providers.
This is the decorator pattern: add behaviour around an object without editing it.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass

from app.llm.provider import LLMProvider, LLMResponse, ProviderError

# US dollars per 1 million tokens: (input, output). Paid-tier list prices from third-party
# price trackers, Dec 2026 (the vendors' own pages didn't show them); Pulse runs on free
# tiers, so this is what it WOULD cost. Unknown model -> cost NULL, never a guess.
PRICES_PER_MILLION: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "openai/gpt-oss-120b": (0.15, 0.60),
}


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    # Gemini may answer with a versioned name ("gemini-3.5-flash-lite-001"), so match the
    # longest known name the answer starts with.
    known = [name for name in PRICES_PER_MILLION if model.startswith(name)]
    if not known:
        return None
    price_in, price_out = PRICES_PER_MILLION[max(known, key=len)]
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


@dataclass(frozen=True)
class CallRecord:
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    estimated_cost_usd: float | None
    error: str | None  # None = success


def model_name(provider: LLMProvider) -> str:
    """The configured model of a provider (real providers have .model; fakes may not)."""
    return getattr(provider, "model", type(provider).__name__)


class MeteredProvider:
    """Calls `inner`, then reports a CallRecord to `on_call`, for failures too.

    A failed attempt still counts: a timeout can still be billed, and a burst of 429s is
    exactly what we want to see in the log. The error is re-raised unchanged, so the
    retry loop behaves the same as without the wrapper.
    """

    def __init__(
        self,
        inner: LLMProvider,
        on_call: Callable[[CallRecord], None],
        clock: Callable[[], float] = time.perf_counter,
    ):
        self.inner = inner
        self.model = model_name(inner)
        self.on_call = on_call
        self.clock = clock  # a parameter so tests can control "time"

    def complete(self, system: str, user: str, timeout: float) -> LLMResponse:
        start = self.clock()
        try:
            response = self.inner.complete(system, user, timeout)
        except ProviderError as e:
            self.on_call(
                CallRecord(
                    self.model, 0, 0, self._ms_since(start), None, f"{type(e).__name__}: {e}"[:500]
                )
            )
            raise
        self.on_call(
            CallRecord(
                model=response.model,
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                latency_ms=self._ms_since(start),
                estimated_cost_usd=estimate_cost(
                    response.model, response.input_tokens, response.output_tokens
                ),
                error=None,
            )
        )
        return response

    def _ms_since(self, start: float) -> int:
        return round((self.clock() - start) * 1000)
