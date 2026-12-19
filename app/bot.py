"""Telegram bot: a thin client of the backend agent.

The keyboard holds only the "hat" buttons (Guest / Member / Admin / Log out, plus a quick
calendar sync for the club manager). Everything else is free chat; the agent's questions come
with inline answer buttons (choices, Yes / No). The manager's request cards carry Approve /
Decline buttons that call the backend directly.
"""

import asyncio
import logging
from collections import defaultdict
from typing import Any, Optional

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from app.config import settings

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # its request logs would include the bot token
logger = logging.getLogger(__name__)

HAT_EVENTS = {
    "👤 Guest": "hat_guest",
    "🔑 Member": "hat_member",
    "🛠️ Admin": "hat_admin",
    "🔄 Sync Calendar": "sync_calendar",
    "🚪 Log out": "logout",
}
UNAVAILABLE = "Sorry, the assistant is not available right now. Please try again in a moment."
MAX_MESSAGE_LENGTH = 4000
_user_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def is_admin(user_id: int) -> bool:
    """True if this Telegram user is the club manager (only decides which buttons are shown; the backend enforces it).
    """
    return settings.admin_telegram_id is not None and user_id == settings.admin_telegram_id


def hat_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    """The persistent keyboard of mode buttons (Admin buttons only for the manager)."""
    rows = [["👤 Guest", "🔑 Member"]]
    if is_admin(user_id):
        rows.append(["🛠️ Admin", "🔄 Sync Calendar"])
    rows.append(["🚪 Log out"])
    return ReplyKeyboardMarkup([[KeyboardButton(label) for label in row] for row in rows], resize_keyboard=True, is_persistent=True)


def choice_keyboard(choices: list[str]) -> InlineKeyboardMarkup:
    """Answer buttons; callback data carries only the index (Telegram limits it to 64 bytes)."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"choice:{i}")] for i, label in enumerate(choices)])


def split_message(text: str) -> list[str]:
    """Split a long reply into parts within Telegram's message limit, preferably at line breaks."""
    parts = []
    while len(text) > MAX_MESSAGE_LENGTH:
        cut = text.rfind("\n", 0, MAX_MESSAGE_LENGTH)
        cut = cut if cut > 0 else MAX_MESSAGE_LENGTH
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return parts + [text or "…"]


class Backend:
    """HTTP client of the backend API; every call carries the shared X-Internal-Token."""

    def __init__(self):
        """Create the HTTP client for the backend URL with the token header."""
        self._http = httpx.AsyncClient(
            base_url=settings.backend_url, headers={"X-Internal-Token": settings.internal_api_token}, timeout=180
        )

    async def post(self, path: str, body: dict[str, Any]) -> Optional[dict]:
        """POST a JSON body and return the JSON reply, or None if the backend failed or is unreachable."""
        try:
            response = await self._http.post(path, json=body)
            if response.status_code == 200:
                return response.json()
            logger.warning("Backend %s returned %s", path, response.status_code)
        except httpx.HTTPError as error:
            logger.warning("Backend %s failed: %s", path, type(error).__name__)
        return None


backend = Backend()


async def keep_typing(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    """Telegram shows "typing…" for about 5 seconds; repeat it until the reply is ready."""
    while True:
        try:
            await context.bot.send_chat_action(chat_id, ChatAction.TYPING)
        except Exception:  # a failed typing hint must never break the conversation
            pass
        await asyncio.sleep(4)


async def converse(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str = "", event: Optional[str] = None, attachment: Optional[dict] = None) -> None:
    """Send one input to the agent and show its reply. One input at a time per user."""
    user, chat = update.effective_user, update.effective_chat
    async with _user_locks[user.id]:
        typing = asyncio.create_task(keep_typing(context, chat.id))
        try:
            body = {"telegram_user_id": str(user.id), "text": text, "event": event, "attachment": attachment}
            reply = await backend.post("/chat", body)
        finally:
            typing.cancel()
        if reply is None:
            await context.bot.send_message(chat.id, UNAVAILABLE, reply_markup=hat_keyboard(user.id))
            return
        choices = reply.get("buttons") or []
        parts = split_message(reply["text"])
        for part in parts[:-1]:
            await context.bot.send_message(chat.id, part)
        sent = await context.bot.send_message(chat.id, parts[-1], reply_markup=choice_keyboard(choices) if choices else hat_keyboard(user.id))
        # Only the buttons of the latest question are live.
        context.user_data["choices"] = {"message_id": sent.message_id, "labels": choices}


# --- Handlers ---
async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/start: begin again in Guest mode."""
    await converse(update, context, event="start")


async def on_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/help: the help of the current mode."""
    await converse(update, context, text="help")  # help for the current mode; /start begins again in Guest mode


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A typed message, or a keyboard button (sent to the backend as an event)."""
    text = update.message.text.strip()
    event = HAT_EVENTS.get(text)
    await converse(update, context, text="" if event else text, event=event)


async def on_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A photo or document (its caption is sent as the text)."""
    message = update.message
    if message.photo:
        attachment = {"kind": "photo", "file_id": message.photo[-1].file_id, "name": "Photo"}
    else:
        attachment = {"kind": "document", "file_id": message.document.file_id, "name": message.document.file_name or "Document"}
    await converse(update, context, text=message.caption or "", attachment=attachment)


async def on_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on an answer button: send the button's label as if the user had typed it.

    Only the buttons of the latest question are active; older ones get a hint to type the answer.
    """
    query = update.callback_query
    await query.answer()
    current = context.user_data.get("choices") or {}
    labels, index = current.get("labels") or [], int(query.data.split(":", 1)[1])
    await query.edit_message_reply_markup(None)  # an answered question keeps no buttons
    if current.get("message_id") != query.message.message_id or index >= len(labels):
        await query.message.reply_text("These buttons are no longer active. Please type your answer, or use the buttons on the latest message.")
        return
    await converse(update, context, text=labels[index])


async def on_decision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Approve / Decline on a request card; the backend checks the manager and updates the card."""
    query = update.callback_query
    _, verdict, request_id = query.data.split(":", 2)
    await query.answer("Working on it…")
    result = await backend.post(
        f"/requests/{request_id}/decision", {"telegram_user_id": str(update.effective_user.id), "approved": verdict == "approve"}
    )
    await query.message.reply_text(result["text"] if result else "Could not record the decision. Please try again.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log an update that failed."""
    logger.error("Update failed: %s", type(context.error).__name__, exc_info=context.error)


def build_application() -> Application:
    """Create the Telegram application and register the handlers.

    Raises RuntimeError if the bot token or the internal API token is missing.
    """
    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured.")
    if not settings.internal_api_token:
        raise RuntimeError("INTERNAL_API_TOKEN is not configured.")
    application = ApplicationBuilder().token(settings.telegram_bot_token).concurrent_updates(True).build()
    application.add_handler(CommandHandler("start", on_start))
    application.add_handler(CommandHandler("help", on_help))
    application.add_handler(CallbackQueryHandler(on_choice, pattern=r"^choice:\d+$"))
    application.add_handler(CallbackQueryHandler(on_decision, pattern=r"^decide:(approve|decline):[A-Z0-9-]+$"))
    application.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, on_file))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    application.add_error_handler(on_error)
    return application


def main() -> None:
    """Run the bot with long polling."""
    build_application().run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])


if __name__ == "__main__":
    main()
