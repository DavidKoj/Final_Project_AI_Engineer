"""Club manager flows: manage studio classes, review freeze requests and sync the calendars."""

from datetime import timedelta

from app.agent import tools
from app.agent.flows.engine import Answer, Flow, FlowContext, Slot
from app.agent.parsing import parse_class_changes, parse_class_number, parse_datetime, parse_month, parse_number
from app.agent.texts import request_line, schedule_text
from app.policy import CLASS_DURATION_MINUTES, MAX_CLASS_CAPACITY, STUDIO_ROOMS
from app.services import ServiceError
from app.services.classes import check_capacity, parse_class_name, parse_instructor, parse_studio_room
from app.text import collapse_spaces

ADMIN = frozenset({"admin"})
APPROVE, DECLINE = "Approve", "Decline"
NO_REASON = "No reason"


def _ask_class(action: str):
    """Build a question that shows the schedule (with bookings) and asks which class to act on."""
    def ask(ctx: FlowContext) -> str:
        """The schedule followed by the question."""
        return schedule_text(ctx.services.schedule.upcoming_classes(), show_bookings=True) + f"\n\nWhich class number would you like to {action}?"

    return ask


def _upcoming_class_id(ctx: FlowContext, answer: Answer) -> int:
    """Validate that the chosen class is active and has not started."""
    return ctx.services.classes.upcoming_class(parse_class_number(answer.text)).id


def _selected_class(ctx: FlowContext):
    """The class chosen in this flow."""
    return ctx.services.schedule.get_class(ctx.slots["class_id"])


# --- Add a class ---
def _parse_class_start(ctx: FlowContext, answer: Answer):
    """Validate the start time: format, future, opening hours and a free room."""
    starts_at = parse_datetime(answer.text)
    ctx.services.classes.check_new_slot(ctx.slots["class_name"], ctx.slots["room"], starts_at)
    return starts_at


def _parse_capacity(ctx: FlowContext, answer: Answer) -> int:
    """Validate the capacity of a new class."""
    capacity = parse_number(answer.text)
    if capacity is None:
        raise ServiceError(f"Please send a number between 1 and {MAX_CLASS_CAPACITY}.")
    return check_capacity(capacity)


def _confirm_new_class(ctx: FlowContext) -> str:
    """The confirmation question: the new class's details."""
    starts_at = ctx.slots["starts_at"]
    ends_at = starts_at + timedelta(minutes=CLASS_DURATION_MINUTES[ctx.slots["class_name"]])
    return (
        "Please confirm the new class:\n"
        f"• {ctx.slots['class_name']} with {ctx.slots['instructor']}\n"
        f"• {starts_at:%A %Y-%m-%d %H:%M}-{ends_at:%H:%M} in {ctx.slots['room']}\n"
        f"• Capacity: {ctx.slots['capacity']}\n"
        "It will appear on the club calendar and be open for booking. Add it?"
    )


def _add_class(ctx: FlowContext) -> str:
    """Add the class through its tool."""
    fields = ("class_name", "room", "instructor", "starts_at", "capacity")
    return ctx.use_tool(tools.add_class, **{field: ctx.slots[field] for field in fields})


ADD_CLASS = Flow(
    intent="add_class",
    description="add a new studio class to the schedule",
    roles=ADMIN,
    slots=(
        Slot(
            "class_name",
            "Which class? (classes come from the official timetable)",
            lambda ctx, a: parse_class_name(a.text),
            choices=lambda ctx: list(CLASS_DURATION_MINUTES),
        ),
        Slot("room", "Which room?", lambda ctx, a: parse_studio_room(a.text), choices=lambda ctx: list(STUDIO_ROOMS)),
        Slot("instructor", "Who is the instructor?", lambda ctx, a: parse_instructor(a.text), free_text=True),
        Slot(
            "starts_at",
            lambda ctx: (
                f"When does it start? (YYYY-MM-DD HH:MM) {ctx.slots['class_name']} lasts "
                f"{CLASS_DURATION_MINUTES[ctx.slots['class_name']]} minutes and must fit the opening hours."
            ),
            _parse_class_start,
        ),
        Slot("capacity", f"What is the maximum capacity? (1-{MAX_CLASS_CAPACITY})", _parse_capacity),
    ),
    confirm=_confirm_new_class,
    run=_add_class,
)


