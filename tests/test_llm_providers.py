"""Tests for SPD-1: provider abstraction, tier resolution, legacy fallback, and gemini.build_command."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "esagent"))
import gemini
import llm
import providers


def test_resolve_tier_with_new_llm_config():
    cfg = {
        "llm": {
            "provider": "gemini_cli",
            "tiers": {
                "fast": {"model": "gemini-2.5-flash", "timeout_seconds": 35},
                "deep": {"model": "gemini-2.5-pro", "timeout_seconds": 150},
            },
            "providers": {
                "gemini_cli": {"model": "auto", "timeout_seconds": 90},
            },
        }
    }
    assert providers.resolve_tier(cfg, "fast") == ("gemini_cli", "gemini-2.5-flash", 35)
    assert providers.resolve_tier(cfg, "deep") == ("gemini_cli", "gemini-2.5-pro", 150)
    assert providers.resolve_tier(cfg, None) == ("gemini_cli", "auto", 90)


def test_resolve_tier_legacy_gemini_fallback():
    cfg = {
        "gemini": {
            "model": "gemini-2.5-flash",
            "fast_model": "gemini-2.5-flash-lite",
            "deep_model": "gemini-2.5-pro",
            "timeout_seconds": 75,
        }
    }
    assert providers.resolve_tier(cfg, "fast") == ("gemini_cli", "gemini-2.5-flash-lite", 75)
    assert providers.resolve_tier(cfg, "deep") == ("gemini_cli", "gemini-2.5-pro", 75)
    assert providers.resolve_tier(cfg, None) == ("gemini_cli", "gemini-2.5-flash", 75)


def test_build_command_applies_explicit_model():
    cfg = {"gemini": {"model": "auto", "approval_mode": "plan"}}
    cmd_auto = gemini.build_command(cfg, "gemini")
    assert "-m" not in cmd_auto
    cmd_fast = gemini.build_command(cfg, "gemini", model="gemini-2.5-flash")
    assert "-m" in cmd_fast and cmd_fast[cmd_fast.index("-m") + 1] == "gemini-2.5-flash"


def test_custom_mock_provider_swaps_cleanly():
    seen = []

    class DummyProvider(providers.LLMProvider):
        name = "dummy_test"

        def complete(self, cfg, req, on_text=None, cancel_check=None):
            seen.append((req.model, req.tier, req.timeout))
            text = "テスト応答だよ。"
            if on_text:
                on_text(text)
            return providers.LLMResult(
                content=text,
                usage=providers.LLMUsage(prompt_tokens=10, output_tokens=5, total_tokens=15),
                provider=self.name,
                model=req.model,
            )

        def status(self, cfg):
            return {"backend": self.name, "model": True, "loaded": True}

    providers.register_provider("dummy_test", DummyProvider())
    cfg = {
        "llm_log": False,
        "llm": {
            "provider": "dummy_test",
            "tiers": {"fast": {"model": "dummy-fast-1", "timeout_seconds": 20}},
        },
    }
    chunks = []
    reply = llm.chat(cfg, [{"role": "user", "content": "やあ"}], on_text=chunks.append, tier="fast")
    assert reply == "テスト応答だよ。"
    assert chunks == ["テスト応答だよ。"]
    assert seen == [("dummy-fast-1", "fast", 20)]


if __name__ == "__main__":
    test_resolve_tier_with_new_llm_config()
    test_resolve_tier_legacy_gemini_fallback()
    test_build_command_applies_explicit_model()
    test_custom_mock_provider_swaps_cleanly()
    print("test_llm_providers ok")
