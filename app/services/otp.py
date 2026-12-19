"""One-time email verification codes: hashed, purpose-bound, rate-limited, attempt-limited, single use."""

import hashlib
import hmac
import secrets
from datetime import timedelta
from typing import Optional

from sqlalchemy import select

from app.db.models import EmailOtp, OtpPurpose
from app.policy import OTP_MAX_ATTEMPTS, OTP_RESEND_COOLDOWN_SECONDS, OTP_TTL_MINUTES
from app.services.context import ServiceContext, ServiceError

_PURPOSE_TITLES = {
    OtpPurpose.REGISTRATION: "plan registration",
    OtpPurpose.RESET_ID: "member ID reset",
    OtpPurpose.TELEGRAM_LINK: "signing in from a new Telegram account",
}


def _hash(email: str, purpose: OtpPurpose, code: str) -> str:
    """Hash a code together with its email and purpose, so only the hash is stored."""
    return hashlib.sha256(f"{email}|{purpose}|{code}".encode()).hexdigest()


class OtpAlreadySent(ServiceError):
    """A valid code for this email and purpose was sent moments ago; the user should use that one."""


class OtpService:
    """One-time email codes: send, verify and consume (registration, member ID reset, Telegram link)."""

    def __init__(self, ctx: ServiceContext):
        """Bind the service to the request's context and database session."""
        self.ctx = ctx
        self.db = ctx.db

    def send(self, email: str, purpose: OtpPurpose) -> Optional[str]:
        """Email a new 6-digit code. Returns the code only when the context exposes codes (development).

        Raises OtpAlreadySent when a still-usable code was sent within the resend cooldown.
        """
        now = self.ctx.now()
        record = self._record(email, purpose)
        if record and now - record.sent_at < timedelta(seconds=OTP_RESEND_COOLDOWN_SECONDS) and self._is_usable(record):
            raise OtpAlreadySent(f"A verification code was emailed to {email} less than a minute ago. Please enter that code.")
        code = f"{secrets.randbelow(1_000_000):06d}"
        if not record:
            record = EmailOtp(email=email, purpose=purpose)
            self.db.add(record)
        record.code_hash = _hash(email, purpose, code)
        record.attempts, record.sent_at = 0, now
        record.expires_at = now + timedelta(minutes=OTP_TTL_MINUTES)
        record.verified_at = record.consumed_at = None
        self.db.commit()
        title = _PURPOSE_TITLES[purpose]
        body = f"Your Country Park verification code for {title} is {code}. It is valid for {OTP_TTL_MINUTES} minutes."
        if not self.ctx.notifier.send_email(email, f"Country Park verification code ({title})", body):
            raise ServiceError("We could not send the verification email right now. Please try again later.")
        return code if self.ctx.expose_otp_codes else None

    def verify(self, email: str, purpose: OtpPurpose, code: str) -> None:
        """Check a code. Wrong codes count as attempts; the code dies after too many attempts."""
        record = self._usable_record(email, purpose)
        if record.attempts >= OTP_MAX_ATTEMPTS:
            raise ServiceError("Too many wrong attempts. Type 'cancel' and start again to get a new verification code.")
        if not hmac.compare_digest(record.code_hash, _hash(email, purpose, (code or "").strip())):
            record.attempts += 1
            self.db.commit()
            left = OTP_MAX_ATTEMPTS - record.attempts
            raise ServiceError(
                f"That code is incorrect. {left} attempt(s) left."
                if left
                else "That code is incorrect. Type 'cancel' and start again to get a new code."
            )
        record.verified_at = self.ctx.now()
        self.db.commit()

    def consume(self, email: str, purpose: OtpPurpose) -> None:
        """Use up a verified code. Does not commit: it is committed with the action it authorizes."""
        record = self._usable_record(email, purpose)
        if not record.verified_at:
            raise ServiceError("Please verify your email with the code we sent first.")
        record.consumed_at = self.ctx.now()

    def _record(self, email: str, purpose: OtpPurpose) -> Optional[EmailOtp]:
        """The stored code for this email and purpose, if any."""
        return self.db.scalars(select(EmailOtp).where(EmailOtp.email == email, EmailOtp.purpose == purpose)).first()

    def _is_usable(self, record: EmailOtp) -> bool:
        """True if the code is unused, not expired and still has attempts left."""
        return not record.consumed_at and record.expires_at >= self.ctx.now() and record.attempts < OTP_MAX_ATTEMPTS

    def _usable_record(self, email: str, purpose: OtpPurpose) -> EmailOtp:
        """The code record for verification.

        Raises ServiceError if there is no code or it expired or was already used.
        """
        record = self._record(email, purpose)
        if not record or record.consumed_at or record.expires_at < self.ctx.now():
            raise ServiceError("This verification code has expired or was already used. Type 'cancel' and start again to get a new one.")
        return record