# --- Edit a class ---
EDIT_FORMAT = (
    "What should change? Send each change as Field: value, and separate several changes with ';'.\n\n"
    "Fields: Class name · Room · Instructor · Date and time (YYYY-MM-DD HH:MM) · Capacity\n"
    "Example: Date and time: 2027-03-18 19:00; Room: Studio Room B"
)


def _parse_changes(ctx: FlowContext, answer: Answer) -> dict:
    """Read the requested changes ('Room: B; Capacity: 15') and validate them against the class."""
    changes = parse_class_changes(answer.text)
    ctx.services.classes.validate_update(ctx.slots["class_id"], changes)
    return vars(changes)


def _confirm_changes(ctx: FlowContext) -> str:
    """The confirmation question: the changes and their effect on booked members."""
    changes = {field: value for field, value in ctx.slots["changes"].items() if value is not None}
    lines = "\n".join(f"• {field.replace('_', ' ').capitalize()}: {value}" for field, value in changes.items())
    return (
        f"Update {_selected_class(ctx).label}:\n{lines}\n"
        "Booked members get the new details by email and Telegram; a booking whose new date falls inside the member's "
        "approved freeze or after their plan's expiry is released with a refund, and that member is told why. "
        "Apply the changes?"
    )


def _edit_class(ctx: FlowContext) -> str:
    """Apply the changes through the update_class tool."""
    return ctx.use_tool(tools.update_class, class_id=ctx.slots["class_id"], **ctx.slots["changes"])


EDIT_CLASS = Flow(
    intent="edit_class",
    description="change an upcoming class: name, room, instructor, date and time or capacity",
    roles=ADMIN,
    slots=(
        Slot("class_id", _ask_class("edit"), _upcoming_class_id),
        Slot("changes", EDIT_FORMAT, _parse_changes),
    ),
    confirm=_confirm_changes,
    run=_edit_class,
)


# --- Cancel a class ---
def _parse_reason(ctx: FlowContext, answer: Answer) -> str:
    """Read the optional cancellation reason (skipping gives an empty reason)."""
    reason = collapse_spaces(answer.text)
    return "" if reason.lower() in {NO_REASON.lower(), "skip", "none", "no"} else reason[:300]


def _cancel_class(ctx: FlowContext) -> str:
    """Cancel the class through its tool."""
    return ctx.use_tool(tools.cancel_class, class_id=ctx.slots["class_id"], reason=ctx.slots["reason"])


CANCEL_CLASS = Flow(
    intent="cancel_class",
    description="cancel an upcoming class (booked members are refunded and notified)",
    roles=ADMIN,
    slots=(
        Slot("class_id", _ask_class("cancel"), _upcoming_class_id),
        Slot(
            "reason",
            "What is the reason? It is included in the message to booked members.",
            _parse_reason,
            choices=lambda ctx: [NO_REASON],
            free_text=True,
        ),
    ),
    confirm=lambda ctx: (
        f"Cancel {_selected_class(ctx).label}? Its {_selected_class(ctx).booked_count} booked member(s) will get their "
        "credit back and a notification."
    ),
    run=_cancel_class,
)


# --- Roster ---
def _any_class_id(ctx: FlowContext, answer: Answer) -> int:
    """Validate that the class exists (past and cancelled classes included)."""
    return ctx.services.schedule.get_class(parse_class_number(answer.text)).id


