"""PR Hook & Watcher Engine for GitHub Pull Requests.

Monitors PRs for:
1. Approval received (reviewDecision becomes APPROVED or a reviewer approves)
2. Status changed to mergeable (mergeable becomes MERGEABLE, checks pass)
3. Ready to merge (both approved and mergeable)

Notifies the user via Telegram and mobile push (ntfy.sh topic from
PR_PIPELINE_NTFY_TOPIC), and manages an automatic cron polling job during
work hours.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

try:
    from tg_markdown import to_markdown_v2
except ImportError:
    def to_markdown_v2(text: str) -> str:
        return text

from accounts import account_for_repo, gh_as, normalize_repo_name
from github import checks_summary

logger = logging.getLogger("github_assistant.pr_hook")

HOOKS_STORE_PATH = Path(
    os.environ.get("PR_HOOKS_STORE", Path.home() / ".github_assistant" / "pr_hooks.json")
)
JOBS_DIR = Path.home() / ".github_assistant_jobs"
POLL_SCRIPT_PATH = JOBS_DIR / "pr-hook-poll.sh"
POLL_LOG_PATH = JOBS_DIR / "pr-hook-poll.log"
CRON_COMMENT = "#pr-hook-poll"
CRON_SCHEDULE = "*/10 8-19 * * 1-5"  # Every 10 min, 08:00 - 19:59 Mon-Fri


# ==============================================================================
# Notification Helpers
# ==============================================================================

def _load_env_credentials() -> tuple[str, str, str]:
    """Retrieve Telegram token, Telegram chat ID, and ntfy topic."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    topic = os.environ.get("PR_PIPELINE_NTFY_TOPIC", "").strip()

    env_file = os.environ.get("GITHUB_ASSISTANT_ENV_FILE")
    candidate_files = [Path(env_file)] if env_file else [
        Path.home() / ".github_assistant" / ".env",
    ]
    for p in candidate_files:
        if p.is_file():
            try:
                for line in p.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("\"'")
                    if not token and k == "TELEGRAM_BOT_TOKEN" and v:
                        token = v
                    if not chat_id and k == "TELEGRAM_CHAT_ID" and v:
                        chat_id = v
                    if k == "PR_PIPELINE_NTFY_TOPIC" and v:
                        topic = v
            except Exception:
                pass

    return token, chat_id, topic


def send_telegram_notification(message: str) -> bool:
    """Send formatted alert to the user via Telegram Bot API."""
    token, chat_id, _ = _load_env_credentials()
    if not token or not chat_id:
        logger.warning("Telegram credentials not configured.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": to_markdown_v2(message),
        "parse_mode": "MarkdownV2",
    }
    try:
        resp = httpx.post(url, json=payload, timeout=15.0)
        if resp.status_code == 400:
            # Fallback to plain text if Markdown parsing failed
            payload.pop("parse_mode", None)
            payload["text"] = message
            resp = httpx.post(url, json=payload, timeout=15.0)
        return resp.is_success
    except Exception as e:
        logger.error("Failed to send Telegram alert: %s", e)
        return False


def send_ntfy_notification(
    title: str,
    message: str,
    click_url: str | None = None,
    tags: str = "white_check_mark",
) -> bool:
    """Send push notification to the user's phone via ntfy.sh."""
    _, _, topic = _load_env_credentials()
    ntfy_server = os.environ.get("PR_PIPELINE_NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    headers = {
        "Title": title,
        "Tags": tags,
        "Priority": "default",
    }
    if click_url:
        headers["Click"] = click_url

    try:
        resp = httpx.post(
            f"{ntfy_server}/{topic}",
            content=message.encode("utf-8"),
            headers=headers,
            timeout=15.0,
        )
        return resp.is_success
    except Exception as e:
        logger.error("Failed to send ntfy alert: %s", e)
        return False


# ==============================================================================
# GitHub PR Inspection
# ==============================================================================

