"""Unit tests for Jira Assistant."""

import os
import sys
from pathlib import Path
from unittest.mock import patch

# Ensure server package is on path
SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER_DIR))

import config
import jira_client
import cli


def _set_tenant_env():
    """Set env vars that define a generic two-tenant Jira setup for tests."""
    return patch.dict(os.environ, {
        # Tenant 1
        "PRIMARY_JIRA_URL": "https://primary-tenant.atlassian.net",
        "PRIMARY_JIRA_USERNAME": "test@example.com",
        "PRIMARY_JIRA_API_TOKEN": "dummy_token_primary_abc123",
        "PRIMARY_JIRA_DEFAULT_PROJECT": "PROJ",
        "PRIMARY_JIRA_DISPLAY_NAME": "Primary Tenant",
        # Tenant 2
        "SECONDARY_JIRA_URL": "https://secondary-tenant.atlassian.net",
        "SECONDARY_JIRA_USERNAME": "test@example.com",
        "SECONDARY_JIRA_API_TOKEN": "dummy_token_secondary_abc123",
        "SECONDARY_JIRA_DEFAULT_PROJECT": "OPS",
        "SECONDARY_JIRA_DISPLAY_NAME": "Secondary Tenant",
        # Aliases + URL mapping + key prefixes
        "JIRA_PROFILE_ALIASES": (
            '{"alpha": "primary", "primary-tenant": "primary", '
            '"beta": "secondary", "secondary-tenant": "secondary", "ops-team": "secondary"}'
        ),
        "JIRA_URL_MAPPING": (
            '{"primary-tenant.atlassian.net": "primary", '
            '"secondary-tenant.atlassian.net": "secondary", '
            '"secondary-alt.atlassian.net": "secondary"}'
        ),
        "JIRA_KEY_PREFIX_PROFILES": (
            '{"proj": "primary", "ops": "secondary", "data": "secondary", "task": "primary"}'
        ),
    }, clear=False)


def test_profile_resolution():
    with _set_tenant_env():
        assert config.resolve_profile_name("primary") == "primary"
        assert config.resolve_profile_name("alpha") == "primary"
        assert config.resolve_profile_name("primary-tenant") == "primary"
        assert config.resolve_profile_name("https://primary-tenant.atlassian.net/browse/PROJ-23901") == "primary"

        assert config.resolve_profile_name("secondary") == "secondary"
        assert config.resolve_profile_name("beta") == "secondary"
        assert config.resolve_profile_name("https://secondary-tenant.atlassian.net/browse/OPS-1") == "secondary"
        assert config.resolve_profile_name("https://secondary-alt.atlassian.net/browse/OPS-2") == "secondary"


def test_profile_config():
    with _set_tenant_env():
        primary = config.get_profile("primary")
        assert primary.name == "primary"
        assert primary.display_name == "Primary Tenant"
        assert "primary-tenant.atlassian.net" in primary.url
        assert primary.default_project == "PROJ"

        secondary = config.get_profile("secondary")
        assert secondary.name == "secondary"
        assert secondary.display_name == "Secondary Tenant"
        assert "atlassian.net" in secondary.url


def test_issue_key_resolution():
    with _set_tenant_env():
        primary = config.get_profile("primary")

        # Pure number -> default project prefix
        assert jira_client.resolve_issue_key("23901", primary) == "PROJ-23901"
        assert jira_client.resolve_issue_key("#23901", primary) == "PROJ-23901"
        assert jira_client.resolve_issue_key("   23901   ", primary) == "PROJ-23901"

        # Already has prefix
        assert jira_client.resolve_issue_key("PROJ-23901", primary) == "PROJ-23901"
        assert jira_client.resolve_issue_key("proj-23901", primary) == "PROJ-23901"
        assert jira_client.resolve_issue_key("OTHER-999", primary) == "OTHER-999"

        # Direct URL
        assert (
            jira_client.resolve_issue_key("https://primary-tenant.atlassian.net/browse/PROJ-23901", primary)
            == "PROJ-23901"
        )

        # Secondary profile
        secondary = config.get_profile("secondary")
        assert jira_client.resolve_issue_key("100", secondary) == "OPS-100"
        assert jira_client.resolve_issue_key("DATA-55", secondary) == "DATA-55"


