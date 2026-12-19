"""SMTP email delivery. Without SMTP credentials (local development) emails are only logged."""

import logging
import smtplib
from email.message import EmailMessage

from app.config import settings

logger = logging.getLogger(__name__)


class SmtpMailer:
    """Sends email through an SMTP server (e.g. Gmail with an app password); only logs when SMTP is not configured."""

    def send(self, to: str, subject: str, body: str) -> bool:
        """Send one plain-text email.

        Returns True if it was sent (or only logged because SMTP is not configured), False on a delivery error. Never
        raises.
        """
        if not (settings.smtp_email and settings.smtp_app_password):
            logger.info("[email not sent: SMTP not configured] To: %s | %s\n%s", to, subject, body)
            return True
        message = EmailMessage()
        message["From"] = f"{settings.smtp_sender_name} <{settings.smtp_email}>"
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        try:
            if settings.smtp_port == 465:
                with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=15) as server:
                    server.login(settings.smtp_email, settings.smtp_app_password.replace(" ", ""))
                    server.send_message(message)
            else:
                with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as server:
                    server.starttls()
                    server.login(settings.smtp_email, settings.smtp_app_password.replace(" ", ""))
                    server.send_message(message)
            return True
        except Exception:
            logger.exception("Could not send email '%s' to %s", subject, to)
            return False
