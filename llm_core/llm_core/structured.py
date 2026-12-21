"""Provider-agnostic structured (JSON) LLM calls, shared across the MCP servers.

Promoted from job_tracker's FitProvider design and generalized: credentials and
endpoints are injected via StructuredConfig (no global settings), and the provider
set is the union of what job_tracker and output-learn-agent need.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Protocol

import httpx

from . import llm_compat
from .model_fallback import is_model_not_found_error, select_fallback_model

logger = logging.getLogger(__name__)

AUTO_ORDER = ("gemini", "openai", "anthropic")
DEFAULT_LMSTUDIO_MODEL = "openai/gpt-oss-20b"


@dataclass
class StructuredConfig:
    gemini_api_key: str | None = None
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    openai_base_url: str | None = None
    lm_studio_base_url: str = "http://localhost:1234/v1"
    lm_studio_api_key: str = "lm-studio"
    ollama_base_url: str = "http://localhost:11434"
    ollama_num_ctx: int = 32768
    timeout: float = 90.0
    gemini_model: str = "gemini-2.5-flash"
    openai_model: str = "gpt-4o"
    anthropic_model: str | None = None
    ollama_model: str | None = None
    lm_studio_model: str = DEFAULT_LMSTUDIO_MODEL


class StructuredProvider(Protocol):
    name: str
    model: str
    def complete_json(
        self,
        system: str,
        user: str,
        schema: dict,
        *,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
    ) -> tuple[dict, dict]: ...


def _schema_system(system: str, schema: dict) -> str:
    """JSON mode only guarantees syntax, so the schema travels in the prompt."""
    return f"{system}\n\nReturn a single JSON object matching this JSON schema:\n{json.dumps(schema)}"


_INVALID_ESCAPE_PATTERN = re.compile(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})')
_THINK_PATTERN = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_FENCE_PATTERN = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```")


def sanitize_json_escapes(s: str) -> str:
    """Escape backslashes that do not form valid JSON escape sequences.

    For instance, \\_ or \\d or \\[ in markdown/regex becomes \\\\_ so standard
    json.loads does not fail with 'Invalid \\escape'.
    """
    return _INVALID_ESCAPE_PATTERN.sub(r"\\\\", s)


def _clean_json_str(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("```json"):
        text = text.removeprefix("```json").strip()
    elif text.startswith("```"):
        text = text.removeprefix("```").strip()
    if text.endswith("```"):
        text = text.removesuffix("```").strip()
    return text


def _extract_markdown_post_fields(text: str, schema: dict) -> dict | None:
    """Extract post fields (title, tags, body) from markdown text when an LLM outputs raw markdown."""
    if not text:
        return None
    title = ""
    tags: list[str] = []
    body = text

    # Check for YAML front matter
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            fm_text = parts[1]
            body = parts[2].strip()
            for line in fm_text.splitlines():
                line = line.strip()
                if line.startswith("title:"):
                    title = line.removeprefix("title:").strip().strip('"\'')
                elif line.startswith("tags:"):
                    tag_part = line.removeprefix("tags:").strip()
                    if tag_part.startswith("[") and tag_part.endswith("]"):
                        tags = [t.strip().strip('"\'') for t in tag_part[1:-1].split(",") if t.strip()]

    # If title not in front matter, look for first H1
    if not title:
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("# ") and not line.startswith("##"):
                title = line.removeprefix("# ").strip()
                break

    props = schema.get("properties", {})
    result = {}
    if "title" in props:
        result["title"] = title
    if "tags" in props:
        result["tags"] = tags
    if "body" in props:
        result["body"] = body
    if "markdown" in props and "body" not in props:
        result["markdown"] = body

    return result if ("body" in result or "markdown" in result) else None


def parse_json_result(
    text: str,
    schema: dict | None = None,
    provider_name: str = "",
) -> dict:
    """Robust parser for LLM structured JSON responses.

    Guards against:
    1. Thinking / reasoning tokens (<think>...</think>).
    2. Markdown fences wrapped in conversational preamble or commentary.
    3. Unescaped newlines or control characters (via strict=False).
    4. Invalid backslash escape sequences (e.g. \\_ in markdown/regex drafts).
    5. Truncated / malformed JSON (repaired via json-repair).
    6. Raw markdown responses when single 'markdown' string schema is expected.
    """
    text = (text or "").strip()
    # 1. Strip reasoning / thinking tokens (e.g. DeepSeek-R1, Qwen thinking)
    text = _THINK_PATTERN.sub("", text).strip()

    if not text:
        logger.error("%s returned an empty response (0 characters).", provider_name or "LLM")
        raise json.JSONDecodeError(
            f"{provider_name or 'LLM'} returned an empty response (0 characters). Check context limits (e.g. OLLAMA_NUM_CTX) or model output.",
            "",
            0,
        )

    # 2. Extract JSON candidate: check code fences first, else fallback to clean strip
    candidate = text
    fence_match = _FENCE_PATTERN.search(text)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        candidate = _clean_json_str(text)

    # 3. Fast-path: json.loads with strict=False (allows unescaped newlines in strings)
    try:
        data = json.loads(candidate, strict=False)
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            req = set(schema.get("required", [])) if schema else set()
            if not req or "items" in req:
                return {"items": data} if schema and schema.get("type") == "object" else data
    except Exception:
        pass

    # 4. Industry standard: json-repair (handles invalid escapes, truncated quotes/braces, single quotes)
    try:
        from json_repair import repair_json
        repaired = repair_json(text, return_objects=True)
        if isinstance(repaired, dict) and len(repaired) > 0:
            return repaired
        if isinstance(repaired, list) and len(repaired) > 0:
            req = set(schema.get("required", [])) if schema else set()
            if not req or "items" in req:
                return {"items": repaired} if schema and schema.get("type") == "object" else repaired
    except Exception as exc:
        logger.debug("json_repair pass failed: %s", exc)

    # 5. Fallback: sanitize invalid escape sequences and retry json.loads
    try:
        sanitized = sanitize_json_escapes(candidate)
        data = json.loads(sanitized, strict=False)
        if isinstance(data, dict):
            return data
    except Exception:
        pass

    # 6. Fallback for pure markdown responses:
    # If the model emitted pure markdown prose/code instead of wrapping in JSON
    if schema and isinstance(schema, dict) and text and not text.startswith("{"):
        # 6a. Single "markdown" field schema:
        if (
            list(schema.get("properties", {}).keys()) == ["markdown"]
            and schema.get("required") == ["markdown"]
        ):
            logger.info("Interpreted pure markdown text as {'markdown': ...} for %s", provider_name or "llm")
            return {"markdown": text}

        # 6b. Schemas with "body" property (e.g. translation, blog drafting):
        if "body" in schema.get("properties", {}):
            extracted = _extract_markdown_post_fields(text, schema)
            if extracted and extracted.get("body"):
                logger.info("Extracted post fields (%s) from pure markdown response for %s", list(extracted.keys()), provider_name or "llm")
                return extracted

    # 7. Failed: log snippet and raise informative JSONDecodeError
    snippet = text[:300] + ("..." if len(text) > 300 else "")
    logger.error("Failed to parse JSON from %s response: %r", provider_name or "llm", snippet)
    raise json.JSONDecodeError(
        f"Failed to parse or repair JSON from {provider_name or 'LLM'} output: {snippet}",
        text,
        0,
    )


class StubProvider:
    """Returns a fixed payload. Lets callers be tested without tokens."""
    name = "stub"
    model = "stub"
    def __init__(self, payload: dict):
        self.payload = payload
    def complete_json(self, system, user, schema, *, temperature=None, reasoning_effort=None):
        return (dict(self.payload), {"tokens_in": 0, "tokens_out": 0, "latency_ms": 0})


class FallbackProvider:
    """Tries providers in order; the first that returns wins. The usage dict of a
    successful call carries the provider and model that actually answered."""
    def __init__(self, providers: list):
        if not providers:
            raise ValueError("FallbackProvider needs at least one provider")
        self.providers = providers
        self.model = providers[0].model
    def complete_json(self, system, user, schema, *, temperature=None, reasoning_effort=None):
        failed: list[str] = []
        call_kwargs = {"temperature": temperature}
        if reasoning_effort is not None:
            call_kwargs["reasoning_effort"] = reasoning_effort
        for p in self.providers:
            pname = getattr(p, "name", p.__class__.__name__)
            started = time.monotonic()
            try:
                data, usage = p.complete_json(system, user, schema, **call_kwargs)
            except Exception as exc:  # noqa: BLE001 - any failure moves to the next provider
                logger.warning("llm provider %s failed: %s", pname, type(exc).__name__)
                if len(self.providers) == 1:
                    raise  # keep the provider's own actionable message
                failed.append(f"{pname} ({type(exc).__name__})")
                continue
            usage = dict(usage)
            usage["provider"] = pname
            usage["model"] = p.model
            usage.setdefault("latency_ms", int((time.monotonic() - started) * 1000))
            return (data, usage)
        raise RuntimeError("all LLM providers failed: " + ", ".join(failed))


class GeminiProvider:
    name = "gemini"
    def __init__(self, model: str, api_key: str | None, timeout: float):
        from google import genai
        from google.genai import types
        self.model = model
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout * 1000))
        )
    def complete_json(self, system, user, schema, *, temperature=None, reasoning_effort=None):
        from google.genai import types
        cfg = dict(
            system_instruction=_schema_system(system, schema),
            response_mime_type="application/json",
            response_schema=schema,
            max_output_tokens=65536,
        )
        if temperature is not None:
            cfg["temperature"] = temperature
        resp = self._client.models.generate_content(
            model=self.model, contents=user, config=types.GenerateContentConfig(**cfg))
        candidates = getattr(resp, "candidates", None)
        if candidates and getattr(candidates[0], "finish_reason", None) in (
            types.FinishReason.MAX_TOKENS, "MAX_TOKENS"
        ):
            raise RuntimeError(
                f"Gemini response was truncated: finish_reason='MAX_TOKENS' (model={self.model!r}). "
                f"Output exceeded max_output_tokens."
            )
        data = parse_json_result(resp.text, schema=schema, provider_name="gemini")
        meta = getattr(resp, "usage_metadata", None)
        out = getattr(meta, "candidates_token_count", None)
        thoughts = getattr(meta, "thoughts_token_count", None)
        if out is not None or thoughts is not None:
            out = (out or 0) + (thoughts or 0)
        return (data, {"tokens_in": getattr(meta, "prompt_token_count", None), "tokens_out": out})


class OpenAIProvider:
    name = "openai"
    def __init__(self, model: str, api_key: str | None, base_url: str | None, timeout: float):
        from openai import OpenAI
        self.model = model
        self._client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout) if base_url \
            else OpenAI(api_key=api_key, timeout=timeout)
    def complete_json(self, system, user, schema, *, temperature=None, reasoning_effort=None):
        kwargs = dict(model=self.model, response_format={"type": "json_object"},
                      messages=[{"role": "system", "content": _schema_system(system, schema)},
                                {"role": "user", "content": user}])
        if temperature is not None:
            kwargs["temperature"] = temperature
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        resp = llm_compat.chat_completion(self._client, **kwargs)
        data = parse_json_result(resp.choices[0].message.content, schema=schema, provider_name="openai")
        u = resp.usage
        return (data, {"tokens_in": getattr(u, "prompt_tokens", None),
                       "tokens_out": getattr(u, "completion_tokens", None)})


class AnthropicProvider:
    name = "anthropic"
    def __init__(self, model: str, api_key: str | None, timeout: float):
        from anthropic import Anthropic
        self.model = model
        self._client = Anthropic(api_key=api_key, timeout=timeout)
    def complete_json(self, system, user, schema, *, temperature=None, reasoning_effort=None):
        tool = {"name": "record", "description": "Record the structured result.",
                "input_schema": schema}
        kwargs = dict(model=self.model, max_tokens=4096, system=system, tools=[tool],
                      tool_choice={"type": "tool", "name": "record"},
                      messages=[{"role": "user", "content": user}])
        if temperature is not None:
            kwargs["temperature"] = temperature
        resp = self._client.messages.create(**kwargs)
        for block in resp.content:
            if getattr(block, "type", None) == "tool_use":
                return (block.input, {"tokens_in": resp.usage.input_tokens,
                                      "tokens_out": resp.usage.output_tokens})
        raise ValueError("model returned no tool_use block")


class OllamaProvider:
    name = "ollama"
    def __init__(self, model: str, base_url: str, num_ctx: int, timeout: float):
        self.model = model
        self._base_url = base_url.rstrip("/")
        self._num_ctx = num_ctx
        self._timeout = timeout
    def complete_json(self, system, user, schema, *, temperature=None, reasoning_effort=None):
        body = {"model": self.model, "stream": False, "format": schema,
                "options": {"num_ctx": self._num_ctx},
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}]}
        if temperature is not None:
            body["options"]["temperature"] = temperature
        if reasoning_effort == "none":
            body["think"] = False
        resp = httpx.post(f"{self._base_url}/api/chat", json=body, timeout=self._timeout)
        resp.raise_for_status()
        b = resp.json()
        is_length_truncated = b.get("done_reason") == "length"
        if is_length_truncated:
            logger.warning(
                "Ollama response was truncated: done_reason='length' (model=%r, num_ctx=%s). "
                "Consider increasing num_ctx or raising token budget.",
                self.model,
                self._num_ctx,
            )
        raw_content = b.get("message", {}).get("content", "")
        eval_count = b.get("eval_count", 0)

        # Logits Mask Deadlock / Premature EOS recovery:
        # If strict format: schema caused the model to produce 0 tokens, gracefully fallback to format: "json"
        # Note: Do not run fallback if truncated by length and content is empty (tokens exhausted during reasoning)
        if (not raw_content.strip() or eval_count == 0) and isinstance(schema, dict) and not is_length_truncated:
            logger.warning(
                "Ollama GBNF mask deadlock / premature EOS detected (eval_count=%s, empty content for model=%r). "
                "Executing graceful fallback to format='json' with prompt schema injection...",
                eval_count, self.model,
            )
            fallback_system = _schema_system(system, schema)
            fallback_body = dict(body)
            fallback_body["format"] = "json"
            fallback_body["messages"] = [
                {"role": "system", "content": fallback_system},
                {"role": "user", "content": user},
            ]
            if temperature is not None:
                fallback_body["options"] = dict(fallback_body.get("options", {}))
                fallback_body["options"]["temperature"] = min(temperature, 0.5)
            fallback_resp = httpx.post(f"{self._base_url}/api/chat", json=fallback_body, timeout=self._timeout)
            if fallback_resp.is_success:
                b = fallback_resp.json()
                is_length_truncated = b.get("done_reason") == "length"
                raw_content = b.get("message", {}).get("content", "")
                eval_count = b.get("eval_count", eval_count)

        if is_length_truncated and not raw_content.strip():
            raise RuntimeError(
                f"Ollama response was truncated: done_reason='length' (model={self.model!r}, num_ctx={self._num_ctx}, eval_count={eval_count}). "
                f"The context window was exhausted before completing generation. "
                f"Increase OLLAMA_NUM_CTX (e.g. 32768 or 65536) in ai/mcp/.env or choose a model with less reasoning overhead."
            )

        try:
            data = parse_json_result(raw_content, schema=schema, provider_name="ollama")
        except json.JSONDecodeError as exc:
            if is_length_truncated:
                raise RuntimeError(
                    f"Ollama response was truncated mid-stream: done_reason='length' (model={self.model!r}, num_ctx={self._num_ctx}, eval_count={eval_count}). "
                    f"Increase OLLAMA_NUM_CTX in ai/mcp/.env or choose a model with larger context."
                ) from exc
            raise

        return (data, {"tokens_in": b.get("prompt_eval_count"), "tokens_out": b.get("eval_count")})


class LMStudioProvider:
    name = "lmstudio"
    _timeout = 90.0  # class default; __init__ overrides
    def __init__(self, model: str, base_url: str, api_key: str, timeout: float):
        self.model = model
        self._base_url = base_url
        self._api_key = api_key or "lm-studio"
        self._timeout = timeout
    def complete_json(self, system, user, schema, *, temperature=None, reasoning_effort=None):
        from openai import OpenAI
        max_retries = int(os.environ.get("LMSTUDIO_MAX_RETRIES", "0"))
        client = OpenAI(
            api_key=self._api_key,
            base_url=self._base_url,
            timeout=self._timeout,
            max_retries=max_retries,
        )
        kwargs = dict(model=self.model,
                      response_format={"type": "json_schema",
                                       "json_schema": {"name": "result", "schema": schema, "strict": True}},
                      messages=[{"role": "system", "content": _schema_system(system, schema)},
                                {"role": "user", "content": user}])
        if temperature is not None:
            kwargs["temperature"] = temperature
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        max_tokens = int(os.environ.get("LMSTUDIO_MAX_TOKENS", "32768"))
        kwargs["max_tokens"] = max_tokens
        try:
            try:
                resp = llm_compat.chat_completion(client, **kwargs)
            except Exception as exc:
                if not is_model_not_found_error(exc):
                    raise
                try:
                    models_page = client.models.list()
                    available = [m.id for m in getattr(models_page, "data", []) if getattr(m, "id", None)]
                except Exception:
                    available = []
                fallback = select_fallback_model(
                    self.model,
                    available,
                    preferred=(DEFAULT_LMSTUDIO_MODEL, "gpt-oss-20b"),
                )
                if not fallback:
                    raise
                logger.warning(
                    "LM Studio model %r not found on %s; falling back to %r (available=%s)",
                    self.model,
                    self._base_url,
                    fallback,
                    available,
                )
                resp = llm_compat.chat_completion(client, **{**kwargs, "model": fallback})
        except Exception as exc:
            msg = str(exc)
            if "exceed_context_size" in msg or "exceeds the available context" in msg:
                raise RuntimeError(
                    f"LM Studio context too small (server={self._base_url}, model={self.model!r}). "
                    f"Increase the model's context length in LM Studio. Original error: {msg}"
                ) from exc
            if "timed out" in msg.lower() or "timeout" in msg.lower():
                raise TimeoutError(
                    f"LM Studio request timed out after {self._timeout}s (model={self.model!r}, server={self._base_url}). "
                    f"Increase POST_TIMEOUT in ai/mcp/.env or choose a faster model. Original error: {msg}"
                ) from exc
            raise
        if resp.choices and getattr(resp.choices[0], "finish_reason", None) == "length":
            # Truncated by the output-token cap: the JSON is incomplete and the post lost
            # material. Fail loudly rather than return a half-written body.
            raise RuntimeError(
                f"LM Studio response was truncated: finish_reason='length' (max_tokens={max_tokens}, "
                f"tokens_out={getattr(resp.usage, 'completion_tokens', None)}). "
                f"Raise LMSTUDIO_MAX_TOKENS / the model's context, or use a stronger backend for long notes."
            )
        raw_content = resp.choices[0].message.content
        data = parse_json_result(raw_content, schema=schema, provider_name="lmstudio")
        return (data,
                {"tokens_in": getattr(resp.usage, "prompt_tokens", None),
                 "tokens_out": getattr(resp.usage, "completion_tokens", None)})


_CLASSES = {
    "gemini": lambda c: GeminiProvider(c.gemini_model, c.gemini_api_key, c.timeout),
    "openai": lambda c: OpenAIProvider(c.openai_model, c.openai_api_key, c.openai_base_url, c.timeout),
    "anthropic": lambda c: AnthropicProvider(c.anthropic_model, c.anthropic_api_key, c.timeout),
    "ollama": lambda c: OllamaProvider(c.ollama_model, c.ollama_base_url, c.ollama_num_ctx, c.timeout),
    "lmstudio": lambda c: LMStudioProvider(c.lm_studio_model, c.lm_studio_base_url, c.lm_studio_api_key, c.timeout),
}
_KEYS = {"gemini": lambda c: c.gemini_api_key, "openai": lambda c: c.openai_api_key,
         "anthropic": lambda c: c.anthropic_api_key}


def get_provider(name: str | None, config: StructuredConfig) -> FallbackProvider:
    chosen = (name or "auto").lower()
    if chosen == "auto":
        configured = [n for n in AUTO_ORDER if _KEYS[n](config)]
        if not configured:
            raise RuntimeError("no LLM API key configured; set GEMINI_API_KEY, OPENAI_API_KEY or ANTHROPIC_API_KEY")
        return FallbackProvider([_CLASSES[n](config) for n in configured])
    if chosen in _KEYS:
        if not _KEYS[chosen](config):
            raise RuntimeError(f"no API key configured for provider {chosen!r}")
        return FallbackProvider([_CLASSES[chosen](config)])
    if chosen in ("ollama", "lmstudio"):
        return FallbackProvider([_CLASSES[chosen](config)])
    raise ValueError(f"unknown provider {chosen!r}; use auto, gemini, openai, anthropic, ollama or lmstudio")
