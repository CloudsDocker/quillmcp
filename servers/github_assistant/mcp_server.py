"""GitHub Assistant MCP server.

Exposes multi-account GitHub inspection and PR-pipeline tools over the Model
Context Protocol: PR search and view (``search_prs``, ``pr_view``,
``pr_status``), Actions run inspection (``list_runs``, ``view_run``,
``rerun_run``), and the per-PR pipeline state machine (``pipeline_*``,
``pr_hook_*``).

Repo → account mapping is data-driven via ``GH_OWNER_ACCOUNTS`` (JSON) so no
tenant identity is hardcoded. Every ``gh`` invocation is auto-routed through
the correct authenticated account; see :mod:`accounts`.
"""

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from fastmcp import FastMCP

import github
import intent
import notify
import pipeline
import pr_hook
from accounts import (
    WORK_ACCOUNTS,
    account_for_repo,
    discovered_logins,
    gh_for_repo,
    normalize_repo_name,
    resolve_account,
)

mcp = FastMCP("GitHub PR & Actions Assistant")

# MRU repo list. Local JSON for now; next release moves this to Upstash Redis
# with periodic sync -- only _load_recent/_save_recent need to change.
STORE = Path(os.environ.get("GH_ASSISTANT_STORE", Path.home() / ".github_assistant" / "recent_repos.json"))
MAX_RECENT = 20

PR_SEARCH_JQ_FILTER = r'.[] | "#\(.number)\t\(.state)\t\(.repository.nameWithOwner)\t\(.title)\t\(.createdAt)"'
PR_SEARCH_JQ_FILTER_RAW = r'.[] | "#\(.number)\t\(repository.nameWithOwner)\t\(.title)\t\(.createdAt)"'

GH_USER = os.environ.get("GH_DEFAULT_ACCOUNT", "")
_switched_to: str | None = None


def _load_recent() -> list[dict]:
    if not STORE.exists():
        return []
    return json.loads(STORE.read_text())


def _save_recent(entries: list[dict]) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(entries, indent=2))


def _touch(repo: str) -> None:
    """Move repo to the front of the MRU list."""
    entries = [e for e in _load_recent() if e["repo"] != repo]
    entries.insert(0, {"repo": repo, "last_used": datetime.now(timezone.utc).isoformat()})
    _save_recent(entries[:MAX_RECENT])


def _gh(*args: str) -> str:
    """Run gh with the ambient PAT env vars stripped so keyring accounts are used."""
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")}
    result = subprocess.run(
        ["gh", *args], capture_output=True, text=True, env=env, timeout=120
    )
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _ensure_account() -> None:
    global _switched_to
    if _switched_to != GH_USER:
        _gh("auth", "switch", "--user", GH_USER)
        _switched_to = GH_USER


@mcp.tool()
def list_recent_repos(n: int = 3) -> list[str]:
    """List the repos I most recently worked with, most recent first.

    Any run/rerun operation in this server updates the list.
    """
    return [e["repo"] for e in _load_recent()[:n]]


# Machine-wide switch: rewrites ~/.config/gh and changes what the user's own
# terminal `gh` is logged in as. Reads must never call it.
@mcp.tool()
def switch_github_account(user: str) -> str:
    """Switch the active gh account machine-wide (e.g. a GitHub login name)."""
    global GH_USER, _switched_to
    GH_USER = user
    _switched_to = None
    _ensure_account()
    return f"active github account: {user}"


@mcp.tool()
def list_runs(repo: str, limit: int = 10, status: str | None = None) -> list[dict]:
    """List recent GitHub Actions runs for a repo (owner/name).

    status filters the runs, e.g. "failure", "success", "in_progress".
    Runs as the repo owner's account via its own config dir.
    """
    repo_norm = normalize_repo_name(repo)
    args = [
        "run", "list", "--repo", repo_norm, "--limit", str(limit),
        "--json", "databaseId,workflowName,displayTitle,status,conclusion,headBranch,createdAt,url",
    ]
    if status:
        args += ["--status", status]
    runs = json.loads(gh_for_repo(repo_norm, account_for_repo(repo_norm), *args))
    _touch(repo_norm)
    return runs


@mcp.tool()
def view_run(repo: str, run_id: int, failed_logs: bool = True) -> str:
    """Show a run's job breakdown, plus the log of failed steps by default."""
    repo_norm = normalize_repo_name(repo)
    args = ["run", "view", str(run_id), "--repo", repo_norm]
    if failed_logs:
        args.append("--log-failed")
    out = gh_for_repo(repo_norm, account_for_repo(repo_norm), *args)
    _touch(repo_norm)
    return out


@mcp.tool()
def rerun_run(repo: str, run_id: int, failed_only: bool = True) -> str:
    """Rerun a workflow run; by default only its failed jobs."""
    repo_norm = normalize_repo_name(repo)
    args = ["run", "rerun", str(run_id), "--repo", repo_norm]
    if failed_only:
        args.append("--failed")
    out = gh_for_repo(repo_norm, account_for_repo(repo_norm), *args)
    _touch(repo_norm)
    return out or f"rerun requested for {repo_norm} run {run_id}"


