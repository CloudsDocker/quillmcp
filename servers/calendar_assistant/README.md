# calendar_assistant — Shared Read-Only ICS Calendar MCP Server

Exposes RFC 5545 calendar parsing and recurrence expansion (`DAILY`, `WEEKLY`, `MONTHLY`,
`EXDATE`, IANA timezones such as `Australia/Sydney`) over MCP so any MCP-aware client can
query meetings without duplicating `.ics` logic or passing secret URLs around.

## Configuration

Register any number of calendar lanes by setting `TODAY_ICS_<KEY>` env vars. Each value
is either a local `.ics` path or an HTTPS ICS subscription URL:

```dotenv
TODAY_ICS_WORK=/path/to/work.ics
TODAY_ICS_PERSONAL=https://outlook.office365.com/owa/calendar/.../reachcalendar.ics
```

Any `<KEY>` works; the calendar is reachable via `calendar="work"`, `calendar="personal"`,
etc. An optional `CHATDIT_TODAY_ICS_<KEY>` fallback is also honoured for backward
compatibility.

## Tools

| Tool | Risk | Description |
| :--- | :--- | :--- |
| `get_calendar_events` | `read` | Expand events between `start_date` and `end_date` (`YYYY-MM-DD`) with optional `query` filter |
| `get_today_agenda` | `read` | Convenience shortcut for today's meetings |
| `get_next_day_agenda` | `read` | Convenience shortcut for tomorrow's meetings |
| `list_calendars` | `read` | Lists calendar keys and whether an ICS source is configured (never reveals URLs/paths) |

## Register with `~/.claude.json`

```json
"calendar_assistant": {
  "command": "uv",
  "args": [
    "run",
    "--directory",
    "<absolute-path-to-this-dir>",
    "python",
    "mcp_server.py"
  ]
}
```
