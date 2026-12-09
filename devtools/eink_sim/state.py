"""Where entity states come from: a YAML/JSON fixture, or a live (read-only) HA.

State file format (YAML or JSON)::

    now: "2026-11-16T07:30:00"          # optional; the render clock
    states:
      sensor.outside_temperature: 4.2    # shorthand: just the state
      weather.home:
        state: cloudy
        attributes: {temperature: 4.2, humidity: 81}
    forecasts:                           # what weather.get_forecasts would return
      weather.home:
        daily:  [{datetime: "2026-11-17T00:00:00", condition: rainy, temperature: 7, templow: 2}]
        hourly: [...]
    history:                             # numeric history for charts
      sensor.outside_temperature: [["2026-11-16T06:00:00", 3.1], ...]
    transit:                             # departures by stop id (what transit.py returns)
      "stop-id":
        stop_name: Avia Letňany
        departures: [{line: "201", destination: Nádraží Holešovice, departure: "07:31", realtime: true}]
    idsjmk:                              # Brno boards by "<stop> > <via>" (what idsjmk.py returns)
      "Hrnčířská > Moravské náměstí":
        stop_name: Hrnčířská
        via_name: Moravské náměstí
        departures: [{line: "1", destination: Ečerova, departure: "07:36", scheduled: "07:33", delay: 3, realtime: true}]
        alerts: [{title: Výluka Česká, lines: ["1"], type: Výluka}]
    observed:                            # measured weather now (what observations.py returns)
      temperature: 2.0
      wind_speed: 3.4
      wind_chill: -1.5
      time: "07:25"
      rain: {last_10min: 0.2, last_hour: 0.6, raining: true, time: "07:10"}

Live mode reads ``HA_URL`` and ``HA_TOKEN`` (a long-lived access token) from the
environment or ``devtools/.env``. It only issues GET requests plus the
``weather.get_forecasts`` service call, which changes nothing.
"""

from __future__ import annotations

import copy
import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from .component import load

_transit = load("transit")
_idsjmk = load("idsjmk")
_observations = load("observations")


def _normalise_entity(value: Any) -> dict[str, Any]:
    if isinstance(value, dict) and "state" in value:
        entity = dict(value)
        entity["state"] = str(entity["state"])
        entity.setdefault("attributes", {})
        return entity
    return {"state": str(value), "attributes": {}}


def parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


