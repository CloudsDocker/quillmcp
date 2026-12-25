#!/usr/bin/env python3
"""Command-line interface (CLI) for Jira Assistant.

Allows searching, inspecting, and managing Jira issues across any configured
Jira tenant profile directly from the shell.

Usage:
  jira-tool get PROJ-123                        # Get issue details
  jira-tool get https://tenant.atlassian.net/browse/PROJ-123
  jira-tool assigned --profile <key>            # List my assigned issues
  jira-tool search "bulk load"                  # Search issues by text
  jira-tool comment PROJ-123 "Deployed to DEV"  # Add comment
  jira-tool profiles                            # Show profile configs
  jira-tool test                                # Test API connectivity
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Add directory to sys.path so config and jira_client are importable
sys.path.insert(0, str(Path(__file__).resolve().parent))

import config
import jira_client


def _cmd_get(args: argparse.Namespace) -> int:
    profile_name = config.resolve_profile_name(args.profile or args.url or args.issue_id)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        data = client.get_issue(args.issue_id, expand_changelog=not args.no_history)
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            output = jira_client.format_issue_markdown(
                data,
                cfg,
                include_changelog=not args.no_history,
                include_comments=not args.no_comments,
            )
            print(output)
        return 0
    except jira_client.JiraError as e:
        print(f"Error fetching issue {args.issue_id}: {e}", file=sys.stderr)
        return 1


def _cmd_assigned(args: argparse.Namespace) -> int:
    profile_name = config.resolve_profile_name(args.url or args.profile)
    cfg = config.get_profile(profile_name)
    if getattr(args, "url", None):
        cfg.url = args.url.rstrip("/")
        cfg.for_you_url = f"{cfg.url}/jira/for-you?tab=assigned"
    client = jira_client.JiraClient(cfg)

    try:
        issues = client.get_assigned_issues(include_closed=args.all, limit=args.limit)
        if args.json:
            print(json.dumps(issues, indent=2))
        else:
            title = "Assigned Issues (Unresolved)" if not args.all else "All Assigned Issues"
            output = jira_client.format_issue_list_markdown(issues, cfg, title=title)
            print(output)
        return 0
    except jira_client.JiraError as e:
        print(f"Error listing assigned issues for profile '{cfg.name}': {e}", file=sys.stderr)
        return 1


def _cmd_search(args: argparse.Namespace) -> int:
    profile_name = config.resolve_profile_name(args.profile)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        issues = client.search(args.query, limit=args.limit)
        if args.json:
            print(json.dumps(issues, indent=2))
        else:
            output = jira_client.format_issue_list_markdown(issues, cfg, title=f"Search: '{args.query}'")
            print(output)
        return 0
    except jira_client.JiraError as e:
        print(f"Error searching issues on profile '{cfg.name}': {e}", file=sys.stderr)
        return 1


def _cmd_changelog(args: argparse.Namespace) -> int:
    profile_name = config.resolve_profile_name(args.profile or args.issue_id)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        entries = client.get_changelog(args.issue_id, limit=args.limit)
        if args.json:
            print(json.dumps(entries, indent=2))
        else:
            resolved_key = jira_client.resolve_issue_key(args.issue_id, cfg)
            print(f"## History / Changelog for [{resolved_key}]({cfg.url.rstrip('/')}/browse/{resolved_key})")
            if not entries:
                print("*No changelog history found.*")
            else:
                for entry in entries:
                    author = (entry.get("author") or {}).get("displayName", "System")
                    date_str = entry.get("created", "")
                    items = entry.get("items", [])
                    print(f"- **{date_str}** by **{author}**:")
                    for item in items:
                        field = item.get("field", "field")
                        from_val = item.get("fromString") or "*None*"
                        to_val = item.get("toString") or "*None*"
                        print(f"  - `{field}`: {from_val} → **{to_val}**")
        return 0
    except jira_client.JiraError as e:
        print(f"Error fetching changelog: {e}", file=sys.stderr)
        return 1


def _cmd_comment(args: argparse.Namespace) -> int:
    profile_name = config.resolve_profile_name(args.profile or args.issue_id)
    cfg = config.get_profile(profile_name)
    client = jira_client.JiraClient(cfg)

    try:
        res = client.add_comment(args.issue_id, args.comment)
        resolved_key = jira_client.resolve_issue_key(args.issue_id, cfg)
        print(f"Comment added successfully to {resolved_key} on {cfg.display_name}!")
        if args.json:
            print(json.dumps(res, indent=2))
        return 0
    except jira_client.JiraError as e:
        print(f"Error adding comment: {e}", file=sys.stderr)
        return 1


def _cmd_profiles(args: argparse.Namespace) -> int:
    profiles = config.list_configured_profiles()
    if args.json:
        print(json.dumps(profiles, indent=2))
    else:
        print("Configured Jira Profiles:")
        print("========================")
        for p in profiles:
            status = "READY" if p["is_configured"] else "INCOMPLETE"
            print(f"Profile:       {p['name']} ({p['display_name']})")
            print(f"Status:        [{status}]")
            print(f"URL:           {p['url']}")
            print(f"Username:      {p['username'] or '(not set)'}")
            print(f"Token:         {p['token_masked'] or '(not set)'}")
            print(f"Default Proj:  {p['default_project'] or '(none)'}")
            print(f"For-You URL:   {p['for_you_url']}")
            print("--------------------------------------------------------")
    return 0


def _cmd_test(args: argparse.Namespace) -> int:
    if args.profile:
        targets = [args.profile]
    else:
        targets = [p["name"] for p in config.list_configured_profiles()]
    all_ok = True

    for p in targets:
        cfg = config.get_profile(p)
        print(f"Testing {cfg.display_name} ({cfg.name}) at {cfg.url}...")
        if not cfg.is_configured:
            print(f"  FAILED: Incomplete credentials for {cfg.name} (username or token missing)")
            all_ok = False
            continue

        client = jira_client.JiraClient(cfg)
        try:
            user_data = client.get_myself()
            name = user_data.get("displayName") or user_data.get("emailAddress")
            print(f"  OK: Authenticated as '{name}' ({user_data.get('emailAddress')})")
        except jira_client.JiraError as e:
            print(f"  FAILED: {e}")
            all_ok = False

    return 0 if all_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jira-tool",
        description="Atlassian Jira Assistant CLI — multi-tenant, profile-agnostic",
    )
    subparsers = parser.add_subparsers(dest="command")

    # get command
    p_get = subparsers.add_parser("get", help="Get issue details, changelog history, and comments")
    p_get.add_argument("issue_id", help="Jira ID (pure number), Key (e.g. PROJ-123), or full Jira URL")
    p_get.add_argument("-p", "--profile", help="Jira profile key (auto-resolved from URL/key when omitted)")
    p_get.add_argument("-u", "--url", help="Override Jira base URL")
    p_get.add_argument("--no-history", action="store_true", help="Omit changelog history")
    p_get.add_argument("--no-comments", action="store_true", help="Omit comments")
    p_get.add_argument("--json", action="store_true", help="Output raw JSON")
    p_get.set_defaults(func=_cmd_get)

    # assigned command
    p_assigned = subparsers.add_parser("assigned", help="List issues assigned to current user ('for-you')")
    p_assigned.add_argument("-p", "--profile", help="Jira profile key (uses DEFAULT_JIRA_PROFILE when omitted)")
    p_assigned.add_argument("-u", "--url", help="Override Jira base URL")
    p_assigned.add_argument("-a", "--all", action="store_true", help="Include resolved/closed tickets")
    p_assigned.add_argument("-n", "--limit", type=int, default=20, help="Max results (default: 20)")
    p_assigned.add_argument("--json", action="store_true", help="Output raw JSON")
    p_assigned.set_defaults(func=_cmd_assigned)

    # search command
    p_search = subparsers.add_parser("search", help="Search issues by keyword or JQL")
    p_search.add_argument("query", help="Text keyword or JQL query")
    p_search.add_argument("-p", "--profile", help="Jira profile key (uses DEFAULT_JIRA_PROFILE when omitted)")
    p_search.add_argument("-u", "--url", help="Override Jira base URL")
    p_search.add_argument("-n", "--limit", type=int, default=20, help="Max results (default: 20)")
    p_search.add_argument("--json", action="store_true", help="Output raw JSON")
    p_search.set_defaults(func=_cmd_search)

    # changelog command
    p_cl = subparsers.add_parser("changelog", help="Show changelog history for an issue")
    p_cl.add_argument("issue_id", help="Jira ID (pure number), Key (e.g. PROJ-123), or full Jira URL")
    p_cl.add_argument("-p", "--profile", help="Jira profile key")
    p_cl.add_argument("-n", "--limit", type=int, default=25, help="Max entries (default: 25)")
    p_cl.add_argument("--json", action="store_true", help="Output raw JSON")
    p_cl.set_defaults(func=_cmd_changelog)

    # comment command
    p_comm = subparsers.add_parser("comment", help="Add a comment to an issue")
    p_comm.add_argument("issue_id", help="Jira ID (pure number), Key (e.g. PROJ-123), or full Jira URL")
    p_comm.add_argument("comment", help="Comment text")
    p_comm.add_argument("-p", "--profile", help="Jira profile key")
    p_comm.add_argument("--json", action="store_true", help="Output raw JSON")
    p_comm.set_defaults(func=_cmd_comment)

    # profiles command
    p_prof = subparsers.add_parser("profiles", help="List configured profiles")
    p_prof.add_argument("--json", action="store_true", help="Output raw JSON")
    p_prof.set_defaults(func=_cmd_profiles)

    # test command
    p_test = subparsers.add_parser("test", help="Test connectivity to Jira instances")
    p_test.add_argument("-p", "--profile", help="Specific profile to test (omitted = all)")
    p_test.set_defaults(func=_cmd_test)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.command is None:
        parser.print_help(sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
