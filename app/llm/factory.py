"""Build the provider chain from settings: Gemini first, Groq as the fallback."""

from app.config import settings
from app.llm.gemini import GeminiProvider
from app.llm.groq import GroqProvider
from app.llm.provider import LLMProvider


def default_providers() -> list[LLMProvider]:
    """Providers with a key configured, in fallback order. Empty if no keys are set."""
    providers: list[LLMProvider] = []
    if key := settings.gemini_api_key.get_secret_value():
        providers.append(GeminiProvider(key, settings.gemini_model))
    if key := settings.groq_api_key.get_secret_value():
        providers.append(GroqProvider(key, settings.groq_model))
    return providers
