"""Wires the real integrations into the agent (built once per process)."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver

from app.agent.approvals import ApprovalWorkflow
from app.agent.chat import ChatAgent
from app.agent.deps import AgentDeps
from app.agent.flows import FLOWS
from app.agent.understanding import OllamaUnderstander, PolicyAnswerer
from app.config import settings
from app.db.session import SessionLocal
from app.integrations.email import SmtpMailer
from app.integrations.google_calendar import GoogleCalendarGateway
from app.integrations.rag import PolicyKnowledgeBase
from app.integrations.telegram import Notifier, TelegramGateway
from app.services import ServiceContext, Services


class Runtime:
    """Builds the real integrations and the agent once per process; every part is created lazily on first use."""

    @cached_property
    def telegram(self) -> TelegramGateway:
        """The Telegram Bot API gateway."""
        return TelegramGateway()

    @cached_property
    def calendar(self):
        """The Google Calendar gateway (or NoCalendar when calendars are disabled)."""
        return GoogleCalendarGateway.from_settings()

    @cached_property
    def notifier(self) -> Notifier:
        """Email and Telegram notifications for members."""
        return Notifier(SmtpMailer(), self.telegram)

    @cached_property
    def knowledge_base(self) -> PolicyKnowledgeBase:
        """The policy PDF index in ChromaDB."""
        return PolicyKnowledgeBase()

    @contextmanager
    def services_scope(self) -> Iterator[Services]:
        """A unit of work: a new database session with all services, closed when the with-block ends."""
        db = SessionLocal()
        try:
            yield Services(ServiceContext(db, self.calendar, self.notifier, expose_otp_codes=settings.dev_mode))
        finally:
            db.close()

    @cached_property
    def checkpointer(self) -> SqliteSaver:
        """The SQLite checkpointer that stores every LangGraph thread (chats and approvals)."""
        Path(settings.langgraph_db_path).parent.mkdir(parents=True, exist_ok=True)
        saver = SqliteSaver(sqlite3.connect(settings.langgraph_db_path, check_same_thread=False))
        saver.setup()
        return saver

    @cached_property
    def deps(self) -> AgentDeps:
        """The agent's dependencies, including the approval workflow."""
        deps = AgentDeps(
            services_scope=self.services_scope,
            understand=OllamaUnderstander({intent: flow.description for intent, flow in FLOWS.items()}),
            answer_policy=PolicyAnswerer(self.knowledge_base),
            telegram=self.telegram,
            admin_chat_id=str(settings.admin_telegram_id) if settings.admin_telegram_id else None,
        )
        # The approval workflow needs the other dependencies, and the tools reach it through deps.
        deps.approvals = ApprovalWorkflow(deps, self.checkpointer)
        return deps

    @cached_property
    def agent(self) -> ChatAgent:
        """The chat agent."""
        return ChatAgent(self.deps, self.checkpointer)


runtime = Runtime()
