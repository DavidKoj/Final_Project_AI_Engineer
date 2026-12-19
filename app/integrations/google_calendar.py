"""Google Calendar gateway (implements services.CalendarGateway).

Event IDs are derived from database IDs (club: cpclass<id>, personal: cpbook<id>), so syncing a
month only needs the list of classes or bookings that should exist.
"""

import logging
import os
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from google.oauth2 import service_account
from googleapiclient.discovery import build

from app.config import settings
from app.db.models import Booking, StudioClass
from app.services.context import CalendarGateway, NoCalendar

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/calendar"]
BOT_NOTE = "Bookings are managed only through the Country Park Telegram bot."


def club_event_id(studio_class: StudioClass) -> str:
    """The club-calendar event ID of a class (derived from the class ID, so syncing is idempotent)."""
    return f"cpclass{studio_class.id:08d}"


def member_event_id(booking: Booking) -> str:
    """The personal-calendar event ID of a booking (derived from the booking ID)."""
    return f"cpbook{booking.id:08d}"


def _status(error: Exception) -> Optional[int]:
    """HTTP status of a Google API error (None for network errors)."""
    return getattr(getattr(error, "resp", None), "status", None)


class GoogleCalendarGateway:
    """CalendarGateway implementation over the Google Calendar API, authenticated with a service account.

    Every method logs failures instead of raising, so a calendar problem never undoes a database change.
    """

    def __init__(self, service_account_file: str, club_calendar_id: str, timezone: str):
        """Authenticate with the service account key and build the Calendar API client."""
        credentials = service_account.Credentials.from_service_account_file(service_account_file, scopes=SCOPES)
        self._api = build("calendar", "v3", credentials=credentials, cache_discovery=False)
        self._club_calendar_id = club_calendar_id
        self._timezone = timezone

    @classmethod
    def from_settings(cls) -> CalendarGateway:
        """The gateway described by the settings, or NoCalendar when calendars are disabled or the key file is missing.
        """
        if not (settings.enable_google_calendar and os.path.exists(settings.google_service_account_file)):
            logger.info("Google Calendar is disabled; calendar operations are skipped.")
            return NoCalendar()
        return cls(settings.google_service_account_file, settings.club_schedule_calendar_id, settings.google_calendar_timezone)

    # --- Personal calendars ---
    def create_member_calendar(self, member_name: str, email: str) -> Optional[str]:
        """Create a personal calendar titled with the member name and share it (read-only) with the member."""
        try:
            calendar = self._api.calendars().insert(
                body={"summary": member_name, "description": f"Country Park studio bookings. {BOT_NOTE}", "timeZone": self._timezone}
            ).execute()
            self._api.acl().insert(
                calendarId=calendar["id"],
                body={"role": "reader", "scope": {"type": "user", "value": email}},
                sendNotifications=True,
            ).execute()
            return calendar["id"]
        except Exception:
            logger.exception("Could not create the personal calendar for %s", member_name)
            return None

    def delete_member_calendar(self, calendar_id: str) -> None:
        """Delete a member's personal calendar."""
        self._quietly(lambda: self._api.calendars().delete(calendarId=calendar_id).execute())

    def upsert_member_event(self, calendar_id: str, booking: Booking) -> None:
        """Create or update the event of a booking in the member's calendar."""
        self._upsert(calendar_id, member_event_id(booking), self._member_event(booking))

    def delete_member_event(self, calendar_id: str, booking: Booking) -> None:
        """Remove the event of a booking from the member's calendar."""
        self._delete(calendar_id, member_event_id(booking))

    def sync_member_calendar(self, calendar_id: str, start: datetime, end: datetime, bookings: Iterable[Booking]) -> None:
        """Make a member's calendar show exactly these bookings between start and end."""
        self._sync(calendar_id, start, end, {member_event_id(b): self._member_event(b) for b in bookings})

    def delete_past_member_events(self, calendar_id: str, before: datetime) -> None:
        """Remove the member calendar's events that ended before the given time."""
        for event_id in self._event_ids(calendar_id, time_max=before):
            self._delete(calendar_id, event_id)

    # --- Club schedule calendar ---
    def upsert_club_event(self, studio_class: StudioClass) -> None:
        """Create or update the event of a class in the club calendar."""
        if self._club_calendar_id:
            self._upsert(self._club_calendar_id, club_event_id(studio_class), self._club_event(studio_class))

    def delete_club_event(self, studio_class: StudioClass) -> None:
        """Remove the event of a class from the club calendar."""
        if self._club_calendar_id:
            self._delete(self._club_calendar_id, club_event_id(studio_class))

    def sync_club_calendar(self, start: datetime, end: datetime, classes: Iterable[StudioClass]) -> None:
        """Make the club calendar show exactly these classes between start and end."""
        if self._club_calendar_id:
            self._sync(self._club_calendar_id, start, end, {club_event_id(c): self._club_event(c) for c in classes})

    # --- Event bodies ---
    def _club_event(self, studio_class: StudioClass) -> dict[str, Any]:
        """The club-calendar event of a class, with its free spots and bookings."""
        spots = "Full" if studio_class.available_spots == 0 else f"{studio_class.available_spots} spots left"
        return self._event(
            studio_class,
            summary=f"{studio_class.class_name} · {spots}",
            description=(
                f"Class #{studio_class.id}\nInstructor: {studio_class.instructor}\n"
                f"Booked: {studio_class.booked_count}/{studio_class.capacity}\n{BOT_NOTE}"
            ),
        )

    def _member_event(self, booking: Booking) -> dict[str, Any]:
        """The personal-calendar event of a booking."""
        studio_class = booking.studio_class
        return self._event(
            studio_class,
            summary=f"{studio_class.class_name} ({studio_class.room})",
            description=f"Class #{studio_class.id}\nInstructor: {studio_class.instructor}\n{BOT_NOTE}",
        )

    def _event(self, studio_class: StudioClass, summary: str, description: str) -> dict[str, Any]:
        """The common Google Calendar event body of a class."""
        return {
            "summary": summary,
            "description": description,
            "location": f"Country Park - {studio_class.room}",
            "start": {"dateTime": self._rfc3339(studio_class.starts_at), "timeZone": self._timezone},
            "end": {"dateTime": self._rfc3339(studio_class.ends_at), "timeZone": self._timezone},
            "status": "confirmed",
            "guestsCanInviteOthers": False,
            "guestsCanModify": False,
        }

    # --- Low-level helpers ---
    def _rfc3339(self, moment: datetime) -> str:
        """Format a club-time datetime as RFC 3339 in the calendar's time zone."""
        return moment.replace(tzinfo=ZoneInfo(self._timezone)).isoformat()

    def _upsert(self, calendar_id: str, event_id: str, body: dict[str, Any]) -> None:
        """Update the event, creating it if missing (updating also revives a deleted event ID)."""
        events = self._api.events()
        try:
            events.update(calendarId=calendar_id, eventId=event_id, body=body).execute()
        except Exception as error:
            if _status(error) != 404:
                logger.warning("Calendar update %s failed: %s", event_id, error)
                return
            self._quietly(lambda: events.insert(calendarId=calendar_id, body={**body, "id": event_id}).execute())

    def _delete(self, calendar_id: str, event_id: str) -> None:
        """Delete an event; an event that is already gone is not an error."""
        try:
            self._api.events().delete(calendarId=calendar_id, eventId=event_id).execute()
        except Exception as error:
            if _status(error) not in (404, 410):
                logger.warning("Calendar delete %s failed: %s", event_id, error)

    def _sync(self, calendar_id: str, start: datetime, end: datetime, expected: dict[str, dict[str, Any]]) -> None:
        """Make the calendar between start and end contain exactly the expected events."""
        for event_id in self._event_ids(calendar_id, time_min=start, time_max=end) - expected.keys():
            self._delete(calendar_id, event_id)
        for event_id, body in expected.items():
            self._upsert(calendar_id, event_id, body)

    def _event_ids(self, calendar_id: str, time_min: Optional[datetime] = None, time_max: Optional[datetime] = None) -> set[str]:
        """The IDs of the calendar's events, optionally limited to a time range (all result pages)."""
        query: dict[str, Any] = {"calendarId": calendar_id, "singleEvents": True, "maxResults": 2500}
        if time_min:
            query["timeMin"] = self._rfc3339(time_min)
        if time_max:
            query["timeMax"] = self._rfc3339(time_max)
        ids: set[str] = set()
        try:
            while True:
                page = self._api.events().list(**query).execute()
                ids.update(item["id"] for item in page.get("items", []))
                if not page.get("nextPageToken"):
                    return ids
                query["pageToken"] = page["nextPageToken"]
        except Exception:
            logger.exception("Could not list events of calendar %s", calendar_id)
            return ids

    @staticmethod
    def _quietly(call) -> None:
        """Run an API call and log any failure instead of raising."""
        try:
            call()
        except Exception as error:
            logger.warning("Calendar call failed: %s", error)
