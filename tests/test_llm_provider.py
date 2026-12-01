"""M10 tests: the provider Protocol (part1), the fake provider (part2) and
retry / backoff / fallback (part3). Run one part with: uv run pytest -k part3
"""

import pytest

from app.llm import provider as p


def ok(text="hi", model="primary"):
    return p.LLMResponse(text=text, model=model, input_tokens=10, output_tokens=2)


def run(providers, **kwargs):
    """complete_with_retry with a fake sleep; returns (result_or_error, waits)."""
    waits = []
    try:
        result = p.complete_with_retry(providers, "sys", "usr", sleep=waits.append, **kwargs)
    except p.ProviderError as e:
        result = e
    return result, waits


# ---------------------------------------------------------------------- part 1
def test_part1_fake_provider_counts_as_an_llm_provider():
    assert hasattr(p, "LLMProvider"), "define LLMProvider"
    assert isinstance(p.FakeProvider(script=[]), p.LLMProvider)


def test_part1_a_class_without_complete_is_not_a_provider():
    class NotAProvider:
        def answer(self, text):
            return text

    assert not isinstance(NotAProvider(), p.LLMProvider)


# ---------------------------------------------------------------------- part 2
def test_part2_fake_returns_script_in_order_and_records_calls():
    fake = p.FakeProvider(script=[ok("one"), ok("two")])
    assert fake.complete("s1", "u1", 5.0).text == "one"
    assert fake.complete("s2", "u2", 9.0).text == "two"
    assert fake.calls == [("s1", "u1", 5.0), ("s2", "u2", 9.0)]


def test_part2_fake_raises_exceptions_from_script():
    fake = p.FakeProvider(script=[p.RateLimitError(), ok()])
    with pytest.raises(p.RateLimitError):
        fake.complete("s", "u", 1.0)
    assert fake.complete("s", "u", 1.0).text == "hi"  # the error was used up
    assert len(fake.calls) == 2  # a failed call is still a call


# ---------------------------------------------------------------------- part 3
def test_part3_success_first_time_never_sleeps():
    result, waits = run([p.FakeProvider(script=[ok()])])
    assert result.text == "hi"
    assert waits == []


def test_part3_passes_prompt_and_timeout_through():
    fake = p.FakeProvider(script=[ok()])
    run([fake], timeout=12.0)
    assert fake.calls == [("sys", "usr", 12.0)]


def test_part3_rate_limit_backs_off_exponentially_then_succeeds():
    fake = p.FakeProvider(script=[p.RateLimitError(), p.RateLimitError(), ok()])
    result, waits = run([fake], base_delay=1.0)
    assert result.text == "hi"
    assert waits == [1.0, 2.0]


def test_part3_timeout_is_retried_too():
    result, waits = run([p.FakeProvider(script=[p.ProviderTimeout(), ok()])])
    assert result.text == "hi"
    assert waits == [1.0]


def test_part3_uses_retry_after_when_the_vendor_gives_one():
    fake = p.FakeProvider(script=[p.RateLimitError(retry_after=7.0), ok()])
    _, waits = run([fake])
    assert waits == [7.0]


def test_part3_waits_are_capped():
    script = [p.RateLimitError(), p.RateLimitError(), p.RateLimitError(retry_after=999), ok()]
    _, waits = run([p.FakeProvider(script=script)], max_attempts=4, base_delay=10, max_delay=15)
    assert waits == [10, 15, 15]


def test_part3_gives_up_after_max_attempts_without_a_last_useless_sleep():
    fake = p.FakeProvider(script=[p.RateLimitError()] * 3)
    result, waits = run([fake], max_attempts=3)
    assert isinstance(result, p.RateLimitError)
    assert len(fake.calls) == 3
    assert waits == [1.0, 2.0]  # no sleep after the 3rd failure


def test_part3_non_retryable_error_fails_at_once_without_fallback():
    primary = p.FakeProvider(script=[p.ProviderError("bad api key")])
    fallback = p.FakeProvider(script=[ok(model="fallback")])
    result, waits = run([primary, fallback])
    assert isinstance(result, p.ProviderError)
    assert len(primary.calls) == 1
    assert fallback.calls == []  # a bad request would be bad for the fallback too
    assert waits == []


def test_part3_falls_back_when_primary_keeps_failing():
    primary = p.FakeProvider(script=[p.RateLimitError()] * 2)
    fallback = p.FakeProvider(script=[ok(model="fallback")])
    result, waits = run([primary, fallback], max_attempts=2)
    assert result.model == "fallback"
    assert len(primary.calls) == 2
    assert waits == [1.0]  # between the primary's two attempts; none before the fallback


def test_part3_raises_last_error_when_everyone_fails():
    primary = p.FakeProvider(script=[p.RateLimitError()])
    fallback = p.FakeProvider(script=[p.ProviderTimeout()])
    result, _ = run([primary, fallback], max_attempts=1)
    assert isinstance(result, p.ProviderTimeout)


def test_part3_retry_after_is_a_minimum_not_a_replacement():
    # Vendor says 1 s, our backoff says 4 s: wait the longer one (waiting more is always safe).
    script = [p.RateLimitError()] * 2 + [p.RateLimitError(retry_after=1.0), ok()]
    _, waits = run([p.FakeProvider(script=script)], max_attempts=4, base_delay=1.0)
    assert waits == [1.0, 2.0, 4.0]


@pytest.mark.parametrize("providers, attempts", [([], 3), (["unused"], 0)])
def test_part3_bad_arguments_fail_loudly_instead_of_returning_none(providers, attempts):
    with pytest.raises(ValueError):
        p.complete_with_retry(providers, "sys", "usr", max_attempts=attempts, sleep=lambda s: None)


def test_part3_server_overload_is_retried_too():
    # Seen live on 2026-12-01: Gemini answered 503 UNAVAILABLE "high demand" for minutes.
    result, waits = run([p.FakeProvider(script=[p.ProviderUnavailable(), ok()])])
    assert result.text == "hi"
    assert waits == [1.0]
