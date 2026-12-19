"""Keep only values the user really wrote in the current message.

A small local model sometimes copies values from earlier messages or invents them (a date for
"book class 25", an email from the history). Every extracted value must be grounded in the
current text; clear-cut values (class number, email, IDs, room, a written date and time, "N days",
approve/decline, the class name of a new class, "with/instructor to <Name>") are read directly from the
text with patterns, which is more reliable than the model.
"""

import re
from typing import Optional

from app.agent.understanding import Understanding
from app.policy import CLASS_DURATION_MINUTES
from app.text import collapse_spaces

_CLASS_NUMBER = re.compile(r"(?:\b(?:class|session|lesson)(?:\s+(?:number|no\.?))?\s*#?|#)\s*(\d{1,6})\b", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_MEMBER_ID = re.compile(r"\bMEM-[A-Z0-9]{8}\b", re.IGNORECASE)
_REQUEST_ID = re.compile(r"\b(?:FRZ|UNF)-[0-9A-F]{8}\b", re.IGNORECASE)
_ROOM = re.compile(r"\b(?:studio\s+)?room\s+([ab])\b", re.IGNORECASE)
_DAYS = re.compile(r"\b(\d{1,3})\s*days?\b", re.IGNORECASE)
_CAPACITY = re.compile(r"\b(?:capacity|max(?:imum)?|spots?)\D{0,12}(\d{1,3})\b", re.IGNORECASE)
_INSTRUCTOR = re.compile(r"\b(?:with|instructor:?|teacher:?)\s+(?:to\s+)?([A-Z][\w'-]+(?:\s+[A-Z][\w'-]+)?)")
_CLASS_NAME = re.compile("|".join(re.escape(name) for name in CLASS_DURATION_MINUTES), re.IGNORECASE)
_APPROVE = re.compile(r"\b(approve|accept)", re.IGNORECASE)
_DECLINE = re.compile(r"\b(decline|reject|deny)", re.IGNORECASE)
_RELATIVE_DATE = re.compile(
    r"\b(today|tomorrow|tonight|next|this|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|"
    r"aug|sep|sept|oct|nov|dec)\b",
    re.IGNORECASE,
)
_DATETIME = re.compile(r"\b(\d{4}-\d{2}-\d{2})(?:\s+at)?\s+(\d{1,2}):(\d{2})\b", re.IGNORECASE)
_RELATIVE_MONTH = re.compile(r"\b(this|next)\s+month\b", re.IGNORECASE)
_PLAN_WORDS = re.compile(r"\b(annual|year|yearly|month|monthly|punch|card|10|ten|class(?:es)?|studio)\b", re.IGNORECASE)
# Free-text values that must appear word for word in the message.
_LITERAL_FIELDS = ("member_name", "instructor", "reason", "class_name")


def _first(pattern: re.Pattern, text: str, group: int = 0) -> Optional[str]:
    """The first match of the pattern in the text (or one of its groups), or None."""
    match = pattern.search(text)
    return match.group(group) if match else None


def _mentioned(value: str, text: str) -> bool:
    """True if the value is written in the text (ignoring case and extra spaces)."""
    return collapse_spaces(value).casefold() in collapse_spaces(text).casefold()


def _grounded_date(value: Optional[str], text: str) -> Optional[str]:
    """A date the model resolved is kept if it is written in the text or the text names a relative day."""
    if value is None:
        return None
    return value if value.split(" ")[0] in text or _RELATIVE_DATE.search(text) else None


def ground(understanding: Understanding, text: str) -> Understanding:
    """Keep only the values the user really stated in this message.

    The model may copy values from earlier messages or invent them. Literal values must appear in the text, dates must
    be written in it, and clear-cut values (class number, email, member ID, room, request ID) are read from the text
    with patterns instead of trusting the model.
    """
    # A blank value is no value (an empty string would also pass the "written in the text" check).
    values = {key: None if isinstance(value, str) and not value.strip() else value for key, value in understanding.model_dump().items()}
    for field in _LITERAL_FIELDS:
        if values[field] is not None and not _mentioned(values[field], text):
            values[field] = None
    for field in ("start_date", "end_date", "class_datetime"):
        values[field] = _grounded_date(values[field], text)
    written = _DATETIME.search(text)
    if written:  # "2027-03-11 at 10:00" is read from the text, not left to the model
        values["class_datetime"] = f"{written.group(1)} {int(written.group(2)):02d}:{written.group(3)}"
    if values["month"] is not None and values["month"] not in text and not _RELATIVE_DATE.search(text):
        values["month"] = None
    relative_month = _first(_RELATIVE_MONTH, text, 1)
    if relative_month:  # resolved from the club clock by the parser, not by the model
        values["month"] = f"{relative_month.lower()} month"
    if values["plan"] is not None and not _PLAN_WORDS.search(text):
        values["plan"] = None  # "sign up" names no plan: ask which one instead of guessing

    days = _first(_DAYS, text, 1)
    if days and values["end_date"] and values["end_date"] not in text:
        values["end_date"] = None  # "for 14 days": count the days deterministically instead of trusting the model's arithmetic
    room = _first(_ROOM, text, 1)
    capacity = _first(_CAPACITY, text, 1)
    class_number = _first(_CLASS_NUMBER, text, 1)
    if values["instructor"] is None:
        values["instructor"] = _first(_INSTRUCTOR, text, 1)
    if values["class_name"] is None and values["intent"] == "add_class":  # not for edits: naming a class is no change
        values["class_name"] = _first(_CLASS_NAME, text)
    values.update(
        class_id=int(class_number) if class_number else None,
        email=_first(_EMAIL, text),
        member_id=(_first(_MEMBER_ID, text) or "").upper() or None,
        request_id=(_first(_REQUEST_ID, text) or "").upper() or None,
        room=f"Studio Room {room.upper()}" if room else None,
        freeze_days=int(days) if days else None,
        capacity=int(capacity) if capacity else None,
        approve=True if _APPROVE.search(text) else False if _DECLINE.search(text) else None,
    )
    return Understanding(**values)
