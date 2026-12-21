import httpx
import pytest

import notify


def test_ntfy_message_carries_repo_and_number_only():
    title, text = notify.ntfy_message("deploy_failed", "alpha-corp/example-dags", 42)
    assert title == "example-dags#42"
    assert text == "deploy failed"


def test_ntfy_rejects_free_text():
    with pytest.raises(ValueError):
        notify.ntfy_message("Secret PR title here", "o/r", 1)


def test_notify_ntfy_posts_and_hides_topic(monkeypatch):
    sent = {}

    def post(url, content, headers, timeout):
        sent.update(url=url, content=content, headers=headers)
        return httpx.Response(500)

    monkeypatch.setenv("PR_PIPELINE_NTFY_TOPIC", "s3cret-topic")
    monkeypatch.setattr(notify.httpx, "post", post)
    with pytest.raises(RuntimeError) as err:
        notify.notify_ntfy("manual_test_due", "o/repo", 7, day=4, priority=4)
    assert "s3cret-topic" not in str(err.value)
    assert sent["content"] == b"manual test outstanding (day 4)"
    assert sent["headers"] == {"Title": "repo#7", "Priority": "4"}


def test_approval_email_is_paste_ready():
    pr = {"repo": "alpha-corp/acme", "number": 5, "title": "Fix encoding",
          "url": "https://github.com/alpha-corp/acme/pull/5", "head_ref": "fix", "base_ref": "develop"}
    subject, body = notify.approval_email(pr, "alice")
    assert subject == "[PR approval] alpha-corp/acme#5"
    assert "Paste into Google Chat" in body
    assert "Fix encoding" in body and pr["url"] in body
    assert "Microsoft Teams" in notify.approval_email(pr, "bob")[1]
