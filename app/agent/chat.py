"""The chat agent: one LangGraph thread per Telegram user ("chat-<telegram user id>").

    route ──► understand ──► flow_step ⟲ (one step per pass; interrupts to ask a question)
      │            │              │
      └────────────┴──────────────┴──► END

* route       — hat buttons, session checks and fast paths that need no LLM.
* understand  — the LLM picks the intent and extracts stated values; role permissions are
                enforced here, in code.
* flow_step   — deterministic flows validate every value, ask for confirmation and execute.

While a flow waits for an answer the thread is interrupted; the next message resumes it.
A hat button starts a fresh turn, which discards the waiting question.
"""

import threading
from collections import defaultdict
from typing import Any, Optional, Union

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from app.agent.deps import AgentDeps
from app.agent.flows import FLOWS, Flow
from app.agent.flows.engine import CLEAN_FLOW, flow_step
from app.agent.grounding import ground
from app.agent.parsing import is_cancel
from app.agent.state import ChatReply, ChatState, Role
from app.agent.texts import WELCOME, help_text
from app.agent.understanding import ModelUnavailable, Understanding
from app.db.models import Member
from app.text import parse_member_id

EVENTS = ("start", "hat_guest", "hat_member", "hat_admin", "logout", "sync_calendar")
HELP_WORDS = {"help", "/help", "menu", "options", "what can you do", "what can you do?"}

# Fields of a new turn: the input plus a clean flow.
_NEW_TURN = {**CLEAN_FLOW, "buttons": []}

MODEL_UNAVAILABLE = (
    "Sorry, I cannot understand free-text messages right now (the language model is not responding). "
    "Please try again in a moment. The buttons still work."
)

_ROLE_LABELS = {"guest": "👤 Guest", "member": "🔑 Member", "admin": "🛠️ Admin"}


def _reply(text: str, **session) -> Command:
    """End the turn with this reply (and any session change)."""
    return Command(update={"reply": text, "buttons": [], **session}, goto=END)


def _start_flow(intent: str, prefill: Optional[dict] = None, **session) -> Command:
    """Start a flow (with the values the LLM extracted) and continue to the flow_step node."""
    return Command(update={"flow": intent, "prefill": prefill or {}, **session}, goto="flow_step")


# --- LLM values -> slot answers ---
_DIRECT_FIELDS = {
    "class_id": "class_id",
    "start_date": "start_date",
    "end_date": "end_date",
    "email": "email",
    "member_name": "member_name",
    "member_id": "member_id",
    "plan": "plan",
    "class_name": "class_name",
    "room": "room",
    "instructor": "instructor",
    "class_datetime": "starts_at",
    "capacity": "capacity",
    "reason": "reason",
    "request_id": "request_id",
    "month": "month",
}
_CHANGE_LABELS = {"class_name": "Class name", "room": "Room", "instructor": "Instructor", "class_datetime": "Date and time", "capacity": "Capacity"}


def prefill_for(flow: Flow, understanding: Understanding) -> dict[str, str]:
    """Turn the values the LLM extracted into answers for the flow's slots (validated later like typed answers)."""
    values = {slot: str(getattr(understanding, field)) for field, slot in _DIRECT_FIELDS.items() if getattr(understanding, field) is not None}
    if understanding.end_date is None and understanding.freeze_days:
        values["end_date"] = f"{understanding.freeze_days} days"
    if understanding.approve is not None:
        values["decision"] = "Approve" if understanding.approve else "Decline"
    changes = [f"{label}: {getattr(understanding, field)}" for field, label in _CHANGE_LABELS.items() if getattr(understanding, field) is not None]
    if changes:
        values["changes"] = "; ".join(changes)
    slot_names = {slot.name for slot in flow.slots}
    if flow.intent == "edit_class":
        slot_names -= {"class_name", "room", "instructor", "starts_at", "capacity"}
    return {name: value for name, value in values.items() if name in slot_names}


# Outside Admin mode "cancel class 25" means the member's own booking, not cancelling the class.
_OUTSIDE_ADMIN = {"cancel_class": "cancel_booking"}


