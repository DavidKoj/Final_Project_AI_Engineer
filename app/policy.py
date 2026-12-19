"""Single source of truth for the club rules published in the official policy PDF.

Every business rule the code enforces (plans, opening hours, studio timetable, freeze limits,
refund cutoff) is defined here once and imported everywhere else.
"""

from dataclasses import dataclass
from datetime import time
from enum import StrEnum


# --- Plans ---
class PlanType(StrEnum):
    """The three membership plans the club sells."""
    MONTHLY = "monthly_membership"
    ANNUAL = "annual_membership"
    PUNCH_CARD = "studio_punch_card_10"


@dataclass(frozen=True)
class Plan:
    """A membership plan: its access, validity, price and studio credits."""
    type: PlanType
    label: str
    access: str
    validity_days: int
    price_usd: int
    studio_credits: int


PLANS: dict[PlanType, Plan] = {
    plan.type: plan
    for plan in (
        Plan(PlanType.MONTHLY, "Monthly Membership", "Gym, pools & sauna", 30, 110, 0),
        Plan(PlanType.ANNUAL, "Annual Membership", "Gym, pools & sauna", 365, 1080, 0),
        Plan(PlanType.PUNCH_CARD, "10-Class Studio Punch Card", "10 group studio classes", 180, 150, 10),
    )
}


# --- Member status ---
class MemberStatus(StrEnum):
    """The lifecycle status of a member's plan."""
    ACTIVE = "active"
    FROZEN = "frozen"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


INACTIVE_STATUSES = frozenset({MemberStatus.EXPIRED, MemberStatus.CANCELLED})


# --- Opening hours (keys follow Python's date.weekday(): Monday=0 ... Sunday=6) ---
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_WEEKDAY_HOURS = (time(6, 0), time(22, 0))
OPENING_HOURS: dict[int, tuple[time, time]] = {
    0: _WEEKDAY_HOURS,
    1: _WEEKDAY_HOURS,
    2: _WEEKDAY_HOURS,
    3: _WEEKDAY_HOURS,
    4: (time(6, 0), time(17, 0)),
    5: (time(9, 0), time(20, 0)),
    6: _WEEKDAY_HOURS,
}


# --- Minimum entry ages (checked at the front desk; the pools have no minimum age) ---
GYM_MIN_AGE = 14
STUDIO_MIN_AGE = 16
SAUNA_MIN_AGE = 18


# --- Studio classes ---
STUDIO_ROOMS = ("Studio Room A", "Studio Room B")
CLASS_DURATION_MINUTES: dict[str, int] = {
    "Vinyasa Yoga": 60,
    "Core Pilates": 50,
    "Indoor Cycling": 45,
    "HIIT Functional": 45,
    "Zumba": 60,
    "Stretch & Mobility": 45,
}
DEFAULT_INSTRUCTOR = "Club Instructor"
MAX_CLASS_CAPACITY = 50


@dataclass(frozen=True)
class RecurringClass:
    """One weekly slot of the official studio timetable."""
    weekday: int
    start: time
    class_name: str
    room: str
    capacity: int


RECURRING_SCHEDULE: tuple[RecurringClass, ...] = (
    RecurringClass(6, time(8, 30), "Vinyasa Yoga", "Studio Room A", 15),
    RecurringClass(2, time(8, 30), "Vinyasa Yoga", "Studio Room A", 15),
    RecurringClass(0, time(18, 0), "Core Pilates", "Studio Room A", 12),
    RecurringClass(3, time(18, 0), "Core Pilates", "Studio Room A", 12),
    RecurringClass(6, time(19, 30), "Indoor Cycling", "Studio Room B", 20),
    RecurringClass(1, time(19, 30), "Indoor Cycling", "Studio Room B", 20),
    RecurringClass(0, time(20, 0), "HIIT Functional", "Studio Room B", 16),
    RecurringClass(2, time(20, 0), "HIIT Functional", "Studio Room B", 16),
    RecurringClass(4, time(10, 0), "Zumba", "Studio Room A", 20),
    RecurringClass(5, time(11, 0), "Stretch & Mobility", "Studio Room A", 15),
)

# Members see and book classes starting within this many days from now.
BOOKING_WINDOW_DAYS = 14
# Cancelling at least this many hours before a class refunds its studio credit.
REFUND_CUTOFF_HOURS = 24


# --- Freeze ---
FREEZE_MIN_DAYS = 1
FREEZE_MAX_DAYS = 90


# --- Identifiers & email verification ---
MEMBER_ID_PREFIX = "MEM"
OTP_TTL_MINUTES = 10
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN_SECONDS = 60
