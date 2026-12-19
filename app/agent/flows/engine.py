"""The flow engine: every action is a Flow that collects its fields, confirms, then runs.

One graph node (`flow_step`) drives all flows. Each pass handles exactly one step and loops back
to itself, so at most one `interrupt()` happens per pass and nothing with side effects runs
before it. That keeps LangGraph's replay-on-resume safe.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any, Optional, Union

from langchain_core.tools import BaseTool
from langgraph.graph import END
from langgraph.types import Command, interrupt

from app.agent.parsing import is_cancel, parse_yes_no
from app.agent.state import NO, YES, ChatState, Role
from app.agent.texts import CANCEL_HINT, NOTHING_CHANGED
from app.db.models import Member
from app.services import Services, ServiceError

HISTORY_TURNS = 4
# Typed answers with at least this many words (and not a button label) are checked for a new request
# before they are parsed, because lenient parsers accept text such as "book a class" as a name. The
# check sees the open question, so a real answer ("Dana Levi Cohen") is still taken as the answer.
SENTENCE_WORDS = 3
# The flow fields of a state with no flow in progress.
CLEAN_FLOW = {"flow": None, "slots": {}, "prefill": {}, "prepared": [], "notice": None, "error": None, "confirmed": False}
BACK_TO_REQUEST = "↩️ Back to your request:"


class EndFlow(Exception):
    """Stop the current flow and reply with this message."""


@dataclass
class Answer:
    """The user's reply to a question: typed text and an optional photo or document."""
    text: str = ""
    attachment: Optional[dict] = None


@dataclass
class Outcome:
    """The result of a flow: the reply text and any session change (for example, signing in)."""
    reply: str
    session: dict = field(default_factory=dict)  # e.g. {"role": "member", "member_id": "MEM-..."}


@dataclass
class FlowContext:
    """What slot parsers, confirm() and run() receive: the request's services, the chat state and the collected slots.
    """
    services: Services
    state: ChatState
    slots: dict
    deps: Any  # app.agent.deps.AgentDeps
    # (state, text, open question) -> (intent, prefill) for a new request to start, a reply text for a
    # request this mode does not allow, or None when the text is not a new request.
    switch_target: Optional[Callable[[ChatState, str, str], Union[tuple[str, dict], str, None]]] = None
    flows: dict = field(default_factory=dict)  # every flow by intent

    @property
    def telegram_user_id(self) -> str:
        """The Telegram user this chat belongs to."""
        return self.state["telegram_user_id"]

    @cached_property
    def member(self) -> Member:
        """The signed-in member, loaded on first use (raises ServiceError if the plan is no longer live)."""
        return self.services.members.get_live(self.state.get("member_id") or "")

    def use_tool(self, chosen: BaseTool, **args) -> str:
        """Invoke one of the agent's LangChain tools with validated arguments and this turn's services."""
        return chosen.invoke(args, config={"configurable": {"services": self.services, "deps": self.deps}})


Text = Union[str, Callable[[FlowContext], str]]


@dataclass(frozen=True)
class Slot:
    """One value a flow needs: how to ask for it, how to validate it, and when it is needed.

    parse() returns the validated value or raises ServiceError; the error is shown and the question is asked again.
    """
    name: str
    ask: Text
    parse: Callable[[FlowContext, Answer], Any]
    choices: Callable[[FlowContext], list[str]] = lambda ctx: []
    needed: Callable[[FlowContext], bool] = lambda ctx: True
    # Runs once before the first question (e.g. emailing a code); returns a notice shown with it.
    prepare: Optional[Callable[[FlowContext], Optional[str]]] = None
    # Any text passes validation (a name, a reason), so every typed reply is checked for a new request first.
    free_text: bool = False


@dataclass(frozen=True)
class Flow:
    """One action of the assistant, described as data: who may use it, the slots to collect, the confirmation question
    and run().
    """
    intent: str
    description: str  # used in the LLM prompt
    roles: frozenset[Role]
    run: Callable[[FlowContext], Union[Outcome, str]]
    slots: tuple[Slot, ...] = ()
    confirm: Optional[Callable[[FlowContext], str]] = None  # question shown with Yes/No before running

    @property
    def is_quick(self) -> bool:
        """Answers at once: nothing to ask and nothing to confirm (help, status, schedule, a club question)."""
        return not self.slots and self.confirm is None


def _text(value: Text, ctx: FlowContext) -> str:
    """Resolve a fixed text or a text built from the context."""
    return value(ctx) if callable(value) else value


def _join(*parts: Optional[str]) -> str:
    """Join the non-empty parts into paragraphs."""
    return "\n\n".join(part for part in parts if part)


def _loop(**update) -> Command:
    """Update the state and run flow_step again (the next step of the flow)."""
    return Command(update=update, goto="flow_step")


def finish(state: ChatState, outcome: Union[Outcome, str]) -> Command:
    """End the flow: reply, apply session changes, reset flow fields and remember the exchange."""
    outcome = outcome if isinstance(outcome, Outcome) else Outcome(outcome)
    history = (state.get("history") or []) + [[state.get("text") or "", outcome.reply]]
    return Command(
        update={
            **CLEAN_FLOW,
            "reply": outcome.reply,
            "buttons": [],
            "history": history[-HISTORY_TURNS:],
            **outcome.session,
        },
        goto=END,
    )