CLASS_ROSTER = Flow(
    intent="class_roster",
    description="show which members are booked for a class",
    roles=ADMIN,
    slots=(Slot("class_id", _ask_class("see the roster of"), _any_class_id),),
    run=lambda ctx: ctx.use_tool(tools.get_class_roster, class_id=ctx.slots["class_id"]),
)


# --- Freeze requests ---
PENDING_REQUESTS = Flow(
    intent="pending_requests",
    description="show the pending freeze and unfreeze requests",
    roles=ADMIN,
    run=lambda ctx: ctx.use_tool(tools.show_pending_requests),
)


def _pending_ids(ctx: FlowContext) -> list[str]:
    """The IDs of all pending requests."""
    return [request.request_id for request in ctx.services.freezes.pending_requests()]


def _parse_request_id(ctx: FlowContext, answer: Answer) -> str:
    """Validate that the ID belongs to a pending request."""
    wanted = collapse_spaces(answer.text).upper()
    if wanted not in _pending_ids(ctx):
        raise ServiceError(f"{wanted or 'That'} is not a pending request. Pending: {', '.join(_pending_ids(ctx)) or 'none'}.")
    return wanted


def _parse_decision(ctx: FlowContext, answer: Answer) -> str:
    """Read Approve or Decline."""
    word = answer.text.strip().lower()
    if word.startswith("approv") or word in {"yes", "accept"}:
        return APPROVE
    if word.startswith("declin") or word in {"no", "reject"}:
        return DECLINE
    raise ServiceError("Please answer Approve or Decline.")


def _confirm_decision(ctx: FlowContext) -> str:
    """The confirmation question: the decision, the request and the member."""
    request = ctx.services.freezes.get_request(ctx.slots["request_id"])
    return f"{ctx.slots['decision']} {request_line(request)} for {request.member.full_name} ({request.member.member_id})?"


DECIDE_REQUEST = Flow(
    intent="decide_request",
    description="approve or decline a pending freeze or unfreeze request",
    roles=ADMIN,
    slots=(
        Slot("request_id", "Which request? (for example: FRZ-1A2B3C4D)", _parse_request_id, choices=_pending_ids),
        Slot("decision", "Approve or decline it?", _parse_decision, choices=lambda ctx: [APPROVE, DECLINE]),
    ),
    confirm=_confirm_decision,
    run=lambda ctx: ctx.use_tool(
        tools.decide_request, request_id=ctx.slots["request_id"], approve=ctx.slots["decision"] == APPROVE
    ),
)


# --- Calendar sync ---
def _month_choices(ctx: FlowContext) -> list[str]:
    """Buttons for this month and next month."""
    today = ctx.services.ctx.today()
    return [f"{year:04d}-{month:02d}" for year, month in (parse_month("this month", today), parse_month("next month", today))]


def _sync_calendar(ctx: FlowContext) -> str:
    """Sync the chosen month through the sync_google_calendar tool."""
    year, month = ctx.slots["month"]
    return ctx.use_tool(tools.sync_google_calendar, year=year, month=month)


SYNC_CALENDAR = Flow(
    intent="sync_calendar",
    description="sync the Google calendars (club and personal) with the server for a month",
    roles=ADMIN,
    slots=(
        Slot(
            "month",
            "Which month should I sync? (YYYY-MM)",
            lambda ctx, a: list(parse_month(a.text, ctx.services.ctx.today())),
            choices=_month_choices,
        ),
    ),
    confirm=lambda ctx: (
        f"Sync the club calendar and members' personal calendars for {ctx.slots['month'][0]:04d}-{ctx.slots['month'][1]:02d} "
        "with the server? Manual edits made directly in Google Calendar for that month will be overwritten."
    ),
    run=_sync_calendar,
)

ADMIN_FLOWS = (ADD_CLASS, EDIT_CLASS, CANCEL_CLASS, CLASS_ROSTER, PENDING_REQUESTS, DECIDE_REQUEST, SYNC_CALENDAR)
