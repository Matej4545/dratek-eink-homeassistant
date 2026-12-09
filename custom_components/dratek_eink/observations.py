"""What the weather is actually doing in Brno right now, measured rather than forecast.

* Hvězdárna a planetárium Brno (Kraví hora) publishes its station's latest
  reading as one line of text every few minutes (``HVEZDARNA_URL``, format in
  ``https://www.hvezdarna.cz/meteo/popis.txt``): temperature, humidity, wind
  speed, wind chill and pressure. The station has no rain gauge.
* Rain comes from a ČHMÚ station's 10-minute data (open data, CC BY 4.0):
  ``SRA10M`` is the precipitation in each 10 minutes, in mm. ČHMÚ publishes the
  day's file about once an hour, so the newest value can be up to ~1 h old.
  The default station is Brno-Žabovřesky (WSI ``0-203-0-11721``).

Both are optional to the screen: a reading too old to trust is dropped, so
the screen falls back to its forecast entity instead of showing stale numbers.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

HVEZDARNA_URL = "https://www.hvezdarna.cz/meteo/lastmeteodata.php"
CHMI_URL = "https://opendata.chmi.cz/meteorology/climate/now/data/10m-{station}-{day}.json"
DEFAULT_RAIN_STATION = "0-203-0-11721"  # Brno, Žabovřesky
RAIN_STATION_NAMES = {
    "0-203-0-11721": "Žabovřesky",
    "0-20000-0-11723": "Tuřany",
    "0-203-0-41501153002": "Jundrov",
    "0-203-0-41502109601": "Židenice",
}
TIMEZONE = "Europe/Prague"
USER_AGENT = "dratek-eink-homeassistant (screen runtime)"

HVEZDARNA_TTL = 5 * 60  # the server caches the file for 300 s anyway
CHMI_TTL = 15 * 60  # ČHMÚ republishes hourly
HVEZDARNA_MAX_AGE = timedelta(minutes=30)
RAIN_MAX_AGE = timedelta(hours=2)
REQUEST_TIMEOUT = 20

_LINE = re.compile(
    r"^\s*\d{14}\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s+"
    r"(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s*$"
)


def prague_tz():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(TIMEZONE)
    except Exception:  # no tzdata (Windows dev box): the host's zone
        return datetime.now().astimezone().tzinfo


def parse_hvezdarna(text: str, tz=None) -> dict[str, Any]:
    """'20261209191730 2026-12-09 19:16:56 1.9 92 0.0 1.9 1013.9' -> a reading (local, aware time)."""
    match = _LINE.match(str(text or "").strip().splitlines()[0] if str(text or "").strip() else "")
    if not match:
        raise ValueError(f"Unexpected observatory data: {str(text)[:80]!r}")
    day, clock, temperature, humidity, wind, chill, pressure = match.groups()
    when = datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=tz or prague_tz())
    return {
        "time": when,
        "temperature": float(temperature),
        "humidity": float(humidity),
        "wind_speed": float(wind),  # m/s
        "wind_chill": float(chill),
        "pressure": float(pressure),
    }


def parse_chmi_rain(payload: Any) -> list[tuple[datetime, float]]:
    """ČHMÚ 10-minute file -> [(UTC time, mm in the 10 min ending then)], oldest first."""
    try:
        data = payload["data"]["data"]
        header = [h.strip() for h in str(data["header"]).split(",")]
        rows = data["values"]
        col = {name: header.index(name) for name in ("ELEMENT", "DT", "VAL")}
    except (KeyError, TypeError, ValueError) as err:
        raise ValueError("Unexpected ČHMÚ data format.") from err
    rain = []
    for row in rows:
        try:
            if row[col["ELEMENT"]] != "SRA10M" or row[col["VAL"]] is None:
                continue
            when = datetime.fromisoformat(str(row[col["DT"]]).replace("Z", "+00:00"))
            rain.append((when, max(0.0, float(row[col["VAL"]]))))
        except (IndexError, TypeError, ValueError):
            continue
    rain.sort()
    return rain


def summarize_rain(points: list[tuple[datetime, float]], now: datetime) -> dict[str, Any] | None:
    """The last hour of 10-minute totals before the newest one, if that is recent enough."""
    if not points:
        return None
    latest = points[-1][0]
    if now - latest > RAIN_MAX_AGE:
        return None
    hour = [mm for when, mm in points if latest - when < timedelta(hours=1)]
    return {
        "time": latest,
        "last_10min": points[-1][1],
        "last_hour": round(sum(hour), 1),
        "raining": points[-1][1] > 0 or sum(hour[-3:]) > 0,  # anything in the last 30 minutes
    }


def build_observation(hvezdarna: dict[str, Any] | None, rain: dict[str, Any] | None, now: datetime,
                      rain_station: str) -> dict[str, Any]:
    """What a screen gets. Times come back as naive local wall-clock strings (HH:MM)."""
    tz = now.tzinfo
    result: dict[str, Any] = {"station": "Hvězdárna Brno", "rain_station": RAIN_STATION_NAMES.get(rain_station,
                                                                                                    rain_station)}
    if hvezdarna and now - hvezdarna["time"] <= HVEZDARNA_MAX_AGE:
        result.update({k: hvezdarna[k] for k in ("temperature", "humidity", "wind_speed", "wind_chill", "pressure")})
        result["time"] = hvezdarna["time"].astimezone(tz).strftime("%H:%M")
    if rain:
        result["rain"] = {**rain, "time": rain["time"].astimezone(tz).strftime("%H:%M")}
    return result


class Client:
    """Fetches and caches both sources. `session` is an aiohttp ClientSession."""

    def __init__(self, session: Any) -> None:
        self.session = session
        self._hvezdarna: tuple[float, dict | None] | None = None
        self._rain: dict[str, tuple[float, list]] = {}

    async def _text(self, url: str) -> str:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            async with self.session.get(url, headers={"User-Agent": USER_AGENT}) as response:
                if response.status != 200:
                    raise ValueError(f"{url} returned {response.status}")
                return await response.text()

    async def _json(self, url: str) -> Any:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            async with self.session.get(url, headers={"User-Agent": USER_AGENT}) as response:
                if response.status == 404:
                    return None
                if response.status != 200:
                    raise ValueError(f"{url} returned {response.status}")
                return await response.json(content_type=None)

    async def hvezdarna(self) -> dict[str, Any] | None:
        if self._hvezdarna and time.monotonic() - self._hvezdarna[0] < HVEZDARNA_TTL:
            return self._hvezdarna[1]
        try:
            reading = parse_hvezdarna(await self._text(HVEZDARNA_URL))
        except Exception as err:
            _LOGGER.warning("Observatory weather data failed: %s", err)
            reading = self._hvezdarna[1] if self._hvezdarna else None  # the age check drops it when too old
        self._hvezdarna = (time.monotonic(), reading)
        return reading

    async def rain(self, station: str, now: datetime) -> list[tuple[datetime, float]]:
        cached = self._rain.get(station)
        if cached and time.monotonic() - cached[0] < CHMI_TTL:
            return cached[1]
        if not re.fullmatch(r"[0-9-]{5,40}", station):
            raise ValueError(f"Not a ČHMÚ station id: {station!r}")
        today = now.astimezone(timezone.utc).date()
        points: list[tuple[datetime, float]] = []
        try:
            for day in (today - timedelta(days=1), today):  # the last hour can straddle UTC midnight
                payload = await self._json(CHMI_URL.format(station=station, day=day.strftime("%Y%m%d")))
                if payload is not None:
                    points.extend(parse_chmi_rain(payload))
        except Exception as err:
            _LOGGER.warning("ČHMÚ rain data failed: %s", err)
            points = cached[1] if cached else []
        points.sort()
        self._rain[station] = (time.monotonic(), points)
        return points

    async def observation(self, rain_station: str = DEFAULT_RAIN_STATION,
                          now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(prague_tz())
        rain_station = str(rain_station or "").strip()
        reading, points = await asyncio.gather(
            self.hvezdarna(),
            self.rain(rain_station, now) if rain_station else asyncio.sleep(0, []),
        )
        return build_observation(reading, summarize_rain(points or [], now), now, rain_station)


async def async_get_observation(hass: Any, rain_station: str) -> dict[str, Any]:
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    domain = hass.data.setdefault("dratek_eink", {})
    client = domain.get("observations_client")
    if client is None:
        client = domain["observations_client"] = Client(async_get_clientsession(hass))
    return await client.observation(rain_station)
