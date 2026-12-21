"""Jira REST API client for Atlassian Cloud.

Handles:
  - Smart issue key resolution (e.g. '23901' -> '<DEFAULT_PROJECT>-23901', URLs, etc.)
  - Fetching issue details, description, changelog history, and comments
  - Converting Atlassian Document Format (ADF) to clean Markdown
  - JQL search and listing assigned tickets ('for-you')
  - Adding comments
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from config import JiraProfileConfig, get_profile, resolve_profile_name


class JiraError(Exception):
    """Base Jira exception with HTTP status code and message."""

    def __init__(self, message: str, status_code: int | None = None, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.details = details


# ==============================================================================
# Atlassian Document Format (ADF) -> Markdown Parser
# ==============================================================================


def adf_to_markdown(node: Any) -> str:
    """Recursively converts an Atlassian Document Format (ADF) JSON structure into Markdown."""
    if not node:
        return ""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return str(node)

    node_type = node.get("type", "")
    content = node.get("content", [])

    # Process child nodes recursively
    child_text = "".join(adf_to_markdown(child) for child in content)

    if node_type == "doc":
        return child_text.strip()

    elif node_type == "paragraph":
        return f"{child_text}\n\n" if child_text.strip() else "\n"

    elif node_type == "heading":
        level = node.get("attrs", {}).get("level", 2)
        level_str = "#" * max(1, min(6, level))
        return f"{level_str} {child_text.strip()}\n\n"

    elif node_type == "text":
        text = node.get("text", "")
        for mark in node.get("marks", []):
            mtype = mark.get("type", "")
            if mtype == "strong":
                text = f"**{text}**"
            elif mtype == "em":
                text = f"*{text}*"
            elif mtype == "code":
                text = f"`{text}`"
            elif mtype == "strike":
                text = f"~~{text}~~"
            elif mtype == "link":
                href = mark.get("attrs", {}).get("href", "")
                text = f"[{text}]({href})"
        return text

    elif node_type == "bulletList":
        items = []
        for item in content:
            t = adf_to_markdown(item).strip()
            items.append(f"- {t}")
        return "\n".join(items) + "\n\n"

    elif node_type == "orderedList":
        items = []
        start_order = node.get("attrs", {}).get("order", 1)
        for i, item in enumerate(content):
            t = adf_to_markdown(item).strip()
            items.append(f"{start_order + i}. {t}")
        return "\n".join(items) + "\n\n"

    elif node_type == "listItem":
        return child_text.strip()

    elif node_type == "codeBlock":
        lang = node.get("attrs", {}).get("language", "")
        return f"```{lang}\n{child_text.rstrip()}\n```\n\n"

    elif node_type == "blockquote":
        lines = [f"> {line}" for line in child_text.strip().split("\n")]
        return "\n".join(lines) + "\n\n"

    elif node_type == "panel":
        ptype = node.get("attrs", {}).get("panelType", "info").upper()
        return f"> **[{ptype}]** {child_text.strip()}\n\n"

    elif node_type == "rule":
        return "---\n\n"

    elif node_type == "mention":
        attrs = node.get("attrs", {})
        mention_text = attrs.get("text") or attrs.get("id") or "user"
        return f"@{mention_text}"

    elif node_type in ("inlineCard", "blockCard"):
        url = node.get("attrs", {}).get("url", "")
        return f"[{url}]({url})" if url else ""

    elif node_type == "table":
        rows = [adf_to_markdown(row).strip() for row in content]
        clean_rows = [r for r in rows if r]
        if not clean_rows:
            return ""
        # If no markdown separator row, synthesize one after first row
        if len(clean_rows) > 1 and "|---" not in clean_rows[1]:
            first_cols = clean_rows[0].count("|") - 1
            if first_cols > 0:
                sep = "| " + " | ".join(["---"] * first_cols) + " |"
                clean_rows.insert(1, sep)
        return "\n".join(clean_rows) + "\n\n"

    elif node_type == "tableRow":
        cells = [adf_to_markdown(cell).strip().replace("\n", " ") for cell in content]
        return "| " + " | ".join(cells) + " |"

    elif node_type in ("tableCell", "tableHeader"):
        return child_text.strip()

    elif node_type == "hardBreak":
        return "\n"

    return child_text


# ==============================================================================
# Issue Key & Identifier Resolution
# ==============================================================================


def resolve_issue_key(identifier: str, profile_cfg: JiraProfileConfig) -> str:
    """Resolve an issue identifier (numeric ID '23901', URL, or standard key 'SN-23901') into a key.

    Examples:
      - '23901' -> 'SN-23901' (when profile default project is SN)
      - '#23901' -> 'SN-23901'
      - 'https://<tenant>.atlassian.net/browse/PROJ-23901' -> 'PROJ-23901'
      - 'sn-23901' -> 'SN-23901'
      - 'PROJB-1042' -> 'PROJB-1042'
    """
    raw = identifier.strip()

    # Match URL browse pattern: .../browse/(PROJ-1234)
    url_match = re.search(r"/browse/([A-Za-z0-9]+-\d+)", raw, re.IGNORECASE)
    if url_match:
        return url_match.group(1).upper()

    # Remove leading hash if present: #23901
    cleaned = raw.lstrip("#").strip()

    # Pure numeric ID: '23901'
    if cleaned.isdigit():
        prefix = profile_cfg.default_project.strip().upper()
        if prefix:
            return f"{prefix}-{cleaned}"
        return cleaned

    # Standard Jira Key: 'SN-23901' or 'PROJB-100'
    key_match = re.match(r"^([A-Za-z0-9]+)-(\d+)$", cleaned)
    if key_match:
        return f"{key_match.group(1).upper()}-{key_match.group(2)}"

    return cleaned


# ==============================================================================
# Jira API Client
# ==============================================================================


class JiraClient:
    """Client for Atlassian Jira Cloud REST API."""

    def __init__(self, profile: JiraProfileConfig | str | None = None):
        if isinstance(profile, JiraProfileConfig):
            self.profile = profile
        else:
            self.profile = get_profile(profile)

    def _get_auth_header(self) -> str:
        """Create Basic Auth header string."""
        if not self.profile.username or not self.profile.api_token:
            raise JiraError(
                f"Missing credentials for Jira profile '{self.profile.name}'. "
                f"Please ensure {self.profile.name.upper()}_JIRA_USERNAME and "
                f"{self.profile.name.upper()}_JIRA_API_TOKEN are configured in environment "
                f"or in ~/.config/jira-creds.sh",
                status_code=401,
            )
        auth_str = f"{self.profile.username}:{self.profile.api_token}"
        b64 = base64.b64encode(auth_str.encode("utf-8")).decode("ascii")
        return f"Basic {b64}"

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        timeout: int = 20,
    ) -> Any:
        """Execute HTTP request against Jira REST API."""
        base = self.profile.url.rstrip("/")
        if not base.startswith("http"):
            base = f"https://{base}"

        url = f"{base}/{path.lstrip('/')}"
        if params:
            query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            url = f"{url}?{query}"

        body_bytes = None
        headers = {
            "Authorization": self._get_auth_header(),
            "Accept": "application/json",
            "User-Agent": "Antigravity-Jira-Assistant/1.0",
        }

        if data is not None:
            body_bytes = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_bytes = resp.read()
                if not resp_bytes:
                    return {}
                return json.loads(resp_bytes.decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")
                err_json = json.loads(err_body)
                messages = err_json.get("errorMessages") or [err_json.get("message")]
                err_msg = "; ".join(str(m) for m in messages if m) or err_body
            except Exception:
                err_msg = err_body or str(e)

            if e.code == 404:
                raise JiraError(f"Resource not found at {url} (HTTP 404): {err_msg}", status_code=404)
            elif e.code == 401:
                raise JiraError(
                    f"Authentication failed for {self.profile.username} on {base} (HTTP 401). "
                    f"Please check your API token. Details: {err_msg}",
                    status_code=401,
                )
            elif e.code == 403:
                raise JiraError(
                    f"Permission denied for {self.profile.username} on {url} (HTTP 403): {err_msg}",
                    status_code=403,
                )
            else:
                raise JiraError(f"Jira API error (HTTP {e.code}) on {url}: {err_msg}", status_code=e.code)
        except urllib.error.URLError as e:
            raise JiraError(f"Network error connecting to {base}: {e.reason}")
        except Exception as e:
            raise JiraError(f"Unexpected error calling Jira: {e}")

    def get_myself(self) -> dict[str, Any]:
        """Verify authentication and return the currently logged-in user profile."""
        return self._request("GET", "rest/api/3/myself")

    def get_issue(self, issue_key_or_id: str, expand_changelog: bool = True) -> dict[str, Any]:
        """Fetch full details for an issue key or ID, including history and comments."""
        key = resolve_issue_key(issue_key_or_id, self.profile)
        expand = ["names", "renderedFields"]
        if expand_changelog:
            expand.append("changelog")

        try:
            return self._request("GET", f"rest/api/3/issue/{key}", params={"expand": ",".join(expand)})
        except JiraError as e:
            # Fallback to API v2 if v3 is not supported
            if e.status_code in (404, 400) and not key.isdigit():
                try:
                    return self._request("GET", f"rest/api/2/issue/{key}", params={"expand": ",".join(expand)})
                except Exception:
                    pass
            raise

    def search_issues(
        self,
        jql: str,
        limit: int = 20,
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Search issues using JQL."""
        req_fields = fields or [
            "summary",
            "status",
            "issuetype",
            "priority",
            "assignee",
            "reporter",
            "updated",
            "created",
            "resolution",
        ]
        payload = {
            "jql": jql,
            "maxResults": min(max(1, limit), 100),
            "fields": req_fields,
        }
        # CHANGE-2046: /rest/api/3/search has been removed by Atlassian in favor of /rest/api/3/search/jql
        try:
            res = self._request("POST", "rest/api/3/search/jql", data=payload)
            return res.get("issues", [])
        except JiraError as e:
            # Fallback for older Jira instances where /search/jql might not exist
            if e.status_code in (404, 405):
                try:
                    res = self._request("POST", "rest/api/3/search", data=payload)
                    return res.get("issues", [])
                except Exception:
                    pass
            raise

    def get_assigned_issues(self, include_closed: bool = False, limit: int = 20) -> list[dict[str, Any]]:
        """List issues assigned to the authenticated user ('for-you')."""
        if include_closed:
            jql = "assignee = currentUser() ORDER BY updated DESC"
        else:
            jql = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"
        return self.search_issues(jql, limit=limit)

    def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Smart search: detects whether query is JQL or plain text."""
        q = query.strip()
        # JQL indicators
        jql_keywords = ("=", "~", "order by", "assignee", "project", "status", "issuetype")
        is_jql = any(k in q.lower() for k in jql_keywords)

        if is_jql:
            jql = q
        else:
            # Escape quotes for text search
            safe_q = q.replace('"', '\\"')
            jql = f'text ~ "{safe_q}" ORDER BY updated DESC'

        return self.search_issues(jql, limit=limit)

    def get_changelog(self, issue_key_or_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch changelog / history of field changes for an issue."""
        key = resolve_issue_key(issue_key_or_id, self.profile)
        res = self._request("GET", f"rest/api/3/issue/{key}/changelog", params={"maxResults": limit})
        return res.get("values", [])

    def get_comments(self, issue_key_or_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch comments for an issue."""
        key = resolve_issue_key(issue_key_or_id, self.profile)
        res = self._request("GET", f"rest/api/3/issue/{key}/comment", params={"maxResults": limit, "orderBy": "-created"})
        return res.get("comments", [])

    def add_comment(self, issue_key_or_id: str, comment_text: str) -> dict[str, Any]:
        """Add a comment to an issue in Atlassian Document Format (ADF)."""
        key = resolve_issue_key(issue_key_or_id, self.profile)
        # Create standard ADF doc with single paragraph
        adf_body = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": comment_text,
                        }
                    ],
                }
            ],
        }
        return self._request("POST", f"rest/api/3/issue/{key}/comment", data={"body": adf_body})


# ==============================================================================
# Markdown Presentation Formatters
# ==============================================================================


def format_issue_markdown(
    issue_data: dict[str, Any],
    profile_cfg: JiraProfileConfig,
    include_changelog: bool = True,
    include_comments: bool = True,
) -> str:
    """Format full issue data into a rich, structured Markdown presentation."""
    key = issue_data.get("key", "UNKNOWN")
    fields = issue_data.get("fields", {})
    summary = fields.get("summary", "No Summary")
    status_dict = fields.get("status") or {}
    status_name = status_dict.get("name", "Unknown")
    issue_type = (fields.get("issuetype") or {}).get("name", "Ticket")
    priority = (fields.get("priority") or {}).get("name", "None")

    assignee_dict = fields.get("assignee")
    assignee_name = assignee_dict.get("displayName", "Unassigned") if assignee_dict else "Unassigned"
    assignee_email = assignee_dict.get("emailAddress", "") if assignee_dict else ""
    assignee_str = f"{assignee_name} ({assignee_email})" if assignee_email else assignee_name

    reporter_dict = fields.get("reporter")
    reporter_name = reporter_dict.get("displayName", "Unknown") if reporter_dict else "Unknown"

    created = fields.get("created", "")
    updated = fields.get("updated", "")
    resolution = (fields.get("resolution") or {}).get("name", "Unresolved")

    labels = fields.get("labels", [])
    labels_str = ", ".join(f"`{l}`" for l in labels) if labels else "None"

    components = [c.get("name") for c in fields.get("components", []) if c.get("name")]
    components_str = ", ".join(components) if components else "None"

    browse_url = f"{profile_cfg.url.rstrip('/')}/browse/{key}"

    # Parse description
    desc_raw = fields.get("description")
    if isinstance(desc_raw, dict):
        description_md = adf_to_markdown(desc_raw).strip()
    elif isinstance(desc_raw, str):
        description_md = desc_raw.strip()
    else:
        description_md = "*No description provided.*"

    lines = [
        f"# [{key}] {summary}",
        f"**Profile**: {profile_cfg.display_name} (`{profile_cfg.name}`) | **Direct URL**: [{browse_url}]({browse_url})\n",
        f"| Field | Value |",
        f"|---|---|",
        f"| **Key** | [{key}]({browse_url}) |",
        f"| **Status** | **{status_name}** |",
        f"| **Type** | {issue_type} |",
        f"| **Priority** | {priority} |",
        f"| **Resolution** | {resolution} |",
        f"| **Assignee** | {assignee_str} |",
        f"| **Reporter** | {reporter_name} |",
        f"| **Created** | {created} |",
        f"| **Updated** | {updated} |",
        f"| **Labels** | {labels_str} |",
        f"| **Components** | {components_str} |",
        "",
        "## Description",
        description_md if description_md else "*Empty*",
        "",
    ]

    # Format Changelog / History Changes
    if include_changelog:
        changelog = issue_data.get("changelog", {}).get("histories", [])
        lines.append("## History / Changelog")
        if not changelog:
            lines.append("*No history records available.*")
        else:
            lines.append(f"Showing {len(changelog)} history entries (most recent first):\n")
            for entry in changelog[:20]:
                author = (entry.get("author") or {}).get("displayName", "System")
                date_str = entry.get("created", "")
                items = entry.get("items", [])
                lines.append(f"- **{date_str}** by **{author}**:")
                for item in items:
                    field = item.get("field", "field")
                    from_val = item.get("fromString") or "*None*"
                    to_val = item.get("toString") or "*None*"
                    lines.append(f"  - `{field}`: {from_val} → **{to_val}**")
        lines.append("")

    # Format Comments
    if include_comments:
        comment_section = fields.get("comment", {})
        comments = comment_section.get("comments", [])
        lines.append("## Comments")
        if not comments:
            lines.append("*No comments on this issue.*")
        else:
            lines.append(f"Showing {len(comments)} comments:\n")
            for c in comments:
                author = (c.get("author") or {}).get("displayName", "Unknown")
                c_date = c.get("created", "")
                body_raw = c.get("body")
                if isinstance(body_raw, dict):
                    body_md = adf_to_markdown(body_raw).strip()
                elif isinstance(body_raw, str):
                    body_md = body_raw.strip()
                else:
                    body_md = ""

                lines.append(f"### {author} ({c_date})")
                lines.append(body_md if body_md else "*Empty comment*")
                lines.append("")

    return "\n".join(lines)


def format_issue_list_markdown(
    issues: list[dict[str, Any]],
    profile_cfg: JiraProfileConfig,
    title: str = "Jira Issues",
) -> str:
    """Format a list of Jira issues as a Markdown summary table."""
    if not issues:
        return f"## {title} ({profile_cfg.display_name})\n\nNo matching issues found.\n\n*Browse URL*: [{profile_cfg.for_you_url}]({profile_cfg.for_you_url})"

    lines = [
        f"## {title} ({profile_cfg.display_name})",
        f"Found **{len(issues)}** issue(s). Profile: `{profile_cfg.name}` | View: [{profile_cfg.for_you_url}]({profile_cfg.for_you_url})\n",
        "| Key | Summary | Status | Assignee | Priority | Updated |",
        "|---|---|---|---|---|---|",
    ]

    for item in issues:
        key = item.get("key", "")
        fields = item.get("fields", {})
        summary = (fields.get("summary") or "").replace("|", "-")
        if len(summary) > 60:
            summary = summary[:57] + "..."
        status = (fields.get("status") or {}).get("name", "Unknown")
        assignee = (fields.get("assignee") or {}).get("displayName", "Unassigned")
        priority = (fields.get("priority") or {}).get("name", "-")
        updated = (fields.get("updated") or "")[:10]
        browse_url = f"{profile_cfg.url.rstrip('/')}/browse/{key}"

        lines.append(f"| [{key}]({browse_url}) | {summary} | {status} | {assignee} | {priority} | {updated} |")

    return "\n".join(lines)

