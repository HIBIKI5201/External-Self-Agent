"""Gemini CLI provider adapter wrapping esagent/gemini.py (SPD-1)."""
import gemini
from providers.base import (
    LLMProvider,
    LLMRequest,
    LLMResult,
    LLMUsage,
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeout,
)


class GeminiCLIProvider(LLMProvider):
    name = "gemini_cli"

    def complete(self, cfg, req: LLMRequest, on_text=None, cancel_check=None) -> LLMResult:
        body = {
            "model": req.model or gemini.model_name(cfg),
            "messages": req.messages,
            "stream": on_text is not None,
            "options": dict(req.options or {}),
        }
        if req.schema:
            body["format"] = req.schema
        if req.tools:
            body["tools"] = req.tools
        try:
            data = gemini.request(
                cfg,
                body,
                timeout=req.timeout,
                on_text=on_text,
                cancel_check=cancel_check,
            )
        except gemini.TimedOut as e:
            raise ProviderTimeout(e.seconds, str(e)) from None
        except gemini.RateLimited as e:
            raise ProviderRateLimitError(str(e)) from None
        except gemini.Unavailable as e:
            raise ProviderError(str(e)) from None

        msg = data.get("message") or {}
        prompt_t = int(data.get("prompt_eval_count") or 0)
        output_t = int(data.get("eval_count") or 0)
        thought_t = int(data.get("thought_tokens") or 0)
        cached_t = int(data.get("cached_tokens") or 0)
        total_t = int(data.get("total_tokens") or (prompt_t + output_t + thought_t))
        return LLMResult(
            content=msg.get("content") or "",
            tool_calls=msg.get("tool_calls"),
            done_reason=data.get("done_reason") or "stop",
            usage=LLMUsage(
                prompt_tokens=prompt_t,
                output_tokens=output_t,
                thought_tokens=thought_t,
                cached_tokens=cached_t,
                total_tokens=total_t,
            ),
            duration_ms=round((data.get("total_duration") or 0) / 1e6),
            provider=self.name,
            model=body["model"],
        )

    def status(self, cfg) -> dict:
        cli_ok = gemini.configured(cfg)
        net_ok = gemini.online() if cli_ok else False
        import time
        ready = cli_ok and net_ok and time.time() >= gemini.STATE["down_until"]
        out = {
            "backend": "gemini-cli",
            "cli": cli_ok,
            "online": net_ok,
            "model": ready,
            "loaded": ready,
            "warming": False,
            "name": gemini.model_name(cfg),
        }
        if gemini.STATE["error"] and not ready:
            out["gemini_error"] = gemini.STATE["error"]
        return out
