"""Unit tests for pr_hook engine."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import pr_hook


@pytest.fixture(autouse=True)
def temp_hook_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store_file = tmp_path / "pr_hooks.json"
    monkeypatch.setattr(pr_hook, "HOOKS_STORE_PATH", store_file)
    monkeypatch.setattr(pr_hook, "POLL_SCRIPT_PATH", tmp_path / "poll.sh")
    monkeypatch.setattr(pr_hook, "POLL_LOG_PATH", tmp_path / "poll.log")
    # Mock subprocess.run to avoid modifying system crontab in tests
    monkeypatch.setattr("subprocess.run", MagicMock(return_value=MagicMock(returncode=0, stdout="")))
    return store_file


def test_register_hook_from_url(monkeypatch: pytest.MonkeyPatch):
    mock_details = {
        "repo": "alpha-corp/ops-dags",
        "account": "alice",
        "url": "https://github.com/alpha-corp/ops-dags/pull/13263",
        "title": "PROJ-964: Preview Tableau password sync targets",
        "reviewDecision": "REVIEW_REQUIRED",
        "approved_by": [],
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BLOCKED",
        "checks": "failing",
        "state": "OPEN",
        "is_ready": False,
    }
    monkeypatch.setattr(pr_hook, "fetch_pr_details", lambda repo, num: mock_details)

    hook = pr_hook.register_hook("https://github.com/alpha-corp/ops-dags/pull/13263")
    assert hook["id"] == "alpha-corp/ops-dags#13263"
    assert hook["number"] == 13263
    assert hook["repo"] == "alpha-corp/ops-dags"
    assert hook["last_state"]["review_decision"] == "REVIEW_REQUIRED"

    # Verify persistence
    hooks = pr_hook.list_hooks()
    assert len(hooks) == 1
    assert hooks[0]["id"] == "alpha-corp/ops-dags#13263"


def test_poll_hook_triggers_approval_event(monkeypatch: pytest.MonkeyPatch):
    mock_tg = MagicMock(return_value=True)
    mock_ntfy = MagicMock(return_value=True)
    monkeypatch.setattr(pr_hook, "send_telegram_notification", mock_tg)
    monkeypatch.setattr(pr_hook, "send_ntfy_notification", mock_ntfy)

    hook = {
        "id": "alpha-corp/ops-dags#13263",
        "repo": "alpha-corp/ops-dags",
        "number": 13263,
        "url": "https://github.com/alpha-corp/ops-dags/pull/13263",
        "title": "PROJ-964",
        "notify_on": ["approval", "mergeable", "ready"],
        "last_state": {
            "review_decision": "REVIEW_REQUIRED",
            "approved_by": [],
            "mergeable": "MERGEABLE",
            "merge_state_status": "BLOCKED",
            "checks": "failing",
            "state": "OPEN",
            "is_ready": False,
        },
        "notified_events": [],
        "completed": False,
    }

    # New state: approved!
    approved_details = {
        "repo": "alpha-corp/ops-dags",
        "account": "alice",
        "url": "https://github.com/alpha-corp/ops-dags/pull/13263",
        "title": "PROJ-964",
        "reviewDecision": "APPROVED",
        "approved_by": ["alice_reviewer"],
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BLOCKED",
        "checks": "failing",
        "state": "OPEN",
        "is_ready": False,
    }
    monkeypatch.setattr(pr_hook, "fetch_pr_details", lambda repo, num: approved_details)

    events = pr_hook.poll_hook(hook)
    assert "approval" in events
    assert mock_tg.called
    assert mock_ntfy.called
    assert "approval" in hook["notified_events"]


def test_poll_hook_triggers_mergeable_and_ready(monkeypatch: pytest.MonkeyPatch):
    mock_tg = MagicMock(return_value=True)
    mock_ntfy = MagicMock(return_value=True)
    monkeypatch.setattr(pr_hook, "send_telegram_notification", mock_tg)
    monkeypatch.setattr(pr_hook, "send_ntfy_notification", mock_ntfy)

    hook = {
        "id": "alpha-corp/ops-dags#13263",
        "repo": "alpha-corp/ops-dags",
        "number": 13263,
        "url": "https://github.com/alpha-corp/ops-dags/pull/13263",
        "title": "PROJ-964",
        "notify_on": ["approval", "mergeable", "ready"],
        "last_state": {
            "review_decision": "APPROVED",
            "approved_by": ["alice_reviewer"],
            "mergeable": "UNKNOWN",
            "merge_state_status": "BLOCKED",
            "checks": "failing",
            "state": "OPEN",
            "is_ready": False,
        },
        "notified_events": ["approval"],
        "completed": False,
    }

    # Now checks turned green and mergeable is MERGEABLE
    ready_details = {
        "repo": "alpha-corp/ops-dags",
        "account": "alice",
        "url": "https://github.com/alpha-corp/ops-dags/pull/13263",
        "title": "PROJ-964",
        "reviewDecision": "APPROVED",
        "approved_by": ["alice_reviewer"],
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "checks": "green",
        "state": "OPEN",
        "is_ready": True,
    }
    monkeypatch.setattr(pr_hook, "fetch_pr_details", lambda repo, num: ready_details)

    events = pr_hook.poll_hook(hook)
    assert "mergeable" in events
    assert "ready" in events
    assert "ready" in hook["notified_events"]


def test_remove_hook(monkeypatch: pytest.MonkeyPatch):
    mock_details = {
        "repo": "alpha-corp/ops-dags",
        "account": "alice",
        "url": "https://github.com/alpha-corp/ops-dags/pull/13263",
        "title": "PROJ-964",
        "reviewDecision": "REVIEW_REQUIRED",
        "approved_by": [],
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BLOCKED",
        "checks": "failing",
        "state": "OPEN",
        "is_ready": False,
    }
    monkeypatch.setattr(pr_hook, "fetch_pr_details", lambda repo, num: mock_details)

    pr_hook.register_hook("alpha-corp/ops-dags", 13263)
    assert len(pr_hook.list_hooks()) == 1

    removed = pr_hook.remove_hook("https://github.com/alpha-corp/ops-dags/pull/13263")
    assert removed is True
    assert len(pr_hook.list_hooks()) == 0
