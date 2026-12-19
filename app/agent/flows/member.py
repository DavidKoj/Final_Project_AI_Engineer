"""Member flows: schedule, status, bookings, freeze/unfreeze requests and plan cancellation."""

from datetime import date, timedelta

from app.agent import tools
from app.agent.flows.engine import Answer, EndFlow, Flow, FlowContext, Outcome, Slot
from app.agent.parsing import parse_class_number, parse_date, parse_number
from app.agent.texts import class_line, request_line, schedule_text
from app.db.models import RequestKind
from app.policy import FREEZE_MAX_DAYS, FREEZE_MIN_DAYS, PlanType
from app.services import ServiceError

MEMBER = frozenset({"member"})
SKIP_DOCUMENT = "Continue without a document"
DOCUMENT_PROMPT = (
    "Would you like to attach a supporting photo or document (for example a medical note)? It is optional, but it "
    "helps the club manager approve your request digitally, without a visit to the front desk. Send it now, "
    f"or tap '{SKIP_DOCUMENT}'."
)


# --- Schedule & status ---
def _show_schedule(ctx: FlowContext) -> str:
    """The schedule: with bookings marked for a member, or with booking counts for the manager."""
    if ctx.state.get("role") == "admin":
        return ctx.use_tool(tools.get_class_schedule, show_bookings=True)
    return ctx.use_tool(tools.get_class_schedule, member_id=ctx.member.member_id)


SHOW_SCHEDULE = Flow(
    intent="show_schedule",
    description="show the upcoming studio class schedule",
    roles=frozenset({"member", "admin"}),
    run=_show_schedule,
)

SHOW_STATUS = Flow(
    intent="show_status",
    description="show my plan status, validity, studio credits, freeze and bookings",
    roles=MEMBER,
    run=lambda ctx: ctx.use_tool(tools.get_member_status, member_id=ctx.member.member_id),
)


# --- Book a class ---
def _require_punch_card(ctx: FlowContext) -> None:
    """End the flow unless the plan is a punch card with credits left."""
    if ctx.member.plan_type != PlanType.PUNCH_CARD:
        raise EndFlow("Your plan does not include group studio classes. Studio classes need a 10-Class Studio Punch Card plan.")
    if ctx.member.studio_credits <= 0:
        raise EndFlow("You have no studio credits left on your punch card.")


def _ask_class_to_book(ctx: FlowContext) -> str:
    """Ask which class to book, listing the open classes the member has not booked yet."""
    booked = {b.class_id for b in ctx.services.bookings.upcoming_bookings(ctx.member)}
    open_classes = [c for c in ctx.services.schedule.upcoming_classes() if c.id not in booked and c.available_spots]
    return schedule_text(open_classes) + "\n\nWhich class number would you like to book?"


def _parse_class_to_book(ctx: FlowContext, answer: Answer) -> int:
    """Validate the chosen class with every booking rule (the service raises ServiceError if one fails)."""
    studio_class = ctx.services.schedule.get_class(parse_class_number(answer.text))
    ctx.services.bookings.check_can_book(ctx.member, studio_class)
    return studio_class.id


BOOK_CLASS = Flow(
    intent="book_class",
    description="book (reserve a spot in) a group studio class",
    roles=MEMBER,
    slots=(Slot("class_id", _ask_class_to_book, _parse_class_to_book, prepare=_require_punch_card),),
    confirm=lambda ctx: (
        f"Book {ctx.services.schedule.get_class(ctx.slots['class_id']).label}? "
        f"It uses 1 studio credit (you have {ctx.member.studio_credits})."
    ),
    run=lambda ctx: ctx.use_tool(tools.book_class, member_id=ctx.member.member_id, class_id=ctx.slots["class_id"]),
)


# --- Cancel a booking ---
def _require_bookings(ctx: FlowContext) -> None:
    """End the flow if the member has no upcoming bookings."""
    if not ctx.services.bookings.upcoming_bookings(ctx.member):
        raise EndFlow("You have no upcoming bookings to cancel.")


