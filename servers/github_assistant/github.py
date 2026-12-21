"""PR and Actions reads/writes the pipeline needs, each run as the repo's own account.

Every read carries `fetched_at` so a status shown anywhere traces back to a fetch
time (design §4).
"""

import json
from datetime import date, datetime, timedelta, timezone

from accounts import account_for_repo, assert_identity, gh_as, gh_for_repo, normalize_repo_name

PR_FIELDS = (
    "number,title,url,state,isDraft,mergeable,mergeStateStatus,reviewDecision,"
    "headRefName,headRefOid,baseRefName,mergeCommit,statusCheckRollup"
)
OK_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
READY_MERGE_STATES = {"CLEAN", "HAS_HOOKS"}

# Lower environment -> higher environment (§7.4). A base not listed here has no
# promotion step; its pipeline ends at `done` after the manual test.
PROMOTIONS: dict[str, str] = {"develop": "master"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _gh(repo: str, *args: str) -> str:
    repo_norm = normalize_repo_name(repo)
    return gh_for_repo(repo_norm, account_for_repo(repo_norm), *args)


def checks_summary(rollup: list[dict] | None) -> str:
    """'green' | 'pending' | 'failing' over a statusCheckRollup (empty counts as green)."""
    summary = "green"
    for check in rollup or []:
        # CheckRun has status/conclusion; StatusContext has state.
        if check.get("__typename") == "StatusContext":
            state = check.get("state")
            if state in ("FAILURE", "ERROR"):
                return "failing"
            if state != "SUCCESS":
                summary = "pending"
            continue
        if check.get("status") != "COMPLETED":
            summary = "pending"
        elif check.get("conclusion") not in OK_CONCLUSIONS:
            return "failing"
    return summary


def pr_status(repo: str, number: int) -> dict:
    repo_norm = normalize_repo_name(repo)
    data = json.loads(_gh(repo_norm, "pr", "view", str(number), "--repo", repo_norm, "--json", PR_FIELDS))
    data["checks"] = checks_summary(data.pop("statusCheckRollup", None))
    data["mergeCommit"] = (data.get("mergeCommit") or {}).get("oid")
    data["repo"] = repo_norm
    data["fetched_at"] = now_iso()
    return data


def review_ok(status: dict) -> bool:
    """Approved, or nothing to approve.

    GitHub leaves `reviewDecision` empty when the base branch requires no review, so
    an empty value does NOT mean "unreviewed" — it means there is nothing to wait
    for, and the PR can be merged as it stands (2026-10-30). A branch that does
    require review reports REVIEW_REQUIRED or CHANGES_REQUESTED instead, and both
    are still refused here. `mergeStateStatus` stays the authority on whether the
    branch's protections are satisfied, so is_ready keeps checking it too.
    """
    return (status.get("reviewDecision") or "") in ("APPROVED", "")


def is_ready(status: dict) -> bool:
    return (
        status["state"] == "OPEN"
        and not status.get("isDraft")
        and review_ok(status)
        and status.get("mergeable") == "MERGEABLE"
        and status.get("mergeStateStatus") in READY_MERGE_STATES
        and status["checks"] == "green"
    )


def blocking_reason(status: dict) -> str | None:
    """Why an open PR is not ready to merge, in a few words."""
    if status.get("isDraft"):
        return "draft — mark ready for review"
    if not review_ok(status):
        return f"review: {(status.get('reviewDecision') or 'none').lower()}"
    if status.get("mergeable") != "MERGEABLE":
        return f"mergeable: {(status.get('mergeable') or 'unknown').lower()}"
    if status["checks"] != "green":
        return f"checks {status['checks']}"
    if status.get("mergeStateStatus") not in READY_MERGE_STATES:
        return f"merge state: {(status.get('mergeStateStatus') or 'unknown').lower()}"
    return None


def merge_squash(repo: str, number: int, head_sha: str) -> None:
    """Squash-merge, refusing if the head moved since the preview the human confirmed."""
    _gh(repo, "pr", "merge", str(number), "--repo", repo, "--squash", "--match-head-commit", head_sha)


def mark_ready(repo: str, number: int) -> None:
    _gh(repo, "pr", "ready", str(number), "--repo", repo)


def close_pr(repo: str, number: int, comment: str | None = None, delete_branch: bool = False) -> dict:
    """Close an open PR without merging, using the repo owner's GitHub identity."""
    repo_norm = normalize_repo_name(repo)
    args = ["pr", "close", str(number), "--repo", repo_norm]
    if comment:
        args.extend(["--comment", comment])
    if delete_branch:
        args.append("--delete-branch")
    out = _gh(repo_norm, *args)
    return {
        "repo": repo_norm,
        "number": number,
        "closed": True,
        "delete_branch": delete_branch,
        "output": out.strip(),
        "fetched_at": now_iso(),
    }


SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "moderate": 2, "low": 3}


