"""Dates and times. All five cities share one time zone, so a day is an Indian calendar day."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
MAX_RANGE_DAYS = 366  # the longest period one request may ask for


def utc_now() -> datetime:
    return datetime.now(UTC)


def today_in_india(now: datetime) -> date:
    return now.astimezone(IST).date()


def last_completed_day(now: datetime) -> date:
    """Yesterday in India. Today is never complete, because its later hours are a forecast."""
    return today_in_india(now) - timedelta(days=1)


def end_of_day(day: date) -> datetime:
    return datetime.combine(day, time(23, 59, 59), IST)
