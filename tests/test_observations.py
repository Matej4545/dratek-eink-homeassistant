"""Measured Brno weather: Hvězdárna Brno's text line and ČHMÚ 10-minute rain."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_PATH = Path(__file__).parents[1] / "custom_components" / "dratek_eink" / "observations.py"
_SPEC = importlib.util.spec_from_file_location("dratek_observations_test", _PATH)
assert _SPEC and _SPEC.loader
obs = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = obs
_SPEC.loader.exec_module(obs)

CET = timezone(timedelta(hours=1))
NOW = datetime(2026, 12, 9, 19, 25, tzinfo=CET)


def chmi(rows):
    return {"data": {"data": {"header": "STATION,ELEMENT,DT,VAL,FLAG,QUALITY", "values": rows}}}


def rain_row(utc, mm, element="SRA10M"):
    return ["0-203-0-11721", element, utc, mm, "", 5.0]


class ObservationTest(unittest.TestCase):
    def test_observatory_line_is_parsed_in_local_time(self) -> None:
        reading = obs.parse_hvezdarna("20261209191730 2026-12-09 19:16:56 1.9 92 0.0 -1.2 1013.9\n", CET)
        self.assertEqual(reading["time"], datetime(2026, 12, 9, 19, 16, 56, tzinfo=CET))
        self.assertEqual((reading["temperature"], reading["humidity"], reading["wind_speed"],
                          reading["wind_chill"], reading["pressure"]), (1.9, 92.0, 0.0, -1.2, 1013.9))

    def test_garbage_from_the_observatory_is_refused(self) -> None:
        for text in ("", "<html>maintenance</html>", "20261209191730 2026-12-09 19:16:56 1.9 92"):
            with self.assertRaises(ValueError):
                obs.parse_hvezdarna(text, CET)

    def test_rain_keeps_only_10_minute_totals_in_order(self) -> None:
        points = obs.parse_chmi_rain(chmi([
            rain_row("2026-12-09T17:50:00Z", 0.2),
            rain_row("2026-12-09T17:40:00Z", 0.0),
            rain_row("2026-12-09T17:50:00Z", 4.0, element="T"),
            rain_row("2026-12-09T17:30:00Z", None),
        ]))
        self.assertEqual([(p[0].strftime("%H:%M"), p[1]) for p in points], [("17:40", 0.0), ("17:50", 0.2)])

    def test_the_last_hour_of_rain_is_summed(self) -> None:
        start = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)
        points = [(start + timedelta(minutes=10 * i), mm) for i, mm in enumerate([5.0, 0, 0.1, 0.2, 0, 0, 0.3, 0])]
        summary = obs.summarize_rain(points, NOW)
        self.assertEqual(summary["last_hour"], 0.6)  # 17:30 .. 18:10, the 17:00 shower is older
        self.assertEqual(summary["last_10min"], 0.0)
        self.assertTrue(summary["raining"])  # 0.3 mm at 18:00, within the last 30 minutes

    def test_dry_and_stale_rain(self) -> None:
        start = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)
        dry = [(start + timedelta(minutes=10 * i), 0.0) for i in range(6)]
        self.assertFalse(obs.summarize_rain(dry, NOW)["raining"])
        old = [(start - timedelta(hours=3), 1.0)]
        self.assertIsNone(obs.summarize_rain(old, NOW))
        self.assertIsNone(obs.summarize_rain([], NOW))

    def test_a_stale_observatory_reading_is_dropped(self) -> None:
        reading = obs.parse_hvezdarna("20261209191730 2026-12-09 19:16:56 1.9 92 3.0 -1.2 1013.9", CET)
        fresh = obs.build_observation(reading, None, NOW, "0-203-0-11721")
        stale = obs.build_observation(reading, None, NOW + timedelta(hours=1), "0-203-0-11721")
        self.assertEqual((fresh["temperature"], fresh["wind_speed"], fresh["time"]), (1.9, 3.0, "19:16"))
        self.assertNotIn("temperature", stale)
        self.assertEqual(stale["rain_station"], "Žabovřesky")


if __name__ == "__main__":
    unittest.main()
