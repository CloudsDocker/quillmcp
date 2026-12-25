<div align="center">

# QuillMCP

**MCP servers for people with more than one GitHub account, Jira site or environment.**

[![PyPI](https://img.shields.io/pypi/v/quillmcp-ai.svg?logo=pypi&logoColor=white)](https://pypi.org/project/quillmcp-ai/)
[![Python](https://img.shields.io/pypi/pyversions/quillmcp-ai.svg?logo=python&logoColor=white)](https://pypi.org/project/quillmcp-ai/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![MCP](https://img.shields.io/badge/Model_Context_Protocol-1.0-black)](https://modelcontextprotocol.io/)
[![CI](https://img.shields.io/github/actions/workflow/status/CloudsDocker/quillmcp/release.yml?branch=main&logo=github)](https://github.com/CloudsDocker/quillmcp/actions)
[![Status](https://img.shields.io/badge/status-beta-yellow)](#)
[![CloudsDocker/quillmcp MCP server](https://glama.ai/mcp/servers/CloudsDocker/quillmcp/badges/score.svg)](https://glama.ai/mcp/servers/CloudsDocker/quillmcp)

<sub>Powering [AskTrail](https://github.com/CloudsDocker/asktrail) and other engineering agents · maintained by [CloudsDocker](https://github.com/CloudsDocker)</sub>

</div>

<!-- mcp-name: io.github.CloudsDocker/quillmcp -->

<p align="center"><img src="docs/demo/demo.gif" alt="uvx quillmcp-ai setup" width="720"></p>

<p align="center"><a href="https://mcprush.com/to/quillmcp?ref=badge"><img src="https://mcprush.com/badge/quillmcp/card.svg" alt="QuillMCP MCP server" width="380" height="200"></a></p>

---

## Overview

**QuillMCP** is a collection of [Model Context Protocol](https://modelcontextprotocol.io/) servers that give LLM agents access to the tools engineers use every day: **GitHub**, **Jira**, **Calendar**, **Airflow**, **Snowflake** and **Salesforce**.

```bash
uvx quillmcp-ai run github_assistant    # or: jira_assistant, calendar_assistant, airflow-snowflake
```

No server is hardwired to a specific tenant, org, or project. Every server discovers its targets through environment variables and optional JSON config, so the same binary serves any workspace.

> **Why QuillMCP?** Most MCP servers assume one API token, one tenant, one project. Real engineering teams work across multiple Jira sites, multiple GitHub accounts, and multiple data environments (dev / sit / stg / prd). QuillMCP is designed around that reality from day one.

## Features

- 🔌 **Multi-tenant by default** — any number of Jira sites, GitHub accounts, calendars or data environments, resolved by prefix.
- 🧩 **Composable** — use one server, several, or all; each ships as an isolated `uv` project.
- 🏷️ **Zero hardcoded identity** — no org names, no project keys, no personal accounts in code.
- 🚀 **Single install surface** — `pip install quillmcp-ai` ships every server inside the wheel at `quillmcp/_kit/`.
- 🛡️ **Apache-2.0 licensed** — safe for commercial and internal use.
- 🧪 **Tested & typed** — `pytest`-driven suite, ruff-linted, Python 3.11 → 3.13.

## Included MCP Servers

| Server | Purpose | Key Tools |
| :--- | :--- | :--- |
| 🐙 [`github_assistant`](servers/github_assistant) | Multi-account GitHub PR & Actions monitoring. Each repo owner is mapped to the right `gh` login, nothing machine-wide is switched. | `search_prs`, `pr_view`, `pr_status`, `list_runs`, `pipeline_*`, `pr_hook_*` |
| 🎫 [`jira_assistant`](servers/jira_assistant) | Multi-tenant Jira search & inspection. Issue keys and URLs are routed to the right site. | `jira_get_issue`, `jira_list_assigned`, `jira_search`, `jira_list_profiles` |
| 📅 [`calendar_assistant`](servers/calendar_assistant) | ICS calendar & daily agenda | `get_calendar_events`, `get_today_agenda`, `get_next_day_agenda`, `list_calendars` |
| ❄️ [`airflow-snowflake`](servers/airflow-snowflake) | Lean read-only Snowflake query server | `snowflake_query`, `snowflake_describe` |
| 🛠️ [`data_ops`](servers/data_ops) | Airflow on Kubernetes, Snowflake & Salesforce ops (advanced, needs `kubectl`) | `dag_runs`, `dag_task_instances`, `snowflake_query`, `sf_soql`, `sf_bulk_logs` |

## Architecture

```
┌─────────────────────────────────────────────┐
│  LLM client (Claude Desktop, Cursor, …)     │
└────────────────────┬────────────────────────┘
                     │ stdio / MCP
     ┌───────────────┼────────────────┐
     ▼               ▼                ▼
┌──────────┐   ┌──────────┐    ┌────────────┐
│  jira_   │   │ github_  │    │ data_ops   │   …
│assistant │   │assistant │    │            │
└────┬─────┘   └────┬─────┘    └──────┬─────┘
     │              │                 │
     └──────── shared libs ───────────┘
      quillmcp • llm_core • tg_markdown
```

Each server is an isolated `uv` project under `servers/<name>/`, with shared code vendored at install time into `quillmcp/_kit/` so `pip install quillmcp-ai` is self-contained.

## Quick Start

### Install

Needs [`uv`](https://docs.astral.sh/uv/). Nothing else to install.

### Guided setup (recommended)

```bash
uvx quillmcp-ai setup
```

It looks for your `gh` logins and any Jira or calendar settings in your shell, asks only for what it cannot find, downloads the dependencies once, and adds the servers to Claude Desktop or Cursor (it asks first and keeps a backup). Pass `--yes` to accept every default.

| Command | What it does |
| :--- | :--- |
| `quillmcp setup` | guided first-run setup |
| `quillmcp doctor` | checks `uv`, `gh` and your Jira/calendar settings, with a fix for each problem |
| `quillmcp warmup [server]` | downloads dependencies now, so the first launch from your client is quick |
| `quillmcp config <server> --client claude-code\|claude-desktop\|cursor\|vscode` | prints a ready-to-paste config |
| `quillmcp list` / `run <server>` | list and run servers |

### By hand

```bash
uvx quillmcp-ai list                       # show bundled servers
uvx quillmcp-ai run jira_assistant         # run one over stdio
```

Or install it:

```bash
pip install quillmcp-ai
quillmcp run github_assistant
```

For development:

```bash
git clone https://github.com/CloudsDocker/quillmcp && cd quillmcp
uv sync
```

### Discover servers programmatically

```python
from quillmcp import list_servers, server_dir

print(list_servers())
# ['calendar_assistant', 'jira_assistant', 'github_assistant', 'data_ops', 'airflow-snowflake']

print(server_dir("jira_assistant"))
# /path/to/quillmcp/_kit/servers/jira_assistant
```

### Wire into Claude Desktop

Add to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "jira": {
      "command": "uvx",
      "args": ["quillmcp-ai", "run", "jira_assistant"],
      "env": {
        "ACME_JIRA_URL": "https://acme.atlassian.net",
        "ACME_JIRA_USERNAME": "you@example.com",
        "ACME_JIRA_API_TOKEN": "..."
      }
    }
  }
}
```

The same pattern works for Cursor, Zed, and any MCP-aware client.

## Configuration

QuillMCP is **configuration-first** — behavior is controlled by env vars, never source code edits.

### Jira — multi-tenant

```bash
# One block per tenant, keyed by an arbitrary prefix:
export ACME_JIRA_URL="https://acme.atlassian.net"
export ACME_JIRA_USERNAME="you@acme.com"
export ACME_JIRA_API_TOKEN="..."

export BETA_JIRA_URL="https://beta.atlassian.net"
# ...

# Optional JSON maps for auto-routing:
export JIRA_PROFILE_ALIASES='{"work":"ACME","side":"BETA"}'
export JIRA_URL_MAPPING='{"acme.atlassian.net":"ACME"}'
export JIRA_KEY_PREFIX_PROFILES='{"ACME-":"ACME","BETA-":"BETA"}'
```

### Calendar

```bash
export TODAY_ICS_WORK="https://calendar.google.com/calendar/ical/.../basic.ics"
export TODAY_ICS_PERSONAL="/path/to/personal.ics"
# Any {KEY} suffix works; each becomes a named lane.
```

### GitHub

Needs the [GitHub CLI](https://cli.github.com) logged in (`gh auth login`). No other setup in the usual cases:

- one `gh` login: it is used for every repo;
- several logins: the one named like the repo owner is used;
- anything else is refused, and the error tells you what to set.

To map owners to logins yourself, set `GH_OWNER_ACCOUNTS`, for example `{"my-org": "alice"}` (see [`accounts.py`](servers/github_assistant/accounts.py) for the other `GH_*` options).

### Data Ops

All local cache paths under `~/.data_ops/` are configurable via env vars; see [`servers/data_ops/README.md`](servers/data_ops/README.md) for the full matrix.

## Development

```bash
uv sync                      # install deps incl. dev group
uv run pytest                # run the test suite
uv run ruff check .          # lint
uv run ruff format .         # format
```

### Repo layout

```
quillmcp/
├── quillmcp/           # thin Python package — server registry & discovery
├── servers/            # one isolated uv project per MCP server
├── llm_core/           # shared LLM helpers
├── tg_markdown/        # shared markdown utilities
├── tests/              # pytest suite
└── .github/workflows/  # CI & release automation
```

## Roadmap

- [ ] Docker images per server for hermetic deploys
- [ ] HTTP transport (SSE) in addition to stdio
- [ ] Prometheus metrics for long-running servers
- [ ] Reference recipes for Cursor, Zed, Continue

Have an idea? [Open an issue](https://github.com/CloudsDocker/quillmcp/issues).

## Contributing

Contributions are warmly welcome — bug reports, new tools, new servers, docs.

1. Fork and branch from `main`.
2. `uv sync && uv run pytest` must pass.
3. Keep PRs focused: one server or one concern per PR.
4. New servers live under `servers/<name>/` and follow the existing layout (own `pyproject.toml`, own `uv.lock`, own `README.md`).

## License

[Apache License 2.0](LICENSE) © [CloudsDocker](https://github.com/CloudsDocker)

## Acknowledgments

Built on the [Model Context Protocol](https://modelcontextprotocol.io/) by Anthropic. Inspired by the thousand small tools that engineering teams keep stitching together — this is an attempt to stitch them once, well, and share.