def _flow_for(intent: str, role: Role) -> Optional[Flow]:
    """The flow for an intent in the current mode (outside Admin mode 'cancel class' means cancelling one's booking)."""
    return FLOWS.get(intent if role == "admin" else _OUTSIDE_ADMIN.get(intent, intent))


class ChatAgent:
    """The chat agent: a LangGraph graph (route, understand, flow_step) with one checkpointed thread per Telegram user.
    """

    def __init__(self, deps: AgentDeps, checkpointer):
        """Build and compile the graph. Each node chooses the next node itself by returning Command(goto=...)."""
        self._deps = deps
        self._user_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        graph = StateGraph(ChatState)
        graph.add_node("route", self._route)
        graph.add_node("understand", self._understand)
        graph.add_node("flow_step", lambda state: flow_step(state, FLOWS, deps, self._switch_target))
        graph.add_edge(START, "route")
        self._graph = graph.compile(checkpointer=checkpointer)

    def handle(self, telegram_user_id: str, text: str = "", event: Optional[str] = None, attachment: Optional[dict] = None) -> ChatReply:
        """Process one message (or button press) from a Telegram user and return the reply."""
        telegram_user_id = str(telegram_user_id)
        config = {"configurable": {"thread_id": f"chat-{telegram_user_id}"}}
        # One input at a time per user, so two quick messages cannot interleave on one state.
        with self._user_locks[telegram_user_id]:
            # If the thread is paused on a question, this message is the answer: resume the flow where it
            # stopped. A keyboard button (event) always starts a new turn and discards the open question.
            waiting = any(task.interrupts for task in self._graph.get_state(config).tasks)
            if waiting and not event:
                result = self._graph.invoke(Command(resume={"text": text, "attachment": attachment}), config)
            else:
                turn = {"telegram_user_id": telegram_user_id, "text": text, "event": event, "attachment": attachment, **_NEW_TURN}
                result = self._graph.invoke(turn, config)
        return self._chat_reply(result)

    @staticmethod
    def _chat_reply(result: dict[str, Any]) -> ChatReply:
        """Turn the graph's result into a ChatReply: the open question if the graph paused, else the final reply."""
        session = {"role": result.get("role") or "guest", "member_id": result.get("member_id")}
        if result.get("__interrupt__"):
            question = result["__interrupt__"][0].value
            return ChatReply(question["text"], list(question.get("buttons") or []), **session)
        return ChatReply(result.get("reply") or "", list(result.get("buttons") or []), **session)

    # --- Nodes ---
    def _route(self, state: ChatState) -> Command:
        """Graph node without LLM: session checks, hat buttons, cancel, help and a bare member ID.

        Every other message goes to the understand node.
        """
        role: Role = state.get("role") or "guest"
        member_id = state.get("member_id")
        telegram_user_id = state["telegram_user_id"]
        event, text = state.get("event"), (state.get("text") or "").strip()

        if role == "member" and not self._live_linked_member(member_id, telegram_user_id):
            notice = "Your member session ended (the plan is no longer active or this account is no longer linked to it). You are now in Guest mode."
            return _reply(f"{notice}\n\n{help_text('guest')}", role="guest", member_id=None)
        if role == "admin" and not self._deps.is_admin(telegram_user_id):
            role = "guest"

        if event:
            return self._handle_event(event, role, member_id, telegram_user_id)
        if state.get("attachment"):
            return _reply("I can use photos and documents only as part of a freeze or unfreeze request. What would you like to do?", role=role)
        if is_cancel(text):
            return _reply("There is nothing in progress to cancel. What would you like to do?", role=role)
        if text.lower() in HELP_WORDS:
            return _start_flow("help", role=role)
        if parse_member_id(text):  # a member ID on its own signs in to that plan, from any mode
            return _start_flow("sign_in", {"member_id": text}, role="guest", member_id=None)
        return Command(update={"role": role}, goto="understand")

    def _understand(self, state: ChatState) -> Command:
        """Graph node: classify the message with the LLM, ground the values, check the role and start the flow.

        The permission check is done in code, never by the model.
        """
        role: Role = state.get("role") or "guest"
        text = state.get("text") or ""
        try:
            understanding = ground(self._deps.understand(text, role, state.get("history") or []), text)
        except ModelUnavailable:
            return _reply(MODEL_UNAVAILABLE)
        flow = _flow_for(understanding.intent, role)
        if flow is None:
            return _reply(f"I'm the Country Park assistant. I did not catch a request in that message.\n\n{self._help_for(role, state.get('member_id'))}")
        if role not in flow.roles:
            return _reply(self._not_in_this_mode(flow, role, state["telegram_user_id"]))
        return _start_flow(flow.intent, prefill_for(flow, understanding))

    def _switch_target(self, state: ChatState, text: str, question: str) -> Union[tuple[str, dict], str, None]:
        """Is a typed answer to the open question really a new request?

        Returns (intent, prefill) for a request (possibly the current one restated), a reply when the
        current mode does not allow it, or None to treat the text as an answer. A single token with a digit or '@' is a mistyped
        value (an ID, a code, a date, an email) and skips the LLM. The message is classified on its
        own, without history, but with the open question, so an answer is not mistaken for a request.
        """
        words = text.split()
        if not words or (len(words) == 1 and any(char.isdigit() or char == "@" for char in words[0])):
            return None
        role: Role = state.get("role") or "guest"
        try:
            understanding = ground(self._deps.understand(text, role, [], question), text)
        except ModelUnavailable:
            return None  # cannot tell: validate the text as an answer
        flow = _flow_for(understanding.intent, role)
        if flow is None:
            return None
        if role not in flow.roles:
            return self._not_in_this_mode(flow, role, state["telegram_user_id"])
        return flow.intent, prefill_for(flow, understanding)

    # --- Helpers ---
    def _handle_event(self, event: str, role: Role, member_id: Optional[str], telegram_user_id: str) -> Command:
        """Handle a keyboard button (start, change hat, log out, calendar sync)."""
        if event == "start":  # a fresh start in Guest mode; linked plans stay linked (one tap on 🔑 Member)
            return _reply(f"{WELCOME}\n\n{help_text('guest')}", role="guest", member_id=None)
        if event == "hat_guest":
            return _reply(self._help_for("guest", None), role="guest")
        if event == "hat_member":  # always ask which plan; the plans this account is linked to are buttons
            return _start_flow("sign_in", role="guest", member_id=None)
        if event == "logout":
            return _reply(f"You are signed out.\n\n{help_text('guest')}", role="guest", member_id=None)
        if not self._deps.is_admin(telegram_user_id):
            return _reply("The Admin mode is available only to the club manager.", role=role)
        if event == "hat_admin":
            return _reply(help_text("admin"), role="admin")
        if event == "sync_calendar":
            return _start_flow("sync_calendar", {"month": "this month"}, role="admin")
        return _reply(f"Unknown action.\n\n{help_text(role)}", role=role)

    def _not_in_this_mode(self, flow: Flow, role: Role, telegram_user_id: str) -> str:
        """Explain why a request is not available in the current mode and how to switch."""
        if "member" in flow.roles:
            return "To do that, please sign in to your plan first: tap 🔑 Member (or send your member ID)."
        if "admin" in flow.roles:
            if self._deps.is_admin(telegram_user_id):
                return "That is a club manager action. Tap 🛠️ Admin to switch to Admin mode first."
            return "Sorry, that action is available only to the club manager."
        return f"That is available in Guest mode. You are in {_ROLE_LABELS[role]} mode — tap 👤 Guest to switch."

    def _live_linked_member(self, member_id: Optional[str], telegram_user_id: str) -> Optional[Member]:
        """The member if the plan is live and still linked to this Telegram account, else None."""
        if not member_id:
            return None
        with self._deps.services_scope() as services:
            member = services.members.find(member_id)
            if member and member.is_live and services.members.is_linked(member, telegram_user_id):
                return member
        return None

    def _help_for(self, role: Role, member_id: Optional[str]) -> str:
        """The help text of a mode (with the plan's details in Member mode)."""
        if role != "member":
            return help_text(role)
        with self._deps.services_scope() as services:
            return help_text("member", services.members.find(member_id or ""))
