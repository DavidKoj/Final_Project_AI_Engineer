"""LLM steps: understanding a free-text message, and answering policy questions by quoting the PDF (RAG).

The LLM only interprets text. Every value it extracts is validated by the same deterministic
parsers and business rules as a typed answer before anything happens.
"""

import logging
from collections.abc import Callable, Iterable
from typing import Literal, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.runnables import Runnable, RunnableBranch, RunnableLambda, RunnablePassthrough
from langchain_ollama import ChatOllama
from pydantic import BaseModel, Field

from app.agent.state import Role
from app.clock import club_today
from app.config import settings
from app.integrations.rag import HEADING_MARK, PolicyKnowledgeBase

logger = logging.getLogger(__name__)

Intent = Literal[
    "help", "ask_policy",
    "register", "sign_in", "forgot_id",
    "show_schedule", "show_status", "book_class", "cancel_booking",
    "request_freeze", "request_unfreeze", "withdraw_request", "cancel_plan",
    "add_class", "edit_class", "cancel_class", "class_roster", "pending_requests", "decide_request", "sync_calendar",
    "other",
]  # fmt: skip


class Understanding(BaseModel):
    """The intent of a message plus any values the user stated explicitly."""

    intent: Intent
    class_id: Optional[int] = Field(None, description="class number, e.g. 12 from '#12' or 'class 12'")
    start_date: Optional[str] = Field(None, description="freeze start date, YYYY-MM-DD")
    end_date: Optional[str] = Field(None, description="freeze end date, YYYY-MM-DD")
    freeze_days: Optional[int] = Field(None, description="freeze length in days when no end date is given")
    email: Optional[str] = None
    member_name: Optional[str] = None
    member_id: Optional[str] = Field(None, description="member ID such as MEM-1234ABCD")
    plan: Optional[Literal["monthly", "annual", "punch_card"]] = None
    class_name: Optional[str] = None
    room: Optional[str] = Field(None, description="Studio Room A or Studio Room B")
    instructor: Optional[str] = None
    class_datetime: Optional[str] = Field(None, description="class date and time, YYYY-MM-DD HH:MM")
    capacity: Optional[int] = None
    reason: Optional[str] = Field(None, description="reason for cancelling a class")
    request_id: Optional[str] = Field(None, description="request ID such as FRZ-1A2B3C4D or UNF-1A2B3C4D")
    approve: Optional[bool] = Field(None, description="true to approve a request, false to decline it")
    month: Optional[str] = Field(None, description="month as YYYY-MM")


class ModelUnavailable(Exception):
    """The language model did not answer (not running, not reachable or failed)."""


class ReplyKind(BaseModel):
    """What a reply to an open question is: the answer, a question about the club, or a different request."""
    kind: Literal["answer", "club_question", "new_request"]


def _chat_model(temperature: float = 0.0) -> ChatOllama:
    """A ChatOllama client of the configured chat model."""
    return ChatOllama(
        base_url=settings.ollama_base_url,
        model=settings.ollama_chat_model,
        temperature=temperature,
        num_predict=settings.ollama_num_predict,
        keep_alive=settings.ollama_keep_alive,
    )


HISTORY_FOR_LLM = 2  # turns
HISTORY_REPLY_CHARS = 300  # long replies (schedules, help) only add prompt time on a CPU


def _history_messages(history: Iterable[list[str]]) -> list[BaseMessage]:
    """The last turns of the conversation as chat messages (long bot replies are shortened)."""
    messages: list[BaseMessage] = []
    for user_text, bot_text in list(history)[-HISTORY_FOR_LLM:]:
        messages += [HumanMessage(user_text), AIMessage(bot_text[:HISTORY_REPLY_CHARS])]
    return messages


