"""Provider-agnostic LLM calling, shared across the MCP servers.

One `call_llm` entry point routes to Ollama / LM Studio / OpenAI / Gemini through
litellm, so each server stops re-implementing a per-provider httpx client. The
contract matches what gdocs_extract's hand-rolled version returned:
`(answer, "provider:model")`, with plain ⚠️ strings on failure so callers can
surface them to the user unchanged.

It also hosts the structured-JSON layer (see `structured`): `get_provider` builds a
`StructuredProvider` (Gemini / OpenAI / Anthropic / Ollama / LM Studio, or
`StubProvider` for tests) from a `StructuredConfig`, wrapped in a `FallbackProvider`;
these are re-exported here.

Configuration is shared too (see `env`): every server and client reads the single
`ai/mcp/.env` via `load_env()`, and `structured_config_from_env()` turns it into a
`StructuredConfig` so no one hand-copies that mapping again.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

try:
    import litellm
except ImportError:
    litellm = None  # type: ignore[assignment]

from .env import (
    ENV_PATH,
    MCP_ROOT,
    load_env,
    ollama_base_url,
    resolve_lmstudio_base_url,
    structured_config_from_env,
)
from .model_fallback import (
    NON_CHAT_MODEL_MARKERS,
    is_chat_capable_model,
    is_model_not_found_error,
    select_fallback_model,
)
from .structured import (
    FallbackProvider,
    StructuredConfig,
    StructuredProvider,
    StubProvider,
    get_provider,
)

__all__ = [
    "LLMConfig",
    "call_llm",
    "NON_CHAT_MODEL_MARKERS",
    "is_chat_capable_model",
    "is_model_not_found_error",
    "select_fallback_model",
    "StructuredConfig",
    "StructuredProvider",
    "StubProvider",
    "FallbackProvider",
    "get_provider",
    "ENV_PATH",
    "MCP_ROOT",
    "load_env",
    "ollama_base_url",
    "resolve_lmstudio_base_url",
    "structured_config_from_env",
]

DEFAULT_SYSTEM_MESSAGE = "你是一个深具同理心与智慧的人生导师和思考助手。"
DEFAULT_FALLBACK_OLLAMA = ["qwen3-coder:30b", "gpt-oss:20b", "qwen3:30b", "llama3.1:8b", "qwen2.5-coder:14b", "qwen3:14b", "phi3:mini"]
DEFAULT_FALLBACK_OPENAI = "gpt-4o-mini"

_KNOWN_PROVIDERS = {"ollama", "lm studio", "lmstudio", "openai", "gemini"}


@dataclass
class LLMConfig:
    """Per-consumer credentials and endpoints, injected so llm_core stays decoupled
    from any single server's settings object."""

    ollama_base_url: str = "http://localhost:11434"
    lm_studio_base_url: str = "http://localhost:1234/v1"
    lm_studio_api_key: str = "lm-studio"
    openai_api_key: Optional[str] = None
    openai_base_url: str = "https://api.openai.com/v1"
    gemini_api_key: Optional[str] = None
    timeout: float = 220.0
    fallback_ollama_models: list[str] = field(
        default_factory=lambda: list(DEFAULT_FALLBACK_OLLAMA)
    )
    fallback_openai_model: str = DEFAULT_FALLBACK_OPENAI


def _complete(
    provider: str, model: str, prompt: str, system_message: str, config: LLMConfig,
    meter: Optional[dict] = None,
) -> Optional[str]:
    """One provider call through litellm. Returns stripped text, or None on any failure
    (missing credentials, HTTP error, empty content) so callers can fall back or warn.

    If `meter` is given, it is filled in place with token usage and cost on a successful
    call (prompt_tokens, completion_tokens, total_tokens, cost_usd). Local providers
    (ollama, lmstudio) report $0. This is additive: callers that pass no meter are unaffected."""
    messages = [
        {"role": "system", "content": system_message},
        {"role": "user", "content": prompt},
    ]
    kwargs: dict = {"messages": messages, "timeout": config.timeout}

    if provider == "ollama":
        kwargs["model"] = f"ollama_chat/{model}"
        kwargs["api_base"] = config.ollama_base_url.rstrip("/")
    elif provider in ("lm studio", "lmstudio"):
        # LM Studio speaks the OpenAI API, so route it as an openai-compatible endpoint
        # instead of litellm's version-dependent lm_studio/ prefix.
        kwargs["model"] = f"openai/{model}"
        kwargs["api_base"] = config.lm_studio_base_url.rstrip("/")
        kwargs["api_key"] = config.lm_studio_api_key or "lm-studio"
    elif provider == "openai":
        if not config.openai_api_key:
            return None
        kwargs["model"] = f"openai/{model}"
        kwargs["api_base"] = config.openai_base_url.rstrip("/")
        kwargs["api_key"] = config.openai_api_key
    elif provider == "gemini":
        if not config.gemini_api_key:
            return None
        kwargs["model"] = f"gemini/{model}"
        kwargs["api_key"] = config.gemini_api_key
    else:
        return None

    global litellm
    if litellm is None:
        try:
            import litellm
        except ImportError:
            return None

    try:
        resp = litellm.completion(**kwargs)
        content = resp["choices"][0]["message"]["content"]
        if meter is not None:
            try:
                usage = resp["usage"]
                for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    v = usage[k] if k in usage else getattr(usage, k, None)
                    meter[k] = int(v) if v is not None else None
            except Exception:
                pass
            try:
                # Real USD for metered cloud models; local models (ollama/lmstudio) -> 0.0.
                meter["cost_usd"] = float(litellm.completion_cost(completion_response=resp) or 0.0)
            except Exception:
                meter["cost_usd"] = 0.0
        return content.strip() if content else None
    except Exception:
        return None


def call_llm(
    prompt: str,
    system_message: str = DEFAULT_SYSTEM_MESSAGE,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    *,
    config: Optional[LLMConfig] = None,
    meter: Optional[dict] = None,
) -> tuple[str, str]:
    """Generate an answer and report which model produced it as `(answer, "provider:model")`.

    With explicit `provider`/`model` (an explicit user choice), call exactly that one and
    report failure plainly rather than drifting to a different model. Otherwise try the
    local Ollama fallback chain, then OpenAI.
    """
    config = config or LLMConfig()

    if provider and model:
        if provider not in _KNOWN_PROVIDERS:
            return f"⚠️ 未知的 LLM provider: {provider}", ""
        result = _complete(provider, model, prompt, system_message, config, meter)
        if result:
            return result, f"{provider}:{model}"
        return (
            f"⚠️ 调用 {provider}:{model} 失败，请检查该模型是否可用（Ollama 是否已拉取 / API key 是否有效）。",
            "",
        )

    # No explicit choice: try local Ollama candidates first, then OpenAI.
    for model_name in config.fallback_ollama_models:
        result = _complete("ollama", model_name, prompt, system_message, config, meter)
        if result:
            return result, f"ollama:{model_name}"

    result = _complete("openai", config.fallback_openai_model, prompt, system_message, config, meter)
    if result:
        return result, f"openai:{config.fallback_openai_model}"

    return "⚠️ 抱歉，当前暂无可用的大语言模型完成反思生成，但你可以查看上方检索到的原始笔记！", ""
