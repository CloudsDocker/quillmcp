"""Behavioral lock for call_llm — mirrors the contract gdocs_extract relied on.

litellm.completion is always mocked; these tests never touch the network.
"""
import llm_core
from llm_core import LLMConfig, call_llm


def _ok(text):
    """A minimal stand-in for a litellm ModelResponse (indexable like the real one)."""
    return {"choices": [{"message": {"content": text}}]}


def _config(**over):
    base = dict(
        ollama_base_url="http://ollama:11434",
        lm_studio_base_url="http://lmstudio:1234/v1",
        lm_studio_api_key="lm-studio",
        openai_api_key="sk-test",
        openai_base_url="https://api.openai.com/v1",
        gemini_api_key="gm-test",
    )
    base.update(over)
    return LLMConfig(**base)


def test_explicit_provider_success_reports_provider_and_model(monkeypatch):
    monkeypatch.setattr(llm_core.litellm, "completion", lambda **kw: _ok("  hi  "))
    answer, used = call_llm("q", "sys", provider="openai", model="gpt-4o", config=_config())
    assert answer == "hi"  # stripped
    assert used == "openai:gpt-4o"


def test_unknown_provider_returns_warning_without_calling(monkeypatch):
    called = False

    def boom(**kw):
        nonlocal called
        called = True
        return _ok("x")

    monkeypatch.setattr(llm_core.litellm, "completion", boom)
    answer, used = call_llm("q", "sys", provider="bananas", model="m", config=_config())
    assert answer == "⚠️ 未知的 LLM provider: bananas"
    assert used == ""
    assert called is False


def test_explicit_provider_failure_returns_failure_message(monkeypatch):
    def raise_err(**kw):
        raise RuntimeError("model not pulled")

    monkeypatch.setattr(llm_core.litellm, "completion", raise_err)
    answer, used = call_llm("q", "sys", provider="ollama", model="qwen3:30b", config=_config())
    assert answer.startswith("⚠️ 调用 ollama:qwen3:30b 失败")
    assert used == ""


def test_lm_studio_routes_through_openai_compatible_base(monkeypatch):
    seen = {}
    monkeypatch.setattr(llm_core.litellm, "completion", lambda **kw: seen.update(kw) or _ok("ok"))
    call_llm("q", "sys", provider="lm studio", model="qwen3", config=_config())
    assert seen["model"] == "openai/qwen3"
    assert seen["api_base"] == "http://lmstudio:1234/v1"
    assert seen["api_key"] == "lm-studio"


def test_ollama_routes_through_ollama_chat(monkeypatch):
    seen = {}
    monkeypatch.setattr(llm_core.litellm, "completion", lambda **kw: seen.update(kw) or _ok("ok"))
    call_llm("q", "sys", provider="ollama", model="qwen3:30b", config=_config())
    assert seen["model"] == "ollama_chat/qwen3:30b"
    assert seen["api_base"] == "http://ollama:11434"


def test_gemini_routes_through_gemini_provider(monkeypatch):
    seen = {}
    monkeypatch.setattr(llm_core.litellm, "completion", lambda **kw: seen.update(kw) or _ok("ok"))
    call_llm("q", "sys", provider="gemini", model="gemini-2.5-flash", config=_config())
    assert seen["model"] == "gemini/gemini-2.5-flash"


def test_auto_mode_uses_first_working_ollama_model(monkeypatch):
    # Fail the first fallback model, succeed on the second.
    def completion(**kw):
        if kw["model"] == "ollama_chat/qwen3:30b":
            raise RuntimeError("down")
        return _ok("auto answer")

    monkeypatch.setattr(llm_core.litellm, "completion", completion)
    cfg = _config()
    cfg.fallback_ollama_models = ["qwen3:30b", "llama3.1:8b"]
    answer, used = call_llm("q", "sys", config=cfg)
    assert answer == "auto answer"
    assert used == "ollama:llama3.1:8b"


def test_auto_mode_falls_back_to_openai_when_all_local_fail(monkeypatch):
    def completion(**kw):
        if kw["model"].startswith("ollama_chat/"):
            raise RuntimeError("down")
        return _ok("cloud answer")

    monkeypatch.setattr(llm_core.litellm, "completion", completion)
    cfg = _config()
    cfg.fallback_ollama_models = ["qwen3:30b"]
    cfg.fallback_openai_model = "gpt-4o-mini"
    answer, used = call_llm("q", "sys", config=cfg)
    assert answer == "cloud answer"
    assert used == "openai:gpt-4o-mini"


def test_auto_mode_all_fail_returns_final_warning(monkeypatch):
    monkeypatch.setattr(
        llm_core.litellm, "completion", lambda **kw: (_ for _ in ()).throw(RuntimeError("x"))
    )
    cfg = _config()
    cfg.fallback_ollama_models = ["qwen3:30b"]
    answer, used = call_llm("q", "sys", config=cfg)
    assert answer.startswith("⚠️ 抱歉，当前暂无可用的大语言模型")
    assert used == ""


def test_openai_skipped_when_no_api_key(monkeypatch):
    # In auto mode with no OpenAI key and all ollama failing, we must not even call openai.
    def completion(**kw):
        if kw["model"].startswith("openai/"):
            raise AssertionError("must not call openai without a key")
        raise RuntimeError("ollama down")

    monkeypatch.setattr(llm_core.litellm, "completion", completion)
    cfg = _config(openai_api_key=None)
    cfg.fallback_ollama_models = ["qwen3:30b"]
    answer, used = call_llm("q", "sys", config=cfg)
    assert answer.startswith("⚠️ 抱歉")
    assert used == ""
