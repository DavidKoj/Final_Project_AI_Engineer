"""Club-local time. All datetimes stored in the database are naive and in the club's timezone."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.config import settings


def club_now() -> datetime:
    """Return the current club-local time as a naive datetime (to the second)."""
    return datetime.now(ZoneInfo(settings.google_calendar_timezone)).replace(tzinfo=None, microsecond=0)


def club_today() -> date:
    """Return today's date in the club's time zone."""
    return club_now().date()
