"""Club administration of studio classes: add, update, cancel and view the roster."""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import select

from app.db.models import Booking, BookingStatus, ClassStatus, StudioClass
from app.policy import CLASS_DURATION_MINUTES, MAX_CLASS_CAPACITY
from app.services.bookings import BookingService
from app.services.context import ServiceContext, ServiceError
from app.services.member_status import refresh_member_status
from app.services.schedule import ScheduleService, class_end
from app.text import collapse_spaces, match_choice, parse_room


@dataclass
class ClassChanges:
    """Fields the admin wants to change; None means unchanged."""

    class_name: Optional[str] = None
    room: Optional[str] = None
    instructor: Optional[str] = None
    starts_at: Optional[datetime] = None
    capacity: Optional[int] = None


@dataclass
class ClassChangeResult:
    """The outcome of changing or cancelling a class: the class and how many members were affected."""
    studio_class: StudioClass
    notified_members: int
    released_bookings: int = 0


def parse_class_name(raw: str) -> str:
    """Return the official class name matching the input.

    Raises ServiceError if it is not one of the timetable's classes.
    """
    class_name = match_choice(raw, CLASS_DURATION_MINUTES)
    if not class_name:
        raise ServiceError(f"Class name must be one of: {', '.join(CLASS_DURATION_MINUTES)}.")
    return class_name


def parse_studio_room(raw: str) -> str:
    """Return the full room name ('Studio Room A' or 'Studio Room B').

    Raises ServiceError for any other room.
    """
    room = parse_room(raw)
    if not room:
        raise ServiceError("Room must be 'Studio Room A' or 'Studio Room B'.")
    return room


def parse_instructor(raw: str) -> str:
    """Return the instructor's name with normalized spaces.

    Raises ServiceError if it is shorter than 2 characters.
    """
    instructor = collapse_spaces(raw)
    if len(instructor) < 2:
        raise ServiceError("Instructor name must have at least 2 characters.")
    return instructor


def check_capacity(capacity: int, booked_count: int = 0) -> int:
    """Return the capacity if it is within the allowed range and not below the current bookings.

    Raises ServiceError otherwise.
    """
    if booked_count > capacity:
        raise ServiceError(f"Capacity cannot be lower than the {booked_count} members already booked. Cancel the class instead.")
    if not 1 <= capacity <= MAX_CLASS_CAPACITY:
        raise ServiceError(f"Capacity must be between {max(1, booked_count)} and {MAX_CLASS_CAPACITY}.")
    return capacity


