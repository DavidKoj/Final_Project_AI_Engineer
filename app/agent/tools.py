"""The agent's tools: the club's business capabilities as LangChain tools.

The LLM chooses which tool a message needs (its intent, returned as structured output); the flow
engine collects and validates the tool's arguments, asks for confirmation before any change, and
then invokes the tool. Every tool has a Pydantic argument schema. The database session and the
agent's dependencies reach a tool through the LangChain RunnableConfig, not through its arguments:

    tool.invoke(args, config={"configurable": {"services": services, "deps": deps}})

Tools marked [external] call outside APIs: Google Calendar, Telegram Bot API, SMTP email.
"""

from datetime import date, datetime
from typing import Literal, Optional

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, Field

from app.agent.texts import schedule_text, status_text
from app.policy import PlanType
from app.services import Attachment, ClassChanges, Services

MemberId = Field(description="the member ID, e.g. MEM-1234ABCD")
ClassId = Field(description="the studio class number")


def _services(config: RunnableConfig) -> Services:
    """The request's business services, passed in the tool's RunnableConfig."""
    return config["configurable"]["services"]


def _deps(config: RunnableConfig):
    """The agent's dependencies, passed in the tool's RunnableConfig."""
    return config["configurable"]["deps"]


# --- Knowledge ---
class PolicyQuestion(BaseModel):
    """Arguments of search_club_policy."""
    question: str = Field(description="the user's question about the club")
    history: list[list[str]] = Field(default_factory=list, description="recent [user message, bot reply] pairs")


@tool(args_schema=PolicyQuestion)
def search_club_policy(question: str, history: list[list[str]], config: RunnableConfig) -> str:
    """Answer a question about the club (hours, plans, prices, rules) by quoting the policy PDF through the RAG chain."""
    return _deps(config).answer_policy(question, history)


# --- Members ---
class ScheduleQuery(BaseModel):
    """Arguments of get_class_schedule."""
    member_id: Optional[str] = Field(None, description="mark this member's bookings; omit for the club manager")
    show_bookings: bool = Field(False, description="show booked/capacity counts (club manager)")


@tool(args_schema=ScheduleQuery)
def get_class_schedule(member_id: Optional[str], show_bookings: bool, config: RunnableConfig) -> str:
    """List the studio classes members can book in the next 14 days."""
    services = _services(config)
    classes = services.schedule.upcoming_classes()
    if not member_id:
        return schedule_text(classes, show_bookings=show_bookings)
    member = services.members.get_live(member_id)
    booked = [booking.class_id for booking in services.bookings.upcoming_bookings(member)]
    hint = "\n\nTo book, say for example \"book class 12\"." if member.plan_type == PlanType.PUNCH_CARD else ""
    return schedule_text(classes, booked) + hint


class MemberQuery(BaseModel):
    """Arguments of tools that act on one member."""
    member_id: str = MemberId


@tool(args_schema=MemberQuery)
def get_member_status(member_id: str, config: RunnableConfig) -> str:
    """Show a member's plan, validity, studio credits, freeze, pending request and upcoming bookings."""
    services = _services(config)
    member = services.members.get_live(member_id)
    return status_text(member, services.bookings.upcoming_bookings(member), services.freezes.pending_request(member))


class BookingArgs(BaseModel):
    """Arguments of book_class and cancel_booking."""
    member_id: str = MemberId
    class_id: int = ClassId


@tool(args_schema=BookingArgs)
def book_class(member_id: str, class_id: int, config: RunnableConfig) -> str:
    """Book a studio class with one punch-card credit. [external: Google Calendar]"""
    services = _services(config)
    member = services.members.get_live(member_id)
    booking = services.bookings.book(member, class_id)
    return (
        f"✅ Booked {booking.studio_class.label}. Studio credits left: {member.studio_credits}. "
        "The class was added to your personal Google calendar."
    )


@tool(args_schema=BookingArgs)
def cancel_booking(member_id: str, class_id: int, config: RunnableConfig) -> str:
    """Cancel a member's booking; the credit is refunded 24+ hours before the class. [external: Google Calendar]"""
    services = _services(config)
    member = services.members.get_live(member_id)
    studio_class = services.schedule.get_class(class_id)
    refunded = services.bookings.cancel(member, class_id)
    credit = "Your studio credit was refunded." if refunded else "No credit was refunded (less than 24 hours before the class)."
    return f"✅ Cancelled {studio_class.label}. {credit} Studio credits left: {member.studio_credits}."


