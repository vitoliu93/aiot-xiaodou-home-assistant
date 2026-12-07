import httpx
import pytest

from xiaodou_host.skills import weather
from xiaodou_host.skills.weather import get_current_weather


@pytest.fixture(autouse=True)
def empty_cache(monkeypatch):
    monkeypatch.setattr(weather, "_places", {})


def mock_client(places, hits=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if "geocoding" in request.url.host:
            if hits is not None:
                hits.append(1)
            return httpx.Response(200, json={"results": places} if places else {})
        return httpx.Response(200, json={"current": {
            "temperature_2m": 12.3, "apparent_temperature": 10.1, "relative_humidity_2m": 60,
            "weather_code": 61, "wind_speed_10m": 8.0,
        }})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_weather_ok():
    async with mock_client([{"name": "上海", "latitude": 31.2, "longitude": 121.5}]) as c:
        r = await get_current_weather("上海", client=c)
    assert r == {"location": "上海", "weather": "小雨", "temperature_c": 12.3, "feels_like_c": 10.1,
                 "humidity_pct": 60, "wind_kmh": 8.0}


def test_candidates():
    assert weather.candidates("上海浦东新区") == ["上海浦东新区", "上海浦东", "浦东", "上海"]
    assert weather.candidates("浙江省杭州市西湖区")[:4] == ["浙江省杭州市西湖区", "西湖", "杭州", "浙江"]
    assert weather.candidates("上海") == ["上海"]


async def test_district_falls_back():
    asked = []

    def handler(request):
        if "geocoding" in request.url.host:
            name = request.url.params["name"]
            asked.append(name)
            return httpx.Response(200, json={"results": [{"name": "上海", "latitude": 31.2, "longitude": 121.5}]} if name == "上海" else {})
        return httpx.Response(200, json={"current": {"temperature_2m": 1, "apparent_temperature": 0, "relative_humidity_2m": 50, "weather_code": 0, "wind_speed_10m": 1}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        r = await get_current_weather("上海浦东新区", client=c)
    assert r["location"] == "上海" and asked == ["上海浦东新区", "上海浦东", "浦东", "上海"]


async def test_geocode_cached():
    hits = []
    async with mock_client([{"name": "上海", "latitude": 31.2, "longitude": 121.5}], hits) as c:
        await get_current_weather("上海", client=c)
        r = await get_current_weather("上海", client=c)
    assert len(hits) == 1 and r["location"] == "上海"


async def test_weather_unknown_city():
    async with mock_client([]) as c:
        r = await get_current_weather("不存在市", client=c)
    assert "error" in r


@pytest.mark.live
async def test_weather_live():
    r = await get_current_weather("上海")
    assert "temperature_c" in r, r
