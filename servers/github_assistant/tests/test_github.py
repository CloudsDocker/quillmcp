import json
from datetime import date

import pytest

import github


def status(**over):
    s = {"state": "OPEN", "isDraft": False, "reviewDecision": "APPROVED", "mergeable": "MERGEABLE",
         "mergeStateStatus": "CLEAN", "checks": "green"}
    s.update(over)
    return s


def test_checks_summary():
    assert github.checks_summary([]) == "green"
    assert github.checks_summary([{"status": "COMPLETED", "conclusion": "SUCCESS"}]) == "green"
    assert github.checks_summary([{"status": "IN_PROGRESS", "conclusion": None}]) == "pending"
    assert github.checks_summary([{"status": "COMPLETED", "conclusion": "FAILURE"},
                                  {"status": "IN_PROGRESS"}]) == "failing"
    assert github.checks_summary([{"__typename": "StatusContext", "state": "PENDING"}]) == "pending"


def test_is_ready_needs_every_gate():
    assert github.is_ready(status())
    for over in [{"reviewDecision": "REVIEW_REQUIRED"}, {"mergeable": "CONFLICTING"},
                 {"checks": "pending"}, {"isDraft": True}, {"mergeStateStatus": "BLOCKED"}]:
        assert not github.is_ready(status(**over)), over
    assert github.blocking_reason(status(reviewDecision="REVIEW_REQUIRED")) == "review: review_required"


def test_search_prs_applies_repo_predicates_client_side(monkeypatch, request):
    seen = {}
    prs = [
        {"number": 1, "title": "a", "url": "u1", "state": "merged", "createdAt": "2026-10-29T03:00:00Z",
         "repository": {"nameWithOwner": "alpha-corp/example-convert-text-encodings"}},
        {"number": 2, "title": "b", "url": "u2", "state": "merged", "createdAt": "2026-10-27T03:00:00Z",
         "repository": {"nameWithOwner": "alpha-corp/sample-dags"}},
        {"number": 3, "title": "c", "url": "u3", "state": "merged", "createdAt": "2026-10-29T03:00:00Z",
         "repository": {"nameWithOwner": "alpha-corp/dags-runner"}},
        {"number": 4, "title": "d", "url": "u4", "state": "merged", "createdAt": "2026-10-28T03:00:00Z",
         "repository": {"nameWithOwner": "alpha-corp/more-dags"}},
    ]

    def gh_as(account, *args):
        seen["args"] = args
        return json.dumps(prs)

    monkeypatch.setattr(github, "assert_identity", lambda a: None)
    monkeypatch.setattr(github, "gh_as", gh_as)
    monkeypatch.setenv("TZ", "UTC")
    import time
    time.tzset()
    request.addfinalizer(time.tzset)  # after monkeypatch restores TZ
    out = github.search_prs("alice", state="merged", base="master", created_days_ago=[0, 2],
                            repo_contains=["encoding"], repo_ends_with=["dags"], today=date(2026, 10, 29))
    assert [p["number"] for p in out] == [1, 2]  # 3 doesn't end with dags; 4 is 1 day ago
    assert "--merged" in seen["args"] and "master" in seen["args"]
    assert "2026-10-26..2026-10-30" in seen["args"]


def test_search_prs_author_override_and_login_rows(monkeypatch):
    seen = {}
    prs = [
        {"number": 7, "title": "colleague-user fix", "url": "u7", "state": "closed",
         "createdAt": "2026-10-29T03:00:00Z",
         "repository": {"nameWithOwner": "beta-group/ops-airflow"},
         "author": {"login": "colleague-user"}},
    ]

    def gh_as(account, *args):
        seen["args"] = args
        return json.dumps(prs)

    monkeypatch.setattr(github, "assert_identity", lambda a: None)
    monkeypatch.setattr(github, "gh_as", gh_as)

    out = github.search_prs("bob", state="closed", author="colleague-user")
    assert seen["args"][seen["args"].index("--author") + 1] == "colleague-user"
    assert "--state" in seen["args"] and "closed" in seen["args"]
    assert out[0]["authorLogin"] == "colleague-user"

    github.search_prs("bob", state="open")
    assert seen["args"][seen["args"].index("--author") + 1] == "@me"