class ClassAdminService:
    """The manager's class management: add, change, cancel and list who is booked."""

    def __init__(self, ctx: ServiceContext, schedule: ScheduleService, bookings: BookingService):
        """Bind the service to the request's context, database session, schedule and bookings."""
        self.ctx = ctx
        self.db = ctx.db
        self.schedule = schedule
        self.bookings = bookings

    def create(self, class_name: str, room: str, instructor: str, starts_at: datetime, capacity: int) -> StudioClass:
        """Add a new class to the schedule and the club calendar.

        Raises ServiceError if a value is invalid or the slot is taken, outside opening hours or in the past.
        """
        class_name, room, instructor = parse_class_name(class_name), parse_studio_room(room), parse_instructor(instructor)
        check_capacity(capacity)
        self.check_new_slot(class_name, room, starts_at)
        studio_class = StudioClass(
            class_name=class_name,
            room=room,
            instructor=instructor,
            starts_at=starts_at,
            ends_at=class_end(class_name, starts_at),
            capacity=capacity,
        )
        self.db.add(studio_class)
        self.db.commit()
        self.ctx.calendar.upsert_club_event(studio_class)
        return studio_class

    def check_new_slot(self, class_name: str, room: str, starts_at: datetime) -> None:
        """A new class must be in the future, within opening hours and in a free room."""
        self._check_future(starts_at)
        # Seed the month first so the recurring timetable is part of the room-overlap check.
        self.schedule.ensure_month_seeded(starts_at.year, starts_at.month)
        self.schedule.require_free_slot(room, starts_at, class_end(class_name, starts_at))

    def validate_update(self, class_id: int, changes: ClassChanges) -> dict:
        """Validate changes to an upcoming class without applying them; returns the resulting fields."""
        studio_class = self.upcoming_class(class_id)
        if not any(value is not None for value in vars(changes).values()):
            raise ServiceError("Please tell me at least one change (class name, room, instructor, date and time, or capacity).")
        class_name = parse_class_name(changes.class_name) if changes.class_name is not None else studio_class.class_name
        room = parse_studio_room(changes.room) if changes.room is not None else studio_class.room
        starts_at = changes.starts_at or studio_class.starts_at
        if changes.starts_at is not None:
            self._check_future(starts_at)
            self.schedule.ensure_month_seeded(starts_at.year, starts_at.month)
        ends_at = class_end(class_name, starts_at)
        self.schedule.require_free_slot(room, starts_at, ends_at, exclude_class_id=studio_class.id)
        instructor = parse_instructor(changes.instructor) if changes.instructor is not None else studio_class.instructor
        capacity = (
            check_capacity(changes.capacity, studio_class.booked_count) if changes.capacity is not None else studio_class.capacity
        )
        return dict(
            class_name=class_name, room=room, instructor=instructor, starts_at=starts_at, ends_at=ends_at, capacity=capacity
        )

    def update(self, class_id: int, changes: ClassChanges) -> ClassChangeResult:
        """Apply changes to an upcoming class.

        Booked members whose freeze window (or plan validity) no longer allows the new date are
        released with a refund and told why; everyone else gets the updated details.
        """
        new_fields = self.validate_update(class_id, changes)
        studio_class = self.upcoming_class(class_id)
        for field, value in new_fields.items():
            setattr(studio_class, field, value)

        class_day, today = studio_class.starts_at.date(), self.ctx.today()
        kept, released = [], []
        for booking in self._confirmed_bookings(studio_class):
            member = booking.member
            refresh_member_status(member, today)
            if member.is_frozen_on(class_day) or class_day > member.valid_until:
                self.bookings.release(booking, refund=True)
                released.append(member)
            else:
                self.bookings.update_member_event(booking)
                kept.append(member)
        self.db.commit()
        self.bookings.sync_club_events([studio_class])
        subject = f"Studio class updated: {studio_class.class_name}"
        for member in kept:
            self.ctx.notify_member(member, subject, f"Your booked class was updated:\n{_details(studio_class)}")
        for member in released:
            why = "inside your approved freeze" if member.is_frozen_on(class_day) else f"after your plan expires on {member.valid_until}"
            self.ctx.notify_member(
                member,
                subject,
                f"Your booked class was moved to {studio_class.starts_at:%Y-%m-%d %H:%M}, which is {why}, so your booking "
                f"was released and your studio credit was refunded (remaining credits: {member.studio_credits}).",
            )
        return ClassChangeResult(studio_class, notified_members=len(kept) + len(released), released_bookings=len(released))

    def cancel(self, class_id: int, reason: Optional[str] = None) -> ClassChangeResult:
        """Cancel an upcoming class, refund every booked member and notify them."""
        studio_class = self.upcoming_class(class_id)
        studio_class.status = ClassStatus.CANCELLED
        affected = []
        for booking in self._confirmed_bookings(studio_class):
            self.bookings.release(booking, refund=True)
            affected.append(booking.member)
        self.db.commit()
        self.ctx.calendar.delete_club_event(studio_class)
        reason_line = f"\nReason: {collapse_spaces(reason)}" if reason and reason.strip() else ""
        for member in affected:
            self.ctx.notify_member(
                member,
                f"Studio class cancelled: {studio_class.class_name}",
                f"The club cancelled {studio_class.label}. Your studio credit was refunded "
                f"(remaining credits: {member.studio_credits}).{reason_line}",
            )
        return ClassChangeResult(studio_class, notified_members=len(affected))

    def roster(self, class_id: int) -> tuple[StudioClass, list[Booking]]:
        """The class and its confirmed bookings."""
        studio_class = self.schedule.get_class(class_id)
        return studio_class, self._confirmed_bookings(studio_class)

    # --- Internals ---
    def upcoming_class(self, class_id: int) -> StudioClass:
        """Return the class if it is active and has not started.

        Raises ServiceError otherwise, since only such classes can be changed or cancelled.
        """
        studio_class = self.schedule.get_class(class_id)
        if studio_class.status != ClassStatus.ACTIVE or studio_class.starts_at <= self.ctx.now():
            raise ServiceError(f"Only active upcoming classes can be changed; {studio_class.label} is not.")
        return studio_class

    def _check_future(self, starts_at: datetime) -> None:
        """Raise ServiceError unless the time is in the future."""
        if starts_at <= self.ctx.now():
            raise ServiceError("The class date and time must be in the future (format YYYY-MM-DD HH:MM).")

    def _confirmed_bookings(self, studio_class: StudioClass) -> list[Booking]:
        """The class's confirmed bookings."""
        return list(
            self.db.scalars(
                select(Booking).where(Booking.class_id == studio_class.id, Booking.status == BookingStatus.CONFIRMED)
            )
        )


def _details(studio_class: StudioClass) -> str:
    """The class details as a bulleted block, used in the notices sent to booked members."""
    return (
        f"- Class: {studio_class.class_name} (#{studio_class.id})\n"
        f"- Time: {studio_class.starts_at:%Y-%m-%d %H:%M}-{studio_class.ends_at:%H:%M}\n"
        f"- Room: {studio_class.room}\n"
        f"- Instructor: {studio_class.instructor}"
    )