class OllamaUnderstander:
    """Classifies messages with the local LLM, returning structured output only (the model never writes replies)."""

    def __init__(self, intent_descriptions: dict[str, str]):
        """Build the intent list for the prompt and the two structured-output models."""
        self._intents = "\n".join(f"- {intent}: {description}" for intent, description in intent_descriptions.items())
        self._model = _chat_model().with_structured_output(Understanding, method="json_schema")
        self._reply_model = _chat_model().with_structured_output(ReplyKind, method="json_schema")

    def __call__(self, text: str, role: Role, history: list[list[str]], open_question: Optional[str] = None) -> Understanding:
        """Classify a message. With open_question, a reply that answers it comes back as intent 'other'."""
        if open_question:
            kind = self._reply_kind(open_question, text)
            if kind == "answer":
                return Understanding(intent="other")
            if kind == "club_question":
                return Understanding(intent="ask_policy")
        today = club_today()
        # The fixed instructions come first and the changing details last, so Ollama can reuse its
        # cached prompt prefix and only process the new tokens of each message.
        system = (
            "You classify messages sent to the Telegram assistant of Country Park Health & Fitness Club.\n"
            f"Choose the single best intent for the user's latest message:\n{self._intents}\n"
            "- other: greetings, thanks or anything unrelated to the club\n"
            "Rules:\n"
            "- Questions about how the club works (hours, prices, rules, policies) are ask_policy, even when they mention "
            "freezing or cancelling. Use action intents only when the user wants to perform the action now.\n"
            "- Classify the latest message on its own; earlier messages are context only. Random letters, gibberish or a "
            "message with no clear request is other.\n"
            "- Extract only values the user explicitly stated; leave everything else null.\n"
            "- Write dates as YYYY-MM-DD and date-times as YYYY-MM-DD HH:MM, resolving words such as 'tomorrow' or "
            "'next Monday' from today's date.\n"
            f"Today is {today:%A} {today}. The user is currently in {role} mode."
        )
        try:
            return self._model.invoke([SystemMessage(system), *_history_messages(history), HumanMessage(text)])
        except Exception as error:
            logger.exception("Intent understanding failed")
            raise ModelUnavailable from error

    def _reply_kind(self, question: str, reply: str) -> str:
        """Is a reply to the assistant's open question an answer, a question about the club, or a new request?"""
        prompt = (
            "A fitness club assistant asked the user a question and is waiting for the answer. Decide what the user's "
            "reply is:\n"
            "- answer: it gives the information the question asks for, even loosely or with extra words: a name, a "
            "reason or explanation, a date in any form ('next Monday please'), a number, a choice, yes/no, or a "
            "statement such as 'the instructor is sick'.\n"
            "- club_question: the user asks something about the club instead (hours, prices, rules, what is needed).\n"
            "- new_request: instead of giving that information, the user asks for a different action (book, cancel, "
            "sign in, register, show something, freeze, ...) or says they need something else, such as 'I forgot my "
            "member ID' or 'I don't have a member ID'. A short phrase naming something the assistant can show or do "
            "('my status', 'pending requests', 'the schedule', 'my bookings') is a new_request, never a name.\n"
            "When unsure, choose answer.\n\n"
            "Examples:\n"
            'Question: "What is the full name of the plan holder?" Reply: "Noa Cohen" -> answer\n'
            'Question: "What is the full name of the plan holder?" Reply: "my status" -> new_request\n'
            'Question: "Who is the instructor?" Reply: "Roni" -> answer\n'
            'Question: "Who is the instructor?" Reply: "pending requests" -> new_request\n'
            'Question: "What is the reason?" Reply: "the instructor is sick" -> answer\n'
            'Question: "From which date should the freeze start?" Reply: "next Monday" -> answer\n'
            'Question: "From which date should the freeze start?" Reply: "can I freeze for 100 days?" -> club_question\n'
            'Question: "Please send your member ID." Reply: "I forgot it" -> new_request\n\n'
            f'Question: "{question}"\nReply: "{reply}"'
        )
        try:
            return self._reply_model.invoke([HumanMessage(prompt)]).kind
        except Exception:
            logger.exception("Reply classification failed")
            return "answer"

    def warm_up(self) -> bool:
        """Load the model into memory and cache both prompt prefixes before the first user message."""
        try:
            self("hello", "guest", [])
        except ModelUnavailable:
            logger.warning("Warm-up failed: the chat model did not answer; it will be loaded on the first message.")
            return False
        self._reply_kind("What is the full name of the plan holder?", "Dana Levi")
        return True


NOT_IN_POLICY = "I could not find that in the club policy. The front desk will be happy to help."
QUOTE_INTRO = "📄 From the club policy:"
MAX_QUOTED = 4


class PolicyQuote(BaseModel):
    """Which policy sentences answer the question (the reply quotes them word for word)."""

    sentence_numbers: list[int] = Field(
        default_factory=list, description="numbers of the fewest sentences that answer the question; empty when none does"
    )


