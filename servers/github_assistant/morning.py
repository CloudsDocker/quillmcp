"""The morning approval window (design 2026-10-29 §5).

When to notify the user about a PR he queued for a morning merge. Pure time
arithmetic: no database, no GitHub, and by construction nothing here can merge
anything (§0).

A fixed 09:00:00 reads as a cron; a varying non-round minute inside a window
reads as a person, so the slot is jittered.
"""

import os
import random
from datetime import datetime, time, timedelta

WINDOW_START = os.environ.get("PR_PIPELINE_MERGE_WINDOW_START", "08:40")
WINDOW_END = os.environ.get("PR_PIPELINE_MERGE_WINDOW_END", "09:15")

SATURDAY = 5


def parse_window(hhmm: str) -> time:
    hours, minutes = hhmm.split(":")
    return time(int(hours), int(minutes))


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def next_morning_slot(
    now: datetime,
    start: str | None = None,
    end: str | None = None,
    rng: random.Random | None = None,
) -> datetime:
    """The next business-day moment inside the morning window, jittered.

    Today's window if today is a weekday and the window has not started yet;
    otherwise the next day, rolling Saturday and Sunday forward to Monday.

    `now` must be timezone-aware; the slot carries the same offset. Across a DST
    boundary that can be an hour out, which is immaterial for a reminder.
    """
    opens = parse_window(start or WINDOW_START)
    closes = parse_window(end or WINDOW_END)
    span = _minutes(closes) - _minutes(opens)
    if span < 0:
        raise ValueError(f"morning window ends before it starts: {opens}-{closes}")

    day = now.date()
    if now.weekday() >= SATURDAY or now.time() >= opens:
        day += timedelta(days=1)
    while day.weekday() >= SATURDAY:
        day += timedelta(days=1)

    jitter = (rng or random).randint(0, span)
    return datetime.combine(day, opens, tzinfo=now.tzinfo) + timedelta(minutes=jitter)
