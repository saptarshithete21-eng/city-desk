"""Dates and times. All five cities share one time zone, so a day is an Indian calendar day."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def utc_now() -> datetime:
    return datetime.now(UTC)


def last_completed_day(now: datetime) -> date:
    """Yesterday in India. Today is never complete, because its later hours are a forecast."""
    return now.astimezone(IST).date() - timedelta(days=1)


def end_of_day(day: date) -> datetime:
    return datetime.combine(day, time(23, 59, 59), IST)
