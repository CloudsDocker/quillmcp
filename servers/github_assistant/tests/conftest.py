import json
import os

import pytest

# Test fixtures use generic tenants (alpha/beta) with generic gh logins (alice/bob).
# Set these BEFORE accounts.py is first imported so its module-level JSON env
# loading picks them up.
os.environ.setdefault("GH_OWNER_ACCOUNTS", json.dumps({
    "alpha-corp": "alice",
    "beta-group": "bob",
    "bob": "bob",
    "personal-user": "personal-user",
}))
os.environ.setdefault("GH_ACCOUNT_ALIASES", json.dumps({
    "alpha": "alice",
    "a": "alice",
    "beta": "bob",
    "b": "bob",
    "personal-user": "personal-user",
    "personal": "personal-user",
}))
os.environ.setdefault("GH_OWNER_NORMALIZE", json.dumps({
    "alpha": "alpha-corp",
    "beta": "beta-group",
}))
os.environ.setdefault("GH_CHAT_FOR_ACCOUNT", json.dumps({
    "alice": "Google Chat",
    "bob": "Microsoft Teams",
}))

TEST_DSN = os.getenv("PR_PIPELINE_TEST_DATABASE_URL")

requires_db = pytest.mark.skipif(
    not TEST_DSN,
    reason="PR_PIPELINE_TEST_DATABASE_URL unset; point it at a disposable Postgres or Neon branch",
)


@pytest.fixture
def clean_db():
    """An empty database: every table these tests touch is dropped first."""
    import psycopg

    with psycopg.connect(TEST_DSN, autocommit=True) as conn:
        conn.execute(
            "DROP TABLE IF EXISTS pr_merge_tokens, pr_pipeline, pr_pipeline_migrations,"
            " checkpoints, checkpoint_blobs, checkpoint_writes, checkpoint_migrations CASCADE"
        )
    return TEST_DSN


@pytest.fixture(autouse=True)
def _no_real_gh_discovery(monkeypatch):
    """Tests never ask the real `gh` which accounts are logged in."""
    import accounts

    monkeypatch.setattr(accounts, "_discovered", [])
