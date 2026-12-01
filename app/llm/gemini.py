"""Gemini over plain HTTPS: one POST per call, no vendor SDK (httpx is already a dependency).
Read later: https://ai.google.dev/api/generate-content
"""

import httpx

from app.llm.provider import LLMResponse, ProviderError, post_json

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class GeminiProvider:
    def __init__(self, api_key: str, model: str, client: httpx.Client | None = None):
        self.api_key = api_key
        self.model = model
        # Tests pass a client with a fake network; real code gets a normal one.
        self.client = client or httpx.Client()

    def complete(self, system: str, user: str, timeout: float) -> LLMResponse:
        url = f"{BASE_URL}/models/{self.model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": system}]},  # our trusted instructions
            "contents": [{"role": "user", "parts": [{"text": user}]}],  # untrusted text
            # JSON mode: the model must answer with valid JSON (M12 validates its shape).
            "generationConfig": {"responseMimeType": "application/json"},
        }
        # Key in a header, not the URL: URLs get written to logs, headers usually don't.
        headers = {"x-goog-api-key": self.api_key}
        data = post_json(self.client, url, headers, body, timeout)
        candidates = data.get("candidates") or []
        if not candidates or not candidates[0].get("content"):
            # e.g. blocked by a safety filter: a 200 with no answer. Never treat that as "".
            raise ProviderError(f"no answer from Gemini: {data.get('promptFeedback')}")
        usage = data.get("usageMetadata", {})
        return LLMResponse(
            # An answer can arrive split into several parts; glue their text together.
            text="".join(part.get("text", "") for part in candidates[0]["content"]["parts"]),
            model=data.get("modelVersion", self.model),  # the exact version that answered
            input_tokens=usage.get("promptTokenCount", 0),
            output_tokens=usage.get("candidatesTokenCount", 0),
        )