class StateSource:
    """In-memory snapshot. Also the base the simulator mutates."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        data = data or {}
        self.now: datetime | None = parse_dt(data["now"]) if data.get("now") else None
        self.states: dict[str, dict[str, Any]] = {
            k: _normalise_entity(v) for k, v in (data.get("states") or {}).items()
        }
        self.forecasts: dict[str, dict[str, list]] = data.get("forecasts") or {}
        self.history_data: dict[str, list] = data.get("history") or {}
        self.transit_data: dict[str, dict] = data.get("transit") or {}
        self.idsjmk_data: dict[str, dict] = data.get("idsjmk") or {}
        self.observed_data: dict[str, Any] = data.get("observed") or {}
        self.calendar_data: dict[str, list] = data.get("calendars") or {}

    def calendar(self, entity_id: str, hours: float) -> list[dict[str, Any]]:
        """Fixture events in the next `hours` hours (start/end as ISO strings, like HA returns)."""
        now = self.now or datetime.now()
        end = now + timedelta(hours=hours)
        events = []
        for event in self.calendar_data.get(entity_id) or []:
            try:
                start = parse_dt(event["start"])
                stop = parse_dt(event.get("end") or event["start"])
            except (KeyError, TypeError, ValueError):
                continue
            if stop >= now and start <= end:
                events.append(dict(event))
        return events

    def refresh(self) -> None:
        """Re-fetch (live sources). No-op for fixtures."""

    def get(self, entity_id: str) -> dict[str, Any] | None:
        return self.states.get(entity_id)

    def forecast(self, entity_id: str, kind: str) -> list[dict[str, Any]]:
        return list((self.forecasts.get(entity_id) or {}).get(kind) or [])

    def history(self, entity_id: str, hours: float, now: datetime) -> list[tuple[datetime, float]]:
        start, end = now - timedelta(hours=hours), now
        points = []
        for stamp, value in self.history_data.get(entity_id) or []:
            when = parse_dt(stamp)
            if start <= when <= end:
                try:
                    points.append((when, float(value)))
                except (TypeError, ValueError):
                    pass
        return points

    def transit(self, stop_id: str, limit: int, now: datetime | None = None) -> dict[str, Any]:
        board = dict(self.transit_data.get(stop_id) or {"stop_name": "", "departures": []})
        now = now or self.now or datetime.now()
        rows = []
        for dep in board.get("departures") or []:  # minutes from the fixture's clock time
            try:
                hh, mm = (int(x) for x in str(dep.get("departure")).split(":"))
                when = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                minutes = int((when - now).total_seconds() // 60)
            except (TypeError, ValueError):
                minutes = int(dep.get("minutes") or 0)
            if minutes >= 0:
                rows.append({**dep, "minutes": minutes})
        board["departures"] = rows[:limit]
        return board

    def idsjmk(self, stop: str, via: str, limit: int, now: datetime | None = None) -> dict[str, Any]:
        """A fixture board; minutes come from its clock times, like transit()."""
        board = self.idsjmk_data.get(f"{stop} > {via}") or {"stop_name": "", "via_name": "", "departures": []}
        clocked = StateSource({"transit": {"board": board}})
        clocked.now = self.now
        return {"alerts": [], **clocked.transit("board", limit, now)}

    def observed(self, rain_station: str) -> dict[str, Any]:
        return dict(self.observed_data)

    def set(self, entity_id: str, value: Any) -> None:
        """Apply a change. A dict merges attributes; a scalar replaces the state."""
        current = self.states.get(entity_id) or {"state": "unknown", "attributes": {}}
        if isinstance(value, dict):
            merged = copy.deepcopy(current)
            if "state" in value:
                merged["state"] = str(value["state"])
            merged["attributes"] = {**merged.get("attributes", {}), **(value.get("attributes") or {})}
            self.states[entity_id] = merged
        else:
            self.states[entity_id] = {**current, "state": str(value)}

    def copy(self) -> "StateSource":
        return copy.deepcopy(self)


def load_state_file(path: str | Path) -> StateSource:
    text = Path(path).read_text(encoding="utf-8")
    data = json.loads(text) if str(path).endswith(".json") else yaml.safe_load(text)
    return StateSource(data or {})


def _load_env_file() -> None:
    env = Path(__file__).resolve().parents[1] / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"'))


class LiveSource(StateSource):
    """Pulls real states from your Home Assistant over its REST API (read-only)."""

    def __init__(self, url: str | None = None, token: str | None = None) -> None:
        super().__init__()
        _load_env_file()
        self.url = (url or os.environ.get("HA_URL") or "").rstrip("/")
        self._token = token or os.environ.get("HA_TOKEN") or ""
        if not self.url or not self._token:
            raise SystemExit("Live mode needs HA_URL and HA_TOKEN (environment or devtools/.env).")
        self._forecast_cache: dict[tuple[str, str], list] = {}
        self._history_cache: dict[tuple[str, int], list] = {}

    def _request(self, path: str, body: dict | None = None) -> Any:
        req = urllib.request.Request(
            self.url + path,
            data=json.dumps(body).encode() if body is not None else None,
            method="POST" if body is not None else "GET",
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - user-configured URL
            return json.loads(resp.read().decode())

    def refresh(self) -> None:
        self.states = {
            item["entity_id"]: {
                "state": item["state"],
                "attributes": item.get("attributes", {}),
                "last_changed": item.get("last_changed"),
            }
            for item in self._request("/api/states")
        }
        self._forecast_cache.clear()
        self._history_cache.clear()

    def forecast(self, entity_id: str, kind: str) -> list[dict[str, Any]]:
        key = (entity_id, kind)
        if key not in self._forecast_cache:
            data = self._request(
                "/api/services/weather/get_forecasts?return_response",
                {"entity_id": entity_id, "type": kind},
            )
            response = data.get("service_response", data)
            self._forecast_cache[key] = (response.get(entity_id) or {}).get("forecast") or []
        return list(self._forecast_cache[key])

    def calendar(self, entity_id: str, hours: float) -> list[dict[str, Any]]:
        data = self._request(
            "/api/services/calendar/get_events?return_response",
            {"entity_id": entity_id, "duration": {"hours": hours}},
        )
        response = data.get("service_response", data)
        return list((response.get(entity_id) or {}).get("events") or [])

    def transit(self, stop_id: str, limit: int, now: datetime | None = None) -> dict[str, Any]:
        """Live departures straight from Transitous, normalized by the integration's own code."""
        query = urllib.parse.urlencode({
            "stopId": stop_id, "n": max(12, limit * 3), "radius": 1, "exactRadius": "false",
            "fetchStops": "true", "language": "cs,sk", "withAlerts": "false",
        })
        req = urllib.request.Request(
            f"{_transit.API_BASE}/api/v6/stoptimes?{query}",
            headers={"User-Agent": "eink-simulator/0.1", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - fixed public API
            return _transit.normalize_departures(json.loads(resp.read().decode()), limit=limit)

    def idsjmk(self, stop: str, via: str, limit: int, now: datetime | None = None) -> dict[str, Any]:
        """Live Brno board straight from KORDIS, computed by the integration's own idsjmk.py."""
        import asyncio

        import aiohttp

        async def fetch() -> dict[str, Any]:
            async with aiohttp.ClientSession() as session:
                loop = asyncio.get_running_loop()
                client = _idsjmk.Client(session, Path(__file__).resolve().parents[1] / "out" / "cache",
                                        lambda fn, *args: loop.run_in_executor(None, fn, *args))
                return await client.board(stop, via, limit)

        return asyncio.run(fetch())

    def observed(self, rain_station: str) -> dict[str, Any]:
        """Live Brno observations, fetched by the integration's own observations.py."""
        import asyncio

        import aiohttp

        async def fetch() -> dict[str, Any]:
            async with aiohttp.ClientSession() as session:
                return await _observations.Client(session).observation(rain_station)

        return asyncio.run(fetch())

    def history(self, entity_id: str, hours: float, now: datetime) -> list[tuple[datetime, float]]:
        start, end = now - timedelta(hours=hours), now
        key = (entity_id, int(start.timestamp()) // 300)
        if key not in self._history_cache:
            stamp = start.astimezone().isoformat()
            rows = self._request(
                f"/api/history/period/{urllib.parse.quote(stamp)}"
                f"?filter_entity_id={entity_id}&minimal_response&no_attributes"
            )
            points = []
            for row in rows[0] if rows else []:
                try:
                    points.append((parse_dt(row["last_changed"]).astimezone().replace(tzinfo=None), float(row["state"])))
                except (KeyError, TypeError, ValueError):
                    pass
            self._history_cache[key] = points
        return [p for p in self._history_cache[key] if start <= p[0] <= end]


def snapshot_to_yaml(source: StateSource, entity_ids: list[str], forecast_ids: list[str], now: datetime) -> str:
    """Freeze part of a (live) source into a fixture file."""
    data: dict[str, Any] = {"now": now.replace(microsecond=0).isoformat(), "states": {}, "forecasts": {}}
    for entity_id in entity_ids:
        entity = source.get(entity_id)
        if entity:
            data["states"][entity_id] = {"state": entity["state"], "attributes": entity.get("attributes", {})}
    for entity_id in forecast_ids:
        data["forecasts"][entity_id] = {k: source.forecast(entity_id, k) for k in ("daily", "hourly")}
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
