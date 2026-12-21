"""Core provider interfaces, request/result types, and tier resolution (SPD-1)."""
from dataclasses import dataclass, field


class ProviderError(Exception):
    """Base error raised by any LLM provider."""


class ProviderTimeout(ProviderError):
    """Provider exceeded its request timeout."""

    def __init__(self, seconds, message=None):
        self.seconds = seconds
        super().__init__(message or f"返事に {seconds} 秒以上かかったので打ち切りました。")


class ProviderRateLimitError(ProviderError):
    """Provider returned HTTP 429 / quota exhaustion."""

    def __init__(self, message, retry_after=None):
        self.retry_after = retry_after
        super().__init__(message)


@dataclass
class LLMRequest:
    messages: list
    model: str = "auto"
    schema: dict | None = None
    tools: list | None = None
    options: dict | None = None
    timeout: int | None = None
    tier: str | None = None
    extra: dict = field(default_factory=dict)


@dataclass
class LLMUsage:
    prompt_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0


@dataclass
class LLMResult:
    content: str = ""
    tool_calls: list | None = None
    done_reason: str = "stop"
    usage: LLMUsage = field(default_factory=LLMUsage)
    duration_ms: int = 0
    provider: str = ""
    model: str = ""


class LLMProvider:
    """Minimal interface every LLM provider adapter implements."""

    name = "base"

    def complete(self, cfg, req: LLMRequest, on_text=None, cancel_check=None) -> LLMResult:
        raise NotImplementedError

    def status(self, cfg) -> dict:
        raise NotImplementedError


_PROVIDERS: dict[str, LLMProvider] = {}


def register_provider(name: str, provider: LLMProvider) -> None:
    _PROVIDERS[str(name)] = provider


def get_provider(name: str) -> LLMProvider:
    key = str(name or "gemini_cli")
    if key not in _PROVIDERS:
        raise ProviderError(f"未登録の LLM プロバイダです: {key}")
    return _PROVIDERS[key]


def list_providers() -> list[str]:
    return sorted(_PROVIDERS.keys())


def _provider_block(cfg: dict, provider_name: str) -> dict:
    llm_cfg = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
    providers = llm_cfg.get("providers") if isinstance(llm_cfg.get("providers"), dict) else {}
    block = providers.get(provider_name)
    if isinstance(block, dict):
        return block
    if provider_name == "gemini_cli" and isinstance(cfg.get("gemini"), dict):
        return cfg["gemini"]
    return {}


def resolve_tier(cfg: dict, tier: str | None = None) -> tuple[str, str, int]:
    """Resolve (provider_name, model_name, timeout_seconds) for a tier ('fast' | 'deep' | None).

    Supports both the new provider-agnostic `llm` config section and the legacy `gemini` section.
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    llm_cfg = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
    legacy_gemini = cfg.get("gemini") if isinstance(cfg.get("gemini"), dict) else {}

    default_provider = str(llm_cfg.get("provider") or "gemini_cli").strip() or "gemini_cli"
    tiers = llm_cfg.get("tiers") if isinstance(llm_cfg.get("tiers"), dict) else {}
    tier_cfg = tiers.get(tier) if tier and isinstance(tiers.get(tier), dict) else {}

    provider_name = str(tier_cfg.get("provider") or default_provider).strip() or default_provider
    pblock = _provider_block(cfg, provider_name)

    # Model resolution: llm.tiers.<tier>.model -> legacy gemini.<tier>_model -> explicit provider/legacy model -> "auto"
    model = str(tier_cfg.get("model") or "").strip()
    if not model and tier in ("fast", "deep"):
        model = str(legacy_gemini.get(f"{tier}_model") or "").strip()
    if not model:
        pblock_model = str(pblock.get("model") or "").strip()
        legacy_model = str(legacy_gemini.get("model") or "").strip() if provider_name == "gemini_cli" else ""
        if pblock_model and pblock_model.lower() != "auto":
            model = pblock_model
        elif legacy_model and legacy_model.lower() != "auto":
            model = legacy_model
        else:
            model = pblock_model or legacy_model or "auto"

    # Timeout resolution: llm.tiers.<tier>.timeout_seconds -> explicit provider/legacy timeout -> 90
    raw_timeout = tier_cfg.get("timeout_seconds")
    if not raw_timeout:
        pblock_t = pblock.get("timeout_seconds")
        legacy_t = legacy_gemini.get("timeout_seconds") if provider_name == "gemini_cli" else None
        if pblock_t and int(pblock_t) != 90:
            raw_timeout = pblock_t
        elif legacy_t and int(legacy_t) != 90:
            raw_timeout = legacy_t
        else:
            raw_timeout = pblock_t or legacy_t or 90
    try:
        timeout_seconds = max(1, min(300, int(raw_timeout)))
    except (TypeError, ValueError):
        timeout_seconds = 90

    return provider_name, model, timeout_seconds
