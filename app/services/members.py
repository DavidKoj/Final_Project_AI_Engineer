"""Member plans: registration, sign-in from Telegram, member ID reset and plan cancellation."""

import secrets
from datetime import timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.models import Member, OtpPurpose, RequestStatus, TelegramLink
from app.policy import INACTIVE_STATUSES, MEMBER_ID_PREFIX, PLANS, MemberStatus, PlanType
from app.services.bookings import BookingService
from app.services.context import ServiceContext, ServiceError
from app.services.member_status import refresh_member_status, require_live
from app.services.otp import OtpService
from app.text import collapse_spaces, name_key, parse_email, parse_member_id


def require_email(raw: str) -> str:
    """Return the normalized email address.

    Raises ServiceError if the input is not a valid address.
    """
    email = parse_email(raw)
    if not email:
        raise ServiceError("Please enter a valid email address (for example: name@example.com).")
    return email


def require_member_name(raw: str) -> str:
    """Return the member name with normalized spaces.

    Raises ServiceError unless it has 2-120 characters.
    """
    name = collapse_spaces(raw)
    if not 2 <= len(name) <= 120:
        raise ServiceError("The member name must have between 2 and 120 characters.")
    return name


class MemberService:
    """Member accounts: lookup, registration, Telegram links, member ID reset and plan cancellation."""

    def __init__(self, ctx: ServiceContext, otp: OtpService, bookings: BookingService):
        """Bind the service to the request's context, database session, OTP and bookings services."""
        self.ctx = ctx
        self.db = ctx.db
        self.otp = otp
        self.bookings = bookings

    # --- Lookup ---
    def find(self, raw_member_id: str) -> Optional[Member]:
        """Return the member with this ID (any status), with its status refreshed."""
        member_id = parse_member_id(raw_member_id)
        member = self.db.scalars(select(Member).where(Member.member_id == member_id)).first() if member_id else None
        if member:
            refresh_member_status(member, self.ctx.today())
            self.db.commit()
        return member

    def get_live(self, raw_member_id: str) -> Member:
        """Return the member with this ID if the plan is active or frozen.

        Raises ServiceError otherwise.
        """
        member = self.find(raw_member_id)
        if not member or not member.is_live:
            raise ServiceError("This member ID is not active. Please check it, or use 'Forgot ID' to get a new one.")
        return member

    def refresh_all_statuses(self) -> None:
        """Expire plans past their validity and update freeze states (run by the maintenance job)."""
        for member in self.db.scalars(select(Member).where(Member.status.not_in(INACTIVE_STATUSES))):
            refresh_member_status(member, self.ctx.today())
        self.db.commit()

    def live_plans_for_email(self, email: str) -> list[Member]:
        """The active or frozen plans registered with this email (statuses are refreshed first)."""
        members = list(self.db.scalars(select(Member).where(Member.email == email).order_by(Member.id)))
        for member in members:
            refresh_member_status(member, self.ctx.today())
        self.db.commit()
        return [member for member in members if member.is_live]

    # --- Sign-in from Telegram ---
    def linked_plans(self, telegram_user_id: str) -> list[Member]:
        """The live plans this Telegram account already signed in to (no code is needed for them)."""
        links = select(TelegramLink.member_pk).where(TelegramLink.telegram_user_id == telegram_user_id)
        members = list(self.db.scalars(select(Member).where(Member.id.in_(links)).order_by(Member.id)))
        for member in members:
            refresh_member_status(member, self.ctx.today())
        self.db.commit()
        return [member for member in members if member.is_live]

    def is_linked(self, member: Member, telegram_user_id: str) -> bool:
        """True if this Telegram account is linked to the member's plan."""
        return any(link.telegram_user_id == telegram_user_id for link in member.telegram_links)

    def send_link_code(self, member: Member) -> Optional[str]:
        """Email a code that lets a new Telegram account sign in as this member."""
        return self.otp.send(member.email, OtpPurpose.TELEGRAM_LINK)

    def link_telegram(self, member: Member, telegram_user_id: str, code: str) -> None:
        """Link a Telegram account to the plan after verifying the code emailed to the member.

        Raises ServiceError if the code is wrong or expired.
        """
        self.otp.verify(member.email, OtpPurpose.TELEGRAM_LINK, code)
        self.otp.consume(member.email, OtpPurpose.TELEGRAM_LINK)
        self._add_link(member, telegram_user_id)
        self.db.commit()

    # --- Registration ---
    def check_new_plan_name(self, raw_email: str, raw_name: str) -> tuple[str, str]:
        """Validate email and member name; the name must be unique among this email's active plans."""
        email, name = require_email(raw_email), require_member_name(raw_name)
        taken = [m.full_name for m in self.live_plans_for_email(email) if m.name_key == name_key(name)]
        if taken:
            raise ServiceError(
                f"A plan under the name '{taken[0]}' already exists for {email}. "
                "Each plan needs its own member name, so please choose a different name for this plan."
            )
        return email, name

    def send_registration_code(self, raw_email: str) -> Optional[str]:
        """Email a registration code; return it only in development mode."""
        return self.otp.send(require_email(raw_email), OtpPurpose.REGISTRATION)

    def verify_registration_code(self, raw_email: str, code: str) -> None:
        """Check a registration code without using it up (it is consumed when the plan is created)."""
        self.otp.verify(require_email(raw_email), OtpPurpose.REGISTRATION, code)

    def register(
        self, raw_email: str, raw_name: str, plan_type: PlanType, health_declaration_approved: bool, telegram_user_id: str
    ) -> Member:
        """Open a new plan with its own member ID. Requires a verified email code and the health declaration."""
        email, name = self.check_new_plan_name(raw_email, raw_name)
        if not health_declaration_approved:
            raise ServiceError("Registration requires approving the health declaration.")
        plan = PLANS[PlanType(plan_type)]
        self.otp.consume(email, OtpPurpose.REGISTRATION)
        today = self.ctx.today()
        member = Member(
            member_id=self._new_member_id(),
            full_name=name,
            name_key=name_key(name),
            email=email,
            plan_type=plan.type,
            valid_until=today + timedelta(days=plan.validity_days - 1),
            studio_credits=plan.studio_credits,
            status=MemberStatus.ACTIVE,
            created_at=self.ctx.now(),
        )
        self.db.add(member)
        self._add_link(member, telegram_user_id)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            raise ServiceError(f"A plan under the name '{name}' already exists for {email}. Please choose a different name.") from None
        return member

    # --- Member ID reset ---
    def send_reset_code(self, raw_email: str) -> Optional[str]:
        """Email a member ID reset code; return it only in development mode.

        Raises ServiceError if no live plan uses this email.
        """
        email = require_email(raw_email)
        if not self.live_plans_for_email(email):
            raise ServiceError("No active plan uses this email address.")
        return self.otp.send(email, OtpPurpose.RESET_ID)

    def verify_reset_code(self, raw_email: str, code: str) -> list[str]:
        """Verify the reset code and return the member names of the email's active plans."""
        email = require_email(raw_email)
        self.otp.verify(email, OtpPurpose.RESET_ID, code)
        return [member.full_name for member in self.live_plans_for_email(email)]

    def reset_member_id(self, raw_email: str, raw_name: Optional[str], telegram_user_id: str) -> Member:
        """Issue a new member ID for one plan of a verified email; history and calendar stay linked.

        Every Telegram account linked to the old ID is signed out: only the account that made the
        reset (it just verified the email) is linked to the new ID; others must sign in again with a code.
        """
        email = require_email(raw_email)
        plans = self.live_plans_for_email(email)
        if raw_name:
            plans = [member for member in plans if member.name_key == name_key(raw_name)]
        if len(plans) != 1:
            names = ", ".join(m.full_name for m in self.live_plans_for_email(email))
            raise ServiceError(f"Please tell me which member name to reset: {names}.")
        self.otp.consume(email, OtpPurpose.RESET_ID)
        member = plans[0]
        member.member_id = self._new_member_id()
        member.telegram_links.clear()
        self.db.flush()  # delete the old links before re-adding this account (unique per member and account)
        self._add_link(member, telegram_user_id)
        self.db.commit()
        return member

    # --- Plan cancellation ---
    def cancel_plan(self, member: Member) -> int:
        """Cancel the plan immediately and clean up everything tied to it. Returns released bookings."""
        require_live(member, self.ctx.today())
        remaining_credits = member.studio_credits
        # Deleting the whole personal calendar first removes every event in one call.
        if member.calendar_id:
            self.ctx.calendar.delete_member_calendar(member.calendar_id)
            member.calendar_id = None
        released = self.bookings.release_future_bookings(member, refund=False, should_release=lambda _: True)
        for request in member.requests:
            if request.status == RequestStatus.PENDING:
                request.status, request.resolved_at = RequestStatus.CANCELLED, self.ctx.now()
        member.status, member.cancelled_at = MemberStatus.CANCELLED, self.ctx.now()
        member.freeze_start = member.freeze_end = None
        member.studio_credits = 0
        member.telegram_links.clear()
        self.db.commit()
        self.bookings.sync_club_events(released)
        credits_line = f"\nUnused studio credits: {remaining_credits}." if member.plan_type == PlanType.PUNCH_CARD else ""
        self.ctx.notifier.send_email(
            member.email,
            f"Country Park plan cancelled ({member.member_id})",
            f"Hello {member.full_name},\n\nYour {member.plan.label} ({member.member_id}) was cancelled in full and your chip "
            f"was deactivated. Your studio bookings were cancelled.{credits_line}\n"
            "Any refund or remaining balance is settled in person at the front desk.",
        )
        return len(released)

    # --- Internals ---
    def _new_member_id(self) -> str:
        """Generate a random member ID that is not in use yet."""
        while True:
            member_id = f"{MEMBER_ID_PREFIX}-{secrets.token_hex(4).upper()}"
            if not self.db.scalar(select(Member.id).where(Member.member_id == member_id)):
                return member_id

    def _add_link(self, member: Member, telegram_user_id: str) -> None:
        """Link a Telegram account to the member (committed by the caller)."""
        member.telegram_links.append(TelegramLink(telegram_user_id=str(telegram_user_id), created_at=self.ctx.now()))
