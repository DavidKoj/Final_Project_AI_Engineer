"""ORM models.

Related rows reference members by the internal primary key (members.id), never by the public
member ID, so resetting a member ID only rewrites one column and keeps all history linked.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import Optional

from sqlalchemy import ForeignKey, Index, String, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.policy import INACTIVE_STATUSES, PLANS, MemberStatus, Plan, PlanType


class Base(DeclarativeBase):
    """Declarative base class of all ORM models."""
    pass


class BookingStatus(StrEnum):
    """Whether a booking holds a spot."""
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"


class ClassStatus(StrEnum):
    """Whether a studio class takes place."""
    ACTIVE = "active"
    CANCELLED = "cancelled"


class RequestKind(StrEnum):
    """The two kinds of request that need the manager's approval."""
    FREEZE = "freeze"
    UNFREEZE = "unfreeze"


class RequestStatus(StrEnum):
    """The lifecycle status of a freeze or unfreeze request."""
    PENDING = "pending"
    APPROVED = "approved"
    DECLINED = "declined"
    EXPIRED = "expired"
    WITHDRAWN = "withdrawn"
    CANCELLED = "cancelled"


class OtpPurpose(StrEnum):
    """What a one-time email code verifies: a new plan, a member ID reset, or linking a Telegram account."""
    REGISTRATION = "registration"
    RESET_ID = "reset_id"
    TELEGRAM_LINK = "telegram_link"


_LIVE_MEMBER = text("status NOT IN ('expired', 'cancelled')")
_CONFIRMED_BOOKING = text("status = 'confirmed'")
_PENDING_REQUEST = text("status = 'pending'")


def _partial_unique(name: str, *columns: str, where) -> Index:
    """Unique index that only covers rows matching `where` (SQLite and PostgreSQL)."""
    return Index(name, *columns, unique=True, sqlite_where=where, postgresql_where=where)


class Member(Base):
    """One plan (monthly, annual or punch card). A person with two plans has two members."""

    __tablename__ = "members"
    __table_args__ = (_partial_unique("uq_live_member_name_per_email", "email", "name_key", where=_LIVE_MEMBER),)

    id: Mapped[int] = mapped_column(primary_key=True)
    member_id: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(120))
    name_key: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(254), index=True)
    plan_type: Mapped[PlanType] = mapped_column(String(32))
    valid_until: Mapped[date]
    studio_credits: Mapped[int] = mapped_column(default=0)
    status: Mapped[MemberStatus] = mapped_column(String(16), default=MemberStatus.ACTIVE)
    freeze_start: Mapped[Optional[date]]
    freeze_end: Mapped[Optional[date]]
    calendar_id: Mapped[Optional[str]] = mapped_column(String(255))
    created_at: Mapped[datetime]
    cancelled_at: Mapped[Optional[datetime]]

    bookings: Mapped[list["Booking"]] = relationship(back_populates="member")
    telegram_links: Mapped[list["TelegramLink"]] = relationship(back_populates="member", cascade="all, delete-orphan")
    requests: Mapped[list["FreezeRequest"]] = relationship(back_populates="member")

    @property
    def plan(self) -> Plan:
        """The plan definition from app.policy that matches this member's plan type."""
        return PLANS[PlanType(self.plan_type)]

    @property
    def is_live(self) -> bool:
        """True while the plan can be used (active or frozen)."""
        return self.status not in INACTIVE_STATUSES

    def is_frozen_on(self, day: date) -> bool:
        """True if the given day falls inside the member's approved freeze."""
        return bool(self.freeze_start and self.freeze_end and self.freeze_start <= day <= self.freeze_end)


