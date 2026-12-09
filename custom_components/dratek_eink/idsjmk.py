"""Brno / South Moravia departures straight from KORDIS JMK, with live delays.

KORDIS JMK coordinates IDS JMK and publishes DPMB's (Brno city transport) data
as open data (CC BY 4.0, data.brno.cz):

* the timetable as GTFS (``GTFS_URL``), refreshed when KORDIS publishes a new one;
* every vehicle's live position and delay, as an ArcGIS stream (``STREAM_URL``);
* planned closures and diversions (``DISRUPTIONS_URL``).

A board is asked for as *from* stop + *to* stop ("Hrnčířská" -> "Moravské
náměstí"): it lists the trips that call at the first stop and then, later on
the same trip, at the second one. That picks the direction and every line that
gets you there - no end stops to list, and a short-turn or diverted tram is
shown exactly when it still serves your stop.

Live delays: the stream reports each running vehicle's line, connection number
(``RouteID``), delay in minutes and last stop. KORDIS's GTFS maps line +
connection to its trip in ``api.txt``. A trip is only live once its vehicle has
started, so the first one or two departures usually carry a delay and the later
ones show the timetable.

Stop ids are never stored: the GTFS parent ids (``U1166N2857``) and trip ids
change with every timetable export. Stops are given by name or by the stable
stop number (``1166`` / ``U1166``).

Network failures degrade, they do not blank the board: no stream means
timetable only, a failed timetable download keeps the last downloaded one.
"""

from __future__ import annotations

import asyncio
import csv
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
import io
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, BinaryIO
import unicodedata
import zipfile

_LOGGER = logging.getLogger(__name__)

GTFS_URL = "https://kordis-jmk.cz/gtfs/gtfs.zip"
STREAM_URL = "wss://gis.brno.cz/geoevent/ws/services/Kordis_stream/StreamServer/subscribe"
DISRUPTIONS_URL = (
    "https://gis.brno.cz/ags1/rest/services/Hosted/"
    "IDS_JMK_v%C3%BDluky_a_odklony_zdroj_GeoJSON/FeatureServer/0/query"
)
ATTRIBUTION = "KORDIS JMK / DPMB, data.brno.cz (CC BY 4.0)"
TIMEZONE = "Europe/Prague"

GTFS_CHECK_SECONDS = 6 * 3600  # how often to ask KORDIS whether there is a newer timetable
REALTIME_TTL = 30
DISRUPTIONS_TTL = 15 * 60
# The stream re-sends every vehicle about every 10 s; listening a little longer
# than that sees each running vehicle at least once.
STREAM_LISTEN_SECONDS = 11
REQUEST_TIMEOUT = 30
LOOKAHEAD = timedelta(hours=3)
# A trip is matched to its vehicle only near its scheduled time; this also
# keeps yesterday's instance of a trip from borrowing today's vehicle.
REALTIME_WINDOW = timedelta(hours=4)

_ROUTE_KINDS = {0: "tram", 1: "metro", 2: "train", 3: "bus", 4: "ferry", 7: "funicular", 11: "trolleybus"}
_DISRUPTION_TYPES = {"V": "Výluka", "P": "Přeložení zastávky", "Z": "Změna", "D": "Doprava"}


class IdsJmkError(RuntimeError):
    """A user-facing failure (Czech, short enough for a panel)."""


# ------------------------------------------------------------------ helpers


