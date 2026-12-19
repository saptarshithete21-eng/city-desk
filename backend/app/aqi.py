"""India's Air Quality Index, calculated from pollutant levels using the CPCB (2014) method.

Open-Meteo only offers US and European AQI, which use different scales, so a CPCB category
cannot be quoted against them. These functions are pure: no database and no network.

Breakpoints: https://ies.gov.in/arthapedia/concept/national-air-quality-index
Checked on 19 December 2026 against the table in CPCB's own report, "National Air Quality Index"
(https://app.cpcbccr.com/ccr_docs/FINAL-REPORT_AQI_.pdf): all six pollutants match.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

# Upper edge of the Good, Satisfactory, Moderate, Poor and Very Poor bands.
# Micrograms per cubic metre, except CO, which is in milligrams.
BREAKPOINTS: dict[str, tuple[float, ...]] = {
    "pm2_5": (30, 60, 90, 120, 250),
    "pm10": (50, 100, 250, 350, 430),
    "no2": (40, 80, 180, 280, 400),
    "so2": (40, 80, 380, 800, 1600),
    "o3": (50, 100, 168, 208, 748),
    "co": (1, 2, 10, 17, 34),
}
INDEX_EDGES = (50, 100, 200, 300, 400)
CATEGORIES = ("Good", "Satisfactory", "Moderate", "Poor", "Very Poor", "Severe")
MAX_AQI = 500

LABELS = {"pm2_5": "PM2.5", "pm10": "PM10", "no2": "NO2", "so2": "SO2", "o3": "O3", "co": "CO"}
PARTICULATES = {"pm2_5", "pm10"}
EIGHT_HOUR_POLLUTANTS = {"o3", "co"}

MIN_HOURS = 16
MIN_POLLUTANTS = 3
# CPCB does not say how complete an 8-hour window must be; 6 of 8 hours is our choice.
WINDOW_HOURS = 8
MIN_WINDOW_HOURS = 6


@dataclass(frozen=True)
class AqiResult:
    aqi: int
    category: str
    main_pollutant: str


def sub_index(pollutant: str, level: float) -> float:
    """Place a pollutant level on the 0-500 scale by straight-line interpolation in its band."""
    low_level, low_index = 0.0, 0.0
    slope = 0.0
    for high_level, high_index in zip(BREAKPOINTS[pollutant], INDEX_EDGES, strict=True):
        slope = (high_index - low_index) / (high_level - low_level)
        if level <= high_level:
            return low_index + (level - low_level) * slope
        low_level, low_index = high_level, high_index
    # Severe has no published upper limit. We continue the Very Poor slope and stop at 500.
    return min(low_index + (level - low_level) * slope, MAX_AQI)


def category_for(aqi: int) -> str:
    for edge, category in zip(INDEX_EDGES, CATEGORIES, strict=False):
        if aqi <= edge:
            return category
    return CATEGORIES[-1]


def _representative_level(pollutant: str, values: Sequence[float | None]) -> float | None:
    """The 24-hour average, or the worst 8-hour average for O3 and CO."""
    known = [v for v in values if v is not None]
    if len(known) < MIN_HOURS:
        return None
    if pollutant not in EIGHT_HOUR_POLLUTANTS:
        return sum(known) / len(known)

    averages = []
    for start in range(len(values) - WINDOW_HOURS + 1):
        window = [v for v in values[start : start + WINDOW_HOURS] if v is not None]
        if len(window) >= MIN_WINDOW_HOURS:
            averages.append(sum(window) / len(window))
    return max(averages, default=None)


def calculate_aqi(readings: Sequence[Mapping[str, float | None]]) -> AqiResult | None:
    """AQI for 24 consecutive hourly readings, or None when CPCB's data rules are not met.

    Levels are in micrograms per cubic metre, as Open-Meteo sends them. A missing hour must be
    present as a reading of None values, so that 8-hour windows cover eight real hours.
    """
    scores: dict[str, float] = {}
    for pollutant in BREAKPOINTS:
        level = _representative_level(pollutant, [r[pollutant] for r in readings])
        if level is None:
            continue
        if pollutant == "co":
            level /= 1000  # micrograms to milligrams
        scores[pollutant] = sub_index(pollutant, level)

    if len(scores) < MIN_POLLUTANTS or not PARTICULATES & scores.keys():
        return None

    worst = max(scores, key=scores.__getitem__)
    # A half goes up, as people expect. Python's round() would turn 50.5 into 50.
    aqi = math.floor(scores[worst] + 0.5)
    return AqiResult(aqi=aqi, category=category_for(aqi), main_pollutant=LABELS[worst])


def hours_ending_at(end: datetime) -> list[datetime]:
    """The last 24 whole UTC hours, oldest first. Open-Meteo readings fall on whole UTC hours."""
    last = end.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return [last - timedelta(hours=back) for back in range(23, -1, -1)]


def aqi_ending_at(
    end: datetime, readings: Mapping[datetime, Mapping[str, float | None]]
) -> AqiResult | None:
    """AQI for the 24 hours up to `end`, from readings keyed by UTC hour. Gaps are allowed."""
    no_reading = dict.fromkeys(BREAKPOINTS)
    return calculate_aqi([readings.get(hour, no_reading) for hour in hours_ending_at(end)])
