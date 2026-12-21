"""Tests for the shared calendar_assistant MCP server and ICS engine."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import ics_engine
import mcp_server

SAMPLE_ICS = "\r\n".join(
    [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "BEGIN:VEVENT",
        "UID:standup-1",
        "SUMMARY:Team Daily Standup",
        "LOCATION:Zoom ",
        " Room 1",
        "DTSTART;TZID=Australia/Sydney:20261201T093000",
        "DTEND;TZID=Australia/Sydney:20261201T094500",
        "RRULE:FREQ=DAILY;COUNT=4",
        "EXDATE;TZID=Australia/Sydney:20261202T093000",
        "END:VEVENT",
        "BEGIN:VEVENT",
        "UID:review-2",
        "SUMMARY:Architecture Review",
        "DTSTART;TZID=Australia/Sydney:20261202T140000",
        "DTEND;TZID=Australia/Sydney:20261202T150000",
        "END:VEVENT",
        "BEGIN:VEVENT",
        "UID:allday-3",
        "SUMMARY:Uni Shutdown Prep",
        "DTSTART;VALUE=DATE:20261202",
        "DTEND;VALUE=DATE:20261203",
        "END:VEVENT",
        "BEGIN:VEVENT",
        "UID:dup-4",
        "SUMMARY:Architecture Review",
        "DTSTART;TZID=Australia/Sydney:20261202T140000",
        "DTEND;TZID=Australia/Sydney:20261202T150000",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
)


def test_local_ics_file_and_recurrence_expansion(tmp_path: Path, monkeypatch):
    ics_file = tmp_path / "work.ics"
    ics_file.write_text(SAMPLE_ICS, encoding="utf-8")
    monkeypatch.setenv("TODAY_ICS_WORK", str(ics_file))

    res = mcp_server.get_calendar_events("2026-12-01", "2026-12-03", calendar="work")
    assert res["available"] is True
    assert res["configured"] is True
    assert res["calendar"] == "work"

    by_day: dict[str, list[str]] = {}
    for ev in res["events"]:
        by_day.setdefault(ev["date"], []).append(ev["title"])

    assert by_day["2026-12-01"] == ["Team Daily Standup"]
    assert sorted(by_day["2026-12-02"]) == ["Architecture Review", "Uni Shutdown Prep"]
    assert by_day["2026-12-03"] == ["Team Daily Standup"]
    assert any(ev.get("location") == "Zoom Room 1" for ev in res["events"])

    filtered = mcp_server.get_calendar_events("2026-12-01", "2026-12-03", calendar="work", query="Architecture")
    assert [e["title"] for e in filtered["events"]] == ["Architecture Review"]


def test_http_ics_and_secret_safety(monkeypatch):
    class _FakeResp:
        def __init__(self, body: bytes):
            self.content = body

        def raise_for_status(self) -> None:
            return None

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url: str):
            return _FakeResp(SAMPLE_ICS.encode("utf-8"))

    monkeypatch.setattr("ics_engine.httpx.Client", _FakeClient)
    monkeypatch.setenv("TODAY_ICS_WORK", "https://secret.example.invalid/private-token/cal.ics")

    res = ics_engine.fetch_events(date(2026, 12, 2), date(2026, 12, 2), calendar="work")
    assert res["available"] is True
    assert res["count"] == 2

    # Failing fetch must never leak the secret URL
    def _boom(*args, **kwargs):
        raise RuntimeError("network failed")

    monkeypatch.setattr(_FakeClient, "get", _boom)
    err = ics_engine.fetch_events(date(2026, 12, 2), date(2026, 12, 2), calendar="work")
    assert err["available"] is False
    assert err["configured"] is True
    assert "private-token" not in err["reason"]
    assert "secret.example.invalid" not in err["reason"]


def test_list_calendars_and_unconfigured(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("ics_engine.REPO_ROOT", tmp_path)
    monkeypatch.delenv("TODAY_ICS_WORK", raising=False)
    monkeypatch.delenv("CHATDIT_TODAY_ICS_WORK", raising=False)
    monkeypatch.delenv("TODAY_ICS_HOME", raising=False)
    monkeypatch.delenv("TODAY_ICS_PERSONAL", raising=False)
    monkeypatch.delenv("TODAY_ICS_WORK", raising=False)

    # With no TODAY_ICS_* env vars set, zero calendar lanes are discovered.
    cals = {c["calendar"]: c["configured"] for c in mcp_server.list_calendars()}
    assert cals == {}

    miss = mcp_server.get_calendar_events("2026-12-01", "2026-12-01", calendar="work")
    assert miss["available"] is False
    assert miss["configured"] is False
    assert "TODAY_ICS_WORK" in miss["reason"]