def fold(text: Any) -> str:
    """Case- and diacritics-insensitive form for matching stop names."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(plain.casefold().split())


_STOP_ID = re.compile(r"^U(\d+)[ZN]")
_STOP_NUMBER_QUERY = re.compile(r"^U?(\d+)$", re.IGNORECASE)


def stop_number(stop_id: str) -> str | None:
    """'U1166Z2' / 'U1166N2857' -> '1166', the number the live stream uses."""
    match = _STOP_ID.match(str(stop_id or ""))
    return match.group(1) if match else None


def _seconds(value: str) -> int | None:
    """GTFS time ('25:10:00' is past midnight on the service day) in seconds."""
    try:
        h, m, s = (int(part) for part in value.split(":"))
    except (AttributeError, ValueError):
        return None
    return h * 3600 + m * 60 + s


def _rows(archive: zipfile.ZipFile, name: str):
    with archive.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, "utf-8-sig", newline=""))


# -------------------------------------------------------------- timetable


@dataclass(frozen=True)
class Trip:
    trip_id: str
    line: str
    connection: str  # line + connection = the vehicle's LineName + RouteID in the stream
    headsign: str
    kind: str
    service_id: str
    departure: int  # seconds after the service day's midnight, at the home stop
    platform: str
    after_home: frozenset[str]  # stop numbers the trip calls at after the home stop
    origin: str = ""  # first stop's number: a vehicle waiting there has not started yet
    origin_departure: int = 0  # seconds after the service day's midnight


@dataclass
class Calendar:
    weekly: dict[str, tuple[tuple[bool, ...], str, str]] = field(default_factory=dict)
    added: dict[str, set[str]] = field(default_factory=dict)  # service_id -> {YYYYMMDD}
    removed: dict[str, set[str]] = field(default_factory=dict)

    def runs(self, service_id: str, day: date) -> bool:
        key = day.strftime("%Y%m%d")
        if key in self.removed.get(service_id, ()):
            return False
        if key in self.added.get(service_id, ()):
            return True
        weekly = self.weekly.get(service_id)
        return bool(weekly and weekly[1] <= key <= weekly[2] and weekly[0][day.weekday()])


@dataclass
class PairIndex:
    home_name: str
    via_name: str
    home_numbers: frozenset[str]
    via_numbers: frozenset[str]
    trips: list[Trip]
    calendar: Calendar

    @property
    def lines(self) -> list[str]:
        return sorted({trip.line for trip in self.trips}, key=lambda line: (len(line), line))


def _resolve_stop(names: dict[str, set[str]], display: dict[str, str], query: str) -> tuple[str, frozenset[str]]:
    """A stop name (diacritics optional) or stop number -> (name, {stop numbers})."""
    query = " ".join(str(query or "").split())
    if not query:
        raise IdsJmkError("Zastávka není nastavená.")
    by_number = _STOP_NUMBER_QUERY.match(query)
    if by_number:
        number = str(int(by_number.group(1)))
        for name, numbers in names.items():
            if number in numbers:
                return display[name], frozenset({number})
        raise IdsJmkError(f"Zastávka č. {number} v jízdním řádu není.")
    wanted = fold(query)
    if wanted in names:
        return display[wanted], frozenset(names[wanted])
    partial = sorted(name for name in names if wanted in name)
    if len(partial) == 1:
        return display[partial[0]], frozenset(names[partial[0]])
    if partial:
        sample = ", ".join(display[name] for name in partial[:4])
        raise IdsJmkError(f"„{query}“ odpovídá více zastávkám: {sample}…")
    raise IdsJmkError(f"Zastávka „{query}“ v jízdním řádu není.")


def build_index(source: str | Path | BinaryIO, home: str, via: str) -> PairIndex:
    """Read a KORDIS GTFS zip and keep only the trips from `home` to `via`.

    One streaming pass over stop_times (about a million rows): KORDIS writes it
    grouped by trip and in stop order, so only one trip is held at a time.
    """
    with zipfile.ZipFile(source) as archive:
        names: dict[str, set[str]] = {}
        display: dict[str, str] = {}
        platforms: dict[str, str] = {}
        for row in _rows(archive, "stops.txt"):
            number = stop_number(row.get("stop_id", ""))
            if not number:
                continue
            key = fold(row.get("stop_name"))
            names.setdefault(key, set()).add(number)
            display.setdefault(key, str(row.get("stop_name") or "").strip())
            platforms[row["stop_id"]] = str(row.get("platform_code") or "").strip()
        home_name, home_numbers = _resolve_stop(names, display, home)
        via_name, via_numbers = _resolve_stop(names, display, via)
        if home_numbers & via_numbers:
            raise IdsJmkError("Výchozí a cílová zastávka jsou stejné.")

        routes = {
            row["route_id"]: (str(row.get("route_short_name") or "").strip(), int(row.get("route_type") or 3))
            for row in _rows(archive, "routes.txt")
        }
        trips_meta = {
            row["trip_id"]: (row["route_id"], row["service_id"], str(row.get("trip_headsign") or "").strip())
            for row in _rows(archive, "trips.txt")
        }
        connections: dict[str, tuple[str, str]] = {}
        with archive.open("api.txt") as raw:
            for line in io.TextIOWrapper(raw, "utf-8-sig"):
                # "Linka/CVlaku = trip_id: 1/1004 = 39587"
                try:
                    pair, trip_id = line.strip().split("trip_id:", 1)[1].split("=")
                    line_name, connection = pair.strip().split("/")
                except ValueError:
                    continue
                connections[trip_id.strip()] = (line_name.strip(), connection.strip())

        calendar = Calendar()
        for row in _rows(archive, "calendar.txt"):
            days = tuple(row.get(day) == "1" for day in
                         ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))
            calendar.weekly[row["service_id"]] = (days, row["start_date"], row["end_date"])
        for row in _rows(archive, "calendar_dates.txt"):
            bucket = calendar.added if row.get("exception_type") == "1" else calendar.removed
            bucket.setdefault(row["service_id"], set()).add(row["date"])

        found: list[Trip] = []

        def consider(trip_id: str, calls: list[tuple[str, str, int | None, bool, bool]]) -> None:
            # calls: (stop_id, number, departure s, can board, can alight), in stop order
            for i, (stop_id, number, departure, boards, _alights) in enumerate(calls):
                if number not in home_numbers or not boards or departure is None:
                    continue
                later = calls[i + 1:]
                if not any(n in via_numbers and alights for _s, n, _d, _b, alights in later):
                    continue
                meta = trips_meta.get(trip_id)
                if not meta:
                    return
                route_name, kind = routes.get(meta[0], ("", 3))
                # No api.txt entry costs only the live delay, never the departure.
                linked = connections.get(trip_id) or (route_name, "")
                found.append(Trip(
                    trip_id=trip_id,
                    line=linked[0] or route_name,
                    connection=linked[1],
                    headsign=meta[2],
                    kind=_ROUTE_KINDS.get(kind, "other"),
                    service_id=meta[1],
                    departure=departure,
                    platform=platforms.get(stop_id, ""),
                    after_home=frozenset(n for _s, n, _d, _b, _a in later),
                    origin=calls[0][1],
                    origin_departure=calls[0][2] if calls[0][2] is not None else departure,
                ))
                return

        current, calls, touches = None, [], False
        with archive.open("stop_times.txt") as raw:
            reader = csv.reader(io.TextIOWrapper(raw, "utf-8-sig", newline=""))
            header = next(reader)
            col = {name: header.index(name) for name in
                   ("trip_id", "departure_time", "stop_id", "pickup_type", "drop_off_type")}
            for row in reader:
                trip_id = row[col["trip_id"]]
                if trip_id != current:
                    if touches:
                        consider(current, calls)
                    current, calls, touches = trip_id, [], False
                stop_id = row[col["stop_id"]]
                number = stop_number(stop_id) or ""
                touches = touches or number in home_numbers
                calls.append((stop_id, number, _seconds(row[col["departure_time"]]),
                              row[col["pickup_type"]] != "1", row[col["drop_off_type"]] != "1"))
            if touches:
                consider(current, calls)

    found.sort(key=lambda trip: trip.departure)
    return PairIndex(home_name, via_name, home_numbers, via_numbers, found, calendar)


# ---------------------------------------------------------------- the board


def prague_now() -> datetime:
    """Timetable times are Brno wall-clock times, whatever zone the host runs in."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(TIMEZONE))
    except Exception:  # no tzdata (Windows dev box): the host's own zone
        return datetime.now().astimezone()



