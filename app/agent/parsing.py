"""Deterministic parsing of the user's answers (fast, no LLM involved)."""

import re
from datetime import date, datetime, timedelta
from typing import Optional

from app.policy import PLANS, PlanType
from app.services import ClassChanges, ServiceError
from app.text import collapse_spaces

_YES = {
    "yes", "y", "yeah", "yep", "sure", "ok", "okay", "confirm", "i confirm", "correct", "approve", "agree", "i agree",
    "go ahead", "do it", "yes do it", "yes go ahead", "ok go ahead", "yes sure", "yes i confirm", "yes i agree",
}  # fmt: skip
_NO = {"no", "n", "nope", "decline", "disagree", "i do not agree", "i don't agree", "don't", "do not", "no don't"}
_CANCEL = {"cancel", "stop", "abort", "quit", "exit", "never mind", "nevermind", "forget it"}


def _words(text: str) -> str:
    """Lower-case text with punctuation and emoji removed, e.g. '✅ Yes!' -> 'yes'."""
    return collapse_spaces(re.sub(r"[^\w\s'-]", " ", (text or "").lower()))


def is_cancel(text: str) -> bool:
    """True if the message asks to stop the current flow ('cancel', 'stop', ...)."""
    return _words(text) in _CANCEL


_POLITE = re.compile(r"\b(please|thanks|thank you)\b")


def parse_yes_no(text: str) -> Optional[bool]:
    """Yes / No, also with polite words around it ('yes please', 'no thanks')."""
    words = collapse_spaces(_POLITE.sub(" ", _words(text)))
    return True if words in _YES else False if words in _NO else None


def parse_number(text: str) -> Optional[int]:
    """The first whole number in the text, or None."""
    match = re.search(r"\d+", text or "")
    return int(match.group()) if match else None


def parse_class_number(text: str) -> int:
    """The class number in the text.

    Raises ServiceError if there is none.
    """
    number = parse_number(text)
    if number is None:
        raise ServiceError("Please send the class number (for example: 12).")
    return number


def parse_date(text: str, today: date) -> date:
    """A date from 'today', 'tomorrow' or YYYY-MM-DD.

    Raises ServiceError for any other format.
    """
    words = _words(text)
    if words == "today":
        return today
    if words == "tomorrow":
        return today + timedelta(days=1)
    try:
        return date.fromisoformat(collapse_spaces(text))
    except ValueError:
        raise ServiceError("Please enter the date as YYYY-MM-DD (for example: 2027-03-10).") from None


def parse_datetime(text: str) -> datetime:
    """A date and time written as YYYY-MM-DD HH:MM.

    Raises ServiceError for any other format.
    """
    try:
        return datetime.fromisoformat(collapse_spaces(text).replace("T", " "))
    except ValueError:
        raise ServiceError("Please enter the date and time as YYYY-MM-DD HH:MM (for example: 2027-03-15 18:00).") from None


def parse_month(text: str, today: date) -> tuple[int, int]:
    """A (year, month) from 'this month', 'next month' or YYYY-MM.

    Raises ServiceError for any other format.
    """
    words = _words(text)
    if words in {"this month", "current month", "current"}:
        return today.year, today.month
    if words in {"next month", "next"}:
        following = today.replace(day=28) + timedelta(days=4)
        return following.year, following.month
    match = re.fullmatch(r"(\d{4})-(\d{1,2})", collapse_spaces(text))
    if not match or not 1 <= int(match.group(2)) <= 12:
        raise ServiceError("Please enter the month as YYYY-MM (for example: 2027-03).")
    return int(match.group(1)), int(match.group(2))


def plan_choice(plan_type: PlanType) -> str:
    """The button label of a plan: its name and price."""
    plan = PLANS[plan_type]
    return f"{plan.label} (${plan.price_usd:,})"


def parse_plan(text: str) -> PlanType:
    """The plan named in the text (annual is checked first, so 'annual membership' is not read as monthly).

    Raises ServiceError if no plan is named.
    """
    words = _words(text)
    if "annual" in words or "year" in words:
        return PlanType.ANNUAL
    if "month" in words:
        return PlanType.MONTHLY
    if any(word in words for word in ("punch", "card", "10", "studio", "class")):
        return PlanType.PUNCH_CARD
    raise ServiceError("Please choose one of: Monthly Membership, Annual Membership or 10-Class Studio Punch Card.")


_CHANGE_FIELDS = {
    "class name": "class_name", "class": "class_name", "name": "class_name",
    "room": "room", "location": "room",
    "instructor": "instructor", "teacher": "instructor",
    "date and time": "starts_at", "datetime": "starts_at", "date": "starts_at", "time": "starts_at", "start": "starts_at",
    "capacity": "capacity", "max capacity": "capacity", "spots": "capacity",
}  # fmt: skip


def parse_class_changes(text: str) -> ClassChanges:
    """Parse 'Field: value; Field: value' (one change per part) into ClassChanges."""
    changes = ClassChanges()
    parts = [part for part in re.split(r"[;\n]", text or "") if part.strip()]
    for part in parts:
        key, separator, value = part.partition(":")
        field = _CHANGE_FIELDS.get(_words(key))
        if not separator or not field or not value.strip():
            raise ServiceError(f"I could not read “{part.strip()}” as a change.")  # the question that follows shows the format
        value = value.strip()
        if field == "starts_at":
            changes.starts_at = parse_datetime(value)
        elif field == "capacity":
            if parse_number(value) is None:
                raise ServiceError("Capacity must be a whole number.")
            changes.capacity = parse_number(value)
        else:
            setattr(changes, field, value)
    if not parts:
        raise ServiceError("Please tell me what to change (for example: Room: Studio Room B).")
    return changes
