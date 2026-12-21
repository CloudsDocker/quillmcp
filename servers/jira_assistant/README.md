# Jira Assistant (FastMCP & CLI)

FastMCP server and standalone CLI for Atlassian Jira, with first-class multi-tenant
support: configure any number of Jira profiles and the server auto-detects which one
a URL / issue key belongs to.

## Key Features

1. **Smart issue-key resolution**
   - Pure numeric: `23901` or `#23901` → prefixed with the active profile's default project (e.g. `PROJ-23901`).
   - Explicit key: `PROJ-23901`, `OTHER-1042`.
   - Full URL: `https://<tenant>.atlassian.net/browse/PROJ-23901` (profile auto-detected).

2. **Full issue context** — summary, status, type, priority, resolution, assignee, reporter, timestamps, labels, components, full ADF→Markdown description, changelog history, and comments.

3. **"Assigned to me" view** — one profile or all profiles, filterable by unresolved/closed.

4. **Multi-tenant profile configuration** — each profile is configured via env vars:

   ```dotenv
   # One block per tenant. {PREFIX} is any uppercase label you pick.
   {PREFIX}_JIRA_URL=https://<tenant>.atlassian.net
   {PREFIX}_JIRA_USERNAME=you@example.com
   {PREFIX}_JIRA_API_TOKEN=...
   ```

   Auto-detection is driven by three JSON env vars (all optional):

   ```dotenv
   # alias -> profile name
   JIRA_PROFILE_ALIASES={"work": "primary", "company-alt-name": "primary"}
   # host -> profile name
   JIRA_URL_MAPPING={"primary-tenant.atlassian.net": "primary"}
   # project-key prefix -> profile name
   JIRA_KEY_PREFIX_PROFILES={"proj": "primary", "ops": "secondary"}
   ```

5. **Search & comments** — plain-text keyword search or raw JQL; post comments in ADF.

---

## Standalone CLI usage

```bash
# Get issue details, history, and comments
./cli.py get 23901 --profile primary

# Get issue by full URL (profile auto-detected)
./cli.py get https://<tenant>.atlassian.net/browse/PROJ-23901

# List issues assigned to you
./cli.py assigned --profile primary

# Search
./cli.py search "snowflake bulk load" --profile primary

# Add comment
./cli.py comment 23901 "Deployed configuration to DEV06" --profile primary

# Inspect configured profiles / credentials
./cli.py profiles

# Test connectivity
./cli.py test
```

---

## FastMCP tools

| Tool | Risk | Purpose |
|---|---|---|
| `jira_get_issue` | Read | Fetch issue details, description, changelog, and comments |
| `jira_list_assigned` | Read | List issues assigned to current user |
| `jira_search` | Read | Search issues by keyword or JQL |
| `jira_get_changelog` | Read | Fetch changelog history records |
| `jira_get_comments` | Read | Fetch comments on an issue |
| `jira_add_comment` | Write | Post a new comment to an issue |
| `jira_list_profiles` | Read | View configured Jira profiles and status |
