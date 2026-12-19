"""The agent's dependencies on the outside world, built once in app.runtime and injected as one object."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Optional

from app.services import Services


@dataclass
class AgentDeps:
    """The agent's dependencies on the outside world, built once in app.runtime and passed to the graphs and tools."""
    # Opens a DB session with all business services; closed when the block ends.
    services_scope: Callable[[], AbstractContextManager[Services]]
    # LLM: (text, role, history[, open question]) -> Understanding
    understand: Callable[..., Any]
    # RAG: (question, history) -> answer from the club policy
    answer_policy: Callable[[str, list[list[str]]], str]
    # Sends and edits Telegram messages (send_message, send_file, edit)
    telegram: Any
    # The club manager's Telegram user/chat id; only this account may use the Admin mode.
    admin_chat_id: Optional[str]
    # app.agent.approvals.ApprovalWorkflow, attached after construction (it needs these deps too)
    approvals: Any = None

    def is_admin(self, telegram_user_id: str) -> bool:
        """True if this Telegram user is the club manager."""
        return bool(self.admin_chat_id) and str(telegram_user_id) == str(self.admin_chat_id)
