"""Conversation state, checkpointed per Telegram user (thread "chat-<telegram user id>")."""

from dataclasses import dataclass, field
from typing import Literal, Optional, TypedDict

Role = Literal["guest", "member", "admin"]

# A button press or typed message that answers a question the agent asked.
YES, NO = "Yes", "No"


class ChatState(TypedDict, total=False):
    """The state of one user's chat thread, checkpointed in SQLite after every graph step.

    It holds the session (hat), the current input, the flow in progress, the reply and a short history.
    """
    # Session ("hat")
    telegram_user_id: str
    role: Role
    member_id: Optional[str]
    # Current input
    text: str
    event: Optional[str]
    attachment: Optional[dict]
    # Active flow
    flow: Optional[str]
    slots: dict
    prefill: dict
    prepared: list[str]
    notice: Optional[str]
    error: Optional[str]
    confirmed: bool
    # Output
    reply: str
    buttons: list[str]
    history: list[list[str]]


@dataclass
class ChatReply:
    """What the bot shows: a message, optional answer buttons and the current session."""

    text: str
    buttons: list[str] = field(default_factory=list)
    role: Role = "guest"
    member_id: Optional[str] = None
