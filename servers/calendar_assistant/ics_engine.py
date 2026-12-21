"""Dependency-free RFC 5545 ICS calendar reader and recurrence expander.

Reads local `.ics` file paths or HTTP(S) ICS subscription URLs configured in
process env or an optional env file (see CALENDAR_ASSISTANT_ENV_FILE). Never
logs or includes raw secret URLs or file tokens in returned errors.

Calendar lanes are auto-discovered from environment variables that follow the
``TODAY_ICS_{KEY}`` pattern. For example, setting ``TODAY_ICS_WORK`` registers
a calendar lane named "work". An optional ``CHATDIT_TODAY_ICS_{KEY}`` env var
provides a fallback for the same lane.

No tenant-specific calendar keys are hardcoded.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

SYD = ZoneInfo("Australia/Sydney")
REPO_ROOT = Path(__file__).resolve().parents[4]

# Prefixes that define auto-discovered calendar lanes. Any env var starting
# with ``TODAY_ICS_`` registers a lane whose key is the suffix lowercased.
_PRIMARY_PREFIX = "TODAY_ICS_"
_FALLBACK_PREFIX = "CHATDIT_TODAY_ICS_"


def _discover_calendar_lanes(env: dict[str, str] | None = None) -> dict[str, tuple[str, ...]]:
    """Scan env vars for TODAY_ICS_* / CHATDIT_TODAY_ICS_* entries and build the lane map.

    Returns a dict mapping lane key (lowercase) -> tuple of env var names to try in priority order.
    """
    env = env if env is not None else os.environ
    lanes: dict[str, list[str]] = {}

    for name in sorted(env.keys()):
        if name.startswith(_PRIMARY_PREFIX) and len(name) > len(_PRIMARY_PREFIX):
            key = name[len(_PRIMARY_PREFIX):].lower()
            lanes.setdefault(key, [])
            if _PRIMARY_PREFIX not in lanes[key][0] if lanes[key] else True:
                lanes[key].insert(0, name)
            else:
                lanes[key] = [name]

    for name in sorted(env.keys()):
        if name.startswith(_FALLBACK_PREFIX) and len(name) > len(_FALLBACK_PREFIX):
            key = name[len(_FALLBACK_PREFIX):].lower()
            lanes.setdefault(key, [])
            if name not in lanes[key]:
                lanes[key].append(name)

    return {k: tuple(v) for k, v in sorted(lanes.items())}


def _calendar_keys_for(calendar: str, lanes: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    """Return the env var names to try for the requested calendar lane.

    Falls back to ``TODAY_ICS_{UPPER}`` if the lane key is not pre-registered
    (e.g. a caller passes a novel key at runtime).
    """
    cal = (calendar or "").strip().lower()
    if cal and cal in lanes:
        return lanes[cal]
    upper = re.sub(r"[^A-Z0-9_]", "", cal.upper())
    return (f"{_PRIMARY_PREFIX}{upper}",) if upper else ()


_BYDAY_MAP = {
    "MO": 0,
    "TU": 1,
    "WE": 2,
    "TH": 3,
    "FR": 4,
    "SA": 5,
    "SU": 6,
}


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    start: datetime
    end: datetime
    all_day: bool
    location: str = ""
    description: str = ""

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "date": self.start.date().isoformat(),
            "time_label": "All day" if self.all_day else f"{self.start.strftime('%H:%M')}–{self.end.strftime('%H:%M')}",
            "all_day": self.all_day,
            "location": self.location,
        }


def _env_candidate_files() -> list[Path]:
    import os
    override = os.environ.get("CALENDAR_ASSISTANT_ENV_FILE")
    if override:
        return [Path(override)]
    return [
        REPO_ROOT / "ai" / "mcp" / ".env",
        Path.home() / ".calendar_assistant" / ".env",
    ]


def _read_env_key(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    for env_file in _env_candidate_files():
        if not env_file.is_file():
            continue
        try:
            for raw in env_file.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == key:
                    cleaned = v.strip().strip('"').strip("'")
                    if cleaned:
                        return cleaned
        except OSError:
            continue
    return ""


def resolve_ics_source(calendar: str = "") -> str:
    """Resolve `.ics` path or URL for `calendar` without logging or exposing the value."""
    lanes = _discover_calendar_lanes()
    keys = _calendar_keys_for(calendar, lanes)
    for var in keys:
        val = _read_env_key(var)
        if val:
            return val
    return ""


def list_calendars() -> list[dict]:
    """List known calendar lanes and whether an ICS source is configured (booleans only)."""
    lanes = _discover_calendar_lanes()
    result = []
    for lane_key, vars_tuple in lanes.items():
        result.append(
            {
                "calendar": lane_key,
                "env_var": vars_tuple[0],
                "configured": bool(resolve_ics_source(lane_key)),
            }
        )
    return result


def _unfold_ics(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for line in normalized.split("\n"):
        if line.startswith((" ", "\t")) and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def _unescape_ics(val: str) -> str:
    return (
        val.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def _parse_ics_dt(raw: str, tzid: str | None = None) -> tuple[datetime, bool]:
    val = raw.strip()
    if re.fullmatch(r"\d{8}", val):
        d = date(int(val[:4]), int(val[4:6]), int(val[6:8]))
        return datetime.combine(d, time.min, tzinfo=SYD), True
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", val)
    if not m:
        raise ValueError(f"Unsupported ICS datetime: {raw!r}")
    dt = datetime(int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5]), int(m[6]))
    if m[7] == "Z":
        return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(SYD), False
    zone = SYD
    if tzid:
        try:
            zone = ZoneInfo(tzid)
        except Exception:
            if "Sydney" in tzid or "AUS Eastern" in tzid:
                zone = SYD
    return dt.replace(tzinfo=zone).astimezone(SYD), False


def _parse_prop(line: str) -> tuple[str, dict[str, str], str]:
    key_part, _, val = line.partition(":")
    parts = key_part.split(";")
    name = parts[0].upper()
    params: dict[str, str] = {}
    for p in parts[1:]:
        if "=" in p:
            pk, pv = p.split("=", 1)
            params[pk.upper()] = pv.strip('"')
    return name, params, val


def _expand_rrule(
    dtstart: datetime,
    duration: timedelta,
    rrule_str: str,
    win_start: date,
    win_end: date,
    exdates: set[date],
) -> list[tuple[datetime, datetime]]:
    parts = dict(item.split("=", 1) for item in rrule_str.split(";") if "=" in item)
    freq = parts.get("FREQ", "").upper()
    interval = max(1, int(parts.get("INTERVAL", "1") or 1))
    count = int(parts["COUNT"]) if parts.get("COUNT", "").isdigit() else None
    until_dt: datetime | None = None
    if "UNTIL" in parts:
        try:
            until_dt, _ = _parse_ics_dt(parts["UNTIL"])
        except ValueError:
            until_dt = None

    byday = [_BYDAY_MAP[d[-2:].upper()] for d in parts.get("BYDAY", "").split(",") if d[-2:].upper() in _BYDAY_MAP]
    results: list[tuple[datetime, datetime]] = []
    emitted = 0

    def _keep(occ_start: datetime) -> bool:
        nonlocal emitted
        if until_dt is not None and occ_start > until_dt:
            return False
        emitted += 1
        if count is not None and emitted > count:
            return False
        if occ_start.date() in exdates:
            return True
        if win_start <= occ_start.date() <= win_end:
            results.append((occ_start, occ_start + duration))
        return True

    if freq == "DAILY":
        cur = dtstart
        for _ in range(4000):
            if cur.date() > win_end or not _keep(cur):
                break
            cur = cur + timedelta(days=interval)
    elif freq == "WEEKLY":
        days = sorted(set(byday)) or [dtstart.weekday()]
        week_monday = dtstart.date() - timedelta(days=dtstart.weekday())
        for w in range(600):
            wk = week_monday + timedelta(weeks=w * interval)
            if wk > win_end:
                break
            for wd in days:
                occ_date = wk + timedelta(days=wd)
                occ = datetime.combine(occ_date, dtstart.time(), tzinfo=dtstart.tzinfo)
                if occ < dtstart:
                    continue
                if occ_date > win_end or not _keep(occ):
                    return results
    elif freq == "MONTHLY":
        year, month = dtstart.year, dtstart.month
        for _ in range(240):
            try:
                occ_date = date(year, month, dtstart.day)
                occ = datetime.combine(occ_date, dtstart.time(), tzinfo=dtstart.tzinfo)
                if occ_date > win_end or not _keep(occ):
                    break
            except ValueError:
                pass
            month += interval
            while month > 12:
                month -= 12
                year += 1
    else:
        if win_start <= dtstart.date() <= win_end and dtstart.date() not in exdates:
            results.append((dtstart, dtstart + duration))
    return results


def events_in_window(ics_bytes: bytes, start_date: date, end_date: date) -> list[CalendarEvent]:
    """Parse ICS bytes and expand events occurring between start_date and end_date (Australia/Sydney)."""
    text = ics_bytes.decode("utf-8", errors="replace")
    lines = _unfold_ics(text)
    events_raw: list[dict] = []
    cur: dict | None = None

    for line in lines:
        upper = line.strip().upper()
        if upper == "BEGIN:VEVENT":
            cur = {"exdates": set()}
            continue
        if upper == "END:VEVENT":
            if cur is not None:
                events_raw.append(cur)
                cur = None
            continue
        if cur is None or ":" not in line:
            continue
        name, params, val = _parse_prop(line)
        if name == "DTSTART":
            try:
                cur["dtstart"], cur["all_day"] = _parse_ics_dt(val, params.get("TZID"))
            except ValueError:
                pass
        elif name == "DTEND":
            try:
                cur["dtend"], _ = _parse_ics_dt(val, params.get("TZID"))
            except ValueError:
                pass
        elif name == "SUMMARY":
            cur["summary"] = _unescape_ics(val)
        elif name == "LOCATION":
            cur["location"] = _unescape_ics(val)
        elif name == "DESCRIPTION":
            cur["description"] = _unescape_ics(val)
        elif name == "RRULE":
            cur["rrule"] = val.strip()
        elif name == "STATUS":
            cur["status"] = val.strip().upper()
        elif name == "EXDATE":
            for part in val.split(","):
                try:
                    ex_dt, _ = _parse_ics_dt(part, params.get("TZID"))
                    cur["exdates"].add(ex_dt.date())
                except ValueError:
                    pass

    out: list[CalendarEvent] = []
    for ev in events_raw:
        if ev.get("status") == "CANCELLED" or "dtstart" not in ev:
            continue
        dtstart: datetime = ev["dtstart"]
        all_day = bool(ev.get("all_day"))
        dtend: datetime = ev.get("dtend") or (dtstart + (timedelta(days=1) if all_day else timedelta(minutes=30)))
        duration = max(timedelta(minutes=1), dtend - dtstart)
        title = ev.get("summary") or "(No title)"
        loc = ev.get("location") or ""
        desc = ev.get("description") or ""
        exdates: set[date] = ev.get("exdates") or set()

        if ev.get("rrule"):
            occs = _expand_rrule(dtstart, duration, ev["rrule"], start_date, end_date, exdates)
        else:
            occs = [(dtstart, dtend)] if (start_date <= dtstart.date() <= end_date and dtstart.date() not in exdates) else []

        for s_dt, e_dt in occs:
            out.append(
                CalendarEvent(
                    title=title,
                    start=s_dt,
                    end=e_dt,
                    all_day=all_day,
                    location=loc,
                    description=desc,
                )
            )
    out.sort(key=lambda e: (e.start, e.title))
    deduped: list[CalendarEvent] = []
    seen: set[tuple[str, str, str]] = set()
    for ev in out:
        sig = (ev.start.isoformat(), ev.end.isoformat(), ev.title.casefold())
        if sig not in seen:
            seen.add(sig)
            deduped.append(ev)
    return deduped


def _read_ics_bytes(source: str, timeout: float = 15.0) -> bytes:
    """Load ICS payload from either an HTTP(S) URL or a local `.ics` file path."""
    lower = source.lower()
    if lower.startswith(("http://", "https://")):
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.get(source)
            resp.raise_for_status()
            return resp.content
    raw_path = source[7:] if lower.startswith("file://") else source
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = (REPO_ROOT / path).resolve()
    return path.read_bytes()


def fetch_events(
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    *,
    calendar: str = "",
    query: str = "",
    timeout: float = 15.0,
) -> dict:
    """Fetch and parse ICS events for [start_date, end_date]. Never leaks secret URLs."""
    today = datetime.now(SYD).date()
    try:
        s_d = start_date if isinstance(start_date, date) else (date.fromisoformat(start_date) if start_date else today)
    except ValueError:
        s_d = today
    try:
        e_d = end_date if isinstance(end_date, date) else (date.fromisoformat(end_date) if end_date else s_d)
    except ValueError:
        e_d = s_d
    if e_d < s_d:
        e_d = s_d

    cal = (calendar or "").strip().lower()
    lanes = _discover_calendar_lanes()
    env_var = _calendar_keys_for(cal, lanes)[0] if _calendar_keys_for(cal, lanes) else ""
    source = resolve_ics_source(cal)
    if not source:
        return {
            "available": False,
            "configured": False,
            "calendar": cal,
            "start_date": s_d.isoformat(),
            "end_date": e_d.isoformat(),
            "reason": f"No ICS source configured for calendar lane {cal!r}. Set {env_var}=<path-to.ics or url>.",
            "events": [],
            "count": 0,
        }
    try:
        raw_bytes = _read_ics_bytes(source, timeout=timeout)
        events = events_in_window(raw_bytes, s_d, e_d)
    except Exception as exc:
        return {
            "available": False,
            "configured": True,
            "calendar": cal,
            "start_date": s_d.isoformat(),
            "end_date": e_d.isoformat(),
            "reason": f"Failed to read {cal} calendar ICS ({type(exc).__name__}).",
            "events": [],
            "count": 0,
        }
    kw = (query or "").strip().lower()
    dicts = [
        e.to_dict()
        for e in events
        if not kw or kw in f"{e.title} {e.location} {e.description}".lower()
    ]
    return {
        "available": True,
        "configured": True,
        "calendar": cal,
        "start_date": s_d.isoformat(),
        "end_date": e_d.isoformat(),
        "count": len(dicts),
        "events": dicts,
    }
