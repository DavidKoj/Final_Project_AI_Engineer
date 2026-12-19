"""Derives a member's status (active, frozen, expired) from its dates."""

from datetime import date

from app.db.models import Member
from app.policy import MemberStatus
from app.services.context import ServiceError


def refresh_member_status(member: Member, today: date) -> None:
    """Expire plans past their validity, drop finished freezes and mark plans frozen inside a freeze."""
    if not member.is_live:
        return
    if member.freeze_end and member.freeze_end < today:
        member.freeze_start = member.freeze_end = None
    if member.valid_until < today:
        member.status = MemberStatus.EXPIRED
        member.freeze_start = member.freeze_end = None
        return
    member.status = MemberStatus.FROZEN if member.is_frozen_on(today) else MemberStatus.ACTIVE


def require_live(member: Member, today: date) -> Member:
    """Refresh the member's status and reject expired or cancelled plans."""
    refresh_member_status(member, today)
    if not member.is_live:
        raise ServiceError(f"Member ID {member.member_id} is not active (plan {member.status}).")
    return member
