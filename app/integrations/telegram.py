"""Outgoing Telegram messages sent by the backend (Bot API over HTTPS).

The bot process receives updates; the backend only sends: decision notices to members and
request cards to the club manager.
"""

import logging
from typing import Any, Optional

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

# Rows of (label, callback_data) inline buttons.
InlineButtons = list[list[tuple[str, str]]]


def _with_keyboard(payload: dict[str, Any], buttons: Optional[InlineButtons]) -> dict[str, Any]:
    """Add inline buttons (label, callback data) to a Bot API payload."""
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in buttons]}
    return payload


class TelegramGateway:
    """Lets the backend send Telegram messages on its own (request cards, notices) through the Bot API."""

    def __init__(self, token: str = settings.telegram_bot_token):
        """Prepare the Bot API base URL; without a token every call is only logged."""
        self._url = f"https://api.telegram.org/bot{token}/" if token else ""
        self._http = httpx.Client(timeout=20)

    def _call(self, method: str, payload: dict[str, Any]) -> Optional[dict]:
        """Call one Bot API method and return its result, or None on any failure (never raises)."""
        if not self._url:
            logger.info("[telegram not sent: no bot token] %s %s", method, payload)
            return None
        try:
            response = self._http.post(self._url + method, json=payload)
            data = response.json()
            if not data.get("ok"):
                logger.warning("Telegram %s failed: %s", method, data.get("description"))
                return None
            return data["result"]
        except Exception as error:  # the request URL contains the bot token, so log only the error type
            logger.warning("Telegram %s failed: %s", method, type(error).__name__)
            return None

    def send_message(self, chat_id: str, text: str, buttons: Optional[InlineButtons] = None) -> Optional[int]:
        """Send a text message; returns its message id."""
        result = self._call("sendMessage", _with_keyboard({"chat_id": chat_id, "text": text}, buttons))
        return result["message_id"] if result else None

    def send_file(self, chat_id: str, kind: str, file_id: str, caption: str, buttons: Optional[InlineButtons] = None) -> Optional[int]:
        """Send a previously uploaded photo or document (by Telegram file id) with a caption."""
        method, field = ("sendPhoto", "photo") if kind == "photo" else ("sendDocument", "document")
        result = self._call(method, _with_keyboard({"chat_id": chat_id, field: file_id, "caption": caption}, buttons))
        return result["message_id"] if result else None

    def edit(self, chat_id: str, message_id: int, text: str, is_caption: bool) -> None:
        """Replace a message's text (or a file's caption) and remove its buttons."""
        if is_caption:
            self._call("editMessageCaption", {"chat_id": chat_id, "message_id": message_id, "caption": text})
        else:
            self._call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text})


class Notifier:
    """Delivers member notifications by email and Telegram (implements services.Notifier)."""

    def __init__(self, mailer, telegram: TelegramGateway):
        """Combine an email sender and the Telegram gateway."""
        self._mailer = mailer
        self._telegram = telegram

    def send_email(self, to: str, subject: str, body: str) -> bool:
        """Send an email; return True if it was sent."""
        return self._mailer.send(to, subject, body)

    def send_telegram(self, chat_id: str, text: str) -> bool:
        """Send a Telegram message; return True if it was sent."""
        return self._telegram.send_message(chat_id, text) is not None
