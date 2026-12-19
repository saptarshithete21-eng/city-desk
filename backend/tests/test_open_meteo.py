"""The Open-Meteo client, against a fake server. Nothing here uses the network or really sleeps."""

from datetime import UTC, date, datetime

import httpx
import pytest

from app import open_meteo
from app.open_meteo import OpenMeteoError, fetch_air, fetch_weather

NAGPUR = {"id": 1, "latitude": 21.1458, "longitude": 79.0882}
DELHI = {"id": 4, "latitude": 28.6139, "longitude": 77.209}
CITIES = [NAGPUR, DELHI]
START, END = date(2026, 12, 17), date(2026, 12, 18)


def weather_body():
    """A real answer for Nagpur and Delhi, cut down to the parts we read."""
    return [
        {
            "daily": {
                "time": ["2026-12-17", "2026-12-18"],
                "temperature_2m_max": [29.8, 27.7],
                "temperature_2m_min": [18.8, 16.7],
                "temperature_2m_mean": [24.2, 22.2],
                "relative_humidity_2m_mean": [56, 45],
                "precipitation_sum": [0.0, 0.0],
                "wind_speed_10m_max": [12.1, 11.5],
            }
        },
        {
            "location_id": 1,
            "daily": {
                "time": ["2026-12-17", "2026-12-18"],
                "temperature_2m_max": [19.1, 18.9],
                "temperature_2m_min": [8.6, 9.2],
                "temperature_2m_mean": [13.8, 13.5],
                "relative_humidity_2m_mean": [72, 68],
                "precipitation_sum": [0.0, 0.0],
                "wind_speed_10m_max": [8.6, 12.3],
            },
        },
    ]


