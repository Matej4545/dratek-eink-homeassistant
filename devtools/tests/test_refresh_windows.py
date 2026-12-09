"""Refresh windows: redraw more often at set times of day (e.g. 07:00-08:30 every 5 min)."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eink_sim.simulate import screen_render  # noqa: E402

UpdatePolicy = screen_render.UpdatePolicy
parse_refresh_windows = screen_render.parse_refresh_windows

MORNING = [{"from": "07:00", "to": "08:30", "seconds": 300}]


class Clock:
    """A monotonic clock and the wall clock that goes with it."""

    def __init__(self, wall: str) -> None:
        self.start = datetime.fromisoformat(wall)
        self.now = 1000.0

    def wall(self) -> datetime:
        return self.start + timedelta(seconds=self.now - 1000.0)


def run_day(wall: str, hours: float, policy_kwargs: dict) -> list[str]:
    """Drive a policy through `hours` of quiet (no entity changes); return the write times."""
    clock = Clock(wall)
    policy = UpdatePolicy(wall_clock=clock.wall, **policy_kwargs)
    policy.start(clock.now)
    writes = []
    end = clock.now + hours * 3600 + 1  # include a write due exactly at the end
    while clock.now < end:
        if policy.decide(clock.now) == "render":
            writes.append(clock.wall().strftime("%H:%M"))
            policy.done(clock.now, sent=True)
        wake = policy.next_wakeup()
        assert wake is not None
        clock.now = max(wake, clock.now + 1e-6)
    return writes


def test_every_five_minutes_in_the_window_and_ten_outside() -> None:
    writes = run_day("2026-12-10T06:40:00", 2.5, dict(
        min_gap=600, interval=600, windows=parse_refresh_windows(MORNING)))
    assert writes == [
        "06:40", "06:50",
        "07:00", "07:05", "07:10", "07:15", "07:20", "07:25", "07:30", "07:35", "07:40", "07:45",
        "07:50", "07:55", "08:00", "08:05", "08:10", "08:15", "08:20", "08:25",
        # after the window the normal 10-minute gap counts from the last write (08:25)
        "08:35", "08:45", "08:55", "09:05",
    ]


def test_the_window_opens_on_time_even_off_the_interval_grid() -> None:
    writes = run_day("2026-12-10T06:53:00", 0.3, dict(
        min_gap=600, interval=600, windows=parse_refresh_windows(MORNING)))
    assert writes[:3] == ["06:53", "07:00", "07:05"]


def test_without_windows_nothing_changes() -> None:
    writes = run_day("2026-12-10T07:00:00", 1, dict(min_gap=600, interval=600))
    assert writes == ["07:00", "07:10", "07:20", "07:30", "07:40", "07:50", "08:00"]


def test_a_window_can_run_past_midnight() -> None:
    windows = parse_refresh_windows([{"from": "23:30", "to": "00:30", "seconds": 900}])
    policy = UpdatePolicy(min_gap=600, interval=3600, windows=windows,
                          wall_clock=lambda: datetime(2026, 12, 10, 0, 10))
    assert policy.current_interval() == 900
    policy.wall_clock = lambda: datetime(2026, 12, 10, 0, 40)
    assert policy.current_interval() == 3600


@pytest.mark.parametrize("bad", [
    [{"from": "7", "to": "08:30", "seconds": 300}],
    [{"from": "07:00", "to": "08:30"}],
    [{"from": "07:00", "to": "08:30", "seconds": 10}],
    [{"from": "07:00", "to": "07:00", "seconds": 300}],
    ["07:00-08:30"],
])
def test_bad_windows_are_refused(bad) -> None:
    with pytest.raises(ValueError):
        parse_refresh_windows(bad)
