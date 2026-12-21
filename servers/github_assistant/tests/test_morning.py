"""Slot math for the morning approval window (design 2026-10-29 §5). Pure: no DB,
no GitHub. 2026-10-29 is a Thursday, so Oct 30 is Friday and Nov 2 is Monday."""

from datetime import datetime, timedelta, timezone

import pytest

import morning

SYD = timezone(timedelta(hours=11))


class FixedRng:
    """A fixed jitter, so the slot is assertable. 08:40 + 12 = 08:52."""

    def __init__(self, value: int):
        self.value = value

    def randint(self, low: int, high: int) -> int:
        assert low <= self.value <= high, f"{self.value} outside {low}..{high}"
        return self.value


def slot(now: datetime, jitter: int = 12) -> datetime:
    return morning.next_morning_slot(now, "08:40", "09:15", FixedRng(jitter))


def test_before_the_window_on_a_weekday_is_today():
    assert slot(datetime(2026, 10, 29, 7, 0, tzinfo=SYD)) == datetime(2026, 10, 29, 8, 52, tzinfo=SYD)


def test_late_at_night_rolls_to_the_next_morning():
    """The motivating case: ready at 9pm Thursday, nudged 8:52 Friday."""
    assert slot(datetime(2026, 10, 29, 21, 0, tzinfo=SYD)) == datetime(2026, 10, 30, 8, 52, tzinfo=SYD)


def test_inside_the_window_rolls_to_the_next_morning():
    assert slot(datetime(2026, 10, 29, 8, 45, tzinfo=SYD)).date() == datetime(2026, 10, 30, tzinfo=SYD).date()


def test_friday_night_rolls_to_monday():
    assert slot(datetime(2026, 10, 30, 21, 0, tzinfo=SYD)) == datetime(2026, 11, 2, 8, 52, tzinfo=SYD)


@pytest.mark.parametrize("day", [31, 1])
def test_the_weekend_rolls_to_monday(day):
    month = 10 if day == 31 else 11
    got = slot(datetime(2026, month, day, 7, 0, tzinfo=SYD))
    assert got == datetime(2026, 11, 2, 8, 52, tzinfo=SYD)


def test_jitter_always_lands_inside_the_window():
    now = datetime(2026, 10, 29, 21, 0, tzinfo=SYD)
    for _ in range(200):
        got = morning.next_morning_slot(now, "08:40", "09:15")
        assert datetime(2026, 10, 30, 8, 40, tzinfo=SYD) <= got <= datetime(2026, 10, 30, 9, 15, tzinfo=SYD)


def test_the_slot_keeps_the_callers_offset():
    assert slot(datetime(2026, 10, 29, 21, 0, tzinfo=SYD)).tzinfo == SYD


def test_a_backwards_window_is_refused():
    with pytest.raises(ValueError, match="ends before it starts"):
        morning.next_morning_slot(datetime(2026, 10, 29, 7, 0, tzinfo=SYD), "09:15", "08:40")