# --- PR pipeline (docs/superpowers/specs/2026-10-28-pr-pipeline-copilot-design.md) ---
# These run gh as the repo's own account via a per-account GH_CONFIG_DIR and never
# call `gh auth switch`.


@mcp.tool()
def pr_status(repo: str, number: int) -> dict:
    """mergeable, mergeStateStatus, reviewDecision, checks and branches of one PR, with fetched_at."""
    return github.pr_status(repo, number)


@mcp.tool()
def pr_view(repo: str, number: int, include_files: bool = True) -> dict:
    """View a PR's state, review decision, checks, branches, and changed files.
    The correct GitHub identity is auto-resolved from the repo owner."""
    repo_norm = normalize_repo_name(repo)
    fields = (
        "number,title,url,state,isDraft,mergeable,mergeStateStatus,"
        "reviewDecision,headRefName,baseRefName,statusCheckRollup"
    )
    if include_files:
        fields += ",files"
    data = json.loads(gh_for_repo(repo_norm, account_for_repo(repo_norm), "pr", "view", str(number), "--repo", repo_norm, "--json", fields))
    data["checks"] = github.checks_summary(data.pop("statusCheckRollup", None))
    data["repo"] = repo_norm
    return data


@mcp.tool()
def search_prs(
    account: str = "any",
    state: str = "any",
    author: str | None = None,
    base: str | None = None,
    created_days_ago: list[int] | None = None,
    created_within_days: int | None = None,
    repo_contains: list[str] | None = None,
    repo_ends_with: list[str] | None = None,
    draft: bool | None = None,
) -> list[dict]:
    """Search PRs on GitHub. account: an alias or account login, or "any".
    state: open | closed | merged | any.
    author: creator's GitHub login or name (default: me, i.e. --author @me).
    A name that is not an exact login is resolved against org members once.
    draft: True = only draft PRs; rows carry authorLogin/isDraft for verification.
    created_days_ago: [0, 2] = today and 2 days ago. Repo-name predicates OR together."""
    names = (WORK_ACCOUNTS or tuple(discovered_logins())) if account == "any" else (resolve_account(account),)
    results: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for name in names:
        for pr in github.search_prs(
            name, state=state, author=author, base=base, created_days_ago=created_days_ago,
            created_within_days=created_within_days, repo_contains=repo_contains,
            repo_ends_with=repo_ends_with, draft=draft,
        ):
            key = (pr["repo"], pr["number"])
            if key in seen:
                continue  # with an explicit author, two accounts can see the same PR
            seen.add(key)
            results.append(pr)
    return results


@mcp.tool()
def watch_run(repo: str, sha: str) -> dict:
    """One poll of the Actions runs for exactly this commit: none | running | success | failure."""
    return github.runs_for_sha(repo, sha)


@mcp.tool()
def pr_create(repo: str, head: str, base: str, title: str, body: str) -> int:
    """Open (or reuse) a DRAFT PR head -> base and return its number. Always a draft,
    so it cannot be merged until someone marks it ready."""
    return github.create_promotion_pr(repo, head, base, title, body)


@mcp.tool()
def pr_merge_preview(target: str, number: int | None = None) -> dict:
    """Phase one of squash-merge: the exact action, PR and GitHub identity, plus a
    single-use token valid 5 minutes. Show this preview to the human and pass the
    token to pr_merge ONLY after they explicitly confirm it."""
    return pipeline.merge_preview(target, number=number)


@mcp.tool()
def pr_merge(target: str, token: str, number: int | None = None) -> dict:
    """Squash-merge a ready_to_merge pipeline PR. Refuses without a live token from
    pr_merge_preview, and if the head moved since that preview."""
    return pipeline.act(target, "merge", number=number, token=token)


@mcp.tool()
def pr_close(repo: str, number: int, comment: str | None = None, delete_branch: bool = False) -> dict:
    """Close a pull request without merging (immediately). Uses the repo owner's GH identity."""
    return github.close_pr(repo, number, comment=comment, delete_branch=delete_branch)


@mcp.tool()
def list_dependabot_alerts(repo: str, severity: list[str] | None = None, state: str = "open") -> dict:
    """List a repo's Dependabot security alerts, high + critical by default, most-severe first.
    severity: subset of critical | high | medium | low. state: open | fixed | dismissed."""
    return github.list_dependabot_alerts(repo, severity=severity, state=state)


@mcp.tool()
def list_code_scanning_alerts(repo: str, severity: list[str] | None = None, state: str = "open") -> dict:
    """List a repo's code-scanning (CodeQL) alerts, high + critical by default, most-severe first.
    severity: subset of critical | high | medium | low; quality findings take error | warning | note.
    state: open | fixed | dismissed."""
    return github.list_code_scanning_alerts(repo, severity=severity, state=state)


