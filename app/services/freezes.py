"""Freeze and unfreeze requests, decided by the club manager.

Rules: one pending request per member; a new freeze only after the previous approved freeze
ended; a pending freeze expires when its start date passes; a member may withdraw a pending
request; every approval or decline is made by the club manager.
"""

import secrets
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.models import FreezeRequest, Member, RequestKind, RequestStatus, StudioClass
from app.policy import FREEZE_MAX_DAYS, FREEZE_MIN_DAYS
from app.services.bookings import BookingService
from app.services.context import ServiceContext, ServiceError
from app.services.member_status import refresh_member_status, require_live


@dataclass(frozen=True)
class Attachment:
    """A supporting photo or document uploaded to Telegram (stored by its Telegram file id)."""

    kind: str  # "photo" or "document"
    file_id: str
    name: str


@dataclass(frozen=True)
class Decision:
    """The outcome of the manager's decision: the request and how many bookings were released."""
    request: FreezeRequest
    released_bookings: int = 0


class FreezeService:
    """Freeze and unfreeze requests: submit, withdraw, decide and expire."""

    def __init__(self, ctx: ServiceContext, bookings: BookingService):
        """Bind the service to the request's context, database session and bookings."""
        self.ctx = ctx
        self.db = ctx.db
        self.bookings = bookings

    # --- Member side ---
    def pending_request(self, member: Member) -> Optional[FreezeRequest]:
        """The member's pending request, if any (stale requests are expired first)."""
        self.expire_stale_requests()
        return next((r for r in member.requests if r.status == RequestStatus.PENDING), None)

    def ensure_can_request(self, member: Member, kind: RequestKind) -> None:
        """Raise ServiceError when the member may not open a new request of this kind right now."""
        require_live(member, self.ctx.today())
        self._require_no_pending(member)
        if kind == RequestKind.FREEZE:
            self._require_no_approved_freeze(member)
        elif not member.freeze_end:
            raise ServiceError("Your plan has no approved freeze to end.")

    def check_freeze_dates(self, member: Member, start: date, end: date) -> int:
        """Validate a requested freeze window for this member and return its length in days."""
        today = self.ctx.today()
        require_live(member, today)
        self._require_no_approved_freeze(member)
        if start < today:
            raise ServiceError("The freeze start date cannot be in the past.")
        if end < start:
            raise ServiceError("The freeze end date cannot be before the start date.")
        days = (end - start).days + 1
        if not FREEZE_MIN_DAYS <= days <= FREEZE_MAX_DAYS:
            raise ServiceError(f"A freeze must last between {FREEZE_MIN_DAYS} and {FREEZE_MAX_DAYS} days (requested: {days}).")
        if start > member.valid_until:
            raise ServiceError(f"The freeze must start before your plan expires on {member.valid_until}.")
        return days

    def submit_freeze(self, member: Member, start: date, end: date, chat_id: str, attachment: Optional[Attachment] = None) -> FreezeRequest:
        """Create a freeze request for the given dates and wait for the manager's decision.

        Raises ServiceError if the member cannot request a freeze or the dates break the rules.
        """
        self.ensure_can_request(member, RequestKind.FREEZE)
        self.check_freeze_dates(member, start, end)
        return self._create(member, RequestKind.FREEZE, chat_id, attachment, start, end)

    def submit_unfreeze(self, member: Member, chat_id: str, attachment: Optional[Attachment] = None) -> FreezeRequest:
        """Create a request to end the member's approved freeze early.

        Raises ServiceError if the member has no approved freeze or already has a pending request.
        """
        self.ensure_can_request(member, RequestKind.UNFREEZE)
        return self._create(member, RequestKind.UNFREEZE, chat_id, attachment, member.freeze_start, member.freeze_end)

    def withdraw(self, member: Member) -> FreezeRequest:
        """Withdraw the member's pending request; it disappears from the manager's list."""
        request = self.pending_request(member)
        if not request:
            raise ServiceError("You have no pending freeze or unfreeze request.")
        self._resolve(request, RequestStatus.WITHDRAWN)
        self.db.commit()
        return request

    # --- Manager side ---
    def pending_requests(self) -> list[FreezeRequest]:
        """All pending requests, oldest first (stale requests are expired first)."""
        self.expire_stale_requests()
        return list(
            self.db.scalars(
                select(FreezeRequest).where(FreezeRequest.status == RequestStatus.PENDING).order_by(FreezeRequest.created_at)
            )
        )

    def get_request(self, request_id: str) -> FreezeRequest:
        """Return the request with this ID.

        Raises ServiceError if it does not exist.
        """
        request = self.db.scalars(select(FreezeRequest).where(FreezeRequest.request_id == request_id)).first()
        if not request:
            raise ServiceError(f"Request {request_id} was not found.")
        return request

    def decide(self, request_id: str, approved: bool) -> Decision:
        """Apply the club manager's decision and notify the member by email and Telegram."""
        self.expire_stale_requests()
        request = self.get_request(request_id)
        if request.status != RequestStatus.PENDING:
            raise ServiceError(f"Request {request_id} is no longer pending (it is {request.status}).")
        member = request.member
        released = []
        if approved:
            require_live(member, self.ctx.today())
            if request.kind == RequestKind.FREEZE:
                self.check_freeze_dates(member, request.start_date, request.end_date)
                released = self._apply_freeze(member, request.start_date, request.end_date)
            else:
                released = self._apply_unfreeze(member)
        self._resolve(request, RequestStatus.APPROVED if approved else RequestStatus.DECLINED)
        self.db.commit()
        self.bookings.sync_club_events(released)
        self.ctx.notify_member(member, *self._decision_message(request, member, len(released)))
        return Decision(request, len(released))

    def expire_stale_requests(self) -> list[FreezeRequest]:
        """Close pending requests that can no longer be decided, and tell the members why."""
        today, closed = self.ctx.today(), []
        for request in self.db.scalars(select(FreezeRequest).where(FreezeRequest.status == RequestStatus.PENDING)):
            member = request.member
            refresh_member_status(member, today)
            if not member.is_live:
                self._resolve(request, RequestStatus.CANCELLED)
            elif request.kind == RequestKind.FREEZE and request.start_date < today:
                self._resolve(request, RequestStatus.EXPIRED)
                self.ctx.notify_member(
                    member,
                    "Freeze request expired",
                    f"Your freeze request for {request.start_date} to {request.end_date} expired because its start date "
                    "passed before the club manager reviewed it. You are welcome to submit a new request.",
                )
            elif request.kind == RequestKind.UNFREEZE and not member.freeze_end:
                self._resolve(request, RequestStatus.EXPIRED)
                self.ctx.notify_member(member, "Unfreeze request expired", "Your unfreeze request expired because your freeze has already ended.")
            else:
                continue
            closed.append(request)
        self.db.commit()
        return closed

    def requests_with_open_workflow(self) -> list[FreezeRequest]:
        """Resolved requests whose approval workflow thread has not been closed yet."""
        return list(
            self.db.scalars(
                select(FreezeRequest).where(FreezeRequest.status != RequestStatus.PENDING, FreezeRequest.workflow_closed.is_(False))
            )
        )

    # --- Internals ---
    def _require_no_approved_freeze(self, member: Member) -> None:
        """Raise ServiceError if the member already has an approved freeze."""
        if member.freeze_end:
            raise ServiceError(
                f"Your plan already has an approved freeze ({member.freeze_start} to {member.freeze_end}). "
                "You can request a new freeze after it ends."
            )

    def _require_no_pending(self, member: Member) -> None:
        """Raise ServiceError if the member already has a pending request."""
        pending = self.pending_request(member)
        if pending:
            raise ServiceError(
                f"You already have a pending {pending.kind} request ({pending.request_id}). "
                "Please wait for the club manager's decision, or withdraw it first."
            )

    def _create(
        self, member: Member, kind: RequestKind, chat_id: str, attachment: Optional[Attachment], start: date, end: date
    ) -> FreezeRequest:
        """Store a new pending request with a random ID and any attached photo or document."""
        prefix = "FRZ" if kind == RequestKind.FREEZE else "UNF"
        request = FreezeRequest(
            request_id=f"{prefix}-{secrets.token_hex(4).upper()}",
            member=member,
            kind=kind,
            start_date=start,
            end_date=end,
            requester_chat_id=str(chat_id),
            document_kind=attachment.kind if attachment else None,
            document_file_id=attachment.file_id if attachment else None,
            document_name=attachment.name if attachment else None,
            created_at=self.ctx.now(),
        )
        self.db.add(request)
        try:
            self.db.commit()
        except IntegrityError:  # A concurrent request from the same member won the race.
            self.db.rollback()
            raise ServiceError("You already have a pending request. Please wait for the club manager's decision.") from None
        return request

    def _resolve(self, request: FreezeRequest, status: RequestStatus) -> None:
        """Close a request with its final status and the current time."""
        request.status, request.resolved_at = status, self.ctx.now()

    def _apply_freeze(self, member: Member, start: date, end: date) -> list[StudioClass]:
        """Apply an approved freeze: extend the validity and release (with refunds) the bookings inside it.

        Returns the classes whose bookings were released.
        """
        member.freeze_start, member.freeze_end = start, end
        member.valid_until += timedelta(days=(end - start).days + 1)
        released = self.bookings.release_future_bookings(
            member, refund=True, should_release=lambda studio_class: member.is_frozen_on(studio_class.starts_at.date())
        )
        refresh_member_status(member, self.ctx.today())
        return released

    def _apply_unfreeze(self, member: Member) -> list[StudioClass]:
        """End the freeze today; validity loses the freeze days that were not used."""
        today = self.ctx.today()
        unused_days = max(0, (member.freeze_end - max(today, member.freeze_start)).days + 1)
        member.valid_until -= timedelta(days=unused_days)
        member.freeze_start = member.freeze_end = None
        released = self.bookings.release_future_bookings(
            member, refund=True, should_release=lambda studio_class: studio_class.starts_at.date() > member.valid_until
        )
        refresh_member_status(member, today)
        return released

    @staticmethod
    def _decision_message(request: FreezeRequest, member: Member, released: int) -> tuple[str, str]:
        """The subject and body of the email/Telegram notice that tells the member the decision."""
        verdict = "approved" if request.status == RequestStatus.APPROVED else "declined"
        if request.kind == RequestKind.FREEZE:
            body = f"Your freeze request for {request.start_date} to {request.end_date} ({request.days} days) was {verdict} by the club manager."
            if verdict == "approved":
                body += f" Your plan is now valid until {member.valid_until}."
                if released:
                    body += f" {released} class booking(s) inside the freeze were released and their credits refunded."
            return f"Freeze request {verdict}", body
        body = f"Your unfreeze request was {verdict} by the club manager."
        if verdict == "approved":
            body += (
                f" Your plan is active again and valid until {member.valid_until}. "
                "Spots released during the freeze are not held, so please book again any classes you want to attend."
            )
        return f"Unfreeze request {verdict}", body