class FakeServer:
    """Gives the listed answers one after another. An exception is raised instead of returned."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def ok():
    return httpx.Response(200, json=weather_body())


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """Records how long the client would have slept between attempts."""
    recorded = []

    async def record(seconds):
        recorded.append(seconds)

    monkeypatch.setattr(open_meteo, "sleep", record)
    return recorded


async def test_weather_becomes_one_row_per_city_and_day():
    server = FakeServer(ok())
    assert await fetch_weather(server.client, CITIES, START, END) == [
        (1, date(2026, 12, 17), 29.8, 18.8, 24.2, 56, 0.0, 12.1),
        (1, date(2026, 12, 18), 27.7, 16.7, 22.2, 45, 0.0, 11.5),
        (4, date(2026, 12, 17), 19.1, 8.6, 13.8, 72, 0.0, 8.6),
        (4, date(2026, 12, 18), 18.9, 9.2, 13.5, 68, 0.0, 12.3),
    ]


async def test_all_cities_go_into_one_request_for_indian_days():
    server = FakeServer(ok())
    await fetch_weather(server.client, CITIES, START, END)
    (request,) = server.requests
    assert dict(request.url.params) == {
        "latitude": "21.1458,28.6139",
        "longitude": "79.0882,77.209",
        "daily": "temperature_2m_max,temperature_2m_min,temperature_2m_mean,"
        "relative_humidity_2m_mean,precipitation_sum,wind_speed_10m_max",
        "timezone": "Asia/Kolkata",
        "start_date": "2026-12-17",
        "end_date": "2026-12-18",
    }


async def test_air_becomes_one_row_per_city_and_utc_hour():
    hourly = {
        "time": [f"2026-12-18T{hour:02}:00" for hour in range(24)],
        "pm2_5": [100 + hour for hour in range(24)],
        "pm10": [200] * 24,
        "nitrogen_dioxide": [30] * 24,
        "sulphur_dioxide": [40] * 24,
        "ozone": [50] * 24,
        "carbon_monoxide": [600] * 23 + [None],
    }
    # One city comes back as an object, not as a list of one.
    server = FakeServer(httpx.Response(200, json={"hourly": hourly}))
    rows = await fetch_air(server.client, [NAGPUR], END, END)
    assert len(rows) == 24
    assert rows[0] == (1, datetime(2026, 12, 18, 0, tzinfo=UTC), 100, 200, 30, 40, 50, 600)
    assert rows[23] == (1, datetime(2026, 12, 18, 23, tzinfo=UTC), 123, 200, 30, 40, 50, None)
    assert server.requests[0].url.params["timezone"] == "UTC"


@pytest.mark.parametrize(
    "problem",
    [
        httpx.ReadTimeout("too slow"),
        httpx.ConnectError("no network"),
        httpx.RemoteProtocolError("hung up"),
        httpx.Response(429, json={"error": True, "reason": "Minutely limit exceeded"}),
        httpx.Response(500),
        httpx.Response(503, text="<html>Service unavailable</html>"),
    ],
    ids=["timeout", "no connection", "hung up", "429", "500", "503"],
)
async def test_passing_problems_are_retried_and_logged(problem, waits, caplog):
    server = FakeServer(problem, ok())
    rows = await fetch_weather(server.client, CITIES, START, END)
    assert len(rows) == 4
    assert len(server.requests) == 2
    assert len(waits) == 1
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "attempt 1 of 5 failed" in caplog.text


@pytest.mark.parametrize(("pick", "expected"), [(min, [1, 2, 4, 8]), (max, [3, 6, 12, 24])])
async def test_waits_double_and_vary_by_half_either_way(monkeypatch, waits, pick, expected):
    # The middle of each range is 2, 4, 8 and 16 seconds.
    monkeypatch.setattr(open_meteo.random, "uniform", lambda low, high: pick(low, high))
    server = FakeServer(*[httpx.Response(503) for _ in range(4)], ok())
    await fetch_weather(server.client, CITIES, START, END)
    assert waits == expected


async def test_gives_up_after_five_attempts(waits):
    server = FakeServer(*[httpx.Response(503, text="overloaded") for _ in range(6)])
    with pytest.raises(OpenMeteoError, match="Gave up after 5 attempts.*HTTP 503: overloaded"):
        await fetch_weather(server.client, CITIES, START, END)
    assert len(server.requests) == 5
    assert len(waits) == 4


async def test_a_refused_request_fails_at_once_with_the_reason(waits):
    reason = "Parameter 'end_date' is out of allowed range from 2026-09-17 to 2027-01-03"
    server = FakeServer(httpx.Response(400, json={"error": True, "reason": reason}), ok())
    with pytest.raises(OpenMeteoError) as raised:
        await fetch_weather(server.client, CITIES, START, END)
    assert str(raised.value) == f"HTTP 400: {reason}"
    assert len(server.requests) == 1
    assert waits == []


def lose_a_city(body):
    del body[1]


def lose_a_section(body):
    del body[0]["daily"]


def lose_a_variable(body):
    del body[1]["daily"]["precipitation_sum"]


def lose_a_value(body):
    body[1]["daily"]["wind_speed_10m_max"].pop()


def lose_every_day(body):
    for name in body[0]["daily"]:
        body[0]["daily"][name] = []


def send_other_days(body):
    body[0]["daily"]["time"] = ["2026-12-16", "2026-12-17"]


def send_a_list_as_a_section(body):
    body[0]["daily"] = []


def send_null_for_a_variable(body):
    body[1]["daily"]["precipitation_sum"] = None


def send_text_for_a_value(body):
    body[1]["daily"]["temperature_2m_max"][0] = "19.1"


def send_true_for_a_value(body):
    body[0]["daily"]["relative_humidity_2m_mean"][1] = True


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lose_a_city, "Asked for 2 cities but got 1"),
        (lose_a_section, "daily times are not the ones we asked for"),
        (lose_a_variable, "precipitation_sum is missing"),
        (lose_a_value, "wind_speed_10m_max has 1 values for 2 times"),
        (lose_every_day, "daily times are not the ones we asked for"),
        (send_other_days, "daily times are not the ones we asked for"),
        (send_a_list_as_a_section, "daily times are not the ones we asked for"),
        (send_null_for_a_variable, "precipitation_sum is missing"),
        (send_text_for_a_value, "temperature_2m_max has a value that is not a number"),
        (send_true_for_a_value, "relative_humidity_2m_mean has a value that is not a number"),
    ],
)
async def test_unusable_answers_are_rejected(damage, message, waits):
    body = weather_body()
    damage(body)
    server = FakeServer(httpx.Response(200, json=body))
    with pytest.raises(OpenMeteoError, match=message):
        await fetch_weather(server.client, CITIES, START, END)
    assert waits == []


async def test_an_answer_that_is_not_json_fails_at_once(waits):
    # What a Wi-Fi login page looks like to the client: status 200, but a web page.
    server = FakeServer(httpx.Response(200, text="<html>Sign in to Wi-Fi</html>"))
    with pytest.raises(OpenMeteoError, match="The answer was not JSON"):
        await fetch_weather(server.client, CITIES, START, END)
    assert len(server.requests) == 1
    assert waits == []


async def test_a_missing_value_stays_missing():
    # Open-Meteo sends null where it has no data. It is stored as NULL, never as 0.
    body = weather_body()
    body[0]["daily"]["precipitation_sum"][0] = None
    server = FakeServer(httpx.Response(200, json=body))
    rows = await fetch_weather(server.client, CITIES, START, END)
    assert rows[0] == (1, date(2026, 12, 17), 29.8, 18.8, 24.2, 56, None, 12.1)
