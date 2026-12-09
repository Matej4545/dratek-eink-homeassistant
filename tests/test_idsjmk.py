"""KORDIS JMK (Brno) departures: timetable filtering, live delays, closures.

Runs on a tiny hand-written GTFS in the shape KORDIS publishes (api.txt maps
line/connection to trip_id; stop ids are U<number>Z<platform> under a
U<number>N<export counter> parent), so nothing here touches the network.
"""

from __future__ import annotations

import importlib.util
import io
import sys
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

_PATH = Path(__file__).parents[1] / "custom_components" / "dratek_eink" / "idsjmk.py"
_SPEC = importlib.util.spec_from_file_location("dratek_idsjmk_test", _PATH)
assert _SPEC and _SPEC.loader
idsjmk = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = idsjmk  # dataclasses look their module up here
_SPEC.loader.exec_module(idsjmk)

TZ = timezone(timedelta(hours=1))  # Brno in winter; the module only needs an aware clock

STOPS = """stop_id,stop_name,stop_lat,stop_lon,zone_id,location_type,parent_station,wheelchair_boarding,platform_code
U1166N2857,Hrnčířská,49.2,16.6,100,1,,1,
U1166Z1,Hrnčířská,49.2,16.6,100,0,U1166N2857,1,
U1166Z2,Hrnčířská,49.2,16.6,100,0,U1166N2857,1,
U1006Z2,Antonínská,49.2,16.6,100,0,U1006N1,1,
U1397Z2,Moravské náměstí,49.1,16.6,100,0,U1397N2854,1,
U1102Z1,Ečerova,49.1,16.5,100,0,U1102N1,1,
U1553Z1,Řečkovice,49.3,16.6,100,0,U1553N1,1,
U2000Z1,"Kuřim, Moravské náměstí",49.3,16.5,100,0,U2000N1,1,
"""
ROUTES = """route_id,agency_id,route_short_name,route_long_name,route_type,route_color,route_text_color
L1D99,99,1,Řečkovice - Ečerova,0,,
L6D99,99,6,Královo Pole - Starý Lískovec,0,,
"""
# 101: 1 towards town (Hrnčířská -> Moravské náměstí). 102: 1 the other way.
# 103: 6 towards town, weekend service only. 104: 1 towards town at 24:05 (past midnight).
# 105: 1 that only sets down at Hrnčířská (no boarding).
TRIPS = """route_id,service_id,trip_id,trip_headsign,wheelchair_accessible,block_id,direction_id,bikes_allowed,exceptional
L1D99,WD,101,Ečerova,1,,0,0,0
L1D99,WD,102,Řečkovice,1,,1,0,0
L6D99,WE,103,Starý Lískovec,1,,0,0,0
L1D99,WD,104,Ečerova,1,,0,0,0
L1D99,WD,105,Ečerova,1,,0,0,0
"""
STOP_TIMES = """trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type,bikes_allowed
101,7:58:00,7:58:00,U1553Z1,1,0,0,2
101,8:10:00,8:10:00,U1166Z2,2,0,0,2
101,8:12:00,8:12:00,U1006Z2,3,0,0,2
101,8:14:00,8:14:00,U1397Z2,4,0,0,2
101,8:30:00,8:30:00,U1102Z1,5,0,0,2
102,8:00:00,8:00:00,U1397Z2,1,0,0,2
102,8:05:00,8:05:00,U1166Z1,2,0,0,2
102,8:20:00,8:20:00,U1553Z1,3,0,0,2
103,8:20:00,8:20:00,U1166Z2,1,0,0,2
103,8:24:00,8:24:00,U1397Z2,2,0,0,2
104,24:05:00,24:05:00,U1166Z2,1,0,0,2
104,24:09:00,24:09:00,U1397Z2,2,0,0,2
105,8:40:00,8:40:00,U1166Z2,1,1,0,2
105,8:44:00,8:44:00,U1397Z2,2,0,0,2
"""
CALENDAR = """service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date
WD,1,1,1,1,1,0,0,20261201,20270430
WE,0,0,0,0,0,1,1,20261201,20270430
"""
CALENDAR_DATES = """service_id,date,exception_type
WD,20261224,2
"""
API = """Linka/CVlaku = trip_id: 1/1001 = 101
Linka/CVlaku = trip_id: 1/1002 = 102
Linka/CVlaku = trip_id: 6/1003 = 103
Linka/CVlaku = trip_id: 1/1004 = 104
Linka/CVlaku = trip_id: 1/1005 = 105
"""


