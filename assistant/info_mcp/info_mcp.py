"""Free, key-less information tools for Hermes. Weather comes from Open-Meteo (they see the place name, nothing else)."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("info")
SKY = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "cloudy", 45: "fog", 48: "fog", 95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail"}


def _sky(code: int) -> str:
    return SKY.get(code) or ("drizzle" if 51 <= code <= 57 else "rain" if 61 <= code <= 67 else "snow" if 71 <= code <= 77 or code in (85, 86)
                             else "rain showers" if 80 <= code <= 82 else "unknown")


def _get(host: str, path: str, **q) -> dict:
    url = f"https://{host}{path}?{urllib.parse.urlencode(q)}"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "atlas-info/1.0"}), timeout=15) as r:
        return json.load(r)


@mcp.tool()
def weather(place: str, days: int = 2) -> dict:
    """Weather now and forecast for a city ("Chennai", "Berlin"), up to 7 days. Ask the user for the city if you don't know it."""
    try:
        found = _get("geocoding-api.open-meteo.com", "/v1/search", name=place, count=1).get("results")
        if not found:
            return {"ok": False, "error": f"no place called {place!r} found"}
        p = found[0]
        d = _get("api.open-meteo.com", "/v1/forecast", latitude=p["latitude"], longitude=p["longitude"], timezone="auto",
                 forecast_days=max(1, min(int(days), 7)), current="temperature_2m,apparent_temperature,weather_code",
                 daily="weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return {"ok": False, "error": f"weather service not reachable ({type(e).__name__})"}
    now, day = d["current"], d["daily"]
    return {"place": f"{p['name']}, {p.get('country', '')}", "now": f"{now['temperature_2m']}°C, feels like {now['apparent_temperature']}°C, {_sky(now['weather_code'])}",
            "days": [f"{('TODAY ', 'TOMORROW ')[i] if i < 2 else ''}{t}: {_sky(c)}, {lo} to {hi}°C, rain chance {r}%" for i, (t, c, hi, lo, r) in enumerate(zip(
                day["time"], day["weather_code"], day["temperature_2m_max"], day["temperature_2m_min"], day["precipitation_probability_max"]))]}


if __name__ == "__main__":
    mcp.run()