def _ask_booking_to_cancel(ctx: FlowContext) -> str:
    """Ask which booking to cancel, listing the member's upcoming bookings."""
    lines = [class_line(b.studio_class, booked=True) for b in ctx.services.bookings.upcoming_bookings(ctx.member)]
    return "Your upcoming bookings:\n" + "\n".join(lines) + "\n\nWhich class number would you like to cancel?"


def _parse_booking_to_cancel(ctx: FlowContext, answer: Answer) -> int:
    """Validate that the member holds a confirmed booking for the chosen class."""
    return ctx.services.bookings.confirmed_booking(ctx.member, parse_class_number(answer.text)).class_id


def _confirm_cancel_booking(ctx: FlowContext) -> str:
    """The confirmation question, warning when the cancellation is too late for a refund."""
    studio_class = ctx.services.schedule.get_class(ctx.slots["class_id"])
    if ctx.services.bookings.is_refundable(studio_class):
        return f"Cancel your booking for {studio_class.label}? Your studio credit will be refunded."
    return (
        f"⚠️ {studio_class.label} starts in less than 24 hours, so cancelling will NOT refund the studio credit. "
        "Cancel anyway?"
    )


CANCEL_BOOKING = Flow(
    intent="cancel_booking",
    description="cancel one of my studio class bookings",
    roles=MEMBER,
    slots=(Slot("class_id", _ask_booking_to_cancel, _parse_booking_to_cancel, prepare=_require_bookings),),
    confirm=_confirm_cancel_booking,
    run=lambda ctx: ctx.use_tool(tools.cancel_booking, member_id=ctx.member.member_id, class_id=ctx.slots["class_id"]),
)


# --- Freeze ---
def _parse_start(ctx: FlowContext, answer: Answer) -> date:
    """Validate the first day of the freeze."""
    start = parse_date(answer.text, ctx.services.ctx.today())
    ctx.services.freezes.check_freeze_dates(ctx.member, start, start)
    return start


def _parse_end(ctx: FlowContext, answer: Answer) -> date:
    """Validate the last day of the freeze, given as a date or as a number of days."""
    start = ctx.slots["start_date"]
    if "day" in answer.text.lower() and parse_number(answer.text):
        end = start + timedelta(days=parse_number(answer.text) - 1)
    else:
        end = parse_date(answer.text, ctx.services.ctx.today())
    ctx.services.freezes.check_freeze_dates(ctx.member, start, end)
    return end


def _parse_document(ctx: FlowContext, answer: Answer) -> dict:
    """The uploaded file as a dict, or an empty dict when the member continues without one."""
    if answer.attachment:
        return answer.attachment
    if answer.text.strip().lower() in {SKIP_DOCUMENT.lower(), "skip", "no", "none", "without"}:
        return {}
    raise ServiceError(f"Please send a photo or a document, or tap '{SKIP_DOCUMENT}'.")


def _document_slot(prepare) -> Slot:
    """The optional supporting photo or document slot (skippable with a button)."""
    return Slot("document", DOCUMENT_PROMPT, _parse_document, choices=lambda ctx: [SKIP_DOCUMENT], prepare=prepare)


def _document_name(ctx: FlowContext) -> str:
    """The name of the attached document, or 'none'."""
    return (ctx.slots.get("document") or {}).get("name") or "none"


def _confirm_freeze(ctx: FlowContext) -> str:
    """The confirmation question: the freeze dates, the document and what approval will change."""
    start, end = ctx.slots["start_date"], ctx.slots["end_date"]
    days = (end - start).days + 1
    return (
        "Please confirm your freeze request:\n"
        f"• Dates: {start} to {end} ({days} days)\n"
        f"• Supporting document: {_document_name(ctx)}\n"
        f"If the club manager approves, your plan validity is extended by {days} days and any class bookings inside "
        "these dates are released with their credits refunded. Send the request?"
    )


def _request_freeze(ctx: FlowContext) -> str:
    """Submit the freeze request through its tool."""
    return ctx.use_tool(
        tools.submit_freeze_request,
        member_id=ctx.member.member_id,
        telegram_user_id=ctx.telegram_user_id,
        start_date=ctx.slots["start_date"],
        end_date=ctx.slots["end_date"],
        document=ctx.slots.get("document") or None,
    )