def fetch_pr_details(repo: str, number: int) -> dict[str, Any]:
    """Fetch current review, mergeability, and check status for a PR."""
    repo_norm = normalize_repo_name(repo)
    account = account_for_repo(repo_norm)

    raw = gh_as(
        account,
        "pr",
        "view",
        str(number),
        "--repo",
        repo_norm,
        "--json",
        "number,title,url,state,isDraft,mergeable,mergeStateStatus,reviewDecision,latestReviews,statusCheckRollup,headRefName,baseRefName",
    )
    data = json.loads(raw)
    checks = checks_summary(data.pop("statusCheckRollup", None))
    data["checks"] = checks
    data["repo"] = repo_norm
    data["account"] = account

    # Extract all approved reviewers
    reviews = data.get("latestReviews") or []
    approved_by = [
        r.get("author", {}).get("login")
        for r in reviews
        if r.get("state") == "APPROVED" and r.get("author")
    ]
    data["approved_by"] = approved_by

    # Assess overall readiness
    decision = data.get("reviewDecision") or ""
    mergeable = data.get("mergeable") or ""
    data["is_approved"] = decision == "APPROVED" or bool(approved_by)
    data["is_mergeable"] = mergeable == "MERGEABLE"
    data["is_checks_ok"] = checks not in ("failing",)
    data["is_ready"] = (
        data["is_approved"]
        and data["is_mergeable"]
        and data["is_checks_ok"]
        and data.get("state") == "OPEN"
    )

    return data


# ==============================================================================
# Persistent Hooks Store
# ==============================================================================