def test_adf_parser():
    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "heading",
                "attrs": {"level": 1},
                "content": [{"type": "text", "text": "Header Title"}],
            },
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "This is "},
                    {"type": "text", "text": "bold", "marks": [{"type": "strong"}]},
                    {"type": "text", "text": " and "},
                    {"type": "text", "text": "code", "marks": [{"type": "code"}]},
                    {"type": "text", "text": " with a "},
                    {
                        "type": "text",
                        "text": "link",
                        "marks": [{"type": "link", "attrs": {"href": "https://example.com"}}],
                    },
                ],
            },
            {
                "type": "codeBlock",
                "attrs": {"language": "python"},
                "content": [{"type": "text", "text": "print('hello world')"}],
            },
            {
                "type": "bulletList",
                "content": [
                    {
                        "type": "listItem",
                        "content": [
                            {"type": "paragraph", "content": [{"type": "text", "text": "Item A"}]}
                        ],
                    },
                    {
                        "type": "listItem",
                        "content": [
                            {"type": "paragraph", "content": [{"type": "text", "text": "Item B"}]}
                        ],
                    },
                ],
            },
        ],
    }

    md = jira_client.adf_to_markdown(adf)
    assert "# Header Title" in md
    assert "**bold**" in md
    assert "`code`" in md
    assert "[link](https://example.com)" in md
    assert "```python\nprint('hello world')\n```" in md
    assert "- Item A" in md
    assert "- Item B" in md


def test_format_issue_markdown():
    with _set_tenant_env():
        primary = config.get_profile("primary")
    mock_issue = {
        "key": "PROJ-23901",
        "fields": {
            "summary": "Fix Salesforce Bulk Load",
            "status": {"name": "In Progress"},
            "issuetype": {"name": "Bug"},
            "priority": {"name": "High"},
            "assignee": {"displayName": "Alice Example", "emailAddress": "alice@example.com"},
            "reporter": {"displayName": "Team Lead"},
            "created": "2026-11-01T10:00:00.000+0000",
            "updated": "2026-11-06T15:00:00.000+0000",
            "resolution": None,
            "labels": ["ops", "snowflake"],
            "components": [{"name": "DataHub"}],
            "description": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"type": "text", "text": "Investigate timeout in staging"}],
                    }
                ],
            },
            "comment": {
                "comments": [
                    {
                        "author": {"displayName": "Alice Example"},
                        "created": "2026-11-06T16:00:00.000+0000",
                        "body": "Fixed in PR #12.",
                    }
                ]
            },
        },
        "changelog": {
            "histories": [
                {
                    "author": {"displayName": "Alice Example"},
                    "created": "2026-11-06T15:30:00.000+0000",
                    "items": [{"field": "status", "fromString": "Open", "toString": "In Progress"}],
                }
            ]
        },
    }

    with _set_tenant_env():
        out = jira_client.format_issue_markdown(mock_issue, primary)
    assert "[PROJ-23901] Fix Salesforce Bulk Load" in out
    assert "In Progress" in out
    assert "Alice Example" in out
    assert "Investigate timeout in staging" in out
    assert "Open → **In Progress**" in out
    assert "Fixed in PR #12." in out


def test_cli_parser():
    parser = cli.build_parser()

    # get command
    args = parser.parse_args(["get", "23901", "--profile", "primary"])
    assert args.command == "get"
    assert args.issue_id == "23901"
    assert args.profile == "primary"

    # assigned command
    args = parser.parse_args(["assigned", "--profile", "secondary", "--all"])
    assert args.command == "assigned"
    assert args.profile == "secondary"
    assert args.all is True

    # search command
    args = parser.parse_args(["search", "bulk load", "--limit", "10"])
    assert args.command == "search"
    assert args.query == "bulk load"
    assert args.limit == 10