def test_runs_for_sha_ignores_other_commits(monkeypatch):
    runs = [
        {"databaseId": 1, "workflowName": "deploy", "status": "completed", "conclusion": "success",
         "headSha": "abc", "url": "r1"},
        {"databaseId": 2, "workflowName": "deploy", "status": "completed", "conclusion": "failure",
         "headSha": "zzz", "url": "r2"},  # a teammate's merge: must not count
    ]
    monkeypatch.setattr(github, "_gh", lambda repo, *a: json.dumps(runs))
    r = github.runs_for_sha("o/r", "abc")
    assert r["status"] == "success" and r["run_id"] == 1 and r["failed_run_ids"] == []
    monkeypatch.setattr(github, "_gh", lambda repo, *a: "[]")
    assert github.runs_for_sha("o/r", "abc")["status"] == "none"


def test_close_pr(monkeypatch):
    seen = {}

    def fake_gh(repo, *args):
        seen["repo"] = repo
        seen["args"] = args
        return "Closed pull request #5740"

    monkeypatch.setattr(github, "_gh", fake_gh)
    out = github.close_pr("alpha/infra-terraform", 5740, comment="Closing", delete_branch=True)
    assert seen["repo"] == "alpha-corp/infra-terraform"
    assert seen["args"] == (
        "pr", "close", "5740", "--repo", "alpha-corp/infra-terraform",
        "--comment", "Closing", "--delete-branch",
    )
    assert out["closed"] is True
    assert out["number"] == 5740


def test_list_dependabot_alerts_keeps_only_high_and_critical(monkeypatch):
    seen = {}
    alerts = [
        {"number": 1, "state": "open", "html_url": "u1", "created_at": "2026-01-01T00:00:00Z",
         "dependency": {"package": {"ecosystem": "pip", "name": "urllib3"}},
         "security_advisory": {"severity": "high", "summary": "SSRF", "ghsa_id": "GHSA-aaaa", "cve_id": None}},
        {"number": 2, "state": "open", "html_url": "u2", "created_at": "2026-01-02T00:00:00Z",
         "dependency": {"package": {"ecosystem": "pip", "name": "requests"}},
         "security_advisory": {"severity": "moderate", "summary": "minor", "ghsa_id": "GHSA-bbbb", "cve_id": None}},
        {"number": 3, "state": "open", "html_url": "u3", "created_at": "2026-01-03T00:00:00Z",
         "dependency": {"package": {"ecosystem": "npm", "name": "ws"}},
         "security_advisory": {"severity": "critical", "summary": "RCE", "ghsa_id": "GHSA-cccc", "cve_id": "CVE-3"}},
    ]

    def fake_gh(repo, *args):
        seen["repo"] = repo
        seen["args"] = args
        return json.dumps(alerts)

    monkeypatch.setattr(github, "_gh", fake_gh)
    out = github.list_dependabot_alerts("alpha/example-parquet")

    assert seen["repo"] == "alpha-corp/example-parquet"
    assert "api" in seen["args"]
    assert any("dependabot/alerts" in a for a in seen["args"])
    # critical first, then high; moderate dropped
    assert [a["number"] for a in out["alerts"]] == [3, 1]
    assert out["count"] == 2
    assert out["alerts"][0]["severity"] == "critical"
    assert out["alerts"][0]["package"] == "ws"
    assert out["alerts"][0]["identifier"] == "CVE-3"  # prefer CVE
    assert out["alerts"][1]["identifier"] == "GHSA-aaaa"  # fall back to GHSA


def test_list_code_scanning_alerts_filters_and_sorts(monkeypatch):
    seen = []
    rows = [
        {"number": 1, "html_url": "u1", "created_at": "2026-01-01T00:00:00Z", "tool": {"name": "CodeQL"},
         "rule": {"id": "py/a", "description": "A", "security_severity_level": "high"},
         "most_recent_instance": {"location": {"path": "x.py", "start_line": 7}}},
        {"number": 2, "html_url": "u2", "created_at": "2026-01-02T00:00:00Z", "tool": {"name": "CodeQL"},
         "rule": {"id": "py/b", "description": "B", "security_severity_level": "medium"}},
        {"number": 3, "html_url": "u3", "created_at": "2026-01-03T00:00:00Z", "tool": {"name": "CodeQL"},
         "rule": {"id": "py/c", "description": "C", "security_severity_level": "critical"}},
    ]

    def fake_gh(repo, *args):
        seen.append((repo, args))
        url = next(a for a in args if "code-scanning/alerts" in a)
        sev = url.split("severity=")[1].split("&")[0]
        return json.dumps([r for r in rows if r["rule"]["security_severity_level"] == sev])

    monkeypatch.setattr(github, "_gh", fake_gh)
    out = github.list_code_scanning_alerts("alpha/example-parquet")

    assert seen[0][0] == "alpha-corp/example-parquet"
    # one server-side filtered request per wanted severity, state passed through
    urls = [next(a for a in args if "code-scanning/alerts" in a) for _, args in seen]
    assert urls == [
        "repos/alpha-corp/example-parquet/code-scanning/alerts?state=open&severity=critical&per_page=100",
        "repos/alpha-corp/example-parquet/code-scanning/alerts?state=open&severity=high&per_page=100",
    ]
    assert [a["number"] for a in out["alerts"]] == [3, 1]
    assert out["alerts"][1]["path"] == "x.py" and out["alerts"][1]["line"] == 7
    assert out["count"] == 2
    assert out["truncated"] is False


