from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app import queries
from app.clock import utc_now
from app.gateway import Gateway
from app.main import app

# 10:00 on 19 December in India, so the last completed day is the 18th.
NOW = datetime(2026, 12, 19, 4, 30, tzinfo=UTC)
LOADED_AT = datetime(2026, 12, 19, 0, 30, tzinfo=UTC)  # 06:00 in India


class FakeRedis:
    def __init__(self, up: bool = True):
        self.up = up

    async def ping(self):
        if not self.up:
            raise RedisConnectionError("refused")


class DownDatabase:
    def __getattr__(self, _name):
        async def refuse(*_args):
            raise ConnectionRefusedError("connection refused")

        return refuse


@pytest.fixture
async def client(pool):
    app.state.pool = pool
    app.state.redis = FakeRedis()
    app.state.gateway = Gateway([], app.state.redis, http=None)  # no API keys
    app.dependency_overrides[utc_now] = lambda: NOW
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
async def nagpur(pool) -> int:
    return (await queries.get_city(pool, "nagpur"))["id"]


def weather_row(city_id: int, day: date, temp_max: float, rain: float = 0.0) -> tuple:
    return (city_id, day, temp_max, temp_max - 10, temp_max - 5, 50.0, rain, 12.0, LOADED_AT)


async def load_air(pool, city_id: int, hours: list[datetime], **levels) -> None:
    names = ("pm2_5", "pm10", "no2", "so2", "o3", "co")
    values = [levels.get(name) for name in names]
    await queries.upsert_air(pool, [(city_id, hour, *values, LOADED_AT) for hour in hours])


# --- Cities ---------------------------------------------------------------------------------


async def test_lists_the_five_cities(client):
    body = (await client.get("/cities")).json()
    assert [city["slug"] for city in body] == ["nagpur", "mumbai", "pune", "delhi", "bengaluru"]


@pytest.mark.parametrize("name", ["atlantis", "nagpur' OR '1'='1", "%"])
async def test_unknown_city_is_404_and_lists_the_options(client, name):
    response = await client.get(httpx.URL("http://test", path=f"/weather/{name}"))
    assert response.status_code == 404
    assert "nagpur, mumbai, pune, delhi, bengaluru" in response.json()["detail"]


async def test_city_name_ignores_case(client):
    assert (await client.get("/weather/NAGPUR")).json()["city"] == "Nagpur"


# --- Weather --------------------------------------------------------------------------------


async def test_weather_defaults_to_the_last_7_completed_days_and_lists_gaps(client, pool, nagpur):
    stored = [date(2026, 12, d) for d in (11, 12, 13, 14, 16, 17, 18, 19)]  # no 15th
    await queries.upsert_weather(pool, [weather_row(nagpur, day, 28.5) for day in stored])

    body = (await client.get("/weather/nagpur")).json()

    assert (body["start"], body["end"]) == ("2026-12-12", "2026-12-18")
    assert [day["date"][-2:] for day in body["days"]] == ["12", "13", "14", "16", "17", "18"]
    assert body["missing_dates"] == ["2026-12-15"]
    assert body["days"][0] == {
        "date": "2026-12-12",
        "temp_max_c": 28.5,
        "temp_min_c": 18.5,
        "temp_mean_c": 23.5,
        "humidity_mean_pct": 50.0,
        "rain_mm": 0.0,
        "wind_max_kmh": 12.0,
    }
    assert "Open-Meteo" in body["source"]


async def test_one_citys_weather_never_appears_under_another(client, pool, nagpur):
    await queries.upsert_weather(pool, [weather_row(nagpur, date(2026, 12, 18), 28.5)])
    body = (await client.get("/weather/pune?start=2026-12-18&end=2026-12-18")).json()
    assert body["days"] == []
    assert body["missing_dates"] == ["2026-12-18"]


@pytest.mark.parametrize(
    "query",
    [
        "start=2026-12-10&end=2026-12-01",  # backwards
        "start=2026-12-19",  # today is after the default end, yesterday
        "start=2025-01-01&end=2026-12-01",  # longer than a year
        "start=yesterday",
        "end=0001-01-01",
    ],
)
async def test_bad_date_ranges_are_rejected(client, query):
    assert (await client.get(f"/weather/nagpur?{query}")).status_code == 422


async def test_compare_uses_two_exact_weeks(client, pool, nagpur):
    recent = [28, 29, 30, 31, 30, 29, 28]  # 12th to 18th: 205 / 7 = 29.29
    rows = [weather_row(nagpur, date(2026, 12, 12 + n), t, 0.5) for n, t in enumerate(recent)]
    rows += [weather_row(nagpur, date(2026, 12, 5 + n), 27, 0) for n in range(7)]
    rows += [weather_row(nagpur, date(2026, 12, d), 45, 99) for d in (4, 19)]  # outside both
    await queries.upsert_weather(pool, rows)

    body = (await client.get("/weather/nagpur/compare")).json()

    assert (body["recent"]["start"], body["recent"]["end"]) == ("2026-12-12", "2026-12-18")
    assert (body["previous"]["start"], body["previous"]["end"]) == ("2026-12-05", "2026-12-11")
    assert (body["recent"]["days_with_data"], body["previous"]["days_with_data"]) == (7, 7)
    assert body["recent"]["avg_temp_max_c"] == 29.3
    assert body["previous"]["avg_temp_max_c"] == 27.0
    assert body["change"]["avg_temp_max_c"] == 2.3
    assert body["change"]["total_rain_mm"] == 3.5