def list_dependabot_alerts(repo: str, severity: list[str] | None = None, state: str = "open") -> dict:
    """Open Dependabot security alerts for a repo, filtered to the given severities.

    Defaults to critical + high. Runs as the repo's own account. Sorted
    most-severe first so the summary leads with what matters.
    """
    repo_norm = normalize_repo_name(repo)
    wanted = {s.lower() for s in (severity or ["critical", "high"])}
    raw = _gh(repo_norm, "api", f"repos/{repo_norm}/dependabot/alerts?state={state}&per_page=100")
    alerts = []
    for a in json.loads(raw):
        adv = a.get("security_advisory") or {}
        sev = (adv.get("severity") or "").lower()
        if sev not in wanted:
            continue
        pkg = ((a.get("dependency") or {}).get("package") or {})
        alerts.append({
            "number": a.get("number"),
            "severity": sev,
            "package": pkg.get("name"),
            "ecosystem": pkg.get("ecosystem"),
            "summary": adv.get("summary"),
            "identifier": adv.get("cve_id") or adv.get("ghsa_id"),
            "url": a.get("html_url"),
            "created_at": a.get("created_at"),
        })
    alerts.sort(key=lambda x: (SEVERITY_RANK.get(x["severity"], 9), x["number"]))
    return {
        "repo": repo_norm,
        "state": state,
        "severity_filter": sorted(wanted),
        "count": len(alerts),
        "alerts": alerts,
        "fetched_at": now_iso(),
    }


def list_code_scanning_alerts(repo: str, severity: list[str] | None = None, state: str = "open") -> dict:
    """Code-scanning (CodeQL etc.) alerts for a repo, filtered to the given severities.

    Severity is ``security_severity_level`` (critical/high/medium/low); rules
    without one (quality findings) fall back to ``rule.severity`` (error/warning/note).
    "moderate" is accepted as an alias for "medium". Defaults to critical + high,
    most-severe first. Each wanted severity is queried server-side (``severity=``)
    so other severities cannot crowd the 100-row page; ``truncated`` is set when
    one of those pages is full, so a silent cut-off is never mistaken for "all".
    """
    if state not in ("open", "fixed", "dismissed"):
        raise ValueError(f"state must be open, fixed or dismissed; got {state!r}")
    repo_norm = normalize_repo_name(repo)
    wanted = {"medium" if s.lower() == "moderate" else s.lower()
              for s in (severity or ["critical", "high"])}
    unknown = wanted - {"critical", "high", "medium", "low", "warning", "note", "error"}
    if unknown:
        raise ValueError(f"unknown severity: {', '.join(sorted(unknown))}")
    alerts, seen, truncated = [], set(), False
    for sev_filter in sorted(wanted):
        rows = json.loads(_gh(
            repo_norm, "api",
            f"repos/{repo_norm}/code-scanning/alerts?state={state}&severity={sev_filter}&per_page=100",
        ))
        truncated = truncated or len(rows) >= 100
        for a in rows:
            number = a.get("number")
            if number in seen:
                continue
            rule = a.get("rule") or {}
            sev = (rule.get("security_severity_level") or rule.get("severity") or "").lower()
            if sev not in wanted:
                continue
            seen.add(number)
            loc = (a.get("most_recent_instance") or {}).get("location") or {}
            alerts.append({
                "number": number,
                "severity": sev,
                "rule": rule.get("id"),
                "description": rule.get("description"),
                "tool": (a.get("tool") or {}).get("name"),
                "path": loc.get("path"),
                "line": loc.get("start_line"),
                "url": a.get("html_url"),
                "created_at": a.get("created_at"),
            })
    alerts.sort(key=lambda x: (SEVERITY_RANK.get(x["severity"], 9), x["number"]))
    return {
        "repo": repo_norm,
        "state": state,
        "severity_filter": sorted(wanted),
        "count": len(alerts),
        "truncated": truncated,
        "alerts": alerts,
        "fetched_at": now_iso(),
    }


