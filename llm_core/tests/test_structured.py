import pytest
from llm_core.structured import _clean_json_str, StubProvider, FallbackProvider

SECRET = "sk-super-secret-value"


class Fake:
    def __init__(self, name, model, exc=None):
        self.name, self.model, self.exc = name, model, exc
    def complete_json(self, system, user, schema, *, temperature=None):
        if self.exc:
            raise self.exc
        return ({"who": self.name}, {"tokens_in": 1, "tokens_out": 2})


def test_clean_json_strips_fences():
    assert _clean_json_str('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert _clean_json_str('```\n{"a": 1}\n```') == '{"a": 1}'
    assert _clean_json_str('{"a": 1}') == '{"a": 1}'


def test_stub_has_model_and_usage():
    data, usage = StubProvider({"a": 1}).complete_json("s", "u", {})
    assert data == {"a": 1} and usage["tokens_in"] == 0


def test_fallback_uses_primary_when_it_works():
    fp = FallbackProvider([Fake("gemini", "g1"), Fake("openai", "o1")])
    data, usage = fp.complete_json("s", "u", {})
    assert data == {"who": "gemini"} and usage["provider"] == "gemini" and usage["model"] == "g1"
    assert fp.model == "g1"


def test_fallback_falls_through_on_error():
    fp = FallbackProvider([Fake("gemini", "g1", RuntimeError(SECRET)), Fake("openai", "o1")])
    data, usage = fp.complete_json("s", "u", {})
    assert data == {"who": "openai"} and usage["model"] == "o1"


def test_all_fail_lists_types_and_leaks_nothing(caplog):
    fp = FallbackProvider([Fake("gemini", "g", ValueError(SECRET)), Fake("openai", "o", KeyError(SECRET))])
    with pytest.raises(RuntimeError) as ei:
        fp.complete_json("s", "u", {})
    msg = str(ei.value)
    assert "gemini (ValueError)" in msg and "openai (KeyError)" in msg
    assert SECRET not in msg and SECRET not in caplog.text


def test_single_provider_reraises_original_error():
    hint = "LM Studio context too small — increase the model's context length"
    fp = FallbackProvider([Fake("lmstudio", "m", RuntimeError(hint))])
    with pytest.raises(RuntimeError) as ei:
        fp.complete_json("s", "u", {})
    assert hint in str(ei.value)
    assert "all LLM providers failed" not in str(ei.value)


def test_stub_provider_has_name():
    assert StubProvider({}).name == "stub"


from types import SimpleNamespace
from llm_core import structured


def _gemini(resp):
    p = object.__new__(structured.GeminiProvider)
    p.name = "gemini"; p.model = "g-model"
    p._client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **kw: resp))
    return p


def test_gemini_parses_json_and_sums_thought_tokens():
    meta = SimpleNamespace(prompt_token_count=10, candidates_token_count=5, thoughts_token_count=7)
    data, usage = _gemini(SimpleNamespace(text='{"a": 1}', usage_metadata=meta)).complete_json("s", "u", {})
    assert data == {"a": 1} and usage == {"tokens_in": 10, "tokens_out": 12}


def test_gemini_invalid_json_raises():
    with pytest.raises(ValueError):
        _gemini(SimpleNamespace(text="not json", usage_metadata=None)).complete_json("s", "u", {})


def _openai(content):
    resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(prompt_tokens=4, completion_tokens=6),
    )
    p = object.__new__(structured.OpenAIProvider)
    p.name = "openai"; p.model = "o-model"
    p._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: resp)))
    return p


def test_openai_parses_json_and_usage():
    data, usage = _openai('{"b": 2}').complete_json("s", "u", {})
    assert data == {"b": 2} and usage == {"tokens_in": 4, "tokens_out": 6}


import httpx