class TelegramLink(Base):
    """A Telegram account that proved (by email code) it may sign in as this member."""

    __tablename__ = "telegram_links"
    __table_args__ = (UniqueConstraint("member_pk", "telegram_user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    member_pk: Mapped[int] = mapped_column(ForeignKey("members.id", ondelete="CASCADE"), index=True)
    telegram_user_id: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime]

    member: Mapped[Member] = relationship(back_populates="telegram_links")


class StudioClass(Base):
    """One scheduled occurrence of a group studio class."""

    __tablename__ = "studio_classes"

    id: Mapped[int] = mapped_column(primary_key=True)
    class_name: Mapped[str] = mapped_column(String(60))
    room: Mapped[str] = mapped_column(String(30))
    instructor: Mapped[str] = mapped_column(String(120))
    starts_at: Mapped[datetime] = mapped_column(index=True)
    ends_at: Mapped[datetime]
    capacity: Mapped[int]
    booked_count: Mapped[int] = mapped_column(default=0)
    status: Mapped[ClassStatus] = mapped_column(String(16), default=ClassStatus.ACTIVE)

    bookings: Mapped[list["Booking"]] = relationship(back_populates="studio_class")

    @property
    def available_spots(self) -> int:
        """Spots still free in the class."""
        return max(0, self.capacity - self.booked_count)

    @property
    def label(self) -> str:
        """A one-line description of the class, used in replies and confirmations."""
        return f"{self.class_name} (#{self.id}) on {self.starts_at:%Y-%m-%d %H:%M} in {self.room}"


class Booking(Base):
    """A member's spot in a studio class; at most one confirmed booking per member and class."""
    __tablename__ = "bookings"
    __table_args__ = (_partial_unique("uq_confirmed_booking", "member_pk", "class_id", where=_CONFIRMED_BOOKING),)

    id: Mapped[int] = mapped_column(primary_key=True)
    member_pk: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    class_id: Mapped[int] = mapped_column(ForeignKey("studio_classes.id"), index=True)
    status: Mapped[BookingStatus] = mapped_column(String(16), default=BookingStatus.CONFIRMED)
    created_at: Mapped[datetime]
    cancelled_at: Mapped[Optional[datetime]]

    member: Mapped[Member] = relationship(back_populates="bookings")
    studio_class: Mapped[StudioClass] = relationship(back_populates="bookings")


class FreezeRequest(Base):
    """A freeze or unfreeze request waiting for (or resolved by) the club manager."""

    __tablename__ = "freeze_requests"
    __table_args__ = (_partial_unique("uq_one_pending_request_per_member", "member_pk", where=_PENDING_REQUEST),)

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    member_pk: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)
    kind: Mapped[RequestKind] = mapped_column(String(16))
    start_date: Mapped[Optional[date]]
    end_date: Mapped[Optional[date]]
    status: Mapped[RequestStatus] = mapped_column(String(16), default=RequestStatus.PENDING)
    requester_chat_id: Mapped[str] = mapped_column(String(32))
    document_kind: Mapped[Optional[str]] = mapped_column(String(16))
    document_file_id: Mapped[Optional[str]] = mapped_column(String(255))
    document_name: Mapped[Optional[str]] = mapped_column(String(255))
    admin_message_id: Mapped[Optional[int]]
    workflow_closed: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime]
    resolved_at: Mapped[Optional[datetime]]

    member: Mapped[Member] = relationship(back_populates="requests")

    @property
    def days(self) -> int:
        """The number of days in the request, both ends included (0 when no dates are set)."""
        return (self.end_date - self.start_date).days + 1 if self.start_date and self.end_date else 0


class EmailOtp(Base):
    """The latest one-time code sent to an email address for one purpose (only a hash is stored)."""

    __tablename__ = "email_otps"
    __table_args__ = (UniqueConstraint("email", "purpose"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254))
    purpose: Mapped[OtpPurpose] = mapped_column(String(16))
    code_hash: Mapped[str] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(default=0)
    sent_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    verified_at: Mapped[Optional[datetime]]
    consumed_at: Mapped[Optional[datetime]]


class SeededMonth(Base):
    """A month (YYYY-MM) whose recurring timetable was created (never re-created), and when its
    Google calendars were last fully synchronized by the monthly job."""

    __tablename__ = "seeded_months"

    month_key: Mapped[str] = mapped_column(String(7), primary_key=True)
    seeded_at: Mapped[datetime]
    calendars_synced_at: Mapped[Optional[datetime]]
