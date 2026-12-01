"""One small interface for "ask an LLM", so the rest of Pulse never knows which vendor it uses.

Everything else (summariser, evals) depends only on LLMProvider. Real vendors, and the
FakeProvider used in tests, are just classes with a matching `complete` method.
Read later: https://peps.python.org/pep-0544/
"""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

import httpx


@dataclass(frozen=True)
class LLMResponse:
    text: str  # the model's raw answer (M12 will parse it as JSON)
    model: str  # which model actually answered (matters once a fallback exists)
    input_tokens: int  # tokens in/out are what you pay for; M14 logs them
    output_tokens: int


class ProviderError(Exception):
    """The call failed and trying again won't help (bad request, bad API key...)."""


class RateLimitError(ProviderError):
    """HTTP 429: too many requests. Worth retrying after a pause.

    Vendors often say how long to wait (a Retry-After header); use it when given.
    """

    def __init__(self, message: str = "rate limited", retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderTimeout(ProviderError):
    """No answer in time. Worth retrying: the next attempt may be fast."""


class ProviderUnavailable(ProviderError):
    """The vendor is down or unreachable. Worth retrying: the next attempt may succeed."""


RETRYABLE = (RateLimitError, ProviderTimeout, ProviderUnavailable)


@runtime_checkable  # lets isinstance() work; it checks method NAMES only, not signatures
class LLMProvider(Protocol):
    """Anything with this method is a provider; no inheritance needed.

    system: our instructions (trusted). user: article text etc. (untrusted, see M13).
    timeout: seconds before this one call gives up.
    """

    def complete(self, system: str, user: str, timeout: float) -> LLMResponse: ...


@dataclass
class FakeProvider:
    """A provider for tests: no network, no cost, fully predictable.

    `script` is what each call returns, in order. An item is either an LLMResponse
    (return it) or an exception (raise it), so tests can fake a 429, then a success.
    Every call's arguments are appended to `calls`, so tests can check what was sent.
    """

    script: list[LLMResponse | Exception]
    calls: list[tuple[str, str, float]] = field(default_factory=list)

    def complete(self, system: str, user: str, timeout: float) -> LLMResponse:
        self.calls.append((system, user, timeout))  # first, so failed calls count too
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def complete_with_retry(
    providers: Sequence[LLMProvider],
    system: str,
    user: str,
    *,
    timeout: float = 30.0,
    max_attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
) -> LLMResponse:
    """Call providers[0]; on a RETRYABLE error wait and try again, up to max_attempts.

    If the primary still fails, do the same with providers[1] (the fallback model), etc.
    Rules (each one has a test):
      - wait before attempt n+1: base_delay * 2**n  (1 s, 2 s, 4 s...), never above max_delay
      - if a RateLimitError has retry_after, wait at least that long (still capped)
      - don't sleep after the LAST attempt of a provider (nothing comes after it)
      - a non-retryable ProviderError is raised at once: no retry, no fallback
      - if every provider runs out of attempts, raise the last error
    `sleep` is a parameter so tests can record the waits instead of really waiting.
    """
    if not providers or max_attempts < 1:
        raise ValueError("need at least one provider and one attempt")
    last_error: Exception | None = None
    for provider in providers:
        for attempt in range(max_attempts):
            try:
                return provider.complete(system, user, timeout)
            except RETRYABLE as e:
                last_error = e
                if attempt + 1 == max_attempts:
                    break  # no more attempts for this provider
                delay = base_delay * (2**attempt)
                if isinstance(e, RateLimitError) and e.retry_after is not None:
                    delay = max(delay, e.retry_after)
                delay = min(delay, max_delay)
                sleep(delay)
    # The guard above means the loops ran and every attempt failed, so there IS an error.
    assert last_error is not None
    raise last_error  # all providers exhausted


def raise_for_status(response: httpx.Response) -> None:
    """Turn an HTTP error status into our error types; do nothing on success.

    429 -> RateLimitError (with retry_after when the vendor sends one), 5xx ->
    ProviderUnavailable (both retryable). Any other 4xx -> plain ProviderError: a bad
    request or API key fails the same way every time, so it isn't retried.
    """
    if response.is_success:
        return
    detail = f"HTTP {response.status_code}: {response.text[:200]}"  # capped: pages can be huge
    if response.status_code == 429:  # before the 4xx rule below, which would also match it
        raise RateLimitError(detail, retry_after=_retry_after_seconds(response))
    if response.status_code >= 500:  # 500, 502, 503, 504: the vendor's problem, often brief
        raise ProviderUnavailable(detail)
    raise ProviderError(detail)


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Retry-After as seconds, or None. It can also be a date; we don't parse that form."""
    value = response.headers.get("Retry-After")
    try:
        return float(value) if value else None
    except ValueError:
        return None


def post_json(
    client: httpx.Client, url: str, headers: dict[str, str], body: dict, timeout: float
) -> dict:
    """POST JSON and return the JSON reply, with every failure turned into our error types.

    Shared by all HTTP providers, so each one only has to know its vendor's JSON format.
    """
    try:
        response = client.post(url, headers=headers, json=body, timeout=timeout)
    except httpx.TimeoutException as e:  # must come first: a timeout IS a TransportError
        raise ProviderTimeout(str(e)) from e
    except httpx.TransportError as e:  # DNS failure, connection refused, reset...
        raise ProviderUnavailable(str(e)) from e
    raise_for_status(response)
    return response.json()
