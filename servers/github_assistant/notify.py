"""User notifications: ntfy (redacted) and email (full detail)."""

import os
import smtplib
from email.message import EmailMessage

import httpx

from accounts import CHAT_FOR_ACCOUNT

NTFY_SERVER = os.environ.get("PR_PIPELINE_NTFY_SERVER", "https://ntfy.sh")

# Callers pass an event, never free text, so the wording is fixed here.
#
# `title` is the one deliberate exception: the user asked for the PR title on
# the "you can merge it now" push, because `repo#number` alone did not tell
# them which change had cleared review. That does put the PR title on the ntfy
# broker, so PR_PIPELINE_NTFY_TOPIC is a secret: anyone who learns the topic
# can read these. Only pass `title` where the user has asked for it.
NTFY_EVENTS: dict[str, str] = {
    "deploy_succeeded": "deploy succeeded — manual test due",
    "deploy_failed": "deploy failed",
    "manual_test_due": "manual test outstanding",
    "morning_merge_due": "ready for your approval — merge when you are",
    "morning_merge_head_changed": "ready for your approval — head changed since you queued it",
    "morning_merge_cleared": "no longer ready — nothing merged, nothing queued",
    "review_approved": "approved — you can merge it now",
}


def ntfy_message(
    event: str, repo: str, number: int, day: int | None = None, title: str | None = None
) -> tuple[str, str]:
    if event not in NTFY_EVENTS:
        raise ValueError(f"unknown ntfy event {event!r}")
    heading = f"{repo.split('/', 1)[-1]}#{number}"
    text = NTFY_EVENTS[event] + (f" (day {day})" if day else "")
    if title:
        text += f"\n{title}"
    return heading, text


def notify_ntfy(
    event: str, repo: str, number: int, *, day: int | None = None, priority: int = 3,
    title: str | None = None,
) -> None:
    topic = os.environ.get("PR_PIPELINE_NTFY_TOPIC")
    if not topic:
        raise RuntimeError("PR_PIPELINE_NTFY_TOPIC is not set")
    heading, text = ntfy_message(event, repo, number, day, title)
    resp = httpx.post(
        f"{NTFY_SERVER.rstrip('/')}/{topic}",
        content=text.encode(),
        headers={"Title": heading, "Priority": str(priority)},
        timeout=15,
    )
    # Never let the topic (a de-facto secret) reach an error message.
    if resp.status_code >= 400:
        raise RuntimeError(f"ntfy publish failed with HTTP {resp.status_code}")


def approval_email(pr: dict, account: str) -> tuple[str, str]:
    """(subject, body). The body is the paste-ready chat message plus the PR URL."""
    repo, number = pr["repo"], pr["number"]
    chat = CHAT_FOR_ACCOUNT.get(account, "team chat")
    subject = f"[PR approval] {repo}#{number}"
    message = (
        f"Hi team, could I please get a review on this PR?\n"
        f"{pr['title']}\n"
        f"{pr['url']}\n"
        f"{pr['head_ref']} → {pr['base_ref']}"
    )
    body = f"Paste into {chat}:\n\n{message}\n"
    return subject, body


def send_email(subject: str, body: str) -> None:
    """Send `body` as an email using standard SMTP env vars.

    Required: SMTP_HOST, SMTP_USER, SMTP_PASSWORD, SMTP_TO.
    Optional: SMTP_PORT (default 465, SSL).
    """
    host = os.environ["SMTP_HOST"]
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    to_addr = os.environ["SMTP_TO"]
    port = int(os.environ.get("SMTP_PORT", "465"))
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP_SSL(host, port) as s:
        s.login(user, password)
        s.send_message(msg)
