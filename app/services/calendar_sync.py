"""Makes the Google calendars match the database, one month at a time.

The club calendar shows every class of the month; personal calendars show only the member's
upcoming bookings. Anything edited directly in Google Calendar is overwritten on sync.
"""

from dataclasses import dataclass

from sqlalchemy import select

from app.db.models import Booking, BookingStatus, ClassStatus, Member, SeededMonth, StudioClass
from app.policy import INACTIVE_STATUSES
from app.services.context import ServiceContext
from app.services.schedule import ScheduleService, month_bounds


@dataclass(frozen=True)
class SyncResult:
    """How many classes and personal calendars a sync updated."""
    classes: int
    member_calendars: int


class CalendarSyncService:
    """Makes the Google calendars match the database (the source of truth) for a month."""

    def __init__(self, ctx: ServiceContext, schedule: ScheduleService):
        """Bind the service to the request's context, database session and schedule."""
        self.ctx = ctx
        self.db = ctx.db
        self.schedule = schedule

    def sync_month(self, year: int, month: int) -> SyncResult:
        """Make the club calendar and every live member's calendar match the database for one month.

        The month's timetable is seeded first if needed. Only upcoming bookings are written to personal calendars.
        """
        self.schedule.ensure_month_seeded(year, month)
        start, end = month_bounds(year, month)
        active_classes = [c for c in self.schedule.classes_in_month(year, month) if c.status == ClassStatus.ACTIVE]
        self.ctx.calendar.sync_club_calendar(start, end, active_classes)

        upcoming_from = max(start, self.ctx.now())
        members = self._members_with_calendar()
        if upcoming_from < end:
            bookings_by_member: dict[int, list[Booking]] = {member.id: [] for member in members}
            for booking in self._confirmed_bookings(upcoming_from, end):
                bookings_by_member.setdefault(booking.member_pk, []).append(booking)
            for member in members:
                self.ctx.calendar.sync_member_calendar(member.calendar_id, upcoming_from, end, bookings_by_member[member.id])

        seeded = self.db.get(SeededMonth, f"{year:04d}-{month:02d}")
        seeded.calendars_synced_at = self.ctx.now()
        self.db.commit()
        return SyncResult(classes=len(active_classes), member_calendars=len(members))

    def sync_current_month_if_due(self) -> bool:
        """Run the monthly synchronization once, at the start of each month."""
        today = self.ctx.today()
        self.schedule.ensure_month_seeded(today.year, today.month)
        seeded = self.db.get(SeededMonth, f"{today.year:04d}-{today.month:02d}")
        if seeded.calendars_synced_at and seeded.calendars_synced_at.date().replace(day=1) == today.replace(day=1):
            return False
        self.sync_month(today.year, today.month)
        return True

    def purge_past_member_events(self) -> None:
        """Members' personal calendars only show upcoming classes."""
        for member in self._members_with_calendar():
            self.ctx.calendar.delete_past_member_events(member.calendar_id, self.ctx.now())

    def _members_with_calendar(self) -> list[Member]:
        """Live members who have a personal calendar."""
        return list(
            self.db.scalars(select(Member).where(Member.calendar_id.is_not(None), Member.status.not_in(INACTIVE_STATUSES)))
        )

    def _confirmed_bookings(self, start, end) -> list[Booking]:
        """Confirmed bookings of classes that start between start and end."""
        return list(
            self.db.scalars(
                select(Booking)
                .join(StudioClass)
                .where(
                    Booking.status == BookingStatus.CONFIRMED,
                    StudioClass.starts_at >= start,
                    StudioClass.starts_at < end,
                )
            )
        )