class Document(BaseModel):
    """A photo or document attached in Telegram, referenced by its Telegram file ID."""
    kind: Literal["photo", "document"]
    file_id: str = Field(description="the Telegram file id")
    name: str


class FreezeArgs(BaseModel):
    """Arguments of submit_freeze_request."""
    member_id: str = MemberId
    telegram_user_id: str = Field(description="the member's Telegram chat, for the decision notice")
    start_date: date
    end_date: date = Field(description="last frozen day, inclusive")
    document: Optional[Document] = Field(None, description="optional supporting photo or document")


class UnfreezeArgs(BaseModel):
    """Arguments of submit_unfreeze_request."""
    member_id: str = MemberId
    telegram_user_id: str = Field(description="the member's Telegram chat, for the decision notice")
    document: Optional[Document] = Field(None, description="optional supporting photo or document")


def _submitted(config: RunnableConfig, request) -> str:
    """Start the request's approval thread (which sends the card to the manager) and confirm to the member."""
    _deps(config).approvals.start(request.request_id)  # sends the request card to the club manager
    return (
        f"📨 Your {request.kind} request {request.request_id} was sent to the club manager for approval. "
        "You will get the decision here and by email. Until then you can withdraw it at any time."
    )


def _attachment(document: Optional[Document]) -> Optional[Attachment]:
    """Convert a tool document into the service's Attachment."""
    return Attachment(**document.model_dump()) if document else None


@tool(args_schema=FreezeArgs)
def submit_freeze_request(
    member_id: str, telegram_user_id: str, start_date: date, end_date: date, document: Optional[Document], config: RunnableConfig
) -> str:
    """Send a plan freeze request to the club manager for approval. [external: Telegram Bot API]"""
    services = _services(config)
    member = services.members.get_live(member_id)
    request = services.freezes.submit_freeze(member, start_date, end_date, telegram_user_id, _attachment(document))
    return _submitted(config, request)


@tool(args_schema=UnfreezeArgs)
def submit_unfreeze_request(member_id: str, telegram_user_id: str, document: Optional[Document], config: RunnableConfig) -> str:
    """Send a request to end an approved freeze early to the club manager. [external: Telegram Bot API]"""
    services = _services(config)
    member = services.members.get_live(member_id)
    return _submitted(config, services.freezes.submit_unfreeze(member, telegram_user_id, _attachment(document)))


@tool(args_schema=MemberQuery)
def withdraw_request(member_id: str, config: RunnableConfig) -> str:
    """Withdraw the member's pending freeze or unfreeze request. [external: Telegram Bot API]"""
    request = _services(config).freezes.withdraw(_services(config).members.get_live(member_id))
    _deps(config).approvals.close_resolved()  # updates the manager's card
    return f"↩️ Request {request.request_id} was withdrawn and removed from the club manager's list."


@tool(args_schema=MemberQuery)
def cancel_plan(member_id: str, config: RunnableConfig) -> str:
    """Cancel a member's whole plan, bookings and personal calendar. [external: Google Calendar, email]"""
    member = _services(config).members.get_live(member_id)
    _services(config).members.cancel_plan(member)
    _deps(config).approvals.close_resolved()
    return (
        f"Your {member.plan.label} ({member.member_id}) was cancelled and a confirmation email was sent. "
        "Any refund or remaining balance is settled at the front desk. You are now signed out."
    )


# --- Club manager ---
class NewClass(BaseModel):
    """Arguments of add_class."""
    class_name: str = Field(description="one of the official timetable classes")
    room: str = Field(description="Studio Room A or Studio Room B")
    instructor: str
    starts_at: datetime
    capacity: int = Field(description="1-50")


@tool(args_schema=NewClass)
def add_class(class_name: str, room: str, instructor: str, starts_at: datetime, capacity: int, config: RunnableConfig) -> str:
    """Add a studio class to the schedule and the club calendar. [external: Google Calendar]"""
    studio_class = _services(config).classes.create(class_name, room, instructor, starts_at, capacity)
    return f"✅ Added {studio_class.label}. It is on the club calendar and open for booking."