@mcp.tool()
def pr_add_comment(repo: str, number: int, body: str) -> dict:
    """Post a comment on an open PR (e.g. a Dependabot high/critical summary).
    Uses the repo owner's GH identity. Returns the comment URL."""
    return github.pr_add_comment(repo, number, body)


@mcp.tool()
def notify_ntfy(event: str, repo: str, number: int) -> str:
    """Push to my phone. event: deploy_succeeded | deploy_failed | manual_test_due.
    Carries repo and PR number only — never a title or free text."""
    notify.notify_ntfy(event, repo, number)
    return "sent"


@mcp.tool()
def notify_email(repo: str, number: int) -> str:
    """Email me the paste-ready approval message for a PR (title, URL, branches)."""
    s = github.pr_status(repo, number)
    pr = {"repo": repo, "number": number, "title": s["title"], "url": s["url"],
          "head_ref": s["headRefName"], "base_ref": s["baseRefName"]}
    notify.send_email(*notify.approval_email(pr, account_for_repo(repo)))
    return "sent"


@mcp.tool()
def pipeline_sync(account: str | None = None) -> dict:
    """Adopt open PRs authored on work accounts, then refresh live rows.
    account: optional alias or login to scope sync to one account."""
    return pipeline.sync(account=account)


@mcp.tool()
def pipeline_tick(state: str = "deploying", account: str | None = None) -> dict:
    """Refresh only the pipeline rows in one state (the page polls 'deploying', and a
    scheduled job polls 'awaiting_review' to catch approvals). `account` scopes it."""
    return pipeline.tick(state, account=account)


@mcp.tool()
def pipeline_list(state: str | None = None) -> list[dict]:
    """The tracked pipeline rows, optionally only those in one state."""
    return pipeline.list_pipeline(state)


@mcp.tool()
def pipeline_act(target: str, action: str, number: int | None = None) -> dict:
    """Apply a command to one tracked PR (target: repo name fragment or owner/repo#n).
    action: test_passed | test_failed | abandon | nudge | rerun | mark_ready | tick.
    Merging goes through pr_merge_preview + pr_merge instead."""
    if action == "merge":
        raise ValueError("merge needs pr_merge_preview and an explicit confirmation, then pr_merge")
    return pipeline.act(target, action, number=number)


@mcp.tool()
def pipeline_queue_morning_merge(target: str, number: int | None = None) -> dict:
    """Queue a ready_to_merge PR for a morning approval nudge, so you merge it in
    working hours instead of late at night. This ONLY sets a reminder: it never
    merges. You still approve through pr_merge_preview + pr_merge yourself."""
    return pipeline.queue_morning_merge(target, number=number)


@mcp.tool()
def pipeline_cancel_morning_merge(target: str, number: int | None = None) -> dict:
    """Drop a PR's morning approval nudge; the PR itself is left untouched."""
    return pipeline.cancel_morning_merge(target, number=number)


@mcp.tool()
def pipeline_morning_nudge(account: str | None = None) -> dict:
    """The daily morning job: push a notification for every queued PR whose slot has
    arrived, and un-queue the ones that stopped being ready. Merges nothing, ever.
    `account` scopes the run to one work identity."""
    return pipeline.morning_nudge(account=account)


@mcp.tool()
def pipeline_remind(thread_id: str) -> str:
    """The daily reminder: ntfy only while the PR is still awaiting its manual test."""
    return pipeline.remind(thread_id)


@mcp.tool()
def parse_intent(text: str) -> dict:
    """Turn one sentence into a structured search / worklist / action / refresh intent.
    Returns kind=unknown when the sentence cannot be understood; it never acts."""
    return intent.parse_intent(text)


@mcp.tool()
def pr_hook_add(repo: str, number: int | None = None, notify_on: list[str] | None = None) -> dict:
    """Register a hook to monitor a GitHub PR.

    Notifies when:
    - approval is received (reviewDecision becomes APPROVED or a reviewer approves)
    - status changes to mergeable (mergeable becomes MERGEABLE, checks pass)
    - PR becomes ready to merge

    Args:
        repo: PR URL or repo name (owner/repo).
        number: PR number if not provided in repo URL.
        notify_on: Optional list of events to notify on ('approval', 'mergeable', 'ready').
    """
    return pr_hook.register_hook(repo, number, notify_on=notify_on)


@mcp.tool()
def pr_hook_remove(repo: str, number: int | None = None) -> dict:
    """Remove a registered PR hook and clean up background cron poller if empty."""
    removed = pr_hook.remove_hook(repo, number)
    return {"removed": removed, "repo": repo, "number": number}


@mcp.tool()
def pr_hook_list(include_completed: bool = False) -> list[dict]:
    """List all registered GitHub PR hooks and their current status."""
    return pr_hook.list_hooks(include_completed=include_completed)


@mcp.tool()
def pr_hook_poll() -> dict:
    """Poll all active PR hooks now, send notifications if state changed, and update store."""
    return pr_hook.poll_all_hooks()


if __name__ == "__main__":
    mcp.run()
