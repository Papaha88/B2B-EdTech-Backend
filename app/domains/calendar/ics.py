"""iCalendar (RFC 5545) invitations in the iTIP style (RFC 5546): METHOD:REQUEST and METHOD:CANCEL.

- UID is stable for a meeting (`<event id>@CALENDAR_ICS_DOMAIN`), so every later message updates the
  same entry in the recipient's calendar instead of adding a new one;
- SEQUENCE is the meeting version minus one and only grows, so a client ignores an older message
  that arrives late;
- times are written in UTC, which every client understands without VTIMEZONE blocks; the text of the
  e-mail shows the local time of the meeting.

Lines end with CRLF and are folded at 75 octets without splitting UTF-8 characters.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

PRODID = "-//EdTech LMS//Corporate calendar//RU"
PARTSTAT = {
    "needs_action": "NEEDS-ACTION",
    "accepted": "ACCEPTED",
    "declined": "DECLINED",
    "tentative": "TENTATIVE",
}


@dataclass(frozen=True, slots=True)
class Person:
    name: str
    email: str
    rsvp_status: str = "needs_action"


@dataclass(frozen=True, slots=True)
class Invitation:
    uid: str
    sequence: int
    method: Literal["REQUEST", "CANCEL"]
    start_at: datetime
    end_at: datetime
    title: str
    organizer: Person
    attendees: list[Person] = field(default_factory=list)
    description: str | None = None
    meeting_url: str | None = None
    stamp: datetime | None = None


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def escape_text(value: str) -> str:
    """TEXT value escaping (RFC 5545 3.3.11)."""
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _param(value: str) -> str:
    """A parameter value is always quoted; a quote, control characters and line breaks cannot appear in it."""
    cleaned = "".join(ch for ch in value if ch != '"' and ch >= " ")
    return f'"{cleaned}"'


def _address(email: str) -> str:
    return "mailto:" + "".join(ch for ch in email if ch not in '\r\n";:,')


def fold(line: str) -> str:
    """Split a content line into 75-octet pieces; continuation lines start with one space."""
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return line
    pieces: list[str] = []
    current = b""
    limit = 75
    for char in line:
        raw = char.encode("utf-8")
        if len(current) + len(raw) > limit:
            pieces.append(current.decode("utf-8"))
            current = b""
            limit = 74  # the leading space of a continuation line counts
        current += raw
    pieces.append(current.decode("utf-8"))
    return "\r\n ".join(pieces)


def build(invitation: Invitation) -> str:
    cancelled = invitation.method == "CANCEL"
    description = invitation.description or ""
    if invitation.meeting_url:
        description = f"{description}\n\n{invitation.meeting_url}".strip()
    lines = [
        "BEGIN:VCALENDAR",
        f"PRODID:{PRODID}",
        "VERSION:2.0",
        "CALSCALE:GREGORIAN",
        f"METHOD:{invitation.method}",
        "BEGIN:VEVENT",
        f"UID:{invitation.uid}",
        f"SEQUENCE:{invitation.sequence}",
        f"DTSTAMP:{_utc(invitation.stamp or datetime.now(UTC))}",
        f"DTSTART:{_utc(invitation.start_at)}",
        f"DTEND:{_utc(invitation.end_at)}",
        f"SUMMARY:{escape_text(invitation.title)}",
    ]
    if description:
        lines.append(f"DESCRIPTION:{escape_text(description)}")
    if invitation.meeting_url:
        lines.append(f"LOCATION:{escape_text(invitation.meeting_url)}")
        lines.append(f"URL:{invitation.meeting_url}")
    lines.append(f"ORGANIZER;CN={_param(invitation.organizer.name)}:{_address(invitation.organizer.email)}")
    for person in invitation.attendees:
        lines.append(
            f"ATTENDEE;CN={_param(person.name)};CUTYPE=INDIVIDUAL;ROLE=REQ-PARTICIPANT;"
            f"PARTSTAT={PARTSTAT.get(person.rsvp_status, 'NEEDS-ACTION')};"
            # answers are given on the platform, not by replying to this e-mail
            f"RSVP=FALSE:{_address(person.email)}"
        )
    lines += [
        f"STATUS:{'CANCELLED' if cancelled else 'CONFIRMED'}",
        "TRANSP:OPAQUE",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(fold(line) for line in lines) + "\r\n"
