import socket
import threading

import pytest

from llm_core import env


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Start from a known environment; the real ai/mcp/.env must not leak in."""
    for name in (
        "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL",
        "LMSTUDIO_BASE_URL", "LMSTUDIO_BASE_URL_CANDIDATES", "LMSTUDIO_API_KEY",
        "LMSTUDIO_MODEL", "OLLAMA_BASE_URL", "OLLAMA_HOST", "OLLAMA_MODEL",
        "OLLAMA_NUM_CTX", "LLM_TIMEOUT", "GEMINI_MODEL", "OPENAI_MODEL",
        "ANTHROPIC_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    # load_env() is a no-op here: these tests drive os.environ directly.
    monkeypatch.setattr(env, "_loaded", True)
    env.resolve_lmstudio_base_url.cache_clear()
    yield
    env.resolve_lmstudio_base_url.cache_clear()


def test_env_path_points_at_the_single_shared_file():
    assert env.ENV_PATH == env.MCP_ROOT / ".env"
    assert env.MCP_ROOT.name == "mcp"


def test_lmstudio_explicit_url_skips_the_probe(monkeypatch):
    monkeypatch.setenv("LMSTUDIO_BASE_URL", "http://pinned:1234/v1")
    monkeypatch.setattr(env, "_reachable", lambda url: pytest.fail("must not probe"))
    assert env.resolve_lmstudio_base_url() == "http://pinned:1234/v1"


def test_lmstudio_takes_the_first_reachable_candidate(monkeypatch):
    monkeypatch.setenv("LMSTUDIO_BASE_URL_CANDIDATES", "http://a:1/v1, http://b:2/v1, http://c:3/v1")
    monkeypatch.setattr(env, "_reachable", lambda url: url == "http://b:2/v1")
    assert env.resolve_lmstudio_base_url() == "http://b:2/v1"


def test_lmstudio_falls_back_to_first_candidate_when_none_answer(monkeypatch):
    """Nothing reachable is reported by the real call, not by guessing here."""
    monkeypatch.setenv("LMSTUDIO_BASE_URL_CANDIDATES", "http://a:1/v1,http://b:2/v1")
    monkeypatch.setattr(env, "_reachable", lambda url: False)
    assert env.resolve_lmstudio_base_url() == "http://a:1/v1"


def test_lmstudio_uses_built_in_candidates_when_unset(monkeypatch):
    seen = []
    monkeypatch.setattr(env, "_reachable", lambda url: seen.append(url) or False)
    env.resolve_lmstudio_base_url()
    assert seen == list(env._default_candidates())


def test_ollama_base_url_prefers_base_url_then_host(monkeypatch):
    assert env.ollama_base_url() == "http://localhost:11434"
    monkeypatch.setenv("OLLAMA_HOST", "http://host:11434")
    assert env.ollama_base_url() == "http://host:11434"
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://explicit:11434")
    assert env.ollama_base_url() == "http://explicit:11434"


def test_structured_config_reads_the_shared_names(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o")
    monkeypatch.setenv("OLLAMA_NUM_CTX", "4096")
    monkeypatch.setenv("LLM_TIMEOUT", "12.5")
    monkeypatch.setattr(env, "_reachable", lambda url: False)

    config = env.structured_config_from_env()

    assert (config.gemini_api_key, config.openai_api_key, config.anthropic_api_key) == ("g", "o", "a")
    assert config.openai_model == "gpt-4o"
    assert config.ollama_num_ctx == 4096
    assert config.timeout == 12.5


def test_openai_embed_model_is_not_the_chat_model(monkeypatch):
    """The merge split these two: gdocs_extract's embedding model used to share
    the OPENAI_MODEL name with everyone else's chat model."""
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o")
    monkeypatch.setenv("OPENAI_EMBED_MODEL", "text-embedding-3-small")
    monkeypatch.setattr(env, "_reachable", lambda url: False)
    assert env.structured_config_from_env().openai_model == "gpt-4o"


