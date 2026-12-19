from datetime import UTC, date, datetime

import pytest

from app.aqi import (
    BREAKPOINTS,
    aqi_ending_at,
    calculate_aqi,
    category_for,
    hours_ending_at,
    sub_index,
)
from app.clock import end_of_day, last_completed_day

# Expected values are worked out by hand from the CPCB table, not copied from the code's output.


def hours(**levels):
    """24 identical hourly readings; pollutants not named are missing."""
    names = ("pm2_5", "pm10", "no2", "so2", "o3", "co")
    return [{n: levels.get(n) for n in names} for _ in range(24)]


@pytest.mark.parametrize(
    ("pollutant", "level", "expected"),
    [
        ("pm2_5", 15, 25),  # halfway through 0-30 -> halfway through 0-50
        ("pm2_5", 45, 75),  # halfway through 30-60 -> 50-100
        ("pm2_5", 75, 150),  # halfway through 60-90 -> 100-200
        ("pm10", 175, 150),  # halfway through 100-250 -> 100-200
        ("pm10", 300, 250),  # halfway through 250-350 -> 200-300
        ("no2", 130, 150),
        ("so2", 230, 150),
        ("o3", 134, 150),
        ("co", 6, 150),  # mg/m3
        ("pm2_5", 0, 0),
    ],
)
def test_hand_worked_sub_indexes(pollutant, level, expected):
    assert sub_index(pollutant, level) == pytest.approx(expected)


@pytest.mark.parametrize("pollutant", BREAKPOINTS)
def test_each_band_edge_lands_on_the_band_limit(pollutant):
    for level, expected in zip(BREAKPOINTS[pollutant], (50, 100, 200, 300, 400), strict=True):
        assert sub_index(pollutant, level) == pytest.approx(expected)


def test_severe_continues_the_slope_then_stops_at_500():
    assert sub_index("pm2_5", 315) == pytest.approx(450)  # 65 of 130 above 250
    assert sub_index("pm2_5", 5000) == 500


@pytest.mark.parametrize(
    ("aqi", "category"),
    [
        (0, "Good"), (50, "Good"),
        (51, "Satisfactory"), (100, "Satisfactory"),
        (101, "Moderate"), (200, "Moderate"),
        (201, "Poor"), (300, "Poor"),
        (301, "Very Poor"), (400, "Very Poor"),
        (401, "Severe"), (500, "Severe"),
    ],
)  # fmt: skip
def test_category_boundaries(aqi, category):
    assert category_for(aqi) == category


def test_worst_pollutant_sets_the_aqi():
    result = calculate_aqi(hours(pm2_5=75, pm10=50, no2=40, so2=40, o3=50, co=1000))
    assert (result.aqi, result.category, result.main_pollutant) == (150, "Moderate", "PM2.5")


def test_co_is_converted_from_micrograms_to_milligrams():
    # 6000 ug/m3 = 6 mg/m3 -> 150. Without the conversion this would be 500.
    result = calculate_aqi(hours(pm2_5=15, pm10=25, co=6000))
    assert (result.aqi, result.main_pollutant) == (150, "CO")


def test_ozone_uses_the_worst_8_hours_not_the_daily_average():
    readings = hours(pm2_5=15, pm10=25, o3=10)
    for reading in readings[10:18]:
        reading["o3"] = 134
    result = calculate_aqi(readings)
    assert (result.aqi, result.main_pollutant) == (150, "O3")


def test_one_reading_does_not_count_as_an_8_hour_average():
    readings = hours(pm2_5=15, pm10=25)
    for reading in readings[:15]:
        reading["o3"] = 10
    readings[23]["o3"] = 700  # alone in the last 8 hours, so that window is ignored
    result = calculate_aqi(readings)
    assert (result.aqi, result.category) == (25, "Good")


def test_sixteen_hours_is_enough_and_fifteen_is_not():
    readings = hours(pm2_5=75, pm10=25, no2=20, so2=20)
    for reading in readings[16:]:
        reading["pm2_5"] = None
    assert calculate_aqi(readings).main_pollutant == "PM2.5"
    readings[15]["pm2_5"] = None
    assert calculate_aqi(readings).main_pollutant != "PM2.5"


def test_no_aqi_without_particulates():
    assert calculate_aqi(hours(no2=300, so2=300, o3=150, co=9000)) is None


def test_no_aqi_with_only_two_pollutants():
    assert calculate_aqi(hours(pm2_5=200, pm10=300)) is None


def test_no_aqi_without_readings():
    assert calculate_aqi([]) is None


def test_a_half_rounds_up():
    # PM10 of 50.5 all day is a sub-index of exactly 50.5: shown as 51, Satisfactory.
    # Python's round() goes to the even number, which would give 50, Good.
    result = calculate_aqi(hours(pm10=50.5, pm2_5=1, no2=1))
    assert (result.aqi, result.category) == (51, "Satisfactory")


def test_category_matches_the_rounded_number_shown():
    # PM2.5 of 60.2 gives 100.67, shown as 101, so it must say Moderate.
    result = calculate_aqi(hours(pm2_5=60.2, pm10=1, no2=1))
    assert (result.aqi, result.category) == (101, "Moderate")


def test_an_indian_day_is_24_readings_from_half_past_midnight():
    # Readings fall on whole UTC hours, which are half past the hour in India.
    day = hours_ending_at(end_of_day(date(2026, 12, 18)))
    assert len(day) == 24
    assert day[0] == datetime(2026, 12, 17, 19, tzinfo=UTC)  # 00:30 on the 18th in India
    assert day[-1] == datetime(2026, 12, 18, 18, tzinfo=UTC)  # 23:30 on the 18th in India


def test_the_last_completed_day_follows_indian_midnight():
    assert last_completed_day(datetime(2026, 12, 18, 18, 29, tzinfo=UTC)) == date(2026, 12, 17)
    assert last_completed_day(datetime(2026, 12, 18, 18, 30, tzinfo=UTC)) == date(2026, 12, 18)


def test_hours_missing_from_the_database_count_as_missing():
    end = datetime(2026, 12, 18, 18, tzinfo=UTC)
    readings = dict(zip(hours_ending_at(end), hours(pm2_5=75, pm10=25, no2=20), strict=True))
    assert aqi_ending_at(end, readings).aqi == 150
    for hour in hours_ending_at(end)[:9]:
        del readings[hour]
    assert aqi_ending_at(end, readings) is None  # 15 hours left
