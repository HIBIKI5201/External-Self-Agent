"""Provider-agnostic LLM abstraction layer for E.S. Agent (SPD-1)."""
from providers.base import (
    LLMProvider,
    LLMRequest,
    LLMResult,
    LLMUsage,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeout,
    get_provider,
    list_providers,
    register_provider,
    resolve_tier,
)
from providers.gemini_cli import GeminiCLIProvider

register_provider("gemini_cli", GeminiCLIProvider())

__all__ = [
    "LLMProvider",
    "LLMRequest",
    "LLMResult",
    "LLMUsage",
    "ProviderError",
    "ProviderRateLimitError",
    "ProviderTimeout",
    "GeminiCLIProvider",
    "get_provider",
    "list_providers",
    "register_provider",
    "resolve_tier",
]