def test_list_code_scanning_alerts_quality_fallback_truncation_and_missing_instance(monkeypatch):
    rows = [
        {"number": n, "html_url": f"u{n}", "created_at": "2026-01-01T00:00:00Z", "tool": {"name": "CodeQL"},
         "rule": {"id": "py/quality", "description": "Q", "severity": "warning"}}
        for n in range(1, 101)
    ]

    monkeypatch.setattr(github, "_gh", lambda repo, *args: json.dumps(rows))
    out = github.list_code_scanning_alerts("alpha/example-parquet", severity=["warning"])

    assert out["truncated"] is True
    assert out["count"] == 100
    assert out["alerts"][0]["severity"] == "warning"
    assert out["alerts"][0]["path"] is None  # missing most_recent_instance tolerated


def test_list_code_scanning_alerts_validates_state_and_maps_moderate(monkeypatch):
    urls = []

    def fake_gh(repo, *args):
        urls.append(next(a for a in args if "code-scanning/alerts" in a))
        return json.dumps([{"number": 1, "rule": {"id": "py/b", "security_severity_level": "medium"}}])

    monkeypatch.setattr(github, "_gh", fake_gh)
    with pytest.raises(ValueError):
        github.list_code_scanning_alerts("alpha/example-parquet", state="OPEN")
    with pytest.raises(ValueError):
        github.list_code_scanning_alerts("alpha/example-parquet", severity=["bogus"])
    assert urls == []  # rejected before any gh call

    out = github.list_code_scanning_alerts("alpha/example-parquet", severity=["moderate"], state="dismissed")
    assert urls == [
        "repos/alpha-corp/example-parquet/code-scanning/alerts?state=dismissed&severity=medium&per_page=100",
    ]
    assert out["severity_filter"] == ["medium"]
    assert [a["number"] for a in out["alerts"]] == [1]


def test_pr_add_comment(monkeypatch):
    seen = {}

    def fake_gh(repo, *args):
        seen["repo"] = repo
        seen["args"] = args
        return "https://github.com/alpha-corp/example-parquet/pull/27#issuecomment-123\n"

    monkeypatch.setattr(github, "_gh", fake_gh)
    out = github.pr_add_comment("alpha/example-parquet", 27, body="High/Critical Dependabot summary")

    assert seen["repo"] == "alpha-corp/example-parquet"
    assert seen["args"] == (
        "pr", "comment", "27", "--repo", "alpha-corp/example-parquet",
        "--body", "High/Critical Dependabot summary",
    )
    assert out["commented"] is True
    assert out["number"] == 27
    assert out["url"].endswith("issuecomment-123")


def test_search_prs_draft_flag_and_is_draft_rows(monkeypatch):
    seen = {}
    prs = [{
        "number": 3196, "title": "Manual Journal Stream 1", "url": "u3196", "state": "open",
        "createdAt": "2026-11-11T23:19:33Z", "isDraft": True,
        "repository": {"nameWithOwner": "beta-group/ops-airflow"},
        "author": {"login": "colleague-user-li"},
    }]

    def gh_as(account, *args):
        seen["args"] = args
        return json.dumps(prs)

    monkeypatch.setattr(github, "assert_identity", lambda a: None)
    monkeypatch.setattr(github, "gh_as", gh_as)

    out = github.search_prs("bob", state="open", author="colleague-user-li", draft=True)
    assert "--draft" in seen["args"]
    assert "isDraft" in seen["args"][seen["args"].index("--json") + 1]
    assert out[0]["isDraft"] is True
    assert out[0]["authorLogin"] == "colleague-user-li"
    assert "resolvedAuthor" not in out[0]

    github.search_prs("bob", state="open", author="colleague-user-li")
    assert "--draft" not in seen["args"]


