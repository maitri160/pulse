"""Groq over plain HTTPS. Groq speaks the OpenAI "chat completions" format, so this is
the same shape as gemini.py with different JSON field names.
Read later: https://console.groq.com/docs/api-reference#chat-create
"""

import httpx

from app.llm.provider import LLMResponse, ProviderError, post_json

URL = "https://api.groq.com/openai/v1/chat/completions"


class GroqProvider:
    def __init__(self, api_key: str, model: str, client: httpx.Client | None = None):
        self.api_key = api_key
        self.model = model
        self.client = client or httpx.Client()

    def complete(self, system: str, user: str, timeout: float) -> LLMResponse:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},  # our trusted instructions
                {"role": "user", "content": user},  # untrusted text
            ],
            "response_format": {"type": "json_object"},  # JSON mode, like Gemini's
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}
        data = post_json(self.client, URL, headers, body, timeout)

        choices = data.get("choices") or []
        content = choices[0].get("message", {}).get("content") if choices else None
        if not content:
            raise ProviderError(f"no answer from Groq: {str(data)[:200]}")
        usage = data.get("usage", {})
        return LLMResponse(
            text=content,
            model=data.get("model", self.model),
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
        )
