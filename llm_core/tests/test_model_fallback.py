from llm_core.model_fallback import (
    is_chat_capable_model,
    is_model_not_found_error,
    select_fallback_model,
)


def test_is_model_not_found_error_detects_known_patterns():
    assert is_model_not_found_error("Error code: 404 - model_not_found")
    assert is_model_not_found_error(RuntimeError("Model baidu/ernie-4.5-21b-a3b not found"))
    assert is_model_not_found_error("No such model: foo")
    assert is_model_not_found_error("Failed to load model xyz")
    assert is_model_not_found_error("model foo does not exist")
    assert not is_model_not_found_error("Connection timed out after 30s")
    assert not is_model_not_found_error("404 page not found")


def test_is_chat_capable_model_filters_non_chat_markers():
    assert is_chat_capable_model("openai/gpt-oss-20b")
    assert not is_chat_capable_model("text-embedding-nomic-embed-text-v1.5")
    assert not is_chat_capable_model("bge-small-en-v1.5")
    assert not is_chat_capable_model("jina-reranker-v2")
    assert not is_chat_capable_model("")
    assert is_chat_capable_model("custom-embed", non_chat_markers=("rerank",))


def test_select_fallback_model_prefers_exact_then_substring_then_first():
    available = [
        "text-embedding-nomic",
        "qwen/qwen3-14b",
        "openai/gpt-oss-20b-q4",
        "openai/gpt-oss-20b",
    ]
    assert (
        select_fallback_model(
            "baidu/ernie-4.5-21b-a3b",
            available,
            preferred=("openai/gpt-oss-20b",),
        )
        == "openai/gpt-oss-20b"
    )
    assert (
        select_fallback_model(
            "openai/gpt-oss-20b",
            available,
            preferred=("gpt-oss-20b",),
        )
        == "openai/gpt-oss-20b-q4"
    )
    assert (
        select_fallback_model(
            "missing",
            ["bge-small", "text-embedding-3-small"],
        )
        is None
    )
