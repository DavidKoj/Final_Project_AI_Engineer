"""Booking and releasing studio class spots.

Spots and studio credits change through single conditional UPDATE statements, so two members
racing for the last spot (or one member double-booking) can never oversell a class.
"""

from collections.abc import Callable, Iterable
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.db.models import Booking, BookingStatus, ClassStatus, Member, StudioClass
from app.policy import BOOKING_WINDOW_DAYS, REFUND_CUTOFF_HOURS, PlanType
from app.services.context import ServiceContext, ServiceError
from app.services.member_status import require_live
from app.services.schedule import ScheduleService


class BookingService:
    """Booking and cancelling studio classes with punch-card credits."""

    def __init__(self, ctx: ServiceContext, schedule: ScheduleService):
        """Bind the service to the request's context, database session and schedule."""
        self.ctx = ctx
        self.db = ctx.db
        self.schedule = schedule

    # --- Queries ---
    def upcoming_bookings(self, member: Member) -> list[Booking]:
        """The member's confirmed bookings of classes that have not started yet, in time order."""
        return list(
            self.db.scalars(
                select(Booking)
                .join(StudioClass)
                .where(
                    Booking.member_pk == member.id,
                    Booking.status == BookingStatus.CONFIRMED,
                    StudioClass.starts_at > self.ctx.now(),
                )
                .order_by(StudioClass.starts_at)
            )
        )

    def confirmed_booking(self, member: Member, class_id: int) -> Booking:
        """Return the member's confirmed booking of this class.

        Raises ServiceError if there is none.
        """
        booking = self.db.scalars(
            select(Booking).where(
                Booking.member_pk == member.id,
                Booking.class_id == class_id,
                Booking.status == BookingStatus.CONFIRMED,
            )
        ).first()
        if not booking:
            raise ServiceError(f"You are not booked for class #{class_id}.")
        return booking

    def is_refundable(self, studio_class: StudioClass) -> bool:
        """True if the class starts far enough ahead for a cancellation to refund the credit."""
        return studio_class.starts_at - self.ctx.now() >= timedelta(hours=REFUND_CUTOFF_HOURS)

    # --- Member actions ---
    def check_can_book(self, member: Member, studio_class: StudioClass) -> None:
        """Raise ServiceError explaining why the member cannot book this class."""
        require_live(member, self.ctx.today())
        class_day = studio_class.starts_at.date()
        if member.plan_type != PlanType.PUNCH_CARD:
            raise ServiceError("Your plan does not include group studio classes. Studio classes need a 10-Class Studio Punch Card.")
        if studio_class.status != ClassStatus.ACTIVE or studio_class.starts_at <= self.ctx.now():
            raise ServiceError(f"Class #{studio_class.id} is no longer open for booking.")
        if studio_class.starts_at > self.ctx.now() + timedelta(days=BOOKING_WINDOW_DAYS):
            raise ServiceError(f"Classes open for booking {BOOKING_WINDOW_DAYS} days ahead. Please book this class closer to its date.")
        if class_day > member.valid_until:
            raise ServiceError(f"This class takes place after your punch card expires on {member.valid_until}.")
        if member.is_frozen_on(class_day):
            raise ServiceError(
                f"This class falls inside your freeze period ({member.freeze_start} to {member.freeze_end}). "
                "Classes before or after the freeze can be booked."
            )
        if self._has_confirmed_booking(member, studio_class.id):
            raise ServiceError(f"You are already booked for {studio_class.label}.")
        if member.studio_credits <= 0:
            raise ServiceError("You have no studio credits left on your punch card.")
        if studio_class.available_spots <= 0:
            raise ServiceError(f"{studio_class.label} is full.")

    def book(self, member: Member, class_id: int) -> Booking:
        """Book a class for the member, using one studio credit.

        Every booking rule is checked again here. The spot and the credit are taken with conditional UPDATEs, so two
        concurrent bookings can never oversell a class or overdraw credits. The booking is committed first; the member's
        calendar is updated after it.

        Raises ServiceError when a rule fails.
        """
        studio_class = self.schedule.get_class(class_id)
        self.check_can_book(member, studio_class)
        if not self._take_spot(studio_class):
            raise ServiceError(f"{studio_class.label} is full.")
        if not self._change_credits(member, -1):
            self.db.rollback()
            raise ServiceError("You have no studio credits left on your punch card.")
        booking = Booking(member_pk=member.id, class_id=studio_class.id, created_at=self.ctx.now())
        self.db.add(booking)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise ServiceError(f"You are already booked for {studio_class.label}.") from None
        self._add_to_member_calendar(member, booking)
        self.db.commit()
        self.ctx.calendar.upsert_club_event(studio_class)
        return booking

    def cancel(self, member: Member, class_id: int) -> bool:
        """Cancel the member's booking. Returns True when the studio credit was refunded."""
        require_live(member, self.ctx.today())
        booking = self.confirmed_booking(member, class_id)
        studio_class = booking.studio_class
        if studio_class.starts_at <= self.ctx.now():
            raise ServiceError(f"{studio_class.label} has already started, so it can no longer be cancelled.")
        refunded = self.is_refundable(studio_class)
        self.release(booking, refund=refunded)
        self.db.commit()
        self.sync_club_events([studio_class])
        return refunded

    # --- Releasing spots (used by cancellations, freezes, class changes and plan cancellation) ---
    def release(self, booking: Booking, refund: bool) -> None:
        """Cancel a booking, free its spot, optionally refund the credit and remove the personal event.

        Does not commit and does not update the club calendar; callers do both once per operation.
        """
        booking.status = BookingStatus.CANCELLED
        booking.cancelled_at = self.ctx.now()
        self.db.execute(
            update(StudioClass)
            .where(StudioClass.id == booking.class_id, StudioClass.booked_count > 0)
            .values(booked_count=StudioClass.booked_count - 1)
            .execution_options(synchronize_session=False)
        )
        self.db.refresh(booking.studio_class, ["booked_count"])
        if refund:
            self._change_credits(booking.member, +1)
        if booking.member.calendar_id:
            self.ctx.calendar.delete_member_event(booking.member.calendar_id, booking)

    def release_future_bookings(self, member: Member, refund: bool, should_release: Callable[[StudioClass], bool]) -> list[StudioClass]:
        """Release the member's upcoming bookings whose class matches `should_release`."""
        released = []
        for booking in self.upcoming_bookings(member):
            if should_release(booking.studio_class):
                self.release(booking, refund)
                released.append(booking.studio_class)
        return released

    def sync_club_events(self, classes: Iterable[StudioClass]) -> None:
        """Refresh the spot counts the club calendar shows for these classes."""
        for studio_class in {c.id: c for c in classes}.values():
            if studio_class.status == ClassStatus.ACTIVE:
                self.ctx.calendar.upsert_club_event(studio_class)

    def update_member_event(self, booking: Booking) -> None:
        """Show the booking in the member's personal calendar, if the member has one."""
        if booking.member.calendar_id:
            self.ctx.calendar.upsert_member_event(booking.member.calendar_id, booking)

    # --- Internals ---
    def _has_confirmed_booking(self, member: Member, class_id: int) -> bool:
        """True if the member already holds a confirmed booking for this class."""
        return self.db.scalar(
            select(Booking.id).where(
                Booking.member_pk == member.id,
                Booking.class_id == class_id,
                Booking.status == BookingStatus.CONFIRMED,
            )
        ) is not None

    def _take_spot(self, studio_class: StudioClass) -> bool:
        """Atomically take one spot in the class; False if it is full or no longer active."""
        taken = self.db.execute(
            update(StudioClass)
            .where(
                StudioClass.id == studio_class.id,
                StudioClass.status == ClassStatus.ACTIVE,
                StudioClass.booked_count < StudioClass.capacity,
            )
            .values(booked_count=StudioClass.booked_count + 1)
            .execution_options(synchronize_session=False)
        ).rowcount
        self.db.refresh(studio_class, ["booked_count"])
        return taken == 1

    def _change_credits(self, member: Member, delta: int) -> bool:
        """Atomically add delta credits (negative to spend); False if the balance would go below zero."""
        changed = self.db.execute(
            update(Member)
            .where(Member.id == member.id, Member.studio_credits + delta >= 0)
            .values(studio_credits=Member.studio_credits + delta)
            .execution_options(synchronize_session=False)
        ).rowcount
        self.db.refresh(member, ["studio_credits"])
        return changed == 1

    def _add_to_member_calendar(self, member: Member, booking: Booking) -> None:
        """Add the booking to the member's calendar, creating the calendar on first use."""
        if not member.calendar_id:
            member.calendar_id = self.ctx.calendar.create_member_calendar(member.full_name, member.email)
        self.update_member_event(booking)