def pr_add_comment(repo: str, number: int, body: str) -> dict:
    """Post a comment on an open PR, using the repo owner's GitHub identity."""
    repo_norm = normalize_repo_name(repo)
    out = _gh(repo_norm, "pr", "comment", str(number), "--repo", repo_norm, "--body", body)
    return {
        "repo": repo_norm,
        "number": number,
        "commented": True,
        "url": out.strip(),
        "fetched_at": now_iso(),
    }


def runs_for_sha(repo: str, sha: str) -> dict:
    """Every Actions run for exactly this commit (§10.4), folded into one verdict.

    status: 'none' (no run yet) | 'running' | 'success' | 'failure'.
    """
    runs = json.loads(_gh(
        repo, "run", "list", "--repo", repo, "--commit", sha, "--limit", "50",
        "--json", "databaseId,workflowName,status,conclusion,headSha,url",
    ))
    runs = [r for r in runs if r.get("headSha") == sha]
    if not runs:
        status = "none"
    elif any(r["status"] != "completed" for r in runs):
        status = "running"
    elif all(r["conclusion"] in ("success", "skipped", "neutral") for r in runs):
        status = "success"
    else:
        status = "failure"
    failed = [r for r in runs if r["status"] == "completed" and r["conclusion"] not in ("success", "skipped", "neutral")]
    lead = failed[0] if failed else (runs[0] if runs else None)
    return {
        "repo": repo,
        "sha": sha,
        "status": status,
        "run_id": lead["databaseId"] if lead else None,
        "run_url": lead["url"] if lead else None,
        "failed_run_ids": [r["databaseId"] for r in failed],
        "runs": runs,
        "fetched_at": now_iso(),
    }


def rerun_failed(repo: str, run_ids: list[int]) -> None:
    for run_id in run_ids:
        _gh(repo, "run", "rerun", str(run_id), "--repo", repo, "--failed")


def branch_tip(repo: str, branch: str) -> str | None:
    try:
        return _gh(repo, "api", f"repos/{repo}/commits/{branch}", "--jq", ".sha").strip() or None
    except RuntimeError:
        return None  # branch deleted after merge


def create_promotion_pr(repo: str, head: str, base: str, title: str, body: str) -> int:
    """Open (or reuse) the draft head -> base promotion PR; return its number."""
    existing = json.loads(_gh(
        repo, "pr", "list", "--repo", repo, "--head", head, "--base", base,
        "--state", "open", "--json", "number",
    ))
    if existing:
        return existing[0]["number"]
    url = _gh(repo, "pr", "create", "--repo", repo, "--head", head, "--base", base,
              "--title", title, "--body", body, "--draft").strip()
    return int(url.rstrip("/").rsplit("/", 1)[1])


def open_prs(account: str) -> list[dict]:
    """Every open --author @me PR for one account (auto-adopt, §10.7)."""
    assert_identity(account)
    out = gh_as(account, "search", "prs", "--author", "@me", "--state", "open",
                "--limit", "200", "--json", "number,repository")
    return [{"repo": p["repository"]["nameWithOwner"], "number": p["number"]} for p in json.loads(out)]


_ORG_LOGIN_CACHE: dict[str, list[str]] = {}


def _org_member_logins(account: str) -> list[str]:
    """Every login in the account's own orgs, cached for the process lifetime."""
    if account in _ORG_LOGIN_CACHE:
        return _ORG_LOGIN_CACHE[account]
    logins: list[str] = []
    try:
        orgs = [o.strip() for o in gh_as(account, "api", "user/orgs", "--jq", ".[].login").splitlines() if o.strip()]
        for org in orgs:
            out = gh_as(account, "api", f"orgs/{org}/members?per_page=100", "--paginate", "--jq", ".[].login")
            logins.extend(line.strip() for line in out.splitlines() if line.strip())
    except RuntimeError:
        logins = []
    _ORG_LOGIN_CACHE[account] = logins
    return logins


