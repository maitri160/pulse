"""Groq provider tests, same fake-network approach as test_llm_gemini.py."""

import json

import httpx
import pytest

from app.llm import factory
from app.llm import provider as p
from app.llm.gemini import GeminiProvider
from app.llm.groq import GroqProvider

GOOD_ANSWER = {
    "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
    "usage": {"prompt_tokens": 27, "completion_tokens": 6},
    "model": "openai/gpt-oss-120b",
}


def groq(handler) -> GroqProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return GroqProvider(api_key="test-key", model="openai/gpt-oss-120b", client=client)


def test_counts_as_an_llm_provider():
    assert isinstance(groq(lambda r: httpx.Response(200, json=GOOD_ANSWER)), p.LLMProvider)


def test_parses_text_model_and_tokens():
    result = groq(lambda r: httpx.Response(200, json=GOOD_ANSWER)).complete("s", "u", 5.0)
    assert result == p.LLMResponse(
        text='{"ok": true}', model="openai/gpt-oss-120b", input_tokens=27, output_tokens=6
    )


def test_sends_bearer_key_messages_and_json_mode():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=GOOD_ANSWER)

    groq(handler).complete("be brief", "the article", 12.0)
    request = sent[0]
    assert request.headers["Authorization"] == "Bearer test-key"
    assert "test-key" not in str(request.url)
    body = json.loads(request.content)
    assert body["model"] == "openai/gpt-oss-120b"
    assert body["messages"] == [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "the article"},
    ]
    assert body["response_format"] == {"type": "json_object"}
    assert request.extensions["timeout"]["read"] == 12.0


def test_rate_limit_carries_retry_after():
    reply = httpx.Response(429, headers={"retry-after": "3"}, json={"error": {}})
    with pytest.raises(p.RateLimitError) as caught:
        groq(lambda r: reply).complete("s", "u", 1.0)
    assert caught.value.retry_after == 3.0


def test_timeout_becomes_provider_timeout():
    def handler(request):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(p.ProviderTimeout):
        groq(handler).complete("s", "u", 1.0)


@pytest.mark.parametrize("body", [{"choices": []}, {"choices": [{"message": {"content": ""}}]}])
def test_empty_answer_is_an_error(body):
    with pytest.raises(p.ProviderError):
        groq(lambda r: httpx.Response(200, json=body)).complete("s", "u", 1.0)


def test_falls_back_from_overloaded_gemini_to_groq():
    # The real situation from 2026-12-01, end to end through both providers' parsing.
    gemini_client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    gemini = GeminiProvider("k", "gemini-3.5-flash-lite", client=gemini_client)
    result = p.complete_with_retry(
        [gemini, groq(lambda r: httpx.Response(200, json=GOOD_ANSWER))],
        "s",
        "u",
        sleep=lambda s: None,
    )
    assert result.model == "openai/gpt-oss-120b"


def test_factory_orders_gemini_then_groq_and_skips_missing_keys(monkeypatch):
    monkeypatch.setattr(factory.settings, "gemini_api_key", p_secret("g"))
    monkeypatch.setattr(factory.settings, "groq_api_key", p_secret("q"))
    assert [type(x) for x in factory.default_providers()] == [GeminiProvider, GroqProvider]
    monkeypatch.setattr(factory.settings, "gemini_api_key", p_secret(""))
    assert [type(x) for x in factory.default_providers()] == [GroqProvider]


def p_secret(value):
    from pydantic import SecretStr

    return SecretStr(value)
