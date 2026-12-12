"""Date windows, seasons and Open-Meteo forecasts."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import json

import httpx

from . import safefetch
from .config import get_settings

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_DAYS = 16

DUBLIN_NORMALS = {
    "winter": "Typical Dublin winter: ~3–8°C, cold and damp, frequent rain, wind.",
    "spring": "Typical Dublin spring: ~6–13°C, changeable, showers, windy.",
    "summer": "Typical Dublin summer: ~15–20°C, mild, rarely hot, showers likely; cooler evenings.",
    "autumn": "Typical Dublin autumn: ~8–14°C, wet and windy, cooling through the season.",
}


@dataclass
class Place:
    name: str
    lat: float
    lon: float
    timezone: str


@dataclass
class Window:
    day: date
    start: time
    end: time

    def label(self) -> str:
        return f"{self.day.isoformat()} {self.start:%H:%M}–{self.end:%H:%M}"


def season(d: date, lat: float) -> str:
    north = ["winter", "winter", "spring", "spring", "spring", "summer",
             "summer", "summer", "autumn", "autumn", "autumn", "winter"]
    s = north[d.month - 1]
    if lat < 0:
        s = {"winter": "summer", "summer": "winter", "spring": "autumn", "autumn": "spring"}[s]
    return s


_HHMM = re.compile(r"^(\d{1,2})(?::(\d{2}))?$")


def _t(v: str | None, default: time) -> time:
    if not v:
        return default
    m = _HHMM.match(v.strip())
    if not m:
        raise ValueError(f"bad time {v!r}, use HH:MM")
    return time(int(m.group(1)) % 24, int(m.group(2) or 0))


def resolve_window(when: str | None, day: str | None, start: str | None, end: str | None, tz: str) -> Window:
    """'today' | 'tonight' | 'tomorrow' | 'tomorrow night' | 'this morning' etc., or explicit date/start/end."""
    now = datetime.now(ZoneInfo(tz))
    d = now.date()
    s, e = time(max(now.hour, 8)), time(22, 0)
    w = (when or "today").strip().lower()
    if "tomorrow" in w:
        d, s = d + timedelta(days=1), time(9, 0)
    if "night" in w or "evening" in w:
        s, e = time(18, 0), time(23, 0)
    elif "morning" in w:
        s, e = time(7, 0), time(12, 0)
    elif "afternoon" in w:
        s, e = time(12, 0), time(18, 0)
    if day:
        d = date.fromisoformat(day)
        if not start and "night" not in w:
            s = time(9, 0)
    s, e = _t(start, s), _t(end, e)
    if e <= s:
        e = time(23, 59)
    return Window(d, s, e)


async def _get_json(url: str, params: dict) -> dict:
    """Open-Meteo through the same guard as every other outside URL."""
    r = await safefetch.fetch(str(httpx.URL(url, params=params)), headers={"Accept": "application/json"})
    if r.status >= 400:
        raise ValueError(f"weather service returned {r.status}")
    return json.loads(r.content)


async def geocode(name: str | None) -> Place:
    st = get_settings()
    if not name or name.strip().lower() == st.default_location.lower():
        return Place(st.default_location, st.default_lat, st.default_lon, st.tz)
    res = (await _get_json(GEOCODE_URL, {"name": name, "count": 1, "language": "en", "format": "json"})
           ).get("results") or []
    if not res:
        raise ValueError(f"couldn't find a place called {name!r}")
    p = res[0]
    label = ", ".join(x for x in [p.get("name"), p.get("country")] if x)
    return Place(label, p["latitude"], p["longitude"], p.get("timezone") or st.tz)


async def forecast(place: Place, window: Window) -> dict:
    """Reduce hourly forecast to the numbers that decide an outfit for the window."""
    today = datetime.now(ZoneInfo(place.timezone)).date()
    sea = season(window.day, place.lat)
    if (window.day - today).days >= FORECAST_DAYS or window.day < today:
        normal = DUBLIN_NORMALS[sea] if place.name == get_settings().default_location \
            else f"Typical {sea} conditions for {place.name}."
        return {"source": "seasonal_normals", "note": "Date is outside the forecast range.", "normals": normal}
    params = {
        "latitude": place.lat, "longitude": place.lon, "timezone": place.timezone,
        "hourly": "temperature_2m,apparent_temperature,precipitation_probability,precipitation,wind_speed_10m",
        "start_date": window.day.isoformat(), "end_date": window.day.isoformat(),
    }
    h = (await _get_json(FORECAST_URL, params))["hourly"]
    rows = []
    for i, ts in enumerate(h["time"]):
        t = datetime.fromisoformat(ts).time()
        if window.start.replace(minute=0) <= t <= window.end:
            rows.append({k: h[k][i] for k in h if k != "time"})
    if not rows:
        rows = [{k: h[k][i] for k in h if k != "time"} for i in range(len(h["time"]))]

    def vals(k):
        return [r[k] for r in rows if r.get(k) is not None]

    temp, feels = vals("temperature_2m"), vals("apparent_temperature")
    rain_p, rain, wind = vals("precipitation_probability"), vals("precipitation"), vals("wind_speed_10m")
    return {
        "source": "open-meteo forecast",
        "temp_c": {"min": min(temp, default=None), "max": max(temp, default=None)},
        "feels_like_min_c": min(feels, default=None),
        "rain_probability_max_pct": max(rain_p, default=None),
        "rain_total_mm": round(sum(rain), 1) if rain else None,
        "wind_max_kmh": max(wind, default=None),
    }