def normalize_vehicles(messages: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Stream features -> {(line, connection): {delay, last_stop}}, newest report wins."""
    vehicles: dict[tuple[str, str], dict[str, Any]] = {}
    for message in messages:
        attrs = message.get("attributes") if isinstance(message, dict) else None
        if not isinstance(attrs, dict) or str(attrs.get("IsInactive")).lower() == "true":
            continue
        key = (str(attrs.get("LineName") or "").strip(), str(attrs.get("RouteID") or "").strip())
        if not all(key):
            continue
        updated = attrs.get("TimeUpdated") or 0
        if key in vehicles and vehicles[key]["updated"] > updated:
            continue
        try:
            delay = float(attrs.get("Delay"))
        except (TypeError, ValueError):
            delay = None
        vehicles[key] = {"delay": delay, "last_stop": str(attrs.get("LastStopID") or ""), "updated": updated}
    return vehicles


def _parse_local(value: Any, tz) -> datetime | None:
    for fmt in ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(value).strip(), fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    return None


def normalize_disruptions(payload: Any, lines: list[str], now: datetime) -> list[dict[str, Any]]:
    """Closures/diversions in force now that name one of `lines` (exact token: '1' is not '211')."""
    wanted = {fold(line) for line in lines}
    result = []
    for feature in (payload or {}).get("features", []) if isinstance(payload, dict) else []:
        attrs = feature.get("attributes") if isinstance(feature, dict) else None
        if not isinstance(attrs, dict):
            continue
        affected = [part.strip() for part in str(attrs.get("affectedlines") or "").split(",") if part.strip()]
        hit = [line for line in affected if fold(line) in wanted]
        if not hit:
            continue
        start = _parse_local(attrs.get("validfrom"), now.tzinfo)
        end = _parse_local(attrs.get("validto"), now.tzinfo)
        if (start and start > now) or (end and end < now):
            continue
        result.append({
            "title": str(attrs.get("title") or "").strip(),
            "lines": hit,
            "type": _DISRUPTION_TYPES.get(str(attrs.get("type_") or ""), "Omezení"),
            "text": str(attrs.get("publictext") or "").strip(),
        })
    return result


def build_board(index: PairIndex, now: datetime, vehicles: dict[tuple[str, str], dict[str, Any]] | None,
                limit: int = 6) -> dict[str, Any]:
    """Upcoming departures from home towards via, live delay applied where known.

    `now` must be timezone-aware (Europe/Prague). Departures that already left -
    by the clock, or because their vehicle has passed the stop - are dropped.
    """
    tz = now.tzinfo
    vehicles = vehicles or {}
    rows = []
    for offset in (-1, 0, 1):  # yesterday's service day runs past midnight
        day = now.date() + timedelta(days=offset)
        midnight = datetime.combine(day, dtime(0), tz)
        for trip in index.trips:
            scheduled = midnight + timedelta(seconds=trip.departure)
            if scheduled > now + LOOKAHEAD or scheduled < now - REALTIME_WINDOW:
                continue
            if not index.calendar.runs(trip.service_id, day):
                continue
            vehicle = vehicles.get((trip.line, trip.connection)) if trip.connection else None
            if vehicle and abs(scheduled - now) > REALTIME_WINDOW:
                vehicle = None
            if (vehicle and vehicle["last_stop"] == trip.origin
                    and now < midnight + timedelta(seconds=trip.origin_departure)):
                vehicle = None  # still waiting at its first stop: its "0 min" is not live yet
            if vehicle and vehicle["last_stop"] in trip.after_home and vehicle["last_stop"] not in index.home_numbers:
                continue  # already past our stop
            delay = vehicle["delay"] if vehicle else None
            expected = scheduled + timedelta(minutes=delay or 0)
            minutes = int((expected - now).total_seconds() // 60)
            if minutes < 0:
                continue
            rows.append((expected, {
                "line": trip.line,
                "destination": trip.headsign,
                "departure": expected.strftime("%H:%M"),
                "scheduled": scheduled.strftime("%H:%M"),
                "minutes": minutes,
                "time": "teď" if minutes == 0 else f"za {minutes} min",
                "delay": None if delay is None else int(round(delay)),
                "realtime": vehicle is not None,
                "kind": trip.kind,
                "platform": trip.platform,
            }))
    rows.sort(key=lambda row: row[0])
    return {
        "stop_name": index.home_name,
        "via_name": index.via_name,
        "lines": index.lines,
        "departures": [row for _when, row in rows[:max(1, min(12, int(limit)))]],
        "attribution": ATTRIBUTION,
    }


# ------------------------------------------------------------ network layer


class Client:
    """Downloads, caches and combines the three feeds. No Home Assistant imports.

    `session` is an aiohttp ClientSession; `cache_dir` holds the timetable zip;
    `run_blocking(fn, *args)` runs CPU/file work off the event loop.
    """

    def __init__(self, session: Any, cache_dir: Path, run_blocking) -> None:
        self.session = session
        self.cache_dir = Path(cache_dir)
        self.run_blocking = run_blocking
        self._gtfs_lock = asyncio.Lock()
        self._gtfs_checked = 0.0
        self._indexes: dict[tuple[str, str, float], PairIndex] = {}
        self._realtime: dict[tuple[str, ...], tuple[float, dict]] = {}
        self._disruptions: tuple[float, Any] | None = None

    @property
    def gtfs_path(self) -> Path:
        return self.cache_dir / "idsjmk-gtfs.zip"

    async def _ensure_gtfs(self) -> Path:
        async with self._gtfs_lock:
            path = self.gtfs_path
            have = path.exists()
            if have and time.monotonic() - self._gtfs_checked < GTFS_CHECK_SECONDS:
                return path
            headers = {}
            if have:
                stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                headers["If-Modified-Since"] = stamp.strftime("%a, %d %b %Y %H:%M:%S GMT")
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT * 4):
                    async with self.session.get(GTFS_URL, headers=headers) as response:
                        if response.status == 304:
                            pass
                        elif response.status != 200:
                            raise IdsJmkError(f"Jízdní řád KORDIS: chyba {response.status}.")
                        else:
                            body = await response.read()
                            await self.run_blocking(self._store_gtfs, body)
                self._gtfs_checked = time.monotonic()
            except Exception as err:  # keep using the copy we have
                if not have:
                    raise IdsJmkError("Jízdní řád KORDIS se nepodařilo stáhnout.") from err
                _LOGGER.warning("Checking for a newer KORDIS timetable failed (keeping %s): %s", path, err)
                self._gtfs_checked = time.monotonic() - GTFS_CHECK_SECONDS + 15 * 60  # retry in 15 min
            return path

    def _store_gtfs(self, body: bytes) -> None:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:  # refuse a truncated or corrupt download
            if archive.testzip() is not None or "stop_times.txt" not in archive.namelist():
                raise IdsJmkError("Stažený jízdní řád KORDIS je poškozený.")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        partial = self.gtfs_path.with_suffix(".part")
        partial.write_bytes(body)
        os.replace(partial, self.gtfs_path)

    async def index(self, home: str, via: str) -> PairIndex:
        path = await self._ensure_gtfs()
        key = (fold(home), fold(via), path.stat().st_mtime)
        if key not in self._indexes:
            started = time.monotonic()
            built = await self.run_blocking(build_index, path, home, via)
            self._indexes = {k: v for k, v in self._indexes.items() if k[2] == key[2]}  # drop old timetables
            self._indexes[key] = built
            _LOGGER.info("KORDIS timetable %s -> %s: %d trips (%.1f s)", built.home_name, built.via_name,
                         len(built.trips), time.monotonic() - started)
        return self._indexes[key]

    async def vehicles(self, lines: list[str]) -> dict[tuple[str, str], dict[str, Any]]:
        key = tuple(lines)
        cached = self._realtime.get(key)
        if cached and time.monotonic() - cached[0] < REALTIME_TTL:
            return cached[1]
        safe = [line for line in lines if re.fullmatch(r"[A-Za-z0-9]{1,8}", line)]
        if not safe:
            return {}
        where = "LineName IN (" + ",".join(f"'{line}'" for line in safe) + ")"
        messages: list[dict] = []
        async with self.session.ws_connect(STREAM_URL, heartbeat=30) as ws:
            await ws.send_str(json.dumps({"filter": {"where": where}}))
            try:
                async with asyncio.timeout(STREAM_LISTEN_SECONDS):
                    async for message in ws:
                        try:
                            data = json.loads(message.data)
                        except (TypeError, ValueError):
                            continue
                        if isinstance(data, dict) and data.get("filter") and data.get("error"):
                            raise IdsJmkError(f"Živá data odmítla filtr: {data['error']}")
                        if isinstance(data, dict) and "attributes" in data:
                            messages.append(data)
            except TimeoutError:
                pass
        result = normalize_vehicles(messages)
        self._realtime[key] = (time.monotonic(), result)
        return result

    async def disruptions(self, lines: list[str], now: datetime) -> list[dict[str, Any]]:
        if self._disruptions is None or time.monotonic() - self._disruptions[0] > DISRUPTIONS_TTL:
            params = {"where": "1=1", "outFields": "title,affectedlines,validfrom,validto,type_,publictext",
                      "returnGeometry": "false", "f": "json"}
            async with asyncio.timeout(REQUEST_TIMEOUT):
                async with self.session.get(DISRUPTIONS_URL, params=params) as response:
                    if response.status != 200:
                        raise IdsJmkError(f"Výluky: chyba {response.status}.")
                    payload = await response.json(content_type=None)
            self._disruptions = (time.monotonic(), payload)
        return normalize_disruptions(self._disruptions[1], lines, now)

    async def board(self, home: str, via: str, limit: int = 6, now: datetime | None = None) -> dict[str, Any]:
        index = await self.index(home, via)
        now = now or prague_now()
        # Only the lines leaving soon matter: over a whole timetable almost any
        # line serves a pair of stops once (diversions, night lines, depot runs).
        soon = build_board(index, now, None, 12)["departures"]
        lines = sorted({row["line"] for row in soon}, key=lambda line: (len(line), line))
        realtime_error = ""
        vehicles: dict = {}
        if lines:
            try:
                vehicles = await self.vehicles(lines)
            except Exception as err:  # timetable only, never an empty board
                _LOGGER.warning("KORDIS live vehicle stream failed: %s", err)
                realtime_error = "Bez živých dat o zpoždění."
        try:
            alerts = await self.disruptions(lines, now) if lines else []
        except Exception as err:
            _LOGGER.debug("KORDIS disruptions failed: %s", err)
            alerts = []
        board = build_board(index, now, vehicles, limit)
        board["lines"] = lines
        board["alerts"] = alerts
        board["realtime_error"] = realtime_error
        return board


async def async_get_board(hass: Any, home: str, via: str, limit: int = 6) -> dict[str, Any]:
    """Home Assistant entry point: one shared Client per HA instance."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    domain = hass.data.setdefault("dratek_eink", {})
    client = domain.get("idsjmk_client")
    if client is None:
        client = Client(async_get_clientsession(hass), Path(hass.config.path(".storage", "dratek_eink_cache")),
                        hass.async_add_executor_job)
        domain["idsjmk_client"] = client
    return await client.board(str(home), str(via), int(limit))