def gtfs() -> io.BytesIO:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, body in (("stops.txt", STOPS), ("routes.txt", ROUTES), ("trips.txt", TRIPS),
                           ("stop_times.txt", STOP_TIMES), ("calendar.txt", CALENDAR),
                           ("calendar_dates.txt", CALENDAR_DATES), ("api.txt", API)):
            archive.writestr(name, body.encode("utf-8"))
    buffer.seek(0)
    return buffer


def vehicle(line, connection, delay, last_stop, inactive="false", updated=1):
    return {"attributes": {"LineName": line, "RouteID": connection, "Delay": delay, "LastStopID": last_stop,
                           "IsInactive": inactive, "TimeUpdated": updated}}


WEDNESDAY = datetime(2026, 12, 9, 8, 0, tzinfo=TZ)


class IdsJmkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.index = idsjmk.build_index(gtfs(), "Hrnčířská", "Moravské náměstí")

    def test_only_trips_that_reach_the_target_later_are_kept(self) -> None:
        self.assertEqual([t.trip_id for t in self.index.trips], ["101", "103", "104"])
        self.assertEqual(self.index.lines, ["1", "6"])
        self.assertEqual(self.index.home_numbers, {"1166"})

    def test_stops_by_name_without_diacritics_or_by_number(self) -> None:
        by_number = idsjmk.build_index(gtfs(), "1166", "U1397")
        plain = idsjmk.build_index(gtfs(), "hrncirska", "moravske namesti")
        self.assertEqual(by_number.home_name, "Hrnčířská")
        self.assertEqual(plain.via_name, "Moravské náměstí")  # exact name beats "Kuřim, Moravské náměstí"
        self.assertEqual([t.trip_id for t in plain.trips], ["101", "103", "104"])

    def test_unknown_and_ambiguous_stops_say_so(self) -> None:
        with self.assertRaisesRegex(idsjmk.IdsJmkError, "není"):
            idsjmk.build_index(gtfs(), "Nikde", "Moravské náměstí")
        with self.assertRaisesRegex(idsjmk.IdsJmkError, "více zastávkám"):
            idsjmk.build_index(gtfs(), "Hrnčířská", "náměstí")

    def test_timetable_only_board_respects_the_service_calendar(self) -> None:
        board = idsjmk.build_board(self.index, WEDNESDAY, {}, 6)
        rows = board["departures"]
        self.assertEqual([(r["line"], r["departure"]) for r in rows], [("1", "08:10")])  # 00:05 is past the look-ahead
        self.assertEqual(rows[0]["minutes"], 10)
        self.assertFalse(rows[0]["realtime"])
        self.assertIsNone(rows[0]["delay"])
        saturday = idsjmk.build_board(self.index, datetime(2026, 12, 12, 8, 0, tzinfo=TZ), {}, 6)
        self.assertEqual([r["line"] for r in saturday["departures"]], ["6"])
        christmas_eve = idsjmk.build_board(self.index, datetime(2026, 12, 24, 8, 0, tzinfo=TZ), {}, 6)
        self.assertEqual(christmas_eve["departures"], [])

    def test_a_trip_past_midnight_belongs_to_the_previous_service_day(self) -> None:
        thursday_night = datetime(2026, 12, 10, 0, 1, tzinfo=TZ)  # 24:05 of Wednesday's service
        rows = idsjmk.build_board(self.index, thursday_night, {}, 6)["departures"]
        self.assertEqual([(r["departure"], r["minutes"]) for r in rows], [("00:05", 4)])

    def test_live_delay_moves_the_departure(self) -> None:
        vehicles = idsjmk.normalize_vehicles([vehicle("1", 1001, 3.0, "1553")])
        row = idsjmk.build_board(self.index, WEDNESDAY, vehicles, 6)["departures"][0]
        self.assertEqual((row["departure"], row["scheduled"], row["delay"], row["minutes"]), ("08:13", "08:10", 3, 13))
        self.assertTrue(row["realtime"])

    def test_a_late_tram_is_still_shown_after_its_scheduled_time(self) -> None:
        vehicles = idsjmk.normalize_vehicles([vehicle("1", 1001, 4.0, "1553")])
        rows = idsjmk.build_board(self.index, WEDNESDAY.replace(minute=12), vehicles, 6)["departures"]
        self.assertEqual((rows[0]["departure"], rows[0]["minutes"]), ("08:14", 2))

    def test_a_tram_past_the_stop_is_gone_whatever_the_clock_says(self) -> None:
        vehicles = idsjmk.normalize_vehicles([vehicle("1", 1001, -2.0, "1006")])  # early, already at Antonínská
        rows = idsjmk.build_board(self.index, WEDNESDAY.replace(minute=7), vehicles, 6)["departures"]
        self.assertNotIn("08:10", [r["scheduled"] for r in rows])

    def test_a_tram_waiting_at_its_first_stop_is_not_live_yet(self) -> None:
        early = WEDNESDAY.replace(hour=7, minute=55)  # trip 101 leaves Řečkovice (1553) at 7:58
        waiting = idsjmk.normalize_vehicles([vehicle("1", 1001, 0.0, "1553")])
        row = idsjmk.build_board(self.index, early, waiting, 6)["departures"][0]
        self.assertFalse(row["realtime"])
        self.assertIsNone(row["delay"])
        late_start = idsjmk.build_board(self.index, early.replace(minute=59), waiting, 6)["departures"][0]
        self.assertTrue(late_start["realtime"])  # past its start time, still there: that is live news

    def test_a_trip_missing_from_api_txt_still_departs(self) -> None:
        global API
        saved = API
        API = API.replace("Linka/CVlaku = trip_id: 1/1001 = 101\n", "")
        try:
            index = idsjmk.build_index(gtfs(), "Hrnčířská", "Moravské náměstí")
        finally:
            API = saved
        self.assertIn("101", [t.trip_id for t in index.trips])
        vehicles = idsjmk.normalize_vehicles([vehicle("1", 1001, 3.0, "1553")])
        row = idsjmk.build_board(index, WEDNESDAY, vehicles, 6)["departures"][0]
        self.assertEqual((row["line"], row["departure"], row["realtime"]), ("1", "08:10", False))

    def test_inactive_vehicles_and_stale_reports_are_ignored(self) -> None:
        vehicles = idsjmk.normalize_vehicles([
            vehicle("1", 1001, 9.0, "1553", inactive="true"),
            vehicle("6", 1003, 5.0, "1553", updated=2),
            vehicle("6", 1003, 1.0, "1553", updated=1),
        ])
        self.assertNotIn(("1", "1001"), vehicles)
        self.assertEqual(vehicles[("6", "1003")]["delay"], 5.0)

    def test_closures_match_whole_line_numbers_and_validity(self) -> None:
        payload = {"features": [
            {"attributes": {"title": "Česká", "affectedlines": "1, 9", "validfrom": "01.12.2026 00:00",
                            "validto": "31.12.2026 23:59", "type_": "V", "publictext": ""}},
            {"attributes": {"title": "Bílovice", "affectedlines": "211, x1", "validfrom": "01.12.2026 00:00",
                            "validto": "31.12.2026 23:59", "type_": "V", "publictext": ""}},
            {"attributes": {"title": "Expired", "affectedlines": "1", "validfrom": "01.11.2026 00:00",
                            "validto": "30.11.2026 23:59", "type_": "V", "publictext": ""}},
        ]}
        alerts = idsjmk.normalize_disruptions(payload, ["1", "6"], WEDNESDAY)
        self.assertEqual([(a["title"], a["lines"], a["type"]) for a in alerts], [("Česká", ["1"], "Výluka")])

    def test_stop_numbers_are_the_stable_part_of_the_id(self) -> None:
        self.assertEqual(idsjmk.stop_number("U1166Z2"), "1166")
        self.assertEqual(idsjmk.stop_number("U1166N2857"), "1166")
        self.assertIsNone(idsjmk.stop_number("cz-PID_U1"))


if __name__ == "__main__":
    unittest.main()