def resolve_author_login(account: str, name: str) -> str | None:
    """Map a typed name ("colleague-user") to a unique login ("colleague-user-li") among the
    account's org members. `gh search prs --author` matches logins exactly, so a
    display name silently returns nothing without this step. Case-insensitive
    exact wins; a unique prefix is accepted; ambiguity returns None, never a guess."""
    logins = _org_member_logins(account)
    exact = [l for l in logins if l.lower() == name.lower()]
    if exact:
        return exact[0]
    prefix = [l for l in logins if l.lower().startswith(name.lower())]
    return prefix[0] if len(prefix) == 1 else None


def search_prs(
    account: str,
    *,
    state: str = "any",
    author: str | None = None,
    base: str | None = None,
    created_days_ago: list[int] | None = None,
    created_within_days: int | None = None,
    repo_contains: list[str] | None = None,
    repo_ends_with: list[str] | None = None,
    draft: bool | None = None,
    today: date | None = None,
) -> list[dict]:
    """`gh search prs` for one account. Repo-name predicates are applied here, because
    gh search cannot express contains/endsWith (§7.2); they OR together.

    `author` replaces the default @me creator filter with an explicit GitHub login,
    so PRs created by a teammate are searchable too. If that login matches nothing,
    the name is resolved once against the account's org members ("colleague-user" ->
    "colleague-user-li"); resolved rows carry `resolvedAuthor`. Every row carries
    `authorLogin` and `isDraft` for client-side verification and filtering.

    `draft`: True restricts the search to draft PRs (`--draft`); False/None keeps
    GitHub's default (drafts included in open results)."""
    today = today or date.today()
    date_args: list[str] = []
    wanted_days: set[date] | None = None
    if created_days_ago:
        wanted_days = {today - timedelta(days=d) for d in created_days_ago}
        # One day of slack each side: gh filters on UTC dates, the user means local days.
        lo, hi = min(wanted_days) - timedelta(days=1), max(wanted_days) + timedelta(days=1)
        date_args += ["--created", f"{lo.isoformat()}..{hi.isoformat()}"]
    elif created_within_days is not None:
        date_args += ["--created", f">={(today - timedelta(days=created_within_days)).isoformat()}"]

    def run(login: str) -> list[dict]:
        args = ["search", "prs", "--author", login, "--limit", "200",
                "--json", "number,title,url,state,createdAt,repository,author,isDraft"]
        if state == "merged":
            args.append("--merged")
        elif state in ("open", "closed"):
            args += ["--state", state]
        if base:
            args += ["--base", base]
        if draft:
            args.append("--draft")
        return json.loads(gh_as(account, *args, *date_args))

    assert_identity(account)
    raw = run(author or "@me")
    resolved_author: str | None = None
    if author and not raw:
        resolved_author = resolve_author_login(account, author)
        if resolved_author and resolved_author.lower() != author.lower():
            raw = run(resolved_author)
        else:
            resolved_author = None
    results = []
    for pr in raw:
        repo = pr["repository"]["nameWithOwner"]
        name = repo.split("/", 1)[1].lower()
        if repo_contains or repo_ends_with:
            hit = any(s.lower() in name for s in repo_contains or []) or any(
                name.endswith(s.lower()) for s in repo_ends_with or []
            )
            if not hit:
                continue
        # gh's created range is UTC; compare on the local calendar day the user means.
        created = datetime.fromisoformat(pr["createdAt"].replace("Z", "+00:00")).astimezone().date()
        if wanted_days is not None and created not in wanted_days:
            continue
        row = {
            "repo": repo, "number": pr["number"], "title": pr["title"], "url": pr["url"],
            "state": pr["state"], "createdAt": pr["createdAt"], "account": account,
            "authorLogin": (pr.get("author") or {}).get("login"),
            "isDraft": pr.get("isDraft"),
        }
        if resolved_author:
            row["resolvedAuthor"] = resolved_author
        results.append(row)
    return results
