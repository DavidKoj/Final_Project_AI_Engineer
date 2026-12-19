"""Monthly studio timetable: seeding the recurring classes, slot rules and the members' booking window."""

import calendar
import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.models import ClassStatus, SeededMonth, StudioClass
from app.policy import (
    BOOKING_WINDOW_DAYS,
    CLASS_DURATION_MINUTES,
    DEFAULT_INSTRUCTOR,
    OPENING_HOURS,
    RECURRING_SCHEDULE,
    WEEKDAY_NAMES,
)
from app.services.context import ServiceContext, ServiceError

logger = logging.getLogger(__name__)


def month_bounds(year: int, month: int) -> tuple[datetime, datetime]:
    """Return [first moment of the month, first moment of the next month)."""
    start = datetime(year, month, 1)
    return start, start + timedelta(days=calendar.monthrange(year, month)[1])


def class_end(class_name: str, starts_at: datetime) -> datetime:
    """The end time of a class: its start plus the fixed duration of that class type."""
    return starts_at + timedelta(minutes=CLASS_DURATION_MINUTES[class_name])


class ScheduleService:
    """The studio timetable: slot rules, the classes of a month and seeding the booking window."""

    def __init__(self, ctx: ServiceContext):
        """Bind the service to the request's context and database session."""
        self.ctx = ctx
        self.db = ctx.db

    # --- Slot rules ---
    def slot_problem(self, room: str, starts_at: datetime, ends_at: datetime, exclude_class_id: Optional[int] = None) -> Optional[str]:
        """Describe why a class cannot take place in this slot, or return None when the slot is free."""
        opens, closes = OPENING_HOURS[starts_at.weekday()]
        if ends_at.date() != starts_at.date() or starts_at.time() < opens or ends_at.time() > closes:
            day = WEEKDAY_NAMES[starts_at.weekday()]
            return f"Classes on {day} must start and end within opening hours ({opens:%H:%M}-{closes:%H:%M})."
        overlap = select(StudioClass).where(
            StudioClass.room == room,
            StudioClass.status == ClassStatus.ACTIVE,
            StudioClass.starts_at < ends_at,
            StudioClass.ends_at > starts_at,
        )
        if exclude_class_id is not None:
            overlap = overlap.where(StudioClass.id != exclude_class_id)
        clash = self.db.scalars(overlap).first()
        return f"{room} is already taken at that time by {clash.label}." if clash else None

    def require_free_slot(self, room: str, starts_at: datetime, ends_at: datetime, exclude_class_id: Optional[int] = None) -> None:
        """Raise ServiceError if the room and time cannot host the class (see slot_problem)."""
        problem = self.slot_problem(room, starts_at, ends_at, exclude_class_id)
        if problem:
            raise ServiceError(problem)

    # --- Monthly seeding ---
    def ensure_month_seeded(self, year: int, month: int) -> list[StudioClass]:
        """Create the recurring timetable of a month exactly once. Returns the classes created now."""
        key = f"{year:04d}-{month:02d}"
        if self.db.get(SeededMonth, key):
            return []
        start, end = month_bounds(year, month)
        created: list[StudioClass] = []
        day = start
        while day < end:
            for recurring in RECURRING_SCHEDULE:
                if recurring.weekday != day.weekday():
                    continue
                starts_at = datetime.combine(day.date(), recurring.start)
                ends_at = class_end(recurring.class_name, starts_at)
                problem = self.slot_problem(recurring.room, starts_at, ends_at)
                if problem:
                    logger.warning("Skipped recurring %s on %s: %s", recurring.class_name, starts_at, problem)
                    continue
                studio_class = StudioClass(
                    class_name=recurring.class_name,
                    room=recurring.room,
                    instructor=DEFAULT_INSTRUCTOR,
                    starts_at=starts_at,
                    ends_at=ends_at,
                    capacity=recurring.capacity,
                )
                self.db.add(studio_class)
                self.db.flush()
                created.append(studio_class)
            day += timedelta(days=1)
        self.db.add(SeededMonth(month_key=key, seeded_at=self.ctx.now()))
        try:
            self.db.commit()
        except IntegrityError:  # Another request seeded the same month concurrently.
            self.db.rollback()
            return []
        for studio_class in created:
            self.ctx.calendar.upsert_club_event(studio_class)
        return created

    def ensure_booking_window_seeded(self) -> None:
        """Make sure every month touched by the members' booking window has its timetable."""
        today = self.ctx.today()
        for day in (today, today + timedelta(days=BOOKING_WINDOW_DAYS)):
            self.ensure_month_seeded(day.year, day.month)

    # --- Queries ---
    def upcoming_classes(self) -> list[StudioClass]:
        """Active classes members can book: starting from now and within the booking window."""
        self.ensure_booking_window_seeded()
        now = self.ctx.now()
        return list(
            self.db.scalars(
                select(StudioClass)
                .where(
                    StudioClass.status == ClassStatus.ACTIVE,
                    StudioClass.starts_at > now,
                    StudioClass.starts_at < now + timedelta(days=BOOKING_WINDOW_DAYS),
                )
                .order_by(StudioClass.starts_at)
            )
        )

    def classes_in_month(self, year: int, month: int) -> list[StudioClass]:
        """All classes (active and cancelled) that start in the given month, in time order."""
        start, end = month_bounds(year, month)
        return list(
            self.db.scalars(
                select(StudioClass)
                .where(StudioClass.starts_at >= start, StudioClass.starts_at < end)
                .order_by(StudioClass.starts_at)
            )
        )

    def get_class(self, class_id: int) -> StudioClass:
        """Return the class with this ID.

        Raises ServiceError if it does not exist.
        """
        studio_class = self.db.get(StudioClass, class_id)
        if not studio_class:
            raise ServiceError(f"Studio class #{class_id} was not found.")
        return studio_class
