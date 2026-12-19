"""Human-in-the-loop approval of freeze and unfreeze requests.

Every request runs in its own LangGraph thread ("approval-<request id>"):

    notify_manager  ->  wait_for_decision (interrupt)  ->  end

The thread's state is checkpointed in SQLite while it waits, so any number of requests from
any number of members can wait in parallel (and survive restarts). It is resumed with the
manager's decision, or closed when the request is withdrawn, expires or the plan is cancelled.
"""

import contextvars
from typing import Any, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from app.agent.texts import request_summary
from app.db.models import FreezeRequest, RequestKind, RequestStatus
from app.services import ServiceError

_STATUS_LABELS = {
    RequestStatus.APPROVED: "✅ Approved",
    RequestStatus.DECLINED: "❌ Declined",
    RequestStatus.EXPIRED: "⌛ Expired — the start date passed (or the freeze already ended)",
    RequestStatus.WITHDRAWN: "↩️ Withdrawn by the member",
    RequestStatus.CANCELLED: "🚫 Closed — the plan is no longer active",
}


class ApprovalState(TypedDict, total=False):
    """The state of one approval thread: the request ID and the final result."""
    request_id: str
    result: str


def card_text(request: FreezeRequest) -> str:
    """The text of the manager's request card, with the final status once the request is closed."""
    member = request.member
    title = "❄️ Freeze request" if request.kind == RequestKind.FREEZE else "☀️ Unfreeze request"
    document = f"📎 {request.document_name or 'Attached'}" if request.document_file_id else "📎 No document attached"
    text = (
        f"{title} {request.request_id}\n"
        f"Member: {member.full_name} ({member.member_id})\n"
        f"Plan: {member.plan.label}, valid until {member.valid_until}\n"
        f"Request: {request_summary(request)}\n"
        f"{document}"
    )
    if request.status != RequestStatus.PENDING:
        text += f"\n\nStatus: {_STATUS_LABELS[request.status]}"
    return text


def card_buttons(request_id: str) -> list[list[tuple[str, str]]]:
    """The Approve / Decline buttons of a request card."""
    return [[("✅ Approve", f"decide:approve:{request_id}"), ("❌ Decline", f"decide:decline:{request_id}")]]


class ApprovalWorkflow:
    """Runs one LangGraph thread per freeze or unfreeze request until the manager decides it or it is closed."""

    def __init__(self, deps: Any, checkpointer):
        """Build the fixed graph: notify_manager, then wait_for_decision, then the end."""
        self._deps = deps
        graph = StateGraph(ApprovalState)
        graph.add_node("notify_manager", self._notify_manager)
        graph.add_node("wait_for_decision", self._wait_for_decision)
        graph.add_edge(START, "notify_manager")
        graph.add_edge("notify_manager", "wait_for_decision")
        graph.add_edge("wait_for_decision", END)
        self._graph = graph.compile(checkpointer=checkpointer)

    # --- Public API ---
    def start(self, request_id: str) -> None:
        """Alert the club manager and wait (checkpointed) for the decision."""
        self._invoke({"request_id": request_id}, request_id)

    def decide(self, request_id: str, approved: bool) -> str:
        """Resume the request's thread with the manager's decision; returns a summary for the manager."""
        if self._is_waiting(request_id):
            result = self._invoke(Command(resume={"approved": approved}), request_id)
            return result["result"]
        return self._apply_decision(request_id, approved)  # no waiting thread (e.g. created before an upgrade)

    def close_resolved(self) -> None:
        """Finish the threads of requests closed without a decision (withdrawn, expired, cancelled)."""
        with self._deps.services_scope() as services:
            request_ids = [r.request_id for r in services.freezes.requests_with_open_workflow()]
        for request_id in request_ids:
            if self._is_waiting(request_id):
                self._invoke(Command(resume={"closed": True}), request_id)
            else:
                self._finish(request_id)

    def resend_pending_cards(self) -> int:
        """Show every pending request to the manager again (the latest card is the one kept up to date)."""
        with self._deps.services_scope() as services:
            pending = services.freezes.pending_requests()
            for request in pending:
                self._send_card(services, request)
            return len(pending)

    # --- Graph nodes ---
    def _notify_manager(self, state: ApprovalState) -> dict:
        """Graph node: send the request card to the manager."""
        with self._deps.services_scope() as services:
            self._send_card(services, services.freezes.get_request(state["request_id"]))
        return {}

    def _wait_for_decision(self, state: ApprovalState) -> dict:
        """Graph node: pause (interrupt) until the thread is resumed.

        decide() resumes it with {'approved': bool}, which applies the decision; close_resolved() resumes it with
        {'closed': True}, which only updates the card.
        """
        decision = interrupt({"request_id": state["request_id"]})
        if "approved" in decision:
            return {"result": self._apply_decision(state["request_id"], decision["approved"])}
        self._finish(state["request_id"])
        return {"result": "closed"}

    # --- Internals ---
    def _apply_decision(self, request_id: str, approved: bool) -> str:
        """Apply the manager's decision through the freeze service and return a summary for the manager."""
        with self._deps.services_scope() as services:
            try:
                decision = services.freezes.decide(request_id, approved)
                request = decision.request
                summary = f"{'Approved' if approved else 'Declined'} {request.kind} request {request_id} for {request.member.full_name}."
                if decision.released_bookings:
                    where = "inside the freeze" if request.kind == RequestKind.FREEZE else "after the new expiry date"
                    summary += f" {decision.released_bookings} booking(s) {where} were released and refunded."
            except ServiceError as error:
                summary = str(error)
        self._finish(request_id)
        return summary

    def _finish(self, request_id: str) -> None:
        """Update the manager's card with the final status and mark the workflow closed."""
        with self._deps.services_scope() as services:
            request = services.freezes.get_request(request_id)
            if request.status == RequestStatus.PENDING:
                return
            if request.admin_message_id and self._deps.admin_chat_id:
                self._deps.telegram.edit(
                    self._deps.admin_chat_id, request.admin_message_id, card_text(request), is_caption=bool(request.document_file_id)
                )
            request.workflow_closed = True
            services.ctx.db.commit()

    def _send_card(self, services, request: FreezeRequest) -> None:
        """Send the request card (with the attached photo or document, if any) and remember its message ID."""
        if not self._deps.admin_chat_id:
            return
        telegram, text, buttons = self._deps.telegram, card_text(request), card_buttons(request.request_id)
        if request.document_file_id:
            message_id: Optional[int] = telegram.send_file(
                self._deps.admin_chat_id, request.document_kind, request.document_file_id, text, buttons
            )
        else:
            message_id = telegram.send_message(self._deps.admin_chat_id, text, buttons)
        request.admin_message_id = message_id
        services.ctx.db.commit()

    def _invoke(self, graph_input, request_id: str) -> dict:
        """Run or resume the request's thread."""
        # Run in a fresh context so the thread never attaches to a chat graph that triggered it.
        return contextvars.Context().run(self._graph.invoke, graph_input, self._config(request_id))

    def _is_waiting(self, request_id: str) -> bool:
        """True if the request's thread is paused waiting for a decision."""
        snapshot = self._graph.get_state(self._config(request_id))
        return any(task.interrupts for task in snapshot.tasks)

    @staticmethod
    def _config(request_id: str) -> dict:
        """The LangGraph config that selects the request's thread."""
        return {"configurable": {"thread_id": f"approval-{request_id}"}}