def test_search_prs_resolves_prefix_login_from_org_members(monkeypatch):
    calls = []

    def gh_as(account, *args):
        calls.append(args)
        if "user/orgs" in args:
            return "beta-group\n"
        if any("orgs/beta-group/members" in a for a in args):
            return "colleague-user-li\nsomeone-else\n"
        author = args[args.index("--author") + 1]
        if author == "colleague-user":
            return "[]"  # exact-login search misses — "colleague-user" is a display name
        return json.dumps([{
            "number": 3196, "title": "Manual Journal Stream 1", "url": "u3196",
            "state": "open", "createdAt": "2026-11-11T23:19:33Z", "isDraft": True,
            "repository": {"nameWithOwner": "beta-group/ops-airflow"},
            "author": {"login": "colleague-user-li"},
        }])

    monkeypatch.setattr(github, "assert_identity", lambda a: None)
    monkeypatch.setattr(github, "gh_as", gh_as)
    monkeypatch.setattr(github, "_ORG_LOGIN_CACHE", {})

    out = github.search_prs("bob", state="open", author="colleague-user")
    assert out[0]["number"] == 3196
    assert out[0]["resolvedAuthor"] == "colleague-user-li"
    assert out[0]["authorLogin"] == "colleague-user-li"
    author_args = [a[a.index("--author") + 1] for a in calls if "--author" in a]
    assert author_args == ["colleague-user", "colleague-user-li"]


def test_actions_reads_use_repo_owner_identity_not_machine_switch(monkeypatch):
    import mcp_server

    seen = {}

    def fake_gh_for_repo(repo, account, *args):
        seen["repo"], seen["account"], seen["args"] = repo, account, args
        return "[]"

    def forbid_machine_wide(*args, **kwargs):
        raise AssertionError("reads must not run gh outside a per-account config dir")

    monkeypatch.setattr(mcp_server, "gh_for_repo", fake_gh_for_repo)
    monkeypatch.setattr(mcp_server, "account_for_repo", lambda repo: "bob")
    monkeypatch.setattr(mcp_server, "normalize_repo_name", lambda repo: repo)
    monkeypatch.setattr(mcp_server, "_touch", lambda repo: None)
    monkeypatch.setattr(mcp_server, "_gh", forbid_machine_wide)
    monkeypatch.setattr(mcp_server, "_ensure_account", forbid_machine_wide)

    assert mcp_server.list_runs("beta-group/ops-airflow", limit=1) == []
    assert seen["account"] == "bob"
    assert seen["args"][:2] == ("run", "list")

    mcp_server.view_run("beta-group/ops-airflow", 1, failed_logs=False)
    assert seen["args"][:2] == ("run", "view")
    mcp_server.rerun_run("beta-group/ops-airflow", 1, failed_only=False)
    assert seen["args"][:2] == ("run", "rerun")


def test_pr_view_uses_repo_owner_identity_not_ambient_gh(monkeypatch):
    """pr_view must resolve the repo's account, never the ambient default login."""
    import mcp_server

    seen = {}

    def fake_gh_for_repo(repo, account, *args):
        seen["repo"], seen["account"], seen["args"] = repo, account, args
        return json.dumps({"number": 3348, "state": "OPEN", "statusCheckRollup": []})

    def forbid_ambient(*args, **kwargs):
        raise AssertionError("pr_view must not run gh as the ambient account")

    monkeypatch.setattr(mcp_server, "gh_for_repo", fake_gh_for_repo)
    monkeypatch.setattr(mcp_server, "account_for_repo", lambda repo: "bob")
    monkeypatch.setattr(mcp_server, "normalize_repo_name", lambda repo: repo)
    monkeypatch.setattr(mcp_server, "_gh", forbid_ambient)
    monkeypatch.setattr(mcp_server, "_ensure_account", forbid_ambient)

    out = mcp_server.pr_view("beta-group/ops-airflow", 3348)

    assert seen["repo"] == "beta-group/ops-airflow"
    assert seen["account"] == "bob"
    assert seen["args"][:3] == ("pr", "view", "3348")
    assert seen["args"][3:5] == ("--repo", "beta-group/ops-airflow")
    fields = seen["args"][seen["args"].index("--json") + 1]
    assert "statusCheckRollup" in fields and fields.endswith(",files")
    assert out["checks"] == "green"
    assert out["repo"] == "beta-group/ops-airflow"
