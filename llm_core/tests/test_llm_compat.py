from types import SimpleNamespace
from llm_core import llm_compat


def _client(calls):
    def create(**kwargs):
        calls.append(dict(kwargs))
        if "temperature" in kwargs:
            raise RuntimeError("Unsupported value: 'temperature' does not support 0.9")
        return SimpleNamespace(ok=True)
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def test_retries_without_temperature_and_remembers(monkeypatch, tmp_path):
    monkeypatch.setenv("BLOG_MODEL_CACHE", str(tmp_path / "models.json"))
    monkeypatch.setattr(llm_compat, "QUIRK_CACHE_PATH", tmp_path / "models.json")
    llm_compat._LOADED = False
    llm_compat._REJECTS_TEMPERATURE.clear()
    calls = []
    out = llm_compat.chat_completion(_client(calls), model="reasoner-x", temperature=0.9, messages=[])
    assert getattr(out, "ok", False) is True
    assert len(calls) == 2 and "temperature" not in calls[1]   # retried without it
    assert llm_compat.rejects_temperature("reasoner-x") is True  # learned
