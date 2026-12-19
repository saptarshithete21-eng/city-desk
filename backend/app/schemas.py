"""The shape of every API response. FastAPI checks responses against these and documents them."""

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, StringConstraints

from app.extraction import Extraction

# Open-Meteo's licence (CC BY 4.0) asks for a link wherever its data is shown.
WEATHER_SOURCE = "Weather data by Open-Meteo.com (https://open-meteo.com), from weather models"
AQI_SOURCE = (
    "Calculated by City Desk from Open-Meteo.com (https://open-meteo.com) data "
    "using the CPCB method. Not an official CPCB reading."
)

AqiStatus = Literal["ok", "insufficient_data"]


class City(BaseModel):
    slug: str
    name: str
    latitude: float
    longitude: float


class WeatherDay(BaseModel):
    date: date
    temp_max_c: float | None
    temp_min_c: float | None
    temp_mean_c: float | None
    humidity_mean_pct: float | None
    rain_mm: float | None
    wind_max_kmh: float | None


class WeatherResponse(BaseModel):
    city: str
    start: date
    end: date
    source: str = WEATHER_SOURCE
    days: list[WeatherDay]
    missing_dates: list[date]


class WeatherAverages(BaseModel):
    avg_temp_max_c: float | None
    avg_temp_min_c: float | None
    avg_temp_mean_c: float | None
    avg_humidity_pct: float | None
    total_rain_mm: float | None


class WeatherPeriod(WeatherAverages):
    start: date
    end: date
    days_with_data: int


class WeatherComparison(BaseModel):
    city: str
    source: str = WEATHER_SOURCE
    recent: WeatherPeriod
    previous: WeatherPeriod
    # Recent minus previous, so a positive temperature change means it got hotter.
    change: WeatherAverages


class AqiDay(BaseModel):
    date: date
    status: AqiStatus
    aqi: int | None
    category: str | None
    main_pollutant: str | None


class AqiResponse(BaseModel):
    city: str
    start: date
    end: date
    source: str = AQI_SOURCE
    days: list[AqiDay]
    missing_dates: list[date]


class CurrentAqi(BaseModel):
    city: str
    status: AqiStatus
    aqi: int | None
    category: str | None
    main_pollutant: str | None
    window_start: datetime
    window_end: datetime
    hours_with_data: int
    # Hours in the window that had not happened yet when the data was last loaded.
    forecast_hours: int
    source: str = AQI_SOURCE


class Health(BaseModel):
    status: Literal["ok", "degraded", "down"]
    database: Literal["ok", "down"]
    redis: Literal["ok", "down"]
    # Whether at least one LLM provider has an API key. It does not change `status`.
    llm: Literal["configured", "not_configured"]
    # The latest day loaded. If these stop moving forward, the worker needs a look.
    weather_latest: date | None
    aqi_latest: date | None


class LlmCheck(BaseModel):
    """The result of sending one fixed test prompt through the gateway."""

    reply: str
    provider: str
    model: str
    cached: bool
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int


class Question(BaseModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class LlmCall(BaseModel):
    step: str
    provider: str
    model: str
    cached: bool
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int


class Answer(BaseModel):
    """An answer and everything needed to check it by hand."""

    question: str
    # "abstained" means no answer was given, and `reason` says why.
    status: Literal["answered", "abstained"]
    reason: str | None
    answer: str
    # Who wrote the sentence: the model (it passed the checker), the Python template, or a
    # fixed sentence used when there is nothing to answer with.
    written_by: Literal["llm", "template", "fixed"]
    # The form the model filled in. None when its reply was not a valid form.
    form: Extraction | None
    # What the SQL tool returned. Every number and date in `answer` is in here.
    facts: dict[str, Any] | None
    source: str | None
    # What the checker found wrong with the model's sentence. Empty when it passed or when
    # the model was not asked.
    checker_rejected: list[str]
    steps: list[str]
    llm_calls: list[LlmCall]
