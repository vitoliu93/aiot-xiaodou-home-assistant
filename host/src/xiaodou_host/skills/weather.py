"""Weather via Open-Meteo (no API key). Keep the result small: the model reads it aloud."""

import re
from typing import Any

import httpx

from .registry import Skill, register

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
CURRENT = "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m"

_places: dict[str, dict[str, Any]] = {}  # city name -> geocoding result; coordinates never change

WMO = {
    0: "晴", 1: "大致晴朗", 2: "多云", 3: "阴",
    45: "雾", 48: "冻雾",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨", 56: "冻毛毛雨", 57: "冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "阵雨", 82: "强阵雨", 85: "阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷阵雨伴冰雹",
}


SUFFIXES = ("特别行政区", "自治区", "新区", "省", "市", "区", "县")
ADMIN_RE = re.compile(r"^(.+?(?:省|自治区|特别行政区))?(.+?市)?(.+)?$")


def candidates(name: str) -> list[str]:
    """Open-Meteo knows cities, not districts: "上海浦东新区" -> 上海浦东新区, 浦东, 上海, ..."""
    out = [name]

    def add(s: str | None) -> None:
        if s:
            for suf in SUFFIXES:
                if s.endswith(suf) and len(s) > len(suf) + 1:
                    s = s[: -len(suf)]
                    break
            if s and s not in out:
                out.append(s)
    m = ADMIN_RE.match(name)
    if m and (m.group(1) or m.group(2)):
        add(m.group(3))
        add(m.group(2))
        add(m.group(1))
    add(name)
    for city in ("北京", "上海", "天津", "重庆"):  # municipalities are often said without 市
        if name.startswith(city) and name != city:
            add(name[len(city):])
            add(city)
    return out


async def get_current_weather(location: str, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    own = client is None
    client = client or httpx.AsyncClient(timeout=5)
    try:
        key = location.strip()
        place = _places.get(key)
        if place is None:
            for name in candidates(key):
                geo = await client.get(GEOCODE_URL, params={"name": name, "count": 1, "language": "zh"})
                geo.raise_for_status()
                places = geo.json().get("results") or []
                if places:
                    place = _places[key] = places[0]
                    break
            else:
                return {"error": f"找不到地点：{location}"}
        fc = await client.get(
            FORECAST_URL,
            params={"latitude": place["latitude"], "longitude": place["longitude"], "current": CURRENT, "timezone": "auto"},
        )
        fc.raise_for_status()
        cur = fc.json()["current"]
        return {
            "location": place.get("name", location),
            "weather": WMO.get(cur["weather_code"], "未知"),
            "temperature_c": cur["temperature_2m"],
            "feels_like_c": cur["apparent_temperature"],
            "humidity_pct": cur["relative_humidity_2m"],
            "wind_kmh": cur["wind_speed_10m"],
        }
    finally:
        if own:
            await client.aclose()


register(
    Skill(
        name="get_current_weather",
        description="获取指定城市的实时天气",
        parameters={
            "type": "object",
            "properties": {"location": {"type": "string", "description": "城市或区县名，例如：上海、浦东新区"}},
            "required": ["location"],
        },
        run=get_current_weather,
    )
)
