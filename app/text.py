"""Normalization helpers for free-text user input, shared by the services, agent and bot."""

import re
from typing import Iterable, Optional

from app.policy import STUDIO_ROOMS

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MEMBER_ID_PATTERN = re.compile(r"^MEM-[A-Z0-9]{8}$")


def collapse_spaces(text: Optional[str]) -> str:
    """Trim the text and collapse inner whitespace runs into single spaces."""
    return " ".join((text or "").split())


def name_key(name: str) -> str:
    """Case-insensitive comparison key for member names."""
    return collapse_spaces(name).casefold()


def parse_email(raw: Optional[str]) -> Optional[str]:
    """Return the lower-cased email address, or None when it is not a valid address."""
    email = collapse_spaces(raw).lower()
    return email if EMAIL_PATTERN.match(email) else None


def parse_member_id(raw: Optional[str]) -> Optional[str]:
    """Return the upper-cased member ID (MEM-XXXXXXXX), or None when the format is wrong."""
    member_id = collapse_spaces(raw).upper()
    return member_id if MEMBER_ID_PATTERN.match(member_id) else None


def mask_email(email: str) -> str:
    """Hide most of the local part of an email address, e.g. d***@gmail.com."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def match_choice(raw: Optional[str], choices: Iterable[str]) -> Optional[str]:
    """Return the canonical choice equal to raw (ignoring case and spacing), or None."""
    wanted = name_key(raw or "")
    return next((choice for choice in choices if name_key(choice) == wanted), None)


def parse_room(raw: Optional[str]) -> Optional[str]:
    """Accept 'Studio Room A', 'Room A' or 'A' (any case) and return the canonical room name."""
    letter = name_key(raw or "").removeprefix("studio ").removeprefix("room ").strip()
    return next((room for room in STUDIO_ROOMS if room[-1].casefold() == letter), None)
