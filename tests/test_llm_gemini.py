"""Gemini provider tests. No real network: httpx.MockTransport answers every request with
whatever the test's `handler` returns, and lets the test inspect what was sent."""

import json

import httpx
import pytest

from app.llm import provider as p
from app.llm.gemini import GeminiProvider

GOOD_ANSWER = {
    "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}, "finishReason": "STOP"}],
    "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 9},
    "modelVersion": "gemini-3.8-flash-001",
}


def gemini(handler) -> GeminiProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return GeminiProvider(api_key="test-key", model="gemini-3.8-flash", client=client)


def answer(status=200, body=None, headers=None):
    return lambda request: httpx.Response(status, json=body or {}, headers=headers)


# ------------------------------------------------- step 2: raise_for_status (you write)
@pytest.mark.parametrize(
    "status, headers, error, retry_after",
    [
        (429, {"Retry-After": "7"}, p.RateLimitError, 7.0),
        (429, {}, p.RateLimitError, None),
        (429, {"Retry-After": "Wed, 02 Dec 2026 10:00:00 GMT"}, p.RateLimitError, None),
        (500, {}, p.ProviderUnavailable, None),
        (502, {}, p.ProviderUnavailable, None),
        (503, {}, p.ProviderUnavailable, None),
        (504, {}, p.ProviderUnavailable, None),
    ],
)
def test_step2_retryable_statuses(status, headers, error, retry_after):
    with pytest.raises(error) as caught:
        p.raise_for_status(httpx.Response(status, headers=headers, text="busy"))
    if error is p.RateLimitError:
        assert caught.value.retry_after == retry_after


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_step2_client_errors_are_not_retryable(status):
    with pytest.raises(p.ProviderError) as caught:
        p.raise_for_status(httpx.Response(status, text="bad request"))
    assert not isinstance(caught.value, p.RETRYABLE)  # retrying a bad request won't fix it


def test_step2_success_raises_nothing():
    p.raise_for_status(httpx.Response(200))


# ------------------------------------------------------- step 3: GeminiProvider (typed)
def test_step3_counts_as_an_llm_provider():
    assert isinstance(gemini(answer(body=GOOD_ANSWER)), p.LLMProvider)


def test_step3_parses_text_model_and_tokens():
    result = gemini(answer(body=GOOD_ANSWER)).complete("sys", "usr", 5.0)
    assert result == p.LLMResponse(
        text='{"ok": true}', model="gemini-3.8-flash-001", input_tokens=11, output_tokens=9
    )


def test_step3_sends_prompt_json_mode_and_key_in_a_header_not_the_url():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=GOOD_ANSWER)

    gemini(handler).complete("be brief", "the article", 12.0)
    request = sent[0]
    assert request.url.path.endswith("/models/gemini-3.8-flash:generateContent")
    assert request.headers["x-goog-api-key"] == "test-key"
    assert "test-key" not in str(request.url)  # URLs end up in logs; headers usually don't
    body = json.loads(request.content)
    assert body["systemInstruction"]["parts"][0]["text"] == "be brief"
    assert body["contents"][0]["parts"][0]["text"] == "the article"
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert request.extensions["timeout"]["read"] == 12.0


def test_step3_http_errors_use_raise_for_status():
    with pytest.raises(p.ProviderUnavailable):
        gemini(answer(503, {"error": {"status": "UNAVAILABLE"}})).complete("s", "u", 1.0)


@pytest.mark.parametrize(
    "network_error, expected",
    [
        (httpx.ReadTimeout("slow"), p.ProviderTimeout),
        (httpx.ConnectTimeout("slow"), p.ProviderTimeout),
        (httpx.ConnectError("dns failed"), p.ProviderUnavailable),
    ],
)
def test_step3_network_failures_become_our_errors(network_error, expected):
    def handler(request):
        raise network_error

    with pytest.raises(expected):
        gemini(handler).complete("s", "u", 1.0)


def test_step3_blocked_answer_is_an_error_not_an_empty_summary():
    # A safety block returns 200 with no candidates. Treat it as a failure, not as "".
    blocked = {"promptFeedback": {"blockReason": "SAFETY"}}
    with pytest.raises(p.ProviderError):
        gemini(answer(body=blocked)).complete("s", "u", 1.0)