async def test_compare_does_not_invent_a_change_without_both_weeks(client, pool, nagpur):
    await queries.upsert_weather(pool, [weather_row(nagpur, date(2026, 12, 18), 28)])
    body = (await client.get("/weather/nagpur/compare")).json()
    assert body["previous"]["days_with_data"] == 0
    assert body["previous"]["avg_temp_max_c"] is None
    assert body["change"]["avg_temp_max_c"] is None


# --- AQI ------------------------------------------------------------------------------------


async def test_aqi_separates_not_enough_data_from_never_loaded(client, pool, nagpur):
    await queries.upsert_aqi(
        pool,
        [
            (nagpur, date(2026, 12, 16), 150, "Moderate", "PM2.5", LOADED_AT),
            (nagpur, date(2026, 12, 17), None, None, None, LOADED_AT),
        ],
    )
    body = (await client.get("/aqi/nagpur?start=2026-12-16&end=2026-12-18")).json()
    assert [(day["status"], day["aqi"]) for day in body["days"]] == [
        ("ok", 150),
        ("insufficient_data", None),
    ]
    assert body["missing_dates"] == ["2026-12-18"]
    assert "Not an official CPCB reading" in body["source"]


async def test_current_aqi_covers_the_24_hours_before_now(client, pool, nagpur):
    last_hour = datetime(2026, 12, 19, 4, tzinfo=UTC)
    window = [last_hour - timedelta(hours=n) for n in range(24)]
    await load_air(pool, nagpur, window, pm2_5=75, pm10=50, no2=20)
    # A reading just before the window and a forecast just after now must both be ignored.
    outside = [window[-1] - timedelta(hours=1), last_hour + timedelta(hours=1)]
    await load_air(pool, nagpur, outside, pm2_5=900, pm10=900, no2=900)

    body = (await client.get("/aqi/nagpur/current")).json()

    assert (body["aqi"], body["category"], body["main_pollutant"]) == (150, "Moderate", "PM2.5")
    assert body["window_start"] == "2026-12-18T10:30:00+05:30"
    assert body["window_end"] == "2026-12-19T09:30:00+05:30"
    assert body["hours_with_data"] == 24
    assert body["forecast_hours"] == 4  # loaded at 00:30 UTC, so 01:00 to 04:00 were forecasts


async def test_current_aqi_says_so_when_there_is_too_little_data(client, pool, nagpur):
    hours = [datetime(2026, 12, 19, 4, tzinfo=UTC) - timedelta(hours=n) for n in range(15)]
    await load_air(pool, nagpur, hours, pm2_5=75, pm10=50, no2=20)
    body = (await client.get("/aqi/nagpur/current")).json()
    assert (body["status"], body["aqi"], body["category"]) == ("insufficient_data", None, None)
    assert body["hours_with_data"] == 15


# --- Health and failures --------------------------------------------------------------------


async def load_latest_day(pool, city_id: int, day: date) -> None:
    await queries.upsert_weather(pool, [weather_row(city_id, day, 28)])
    await queries.upsert_aqi(pool, [(city_id, day, 150, "Moderate", "PM2.5", LOADED_AT)])


@pytest.mark.parametrize(
    ("latest", "expected"),
    [
        (date(2026, 12, 18), "ok"),
        (date(2026, 12, 17), "ok"),  # normal before the 06:00 load
        (date(2026, 12, 16), "degraded"),
    ],
)
async def test_health_notices_old_data(client, pool, nagpur, latest, expected):
    await load_latest_day(pool, nagpur, latest)
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == expected


async def test_health_is_degraded_before_the_first_load(client):
    response = await client.get("/health")
    assert (response.status_code, response.json()["status"]) == (200, "degraded")
    assert response.json()["llm"] == "not_configured"


async def test_redis_being_down_does_not_stop_answers(client, pool, nagpur):
    await load_latest_day(pool, nagpur, date(2026, 12, 18))
    app.state.redis = FakeRedis(up=False)
    health = await client.get("/health")
    assert (health.status_code, health.json()["status"]) == (200, "degraded")
    assert health.json()["redis"] == "down"
    assert (await client.get("/weather/nagpur")).status_code == 200


async def test_database_being_down_gives_503_not_a_crash(client):
    app.state.pool = DownDatabase()
    health = await client.get("/health")
    assert (health.status_code, health.json()["status"]) == (503, "down")
    response = await client.get("/weather/nagpur")
    assert response.status_code == 503
    assert "refused" not in response.text  # internal details stay in the log
