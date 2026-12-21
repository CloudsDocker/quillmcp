"""Shared read-only ICS calendar MCP server (`calendar_assistant`).

Exposes multi-day ICS agenda lookup across local `.ics` files and remote ICS URLs
configured in ``TODAY_ICS_{KEY}`` / ``CHATDIT_TODAY_ICS_{KEY}`` environment vars.
Calendar lanes are auto-discovered from env vars — no tenant-specific keys are
hardcoded. Never reveals the secret URL.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastmcp import FastMCP

import ics_engine

mcp = FastMCP("ICS Calendar Assistant")


@mcp.tool()
def get_calendar_events(
    start_date: str = "",
    end_date: str = "",
    calendar: str = "",
    query: str = "",
) -> dict[str, Any]:
    """Read calendar events in [start_date, end_date] (YYYY-MM-DD, Australia/Sydney).

    Args:
        start_date: Inclusive start date 'YYYY-MM-DD' (defaults to today in Australia/Sydney).
        end_date: Inclusive end date 'YYYY-MM-DD' (defaults to start_date).
        calendar: Calendar lane key matching a TODAY_ICS_{KEY} env var suffix (e.g. "work", "personal").
        query: Optional case-insensitive keyword filter across title, location, and description.
    """
    return ics_engine.fetch_events(
        start_date=start_date or None,
        end_date=end_date or None,
        calendar=calendar,
        query=query,
    )


@mcp.tool()
def get_today_agenda(calendar: str = "", query: str = "") -> dict[str, Any]:
    """Return today's meetings (Australia/Sydney) from the configured ICS feed."""
    today = datetime.now(ics_engine.SYD).date()
    return ics_engine.fetch_events(today, today, calendar=calendar, query=query)


@mcp.tool()
def get_next_day_agenda(calendar: str = "", query: str = "") -> dict[str, Any]:
    """Return tomorrow's / next day's meetings (Australia/Sydney) from the configured ICS feed."""
    tomorrow = datetime.now(ics_engine.SYD).date() + timedelta(days=1)
    return ics_engine.fetch_events(tomorrow, tomorrow, calendar=calendar, query=query)


@mcp.tool()
def list_calendars() -> list[dict[str, Any]]:
    """List discovered calendar lanes and whether each ICS source is configured."""
    return ics_engine.list_calendars()


if __name__ == "__main__":
    mcp.run()
