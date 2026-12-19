"""User-facing texts and formatting shared by the agent's flows."""

from collections.abc import Iterable
from typing import Optional

from app.agent.state import Role
from app.db.models import Booking, FreezeRequest, Member, StudioClass
from app.policy import BOOKING_WINDOW_DAYS, PlanType

WELCOME = "Welcome to Country Park Health & Fitness Club! 👋"
NOTHING_CHANGED = "Okay, I stopped. Nothing was changed."
CANCEL_HINT = "(You can type 'cancel' at any time to stop.)"

_HELP = {
    "guest": (
        "👤 Guest — here is what I can do for you:\n"
        "• Answer questions about the club: opening hours, plans and prices, rules, studio classes, freezes and cancellations\n"
        "• Open a new plan — e.g. \"I want to register\"\n"
        "• Sign in to your plan — tap 🔑 Member or send your member ID (e.g. MEM-1234ABCD)\n"
        "• Recover a lost member ID — e.g. \"I forgot my member ID\""
    ),
    "member": (
        "🔑 Member — here is what I can do for you:\n"
        f"• Show the studio schedule for the next {BOOKING_WINDOW_DAYS} days\n"
        "• Show your plan status and bookings\n"
        "• Book a class — e.g. \"book class 12\"\n"
        "• Cancel a booking — e.g. \"cancel my booking for class 12\"\n"
        "• Request a freeze — e.g. \"freeze my plan from 2027-03-10 to 2027-03-20\"\n"
        "• Request an unfreeze, or withdraw a pending request\n"
        "• Cancel your plan\n"
        "• Answer questions about the club policy"
    ),
    "admin": (
        "🛠️ Admin — here is what I can do for you:\n"
        f"• Show the classes of the next {BOOKING_WINDOW_DAYS} days with bookings\n"
        "• Add a class — e.g. \"add a Zumba class on 2027-03-16 12:00 in room B\"\n"
        "• Edit a class — e.g. \"move class 12 to 2027-03-18 19:00\"\n"
        "• Cancel a class — e.g. \"cancel class 12 because the instructor is sick\"\n"
        "• Show a class roster — e.g. \"who is booked for class 12?\"\n"
        "• Show pending freeze/unfreeze requests, and approve or decline them\n"
        "• Sync the Google calendars for a month (or tap 🔄 Sync Calendar)\n"
        "• Answer questions about the club policy"
    ),
}


def help_text(role: Role, member: Optional[Member] = None) -> str:
    """The help message of a mode, with the signed-in plan for members."""
    signed_in = f"\nSigned in as {member.full_name} ({member.member_id}) — {member.plan.label}." if member else ""
    return f"{_HELP[role]}{signed_in}"


def class_line(studio_class: StudioClass, booked: bool = False, show_bookings: bool = False) -> str:
    """One line of the schedule: number, class, time, room and free spots (or bookings for the manager)."""
    when = f"{studio_class.starts_at:%a %d %b %H:%M}-{studio_class.ends_at:%H:%M}"
    if show_bookings:
        spots = f"{studio_class.booked_count}/{studio_class.capacity} booked"
    else:
        spots = "full" if studio_class.available_spots == 0 else f"{studio_class.available_spots} spots left"
    mark = " ✅ booked" if booked else ""
    return f"#{studio_class.id} {studio_class.class_name} — {when}, {studio_class.room}, {spots}{mark}"


def schedule_text(classes: Iterable[StudioClass], booked_class_ids: Iterable[int] = (), show_bookings: bool = False) -> str:
    """The schedule of the booking window, one line per class."""
    booked = set(booked_class_ids)
    lines = [class_line(c, c.id in booked, show_bookings) for c in classes]
    if not lines:
        return f"There are no studio classes in the next {BOOKING_WINDOW_DAYS} days."
    return f"📅 Studio classes in the next {BOOKING_WINDOW_DAYS} days:\n" + "\n".join(lines)


def freeze_note(member: Member) -> str:
    """A note about the member's approved freeze, or an empty string if there is none."""
    if not member.freeze_end:
        return ""
    effect = (
        "Classes inside these dates cannot be booked; classes before or after them can."
        if member.plan_type == PlanType.PUNCH_CARD
        else "During these dates your plan is frozen and gym and pool entry is not available."
    )
    return f"❄️ Approved freeze: {member.freeze_start} to {member.freeze_end}. {effect}"


def request_summary(request: FreezeRequest) -> str:
    """A short description of what a freeze or unfreeze request asks for."""
    if request.kind == "freeze":
        return f"freeze {request.start_date} to {request.end_date} ({request.days} days)"
    return f"end the freeze of {request.start_date} to {request.end_date} early"


def request_line(request: FreezeRequest) -> str:
    """The request ID followed by its summary."""
    return f"{request.request_id}: {request_summary(request)}"


def status_text(member: Member, bookings: list[Booking], pending: Optional[FreezeRequest]) -> str:
    """The member's status card: plan, validity, credits, freeze, pending request and upcoming bookings."""
    lines = [
        f"👤 {member.full_name} ({member.member_id})",
        f"📧 {member.email}",
        f"🏋️ {member.plan.label} — {member.plan.access}",
        f"📌 Status: {member.status.capitalize()} — valid until {member.valid_until}",
    ]
    if member.plan_type == PlanType.PUNCH_CARD:
        lines.append(f"🎟️ Studio credits left: {member.studio_credits}")
    if member.freeze_end:
        lines.append(freeze_note(member))
    if pending:
        lines.append(f"⏳ Pending request: {request_line(pending)}")
    if bookings:
        lines.append("🗓️ Upcoming bookings:\n" + "\n".join(class_line(b.studio_class, booked=True) for b in bookings))
    elif member.plan_type == PlanType.PUNCH_CARD:
        lines.append("🗓️ No upcoming bookings.")
    return "\n".join(lines)
