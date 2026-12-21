"""FastMCP server for Atlassian Jira Assistant.

Provides tools to query, inspect, and comment on Jira issues across any
configured Jira tenant. All tenant discovery is driven by
``{PREFIX}_JIRA_*`` environment variables and optional
``JIRA_PROFILE_ALIASES`` / ``JIRA_URL_MAPPING`` / ``JIRA_KEY_PREFIX_PROFILES``
JSON env vars.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

import config
import jira_client

mcp = FastMCP("Multi-Profile Jira Assistant")


def _default_profile() -> str:
    """Resolve the configured default profile, falling back to the first known profile."""
    configured = config.list_configured_profiles()
    if configured:
        return configured[0]["name"]
    return ""


@mcp.tool()
def jira_get_issue(
    issue_key_or_id: str,
    profile: str | None = None,
    include_changelog: bool = True,
    include_comments: bool = True,
) -> str:
    """Get full details of a Jira issue, including its description, history of changes, and comments.

    Supports:
      - Issue key (e.g. 'PROJ-123')
      - Direct Jira browse URL (e.g. 'https://tenant.atlassian.net/browse/PROJ-123')

    Args:
        issue_key_or_id: Issue key or full browse URL.
        profile: Jira profile key. Auto-resolved from the URL/issue key when omitted.
        include_changelog: Whether to fetch and render the audit history of field changes.
        include_comments: Whether to fetch and render user comments.

    Returns:
        Structured Markdown containing issue metadata, description, change history, and comments.
    """
    profile_name = config.resolve_profile_name(profile or issue_key_or_id)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        data = client.get_issue(issue_key_or_id, expand_changelog=include_changelog)
        return jira_client.format_issue_markdown(
            data,
            cfg,
            include_changelog=include_changelog,
            include_comments=include_comments,
        )
    except jira_client.JiraError as e:
        return f"**Error retrieving Jira issue `{issue_key_or_id}` from `{cfg.name}`**: {e}"


@mcp.tool()
def jira_list_assigned(
    profile: str | None = None,
    include_closed: bool = False,
    limit: int = 20,
) -> str:
    """List Jira issues currently assigned to you ('for-you' view).

    Args:
        profile: Jira profile key. Uses the configured default when omitted.
        include_closed: If True, includes resolved and completed tickets; if False, only open/unresolved.
        limit: Maximum number of tickets to return (default: 20).

    Returns:
        Markdown table of assigned Jira issues with key, summary, status, priority, and links.
    """
    profile_name = config.resolve_profile_name(profile)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        issues = client.get_assigned_issues(include_closed=include_closed, limit=limit)
        title = "My Assigned JIRAs (Unresolved)" if not include_closed else "All My Assigned JIRAs"
        return jira_client.format_issue_list_markdown(issues, cfg, title=title)
    except jira_client.JiraError as e:
        return f"**Error listing assigned issues for profile `{cfg.name}`**: {e}"


@mcp.tool()
def jira_search(
    query: str,
    profile: str | None = None,
    limit: int = 20,
) -> str:
    """Search Jira issues using a text keyword or a JQL query.

    If query contains JQL syntax (e.g. 'assignee = currentUser()' or 'status = "In Progress"'),
    it runs as a direct JQL search. Otherwise, it performs a full-text search (text ~ "query").

    Args:
        query: Text keyword (e.g. 'salesforce bulk load') or full JQL string.
        profile: Jira profile key. Uses the configured default when omitted.
        limit: Maximum number of matching issues to return (default: 20).

    Returns:
        Markdown summary table of search results.
    """
    profile_name = config.resolve_profile_name(profile)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        issues = client.search(query, limit=limit)
        return jira_client.format_issue_list_markdown(issues, cfg, title=f"Search Results for '{query}'")
    except jira_client.JiraError as e:
        return f"**Error searching issues on profile `{cfg.name}`**: {e}"


@mcp.tool()
def jira_get_changelog(
    issue_key_or_id: str,
    profile: str | None = None,
    limit: int = 25,
) -> str:
    """Get the full audit history / changelog of field changes for a Jira issue.

    Args:
        issue_key_or_id: Issue key or full browse URL.
        profile: Jira profile key. Auto-resolved from the URL/issue key when omitted.
        limit: Maximum history records to return (default: 25).

    Returns:
        Markdown list of changelog entries with author, timestamp, and field differences.
    """
    profile_name = config.resolve_profile_name(profile or issue_key_or_id)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        entries = client.get_changelog(issue_key_or_id, limit=limit)
        resolved_key = jira_client.resolve_issue_key(issue_key_or_id, cfg)
        lines = [
            f"## Changelog History for [{resolved_key}]({cfg.url.rstrip('/')}/browse/{resolved_key})",
            f"Profile: `{cfg.name}` ({cfg.display_name})\n",
        ]
        if not entries:
            lines.append("*No changelog history found.*")
        else:
            for entry in entries[:limit]:
                author = (entry.get("author") or {}).get("displayName", "System")
                date_str = entry.get("created", "")
                items = entry.get("items", [])
                lines.append(f"- **{date_str}** by **{author}**:")
                for item in items:
                    field = item.get("field", "field")
                    from_val = item.get("fromString") or "*None*"
                    to_val = item.get("toString") or "*None*"
                    lines.append(f"  - `{field}`: {from_val} → **{to_val}**")
        return "\n".join(lines)
    except jira_client.JiraError as e:
        return f"**Error retrieving changelog for `{issue_key_or_id}`**: {e}"


@mcp.tool()
def jira_get_comments(
    issue_key_or_id: str,
    profile: str | None = None,
    limit: int = 25,
) -> str:
    """Get all comments on a Jira issue.

    Args:
        issue_key_or_id: Issue key or full browse URL.
        profile: Jira profile key. Auto-resolved from the URL/issue key when omitted.
        limit: Maximum comments to return (default: 25).

    Returns:
        Markdown formatted comments with authors and timestamps.
    """
    profile_name = config.resolve_profile_name(profile or issue_key_or_id)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        comments = client.get_comments(issue_key_or_id, limit=limit)
        resolved_key = jira_client.resolve_issue_key(issue_key_or_id, cfg)
        lines = [
            f"## Comments for [{resolved_key}]({cfg.url.rstrip('/')}/browse/{resolved_key})",
            f"Profile: `{cfg.name}` ({cfg.display_name})\n",
        ]
        if not comments:
            lines.append("*No comments on this issue.*")
        else:
            for c in comments[:limit]:
                author = (c.get("author") or {}).get("displayName", "Unknown")
                c_date = c.get("created", "")
                body_raw = c.get("body")
                body_md = jira_client.adf_to_markdown(body_raw).strip() if isinstance(body_raw, dict) else str(body_raw or "").strip()
                lines.append(f"### {author} ({c_date})")
                lines.append(body_md if body_md else "*Empty comment*")
                lines.append("")
        return "\n".join(lines)
    except jira_client.JiraError as e:
        return f"**Error retrieving comments for `{issue_key_or_id}`**: {e}"


@mcp.tool()
def jira_add_comment(
    issue_key_or_id: str,
    comment: str,
    profile: str | None = None,
) -> str:
    """Add a new comment to a Jira issue.

    Args:
        issue_key_or_id: Issue key or full browse URL.
        comment: Plain text comment content to post.
        profile: Jira profile key. Auto-resolved from the URL/issue key when omitted.

    Returns:
        Success message with issue link or error details.
    """
    profile_name = config.resolve_profile_name(profile or issue_key_or_id)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        client.add_comment(issue_key_or_id, comment)
        resolved_key = jira_client.resolve_issue_key(issue_key_or_id, cfg)
        browse_url = f"{cfg.url.rstrip('/')}/browse/{resolved_key}"
        return f"Successfully added comment to [{resolved_key}]({browse_url}) on {cfg.display_name}."
    except jira_client.JiraError as e:
        return f"**Error adding comment to `{issue_key_or_id}`**: {e}"


@mcp.tool()
def jira_list_profiles() -> str:
    """List all configured Jira profiles, their base URLs, usernames, and authentication readiness.

    Returns:
        Markdown summary of configured Jira profiles.
    """
    profiles = config.list_configured_profiles()
    lines = [
        "## Jira Assistant Configured Profiles",
        "",
        "| Profile | Name | URL | Username | Auth Status | Default Project | For-You URL |",
        "|---|---|---|---|---|---|---|",
    ]
    for p in profiles:
        auth_status = "Ready" if p["is_configured"] else "Incomplete"
        lines.append(
            f"| `{p['name']}` | {p['display_name']} | {p['url']} | {p['username']} | **{auth_status}** | `{p['default_project']}` | [Link]({p['for_you_url']}) |"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    mcp.run()