def _ask(question: str, choices: list[str]) -> Answer:
    """Ask the user a question and return the answer.

    The first call pauses the graph (LangGraph interrupt) and the question is sent to the user; when the next message
    resumes the graph, the same call returns that message. Raises EndFlow if the user cancels.
    """
    answer = interrupt({"text": question, "buttons": choices})
    answer = Answer(**answer) if isinstance(answer, dict) else Answer(str(answer))
    if is_cancel(answer.text):
        raise EndFlow(NOTHING_CHANGED)
    return answer


def _new_request(ctx: FlowContext, answer: Answer, question: str, free_text: bool = False) -> Optional[Command]:
    """If the typed answer is really a new request, handle it instead of the open question.

    A quick request (a club question, the status, the schedule, help) is answered, and so is a request
    this mode does not allow; then the open question is asked again. Any other request replaces the
    current one. The current request restated with new values keeps the answers given before the first
    changed one (later answers may depend on it, e.g. a code sent to the email) and takes the rest anew.
    """
    if answer.attachment or not ctx.switch_target:
        return None
    # The last paragraph is the question itself (a schedule or a notice may come before it).
    target = ctx.switch_target(ctx.state, answer.text, question.strip().split("\n\n")[-1][-400:])
    if target is None:
        return None
    if isinstance(target, str):  # a request this mode does not allow: explain, then back to the request
        return _loop(error=f"{target}\n\n{BACK_TO_REQUEST}")
    intent, prefill = target
    if intent == ctx.state.get("flow") and not prefill:
        # The current request again with nothing new: a free-text question (a name) would take the
        # request itself as the answer, so ask it again; other answers are validated by their parser.
        return _loop(error=f"We are already working on that request. {BACK_TO_REQUEST}") if free_text else None
    flow = ctx.flows.get(intent)
    if flow and flow.is_quick:
        try:
            outcome = flow.run(replace(ctx, state={**ctx.state, "text": answer.text}))
        except ServiceError as error:
            outcome = str(error)
        reply = outcome.reply if isinstance(outcome, Outcome) else outcome
        return _loop(error=f"{reply}\n\n{BACK_TO_REQUEST}")
    kept: dict = {}
    if intent == ctx.state.get("flow"):
        for name, value in ctx.slots.items():  # filled in the flow's order
            if name in prefill:
                break
            kept[name] = value
    prepared = [name for name in ctx.state.get("prepared") or [] if name in kept]
    return Command(
        update={**CLEAN_FLOW, "flow": intent, "prefill": prefill, "slots": kept, "prepared": prepared, "text": answer.text},
        goto="flow_step",
    )


def _check_first(slot: Slot, answer: Answer, choices: list[str]) -> bool:
    """Should the reply be checked for a new request before it is validated as the answer?

    Button labels never are. Replies to free-text questions always are; other replies when they look
    like a sentence, because lenient parsers accept text such as "book a class" as a plan choice.
    """
    text = answer.text.strip()
    if not text or text.casefold() in {choice.casefold() for choice in choices}:
        return False
    return slot.free_text or len(text.split()) >= SENTENCE_WORDS


def _fill_slot(slot: Slot, ctx: FlowContext) -> Command:
    """Handle one missing slot: run its preparation once, else validate the LLM's value, else ask for it."""
    state = ctx.state
    prepared = state.get("prepared") or []
    if slot.prepare and slot.name not in prepared:
        return _loop(prepared=prepared + [slot.name], notice=slot.prepare(ctx))

    prefill = dict(state.get("prefill") or {})
    if slot.name in prefill:  # a value the LLM extracted from the user's first message
        raw = prefill.pop(slot.name)
        try:
            return _loop(prefill=prefill, slots={**ctx.slots, slot.name: slot.parse(ctx, Answer(str(raw)))})
        except ServiceError as error:
            return _loop(prefill=prefill, error=str(error))

    asked = _text(slot.ask, ctx)
    choices = slot.choices(ctx)
    answer = _ask(_join(state.get("notice"), state.get("error"), asked), choices)
    checked = _check_first(slot, answer, choices)
    if checked and (switched := _new_request(ctx, answer, asked, slot.free_text)):
        return switched
    try:
        value = slot.parse(ctx, answer)
    except ServiceError as error:
        return (None if checked else _new_request(ctx, answer, asked)) or _loop(error=f"{error} {CANCEL_HINT}", notice=None)
    return _loop(slots={**ctx.slots, slot.name: value}, error=None, notice=None)


def flow_step(state: ChatState, flows: dict[str, Flow], deps: Any, switch_target=None) -> Command:
    """Advance the active flow by one step."""
    flow = flows[state["flow"]]
    scope: AbstractContextManager[Services] = deps.services_scope()
    with scope as services:
        ctx = FlowContext(services, state, dict(state.get("slots") or {}), deps, switch_target, flows)
        try:
            # 1. Collect the first slot that is still missing (and needed).
            slot = next((s for s in flow.slots if s.name not in ctx.slots and s.needed(ctx)), None)
            if slot:
                return _fill_slot(slot, ctx)
            # 2. Every value is valid: ask Yes / No before anything changes.
            if flow.confirm and not state.get("confirmed"):
                confirm_question = flow.confirm(ctx)
                answer = _ask(_join(state.get("error"), confirm_question), [YES, NO])
                decision = parse_yes_no(answer.text)
                if decision is None:
                    return _new_request(ctx, answer, confirm_question) or _loop(error="Please answer Yes or No.")
                if not decision:
                    raise EndFlow(NOTHING_CHANGED)
                return _loop(confirmed=True, error=None)
            # 3. Run the action (usually a tool). A rule that fails now raises ServiceError, whose message is the reply.
            outcome = flow.run(ctx)
        except (EndFlow, ServiceError) as stop:
            outcome = Outcome(str(stop))
    return finish(state, outcome)