def _load_store() -> dict[str, Any]:
    if not HOOKS_STORE_PATH.exists():
        return {"hooks": []}
    try:
        return json.loads(HOOKS_STORE_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("Could not read hooks store: %s", e)
        return {"hooks": []}


def _save_store(data: dict[str, Any]) -> None:
    HOOKS_STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    HOOKS_STORE_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")


def list_hooks(include_completed: bool = False) -> list[dict[str, Any]]:
    """List registered PR hooks."""
    data = _load_store()
    hooks = data.get("hooks", [])
    if not include_completed:
        return [h for h in hooks if not h.get("completed")]
    return hooks


def get_hook(repo: str, number: int) -> dict[str, Any] | None:
    """Retrieve an existing hook by repo and PR number."""
    repo_norm = normalize_repo_name(repo)
    for h in list_hooks(include_completed=True):
        if h["repo"] == repo_norm and h["number"] == int(number):
            return h
    return None


def register_hook(
    repo_or_url: str,
    number: int | None = None,
    notify_on: list[str] | None = None,
) -> dict[str, Any]:
    """Register a new PR hook to watch for approvals and mergeability changes.

    Args:
        repo_or_url: Full GitHub PR URL or repo name (e.g. 'example-org/example-repo').
        number: PR number (extracted from URL if omitted).
        notify_on: Events to alert on (default: ['approval', 'mergeable', 'ready']).

    Returns:
        Structured hook details with initial status and polling schedule.
    """
    # Parse target if PR URL
    if "github.com/" in repo_or_url:
        m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", repo_or_url)
        if not m:
            raise ValueError(f"Invalid GitHub PR URL: {repo_or_url}")
        repo = m.group(1)
        num = int(m.group(2))
    elif "/" in repo_or_url and "#" in repo_or_url:
        repo, num_str = repo_or_url.split("#", 1)
        num = int(num_str)
    elif number is not None:
        repo = repo_or_url
        num = int(number)
    else:
        raise ValueError(f"PR number is required for repo: {repo_or_url}")

    repo_norm = normalize_repo_name(repo)
    hook_id = f"{repo_norm}#{num}"

    # Fetch initial state from GitHub
    pr_data = fetch_pr_details(repo_norm, num)

    store = _load_store()
    hooks = store.get("hooks", [])

    # Check if already registered
    existing = next((h for h in hooks if h["id"] == hook_id and not h.get("completed")), None)
    now_iso = datetime.now(timezone.utc).isoformat()

    hook_entry: dict[str, Any] = {
        "id": hook_id,
        "repo": repo_norm,
        "number": num,
        "account": pr_data["account"],
        "url": pr_data["url"],
        "title": pr_data["title"],
        "notify_on": notify_on or ["approval", "mergeable", "ready"],
        "created_at": existing["created_at"] if existing else now_iso,
        "last_checked_at": now_iso,
        "last_state": {
            "review_decision": pr_data["reviewDecision"],
            "approved_by": pr_data["approved_by"],
            "mergeable": pr_data["mergeable"],
            "merge_state_status": pr_data["mergeStateStatus"],
            "checks": pr_data["checks"],
            "state": pr_data["state"],
            "is_ready": pr_data["is_ready"],
        },
        "notified_events": existing["notified_events"] if existing else [],
        "completed": False,
    }

    if existing:
        hooks = [h if h["id"] != hook_id else hook_entry for h in hooks]
    else:
        hooks.append(hook_entry)

    store["hooks"] = hooks
    _save_store(store)

    # Ensure background cron poller is installed
    ensure_cron_poller()

    return hook_entry


def remove_hook(repo_or_url: str, number: int | None = None) -> bool:
    """Remove a registered PR hook."""
    if "github.com/" in repo_or_url:
        m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", repo_or_url)
        if m:
            repo = m.group(1)
            num = int(m.group(2))
        else:
            repo = repo_or_url
            num = int(number or 0)
    elif "/" in repo_or_url and "#" in repo_or_url:
        repo, num_str = repo_or_url.split("#", 1)
        num = int(num_str)
    elif number is not None:
        repo = repo_or_url
        num = int(number)
    else:
        repo = repo_or_url
        num = 0

    repo_norm = normalize_repo_name(repo)
    hook_id = f"{repo_norm}#{num}"

    store = _load_store()
    hooks = store.get("hooks", [])
    filtered = [h for h in hooks if h["id"] != hook_id]

    if len(filtered) != len(hooks):
        store["hooks"] = filtered
        _save_store(store)
        remove_cron_poller_if_empty()
        return True
    return False


# ==============================================================================
# Cron Management
# ==============================================================================

def get_bash_executable() -> str:
    found = shutil.which("bash")
    if found:
        return found
    if Path("/bin/bash").exists():
        return "/bin/bash"
    return "/usr/bin/bash"


def ensure_cron_poller() -> None:
    """Create polling bash script and register in user's crontab if active hooks exist."""
    active = list_hooks(include_completed=False)
    if not active:
        return

    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    server_dir = Path(__file__).resolve().parent

    script_content = f"""#!/bin/bash
# PR Hook Poll for GitHub PRs. Managed by github_assistant.
# Automatically polls watched PRs for approval and mergeable status changes.
echo "=== PR hook poll $(date) ==="
export PATH="$HOME/.local/bin:/home/linuxbrew/.linuxbrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
uv run --directory {server_dir} python -m pr_hook poll
"""
    POLL_SCRIPT_PATH.write_text(script_content, encoding="utf-8")
    POLL_SCRIPT_PATH.chmod(0o755)

    # Inspect and update crontab
    res = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    cur = res.stdout if res.returncode == 0 else ""
    bash_bin = get_bash_executable()
    cron_line = f"{CRON_SCHEDULE} {bash_bin} \"{POLL_SCRIPT_PATH}\" >> \"{POLL_LOG_PATH}\" 2>&1 {CRON_COMMENT}"

    lines = [l for l in cur.splitlines() if CRON_COMMENT not in l]
    lines.append(cron_line)
    lines_str = "\n".join(lines).rstrip("\n") + "\n"
    subprocess.run(["crontab", "-"], input=lines_str, text=True, check=True)
    logger.info("Cron poller ensured in crontab: %s", cron_line)


def remove_cron_poller_if_empty() -> None:
    """Remove cron poller from crontab if no active hooks remain."""
    active = list_hooks(include_completed=False)
    if active:
        return

    res = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if res.returncode != 0:
        return

    lines = [l for l in res.stdout.splitlines() if CRON_COMMENT not in l]
    lines_str = "\n".join(lines).rstrip("\n") + "\n" if lines else ""
    subprocess.run(["crontab", "-"], input=lines_str, text=True, check=True)
    logger.info("Removed cron poller because no active PR hooks remain.")


# ==============================================================================
# Polling and Event Triggering
# ==============================================================================

def poll_hook(hook: dict[str, Any]) -> list[str]:
    """Poll a single hook, detect events, send notifications, and update state."""
    repo = hook["repo"]
    number = hook["number"]
    url = hook.get("url") or f"https://github.com/{repo}/pull/{number}"
    title = hook.get("title") or f"PR #{number}"
    last = hook.get("last_state", {})
    notified = set(hook.get("notified_events", []))
    events_triggered: list[str] = []

    try:
        curr = fetch_pr_details(repo, number)
    except Exception as e:
        logger.error("Failed to inspect %s#%d: %s", repo, number, e)
        return []

    # Update title and url if retrieved
    if curr.get("title"):
        title = curr["title"]
        hook["title"] = title
    if curr.get("url"):
        url = curr["url"]
        hook["url"] = url

    # 1. Closed or Merged
    if curr["state"] in ("MERGED", "CLOSED") and "closed_or_merged" not in notified:
        state_str = curr["state"]
        msg = (
            f"🟣 **PR {state_str}**\n\n"
            f"• **PR**: [#{number}]({url})\n"
            f"• **Repo**: `{repo}`\n"
            f"• **Title**: {title}\n"
            f"• **Status**: `{state_str}`\n\n"
            f"The PR has been {state_str.lower()}. Hook monitoring concluded."
        )
        send_telegram_notification(msg)
        send_ntfy_notification(f"PR #{number} {state_str}", title, click_url=url, tags="tada")
        events_triggered.append("closed_or_merged")
        hook["completed"] = True

    # 2. Approval Received
    has_new_approval = (
        curr["reviewDecision"] == "APPROVED" and last.get("review_decision") != "APPROVED"
    ) or any(u not in last.get("approved_by", []) for u in curr["approved_by"])

    if has_new_approval and "approval" not in notified and not hook.get("completed"):
        approved_by = ", ".join(curr["approved_by"]) or "Reviewer"
        msg = (
            f"🎉 **PR Approval Received!**\n\n"
            f"• **PR**: [#{number}]({url})\n"
            f"• **Repo**: `{repo}`\n"
            f"• **Title**: {title}\n"
            f"• **Approved by**: `{approved_by}`\n"
            f"• **Review Decision**: `{curr['reviewDecision']}` ✅\n"
            f"• **Mergeable**: `{curr['mergeable']}`\n"
            f"• **Checks**: `{curr['checks']}`\n\n"
            f"You can now review merge readiness."
        )
        send_telegram_notification(msg)
        send_ntfy_notification(
            f"PR #{number} Approved by {approved_by}",
            f"{title}\nReview: APPROVED, Mergeable: {curr['mergeable']}",
            click_url=url,
            tags="tada,white_check_mark",
        )
        events_triggered.append("approval")

    # 3. Status Changed to Mergeable
    became_mergeable = (
        curr["mergeable"] == "MERGEABLE" and last.get("mergeable") != "MERGEABLE"
    ) or (
        curr["checks"] in ("green", "success") and last.get("checks") in ("failing", "pending")
    ) or (
        curr["mergeStateStatus"] in ("CLEAN", "HAS_HOOKS")
        and last.get("merge_state_status") not in ("CLEAN", "HAS_HOOKS")
    )

    if became_mergeable and "mergeable" not in notified and not hook.get("completed"):
        msg = (
            f"🟢 **PR Status Changed: Mergeable!**\n\n"
            f"• **PR**: [#{number}]({url})\n"
            f"• **Repo**: `{repo}`\n"
            f"• **Title**: {title}\n"
            f"• **Mergeable**: `{curr['mergeable']}` 🟢\n"
            f"• **Checks Status**: `{curr['checks']}`\n"
            f"• **Merge State**: `{curr['mergeStateStatus']}`\n"
            f"• **Review**: `{curr['reviewDecision']}`"
        )
        send_telegram_notification(msg)
        send_ntfy_notification(
            f"PR #{number} Status: Mergeable",
            f"{title}\nMergeable: {curr['mergeable']}, Checks: {curr['checks']}",
            click_url=url,
            tags="green_heart",
        )
        events_triggered.append("mergeable")

    # 4. Ready to Merge (Both approved AND mergeable AND checks ok)
    if curr["is_ready"] and not last.get("is_ready") and "ready" not in notified and not hook.get("completed"):
        approved_by = ", ".join(curr["approved_by"]) or "Reviewer"
        msg = (
            f"🚀 **PR Ready to Merge!**\n\n"
            f"All requirements met: approval received and checks passing!\n"
            f"• **PR**: [#{number}]({url})\n"
            f"• **Repo**: `{repo}`\n"
            f"• **Title**: {title}\n"
            f"• **Review**: `APPROVED` (by `{approved_by}`) ✅\n"
            f"• **Mergeable**: `MERGEABLE` 🟢\n"
            f"• **Checks**: `{curr['checks']}` ✨\n\n"
            f"👉 **Action**: You can now move ahead and merge this PR!"
        )
        send_telegram_notification(msg)
        send_ntfy_notification(
            f"🚀 PR #{number} Ready to Merge!",
            f"{title}\nApproved and Mergeable. Move ahead to merge!",
            click_url=url,
            tags="rocket,white_check_mark",
        )
        events_triggered.append("ready")

    # Update hook state
    hook["last_checked_at"] = datetime.now(timezone.utc).isoformat()
    hook["last_state"] = {
        "review_decision": curr["reviewDecision"],
        "approved_by": curr["approved_by"],
        "mergeable": curr["mergeable"],
        "merge_state_status": curr["mergeStateStatus"],
        "checks": curr["checks"],
        "state": curr["state"],
        "is_ready": curr["is_ready"],
    }
    hook["notified_events"] = sorted(notified | set(events_triggered))

    return events_triggered


def poll_all_hooks() -> dict[str, Any]:
    """Poll all active hooks and send notifications on state changes."""
    store = _load_store()
    hooks = store.get("hooks", [])
    active = [h for h in hooks if not h.get("completed")]

    results = []
    for h in active:
        triggered = poll_hook(h)
        results.append({
            "id": h["id"],
            "repo": h["repo"],
            "number": h["number"],
            "triggered": triggered,
            "completed": h.get("completed", False),
        })

    _save_store(store)
    remove_cron_poller_if_empty()

    return {
        "polled": len(active),
        "results": results,
        "polled_at": datetime.now(timezone.utc).isoformat(),
    }


# ==============================================================================
# CLI Entry Point
# ==============================================================================

def main() -> None:
    parser = argparse.ArgumentParser(description="GitHub PR Hook CLI")
    subparsers = parser.add_subparsers(dest="command")

    # add
    p_add = subparsers.add_parser("add", help="Add PR hook")
    p_add.add_argument("repo", help="Repository or PR URL")
    p_add.add_argument("number", nargs="?", type=int, help="PR number")

    # list
    subparsers.add_parser("list", help="List registered PR hooks")

    # remove
    p_rm = subparsers.add_parser("remove", help="Remove PR hook")
    p_rm.add_argument("repo", help="Repository or PR URL")
    p_rm.add_argument("number", nargs="?", type=int, help="PR number")

    # poll
    subparsers.add_parser("poll", help="Run one polling check across all active hooks")

    args = parser.parse_args()

    if args.command == "add":
        res = register_hook(args.repo, args.number)
        print(f"Hook registered: {res['id']}")
        print(f"Title: {res.get('title')}")
        print(f"Status: {res['last_state']}")
    elif args.command == "list":
        hooks = list_hooks(include_completed=False)
        print(f"Active Hooks ({len(hooks)}):")
        for h in hooks:
            print(f"- {h['id']}: {h.get('title', '')} | Review: {h['last_state'].get('review_decision')} | Mergeable: {h['last_state'].get('mergeable')} | Checks: {h['last_state'].get('checks')}")
    elif args.command == "remove":
        removed = remove_hook(args.repo, args.number)
        print(f"Removed: {removed}")
    elif args.command == "poll":
        res = poll_all_hooks()
        print(json.dumps(res, indent=2))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