def test_overrides_win_over_the_environment(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT", "180.0")
    monkeypatch.setattr(env, "_reachable", lambda url: False)
    assert env.structured_config_from_env(timeout=500.0).timeout == 500.0


def test_unknown_override_is_rejected(monkeypatch):
    monkeypatch.setattr(env, "_reachable", lambda url: False)
    with pytest.raises(TypeError, match="no field 'nope'"):
        env.structured_config_from_env(nope=1)


def test_wsl_gateway_is_inserted_after_localhost(monkeypatch):
    monkeypatch.setattr(env, "_wsl_host_gateway", lambda: "172.30.1.1")
    seen = []
    monkeypatch.setattr(env, "_reachable", lambda url: seen.append(url) or False)
    env.resolve_lmstudio_base_url()
    assert seen[0] == "http://localhost:1234/v1"
    assert seen[1] == "http://172.30.1.1:1234/v1"


def test_missing_gateway_is_skipped_not_fatal(monkeypatch):
    monkeypatch.setattr(env, "_wsl_host_gateway", lambda: None)
    monkeypatch.setattr(env, "_reachable", lambda url: False)
    assert env.resolve_lmstudio_base_url() == "http://localhost:1234/v1"


def test_probe_accepts_401_as_lm_studio_present(monkeypatch):
    # With Bearer auth on, /v1/models answers 401 -- that proves LM Studio is there.
    monkeypatch.setattr(env, "_probe_status", lambda url: 401)
    assert env._reachable("http://host:1234/v1") is True


def test_probe_rejects_404_and_connection_error(monkeypatch):
    monkeypatch.setattr(env, "_probe_status", lambda url: 404)
    assert env._reachable("http://host:1234/v1") is False
    monkeypatch.setattr(env, "_probe_status", lambda url: None)
    assert env._reachable("http://host:1234/v1") is False


def test_wsl_gateway_reads_the_default_route(monkeypatch, tmp_path):
    route = tmp_path / "route"
    route.write_text(
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
        "eth0\t0008FEA9\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
        "eth0\t00000000\t014019AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
    )
    monkeypatch.setattr(env, "_PROC_NET_ROUTE", str(route))
    assert env._wsl_host_gateway() == "172.25.64.1"


def test_wsl_gateway_is_none_without_route_table(monkeypatch, tmp_path):
    monkeypatch.setattr(env, "_PROC_NET_ROUTE", str(tmp_path / "missing"))
    assert env._wsl_host_gateway() is None


def _serve_once(payload: bytes) -> tuple[str, threading.Thread]:
    """A localhost socket that answers one connection with raw bytes, then stops."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def run():
        try:
            conn, _ = server.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(payload)
        except OSError:
            pass
        finally:
            server.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}/v1", thread


def test_probe_returns_none_when_something_answers_but_not_in_http():
    """A non-HTTP service on port 1234 must not take down the caller.

    This is the mirrored-networking case the dynamic gateway introduced: the
    default route points at the home router, and whatever answers there is not
    LM Studio. urllib raises http.client.BadStatusLine, which is NOT an OSError.
    """
    url, thread = _serve_once(b"GARBAGE NOT HTTP\r\n\r\n")
    try:
        assert env._probe_status(url) is None
    finally:
        thread.join(timeout=2)


def test_probe_returns_none_for_a_closed_port():
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    assert env._probe_status(f"http://127.0.0.1:{port}/v1") is None


def test_probe_reads_a_real_http_status():
    url, thread = _serve_once(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
    try:
        assert env._probe_status(url) == 401
        assert env._reachable(url) is False  # socket is spent; a second GET fails
    finally:
        thread.join(timeout=2)


def test_probe_tolerates_a_trailing_slash_in_a_candidate():
    """A user-supplied candidate ending in `/` must not become `/v1//models`."""
    seen = {}

    class _Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class _Opener:
        def open(self, url, timeout=None):
            seen["url"] = url
            return _Resp()

    original = env.urlrequest.build_opener
    env.urlrequest.build_opener = lambda *a, **k: _Opener()
    try:
        env._probe_status("http://host:1234/v1/")
    finally:
        env.urlrequest.build_opener = original
    assert seen["url"] == "http://host:1234/v1/models"