def test_ollama_sends_num_ctx_and_format(monkeypatch):
    seen = {}
    def fake_post(url, json, timeout):
        seen.update(url=url, body=json)
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"message": {"content": '{"ok": 1}'},
                                             "prompt_eval_count": 3, "eval_count": 4})
    monkeypatch.setattr(structured.httpx, "post", fake_post)
    p = structured.OllamaProvider(model="qwen3:30b", base_url="http://h:11434", num_ctx=16384, timeout=5.0)
    data, usage = p.complete_json("s", "u", {"type": "object"}, temperature=0.9)
    assert data == {"ok": 1}
    assert seen["body"]["options"]["num_ctx"] == 16384
    assert seen["body"]["format"] == {"type": "object"}
    assert usage == {"tokens_in": 3, "tokens_out": 4}


def test_lmstudio_wraps_context_overflow(monkeypatch):
    def boom(client, **kw):
        raise RuntimeError("exceed_context_size: prompt is too long")
    monkeypatch.setattr(structured.llm_compat, "chat_completion", boom)
    p = object.__new__(structured.LMStudioProvider)
    p.name = "lmstudio"; p.model = "local"; p._base_url = "http://h:1234/v1"; p._api_key = "k"; p._timeout = 90.0
    with pytest.raises(RuntimeError, match="context"):
        p.complete_json("s", "u", {"type": "object"})


def test_lmstudio_wraps_timeout(monkeypatch):
    def boom(client, **kw):
        raise RuntimeError("Request timed out.")
    monkeypatch.setattr(structured.llm_compat, "chat_completion", boom)
    p = object.__new__(structured.LMStudioProvider)
    p.name = "lmstudio"; p.model = "local"; p._base_url = "http://h:1234/v1"; p._api_key = "k"; p._timeout = 90.0
    with pytest.raises(TimeoutError, match="timed out after 90.0s"):
        p.complete_json("s", "u", {"type": "object"})


def test_get_provider_auto_order_and_skips_missing_keys():
    cfg = structured.StructuredConfig(openai_api_key="o", anthropic_api_key="a")
    fp = structured.get_provider("auto", cfg)
    assert [p.name for p in fp.providers] == ["openai", "anthropic"]


def test_get_provider_unknown_raises():
    with pytest.raises(ValueError, match="unknown provider"):
        structured.get_provider("bogus", structured.StructuredConfig())


def test_parse_json_result_clean():
    res = structured.parse_json_result('{"title": "hello"}', {"type": "object"})
    assert res == {"title": "hello"}


def test_parse_json_result_fences_and_commentary():
    text = "Here is the response:\n```json\n{\"score\": 42}\n```\nHope it helps!"
    res = structured.parse_json_result(text)
    assert res == {"score": 42}


def test_parse_json_result_thinking_tags():
    text = "<think>Analyzing prompt...</think>\n```json\n{\"ok\": true}\n```"
    res = structured.parse_json_result(text)
    assert res == {"ok": True}


def test_parse_json_result_invalid_escape_sequences():
    # The exact issue in markdown-escapte-skills-telebot: backslash escapes like \_ and \d
    text = r'{"markdown": "re.sub(r\"(?<!\\)(?<=[^\W_])_(?=[^\W_])\", r\"\\_\", token)"}'
    schema = {"type": "object", "properties": {"markdown": {"type": "string"}}, "required": ["markdown"]}
    res = structured.parse_json_result(text, schema)
    assert "re.sub" in res["markdown"]


def test_parse_json_result_unescaped_newlines():
    text = '{"markdown": "Line 1\nLine 2\nLine 3"}'
    res = structured.parse_json_result(text)
    assert len(res["markdown"].splitlines()) == 3


def test_parse_json_result_truncated_json():
    text = '{"markdown": "This was cut off'
    res = structured.parse_json_result(text)
    assert res["markdown"] == "This was cut off"


def test_parse_json_result_pure_markdown_section_schema():
    pure_md = "### 一、 庖丁解牛\n\n这是直接返回的 Markdown 文本，没有外层 JSON。"
    schema = {"type": "object", "properties": {"markdown": {"type": "string"}}, "required": ["markdown"]}
    res = structured.parse_json_result(pure_md, schema)
    assert res == {"markdown": pure_md}


def test_parse_json_result_invalid_raises_informative_error():
    with pytest.raises(structured.json.JSONDecodeError) as exc_info:
        structured.parse_json_result("completely invalid non-json", {"type": "object", "properties": {"a": {"type": "number"}}})
    assert "Failed to parse or repair JSON" in str(exc_info.value)