REQUEST_FREEZE = Flow(
    intent="request_freeze",
    description=f"request a temporary freeze of my plan between two dates ({FREEZE_MIN_DAYS}-{FREEZE_MAX_DAYS} days)",
    roles=MEMBER,
    slots=(
        Slot(
            "start_date",
            lambda ctx: f"From which date should the freeze start? (YYYY-MM-DD, for example {ctx.services.ctx.today() + timedelta(days=7)})",
            _parse_start,
            prepare=lambda ctx: ctx.services.freezes.ensure_can_request(ctx.member, RequestKind.FREEZE),
        ),
        Slot(
            "end_date",
            f"Until which date, inclusive? (YYYY-MM-DD, or a number of days such as '14 days'; "
            f"a freeze lasts {FREEZE_MIN_DAYS}-{FREEZE_MAX_DAYS} days)",
            _parse_end,
        ),
        _document_slot(prepare=None),
    ),
    confirm=_confirm_freeze,
    run=_request_freeze,
)


# --- Unfreeze ---
def _confirm_unfreeze(ctx: FlowContext) -> str:
    """The confirmation question: ending the freeze early and what approval will change."""
    return (
        f"Request to end your freeze ({ctx.member.freeze_start} to {ctx.member.freeze_end}) early?\n"
        f"• Supporting document: {_document_name(ctx)}\n"
        "If the club manager approves, your plan becomes active again, the unused freeze days are removed from your "
        "plan's validity, and you need to book again any classes you want (released spots are not held). Send the request?"
    )


REQUEST_UNFREEZE = Flow(
    intent="request_unfreeze",
    description="request to end my approved freeze early (unfreeze)",
    roles=MEMBER,
    slots=(_document_slot(prepare=lambda ctx: ctx.services.freezes.ensure_can_request(ctx.member, RequestKind.UNFREEZE)),),
    confirm=_confirm_unfreeze,
    run=lambda ctx: ctx.use_tool(
        tools.submit_unfreeze_request,
        member_id=ctx.member.member_id,
        telegram_user_id=ctx.telegram_user_id,
        document=ctx.slots.get("document") or None,
    ),
)


# --- Withdraw a pending request ---
def _confirm_withdraw(ctx: FlowContext) -> str:
    """The confirmation question for withdrawing the pending request (ends the flow if there is none)."""
    pending = ctx.services.freezes.pending_request(ctx.member)
    if not pending:
        raise EndFlow("You have no pending freeze or unfreeze request.")
    return f"Withdraw your pending request ({request_line(pending)})? It will be removed from the club manager's list."


WITHDRAW_REQUEST = Flow(
    intent="withdraw_request",
    description="withdraw (cancel) my pending freeze or unfreeze request",
    roles=MEMBER,
    confirm=_confirm_withdraw,
    run=lambda ctx: ctx.use_tool(tools.withdraw_request, member_id=ctx.member.member_id),
)


# --- Cancel the plan ---
def _cancel_plan(ctx: FlowContext) -> Outcome:
    """Cancel the plan through its tool and return to Guest mode."""
    reply = ctx.use_tool(tools.cancel_plan, member_id=ctx.member.member_id)
    return Outcome(reply, session={"role": "guest", "member_id": None})


CANCEL_PLAN = Flow(
    intent="cancel_plan",
    description="cancel my whole plan (membership or punch card)",
    roles=MEMBER,
    confirm=lambda ctx: (
        f"⚠️ Cancel your {ctx.member.plan.label} ({ctx.member.member_id})? Cancellation takes effect immediately: the plan "
        "is cancelled in full, your chip is deactivated, all your studio bookings are cancelled, your personal calendar "
        "is removed and any pending request is closed. Any refund or remaining balance is settled in person at the "
        "front desk."
    ),
    run=_cancel_plan,
)

MEMBER_FLOWS = (
    SHOW_SCHEDULE,
    SHOW_STATUS,
    BOOK_CLASS,
    CANCEL_BOOKING,
    REQUEST_FREEZE,
    REQUEST_UNFREEZE,
    WITHDRAW_REQUEST,
    CANCEL_PLAN,
)