_QUOTE_SYSTEM = (
    "You help the assistant of Country Park Health & Fitness Club answer questions by quoting the club policy word "
    "for word. Below are numbered policy sentences under their headings. Choose the numbers of the fewest sentences "
    f"(at most {MAX_QUOTED}) that directly answer the user's latest question.\n"
    "- A sentence answers only about what it names: an age limit for the sauna is not an age limit for the pool, and "
    "what happens when a class is cancelled is not what happens when a plan is cancelled.\n"
    "- A sentence that contains the answer among other details still answers the question, and so does a sentence "
    "the answer follows from (the opening hours answer 'are you open at 8 on Saturday?').\n"
    "- A sentence saying there is no such rule or limit ('has no minimum age') answers a question about that rule.\n"
    "- Prefer the one sentence that states the rule asked about; add another only when the answer needs it.\n"
    "- Return an empty list only when none of the sentences is about what the question asks.\n\n"
    "Policy sentences:\n{sentences}"
)


def numbered_sentences(chunks: Iterable[str]) -> list[tuple[str, str]]:
    """The (heading, sentence) pairs of the retrieved chunks, without repeats, in retrieval order."""
    pairs: dict[str, str] = {}
    for chunk in chunks:
        heading, *lines = chunk.split("\n")
        for line in lines:
            pairs.setdefault(line, heading.removeprefix(HEADING_MARK))
    return [(heading, sentence) for sentence, heading in pairs.items()]


def _sentence_list(numbered: list[tuple[str, str]]) -> str:
    """The numbered sentences as prompt text, grouped under their section headings."""
    lines, heading = [], None
    for number, (section, sentence) in enumerate(numbered, start=1):
        if section != heading:
            lines.append(f"{HEADING_MARK}{section}")
            heading = section
        lines.append(f"[{number}] {sentence}")
    return "\n".join(lines)


def quote_reply(numbered: list[tuple[str, str]], quote: PolicyQuote) -> str:
    """The chosen sentences, word for word, in policy order; numbers that were not offered are ignored."""
    chosen = sorted({number for number in quote.sentence_numbers if 1 <= number <= len(numbered)})[:MAX_QUOTED]
    if not chosen:
        return NOT_IN_POLICY
    return "\n".join([QUOTE_INTRO, *(f"“{numbered[number - 1][1]}”" for number in chosen)])


def policy_chain(search: Callable[[str], list[str]], model: Runnable) -> Runnable:
    """The RAG chain (LCEL): retrieve -> number the sentences -> the model picks numbers -> quote them.

    The model never writes the answer: it returns a PolicyQuote (structured output) and the reply is
    built from the policy's own sentences. Input: {"question": str, "history": [[user text, bot reply], ...]}.
    """
    prompt = ChatPromptTemplate.from_messages(
        [("system", _QUOTE_SYSTEM), MessagesPlaceholder("history"), ("human", "{question}")]
    )
    choose = RunnablePassthrough.assign(sentences=lambda inputs: _sentence_list(inputs["numbered"])) | prompt | model
    return (
        RunnablePassthrough.assign(
            numbered=RunnableLambda(lambda inputs: numbered_sentences(search(inputs["question"]))),
            history=RunnableLambda(lambda inputs: _history_messages(inputs["history"])),
        )
        | RunnableBranch(
            (lambda inputs: not inputs["numbered"], RunnableLambda(lambda inputs: NOT_IN_POLICY)),
            RunnablePassthrough.assign(quote=choose)
            | RunnableLambda(lambda inputs: quote_reply(inputs["numbered"], inputs["quote"])),
        )
    )


class PolicyAnswerer:
    """Answers questions about the club by quoting the policy PDF, through the RAG chain."""

    def __init__(self, knowledge_base: PolicyKnowledgeBase):
        """Build the RAG chain over the knowledge base with a structured-output model."""
        model = _chat_model(temperature=0).with_structured_output(PolicyQuote, method="json_schema")
        self._chain = policy_chain(knowledge_base.search, model)

    def __call__(self, question: str, history: list[list[str]]) -> str:
        """Answer a club question by quoting the policy; a polite apology if the model fails."""
        try:
            return self._chain.invoke({"question": question, "history": history}).strip() or NOT_IN_POLICY
        except Exception:
            logger.exception("Policy answer failed")
            return "Sorry, I cannot answer questions right now. Please try again in a moment."