class ClassUpdate(BaseModel):
    """Arguments of update_class; only the fields that are set are changed."""
    class_id: int = ClassId
    class_name: Optional[str] = None
    room: Optional[str] = None
    instructor: Optional[str] = None
    starts_at: Optional[datetime] = None
    capacity: Optional[int] = None


@tool(args_schema=ClassUpdate)
def update_class(
    class_id: int,
    class_name: Optional[str],
    room: Optional[str],
    instructor: Optional[str],
    starts_at: Optional[datetime],
    capacity: Optional[int],
    config: RunnableConfig,
) -> str:
    """Change an upcoming class and notify its booked members. [external: Google Calendar, Telegram, email]"""
    changes = ClassChanges(class_name, room, instructor, starts_at, capacity)
    result = _services(config).classes.update(class_id, changes)
    released = (
        f" {result.released_bookings} of them now fell inside a freeze or after a plan's expiry, so those bookings were "
        "released and refunded."
        if result.released_bookings
        else ""
    )
    return f"✅ Updated {result.studio_class.label}. {result.notified_members} booked member(s) were notified.{released}"


class ClassCancellation(BaseModel):
    """Arguments of cancel_class."""
    class_id: int = ClassId
    reason: str = Field("", description="included in the message to booked members; may be empty")


@tool(args_schema=ClassCancellation)
def cancel_class(class_id: int, reason: str, config: RunnableConfig) -> str:
    """Cancel an upcoming class, refund and notify its booked members. [external: Google Calendar, Telegram, email]"""
    result = _services(config).classes.cancel(class_id, reason or None)
    return (
        f"✅ Cancelled {result.studio_class.label}. {result.notified_members} booked member(s) got their credit back "
        "and were notified."
    )


class ClassQuery(BaseModel):
    """Arguments of get_class_roster."""
    class_id: int = ClassId


@tool(args_schema=ClassQuery)
def get_class_roster(class_id: int, config: RunnableConfig) -> str:
    """List the members booked for a class."""
    studio_class, bookings = _services(config).classes.roster(class_id)
    names = "\n".join(f"• {b.member.full_name} ({b.member.member_id})" for b in bookings) or "No members are booked yet."
    return f"📋 {studio_class.label} — {studio_class.booked_count}/{studio_class.capacity} booked\n{names}"


class NoArgs(BaseModel):
    """For tools that take no arguments."""
    pass


@tool(args_schema=NoArgs)
def show_pending_requests(config: RunnableConfig) -> str:
    """Send the club manager every pending freeze/unfreeze request card again. [external: Telegram Bot API]"""
    count = _deps(config).approvals.resend_pending_cards()
    if not count:
        return "There are no pending freeze or unfreeze requests."
    return f"📋 {count} pending request(s) — each one is shown above with Approve and Decline buttons."


class Decision(BaseModel):
    """Arguments of decide_request."""
    request_id: str = Field(description="FRZ-... or UNF-...")
    approve: bool


@tool(args_schema=Decision)
def decide_request(request_id: str, approve: bool, config: RunnableConfig) -> str:
    """Approve or decline a pending request and notify the member. [external: Telegram Bot API, email, Google Calendar]"""
    return _deps(config).approvals.decide(request_id, approve)


class Month(BaseModel):
    """Arguments of sync_google_calendar."""
    year: int
    month: int = Field(ge=1, le=12)


@tool(args_schema=Month)
def sync_google_calendar(year: int, month: int, config: RunnableConfig) -> str:
    """Make the club and personal Google calendars match the database for a month. [external: Google Calendar API]"""
    result = _services(config).calendar_sync.sync_month(year, month)
    return (
        f"🔄 Synced {year:04d}-{month:02d}: the club calendar shows {result.classes} active classes and "
        f"{result.member_calendars} personal calendar(s) were updated from the server."
    )


TOOLS: tuple[BaseTool, ...] = (
    search_club_policy,
    get_class_schedule,
    get_member_status,
    book_class,
    cancel_booking,
    submit_freeze_request,
    submit_unfreeze_request,
    withdraw_request,
    cancel_plan,
    add_class,
    update_class,
    cancel_class,
    get_class_roster,
    show_pending_requests,
    decide_request,
    sync_google_calendar,
)
