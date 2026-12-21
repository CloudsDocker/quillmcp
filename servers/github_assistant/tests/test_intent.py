from llm_core import StubProvider

import intent

GOOD = {
    "kind": "search", "account": "alpha", "pr_state": "merged", "base": "master",
    "created_days_ago": [0, 2], "created_within_days": None, "repo_contains": ["encoding"],
    "repo_ends_with": ["dags"], "worklist_state": None, "action": None, "target": None,
    "target_number": None,
}


def test_valid_intent_passes_through():
    assert intent.parse_intent("list my PRs ...", provider=StubProvider(GOOD)) == GOOD


def test_bad_enum_fails_closed():
    out = intent.parse_intent("x", provider=StubProvider({**GOOD, "action": "delete_repo"}))
    assert out["kind"] == "unknown"


def test_missing_key_fails_closed():
    bad = dict(GOOD)
    del bad["target"]
    assert intent.parse_intent("x", provider=StubProvider(bad))["kind"] == "unknown"


def test_action_without_target_fails_closed():
    out = intent.parse_intent("x", provider=StubProvider({**GOOD, "kind": "action", "action": "merge"}))
    assert out["kind"] == "unknown"


def test_provider_error_fails_closed():
    class Broken:
        def complete_json(self, *a, **k):
            raise ConnectionError("lm studio down")
    out = intent.parse_intent("x", provider=Broken())
    assert out["kind"] == "unknown" and "lm studio down" in out["reason"]
