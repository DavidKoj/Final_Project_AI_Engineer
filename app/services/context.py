"""Shared dependencies of all services, and the interfaces of the outside world they talk to."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional, Protocol

from sqlalchemy.orm import Session

from app.clock import club_now
from app.db.models import Booking, Member, StudioClass


class ServiceError(Exception):
    """A business rule rejected the request. The message is written for the end user."""


class CalendarGateway(Protocol):
    """Google Calendar operations. Event IDs derive from class and booking IDs, so the database
    stays the single source of truth. Implementations must never raise; failures are logged."""

    def create_member_calendar(self, member_name: str, email: str) -> Optional[str]:
        """Create a personal calendar shared read-only with the member; return its ID, or None if unavailable."""
        ...

    def delete_member_calendar(self, calendar_id: str) -> None:
        """Delete a member's personal calendar."""
        ...

    def upsert_member_event(self, calendar_id: str, booking: Booking) -> None:
        """Create or update the event of a booking in the member's calendar."""
        ...

    def delete_member_event(self, calendar_id: str, booking: Booking) -> None:
        """Remove the event of a booking from the member's calendar."""
        ...

    def upsert_club_event(self, studio_class: StudioClass) -> None:
        """Create or update the event of a studio class in the club calendar."""
        ...

    def delete_club_event(self, studio_class: StudioClass) -> None:
        """Remove the event of a studio class from the club calendar."""
        ...

    def sync_club_calendar(self, start: datetime, end: datetime, classes: Iterable[StudioClass]) -> None:
        """Make the club calendar between start and end show exactly these classes."""

    def sync_member_calendar(self, calendar_id: str, start: datetime, end: datetime, bookings: Iterable[Booking]) -> None:
        """Make a personal calendar between start and end show exactly these bookings."""

    def delete_past_member_events(self, calendar_id: str, before: datetime) -> None:
        """Remove the member calendar's events that ended before the given time."""
        ...


class Notifier(Protocol):
    """Email and Telegram delivery. Implementations return False instead of raising."""

    def send_email(self, to: str, subject: str, body: str) -> bool:
        """Send an email; return True if it was sent."""
        ...

    def send_telegram(self, chat_id: str, text: str) -> bool:
        """Send a Telegram message; return True if it was sent."""
        ...


class NoCalendar:
    """Calendar gateway used when Google Calendar is disabled: every operation is a no-op."""

    def create_member_calendar(self, member_name: str, email: str) -> Optional[str]:
        """No calendar is created, so the member has no calendar ID."""
        return None

    def __getattr__(self, _name: str) -> Callable[..., None]:
        """Answer every other calendar operation with a function that does nothing."""
        return lambda *args, **kwargs: None


@dataclass
class ServiceContext:
    """Everything a service needs for one unit of work: the database session, the integrations and the clock.

    One context is created per request (see app.runtime.services_scope) and shared by all services of that request.
    """
    db: Session
    calendar: CalendarGateway
    notifier: Notifier
    clock: Callable[[], datetime] = club_now
    # When True, one-time codes are returned to the caller so the bot can show them (local development only).
    expose_otp_codes: bool = False

    def now(self) -> datetime:
        """The current club time (taken from the injected clock)."""
        return self.clock()

    def today(self) -> date:
        """The current club date (taken from the injected clock)."""
        return self.clock().date()

    def notify_member(self, member: Member, subject: str, body: str) -> None:
        """Email the member and message every Telegram account linked to the plan."""
        self.notifier.send_email(member.email, subject, f"Hello {member.full_name} ({member.member_id}),\n\n{body}")
        for link in member.telegram_links:
            self.notifier.send_telegram(link.telegram_user_id, f"{subject}\n\n{body}")