def test_ollama_parses_escaped_json_and_handles_length_truncation(monkeypatch, caplog):
    def fake_post(url, json, timeout):
        # Return content with invalid escapes like \_ and done_reason="length"
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "message": {"content": r'{"markdown": "hello \_ world"}'},
                "done_reason": "length",
                "prompt_eval_count": 10,
                "eval_count": 20,
            },
        )
    monkeypatch.setattr(structured.httpx, "post", fake_post)
    p = structured.OllamaProvider(model="gpt-oss:20b", base_url="http://localhost:11434", num_ctx=16384, timeout=5.0)
    schema = {"type": "object", "properties": {"markdown": {"type": "string"}}, "required": ["markdown"]}
    data, usage = p.complete_json("system", "user", schema)
    assert data["markdown"] == "hello \\_ world"
    assert usage["tokens_in"] == 10
    assert usage["tokens_out"] == 20
    assert "Ollama response was truncated: done_reason='length'" in caplog.text


def test_parse_json_result_empty_string_raises_informative_error():
    with pytest.raises(structured.json.JSONDecodeError) as exc_info:
        structured.parse_json_result("", {"type": "object"})
    assert "empty response (0 characters)" in str(exc_info.value)


def test_parse_json_result_markdown_post_schema_fallback():
    pure_md = "---\ntitle: \"My Awesome Post\"\ntags: [python, llm]\n---\n# My Awesome Post\n\nThis is the translated body."
    schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "body": {"type": "string"},
        },
        "required": ["title", "tags", "body"],
    }
    res = structured.parse_json_result(pure_md, schema)
    assert res["title"] == "My Awesome Post"
    assert res["tags"] == ["python", "llm"]
    assert "This is the translated body." in res["body"]


def test_ollama_length_truncation_empty_content_raises_runtime_error(monkeypatch):
    def fake_post(url, json, timeout):
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "message": {"content": "", "thinking": "Thinking..."},
                "done_reason": "length",
                "prompt_eval_count": 100,
                "eval_count": 16384,
            },
        )
    monkeypatch.setattr(structured.httpx, "post", fake_post)
    p = structured.OllamaProvider(model="gpt-oss:20b", base_url="http://localhost:11434", num_ctx=16384, timeout=5.0)
    schema = {"type": "object", "properties": {"body": {"type": "string"}}, "required": ["body"]}
    with pytest.raises(RuntimeError) as exc_info:
        p.complete_json("system", "user", schema)
    assert "done_reason='length'" in str(exc_info.value)
    assert "OLLAMA_NUM_CTX" in str(exc_info.value)


def test_lmstudio_model_not_found_falls_back_to_available_model(monkeypatch):
    from types import SimpleNamespace

    seen_models = []

    class FakeModels:
        def list(self):
            return SimpleNamespace(
                data=[
                    SimpleNamespace(id="text-embedding-nomic"),
                    SimpleNamespace(id="openai/gpt-oss-20b"),
                ]
            )

    class FakeClient:
        models = FakeModels()

    def fake_chat_completion(client, **kwargs):
        seen_models.append(kwargs["model"])
        if kwargs["model"] == "baidu/ernie-4.5-21b-a3b":
            raise RuntimeError("Error code: 404 - {'error': 'Model baidu/ernie-4.5-21b-a3b not found'}")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )

    import openai
    monkeypatch.setattr(openai, "OpenAI", lambda **kw: FakeClient())
    monkeypatch.setattr(structured.llm_compat, "chat_completion", fake_chat_completion)

    p = structured.LMStudioProvider(
        model="baidu/ernie-4.5-21b-a3b",
        base_url="http://localhost:1234/v1",
        api_key="lm-studio",
        timeout=5.0,
    )
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    data, usage = p.complete_json("system", "user", schema)
    assert data == {"ok": True}
    assert seen_models == ["baidu/ernie-4.5-21b-a3b", "openai/gpt-oss-20b"]
    assert usage == {"tokens_in": 10, "tokens_out": 5}

