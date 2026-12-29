"""Calendar entries for alerted slots.

The entry is a personal, tentative reminder. Creating it does not book or hold
the appointment, and its text says so.
"""

from __future__ import annotations

import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .models import Slot, parse_slot_time

DEFAULT_DURATION_MINUTES = 30
GOOGLE_CALENDAR_URL = "https://calendar.google.com/calendar/render"
_STAMP = "%Y%m%dT%H%M%S"


def _title(slot: Slot) -> str:
    return f"NOT BOOKED YET: {slot.watch.country_to} visa appointment, {slot.watch.city}"


def _span(slot: Slot, duration_minutes: int) -> tuple[str, str, bool]:
    """Return start, end, and whether the entry lasts all day.

    Times are UTC when the centre's timezone is known and "floating" (local to
    the reader) otherwise.
    """
    clock = parse_slot_time(slot.slot_time)
    if clock is None:
        next_day = slot.slot_date + timedelta(days=1)
        return slot.slot_date.strftime("%Y%m%d"), next_day.strftime("%Y%m%d"), True
    start = datetime.combine(slot.slot_date, clock)
    suffix = ""
    if slot.watch.timezone:
        start = start.replace(tzinfo=ZoneInfo(slot.watch.timezone)).astimezone(timezone.utc)
        suffix = "Z"
    end = start + timedelta(minutes=duration_minutes)
    return start.strftime(_STAMP) + suffix, end.strftime(_STAMP) + suffix, False


def _escape(text: str) -> str:
    text = text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return text.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")


def _fold(line: str) -> str:
    """Fold ``line`` to 75 octets without splitting a UTF-8 character."""
    parts: list[str] = []
    current = ""
    size = 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > 75:
            parts.append(current)
            current, size = " ", 1
        current += char
        size += width
    parts.append(current)
    return "\r\n".join(parts)


def build_ics(slot: Slot, created_at: datetime, duration_minutes: int) -> str:
    """Return an iCalendar (RFC 5545) file with one tentative event."""
    start, end, all_day = _span(slot, duration_minutes)
    kind = ";VALUE=DATE" if all_day else ""
    description = "Seen by Open Claw, which never books or holds a slot. Book it yourself"
    description += f": {slot.booking_url}" if slot.booking_url else " on the official portal."
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Open Claw//Visa slot alerts//EN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{slot.key}@openclaw",
        f"DTSTAMP:{created_at.astimezone(timezone.utc).strftime(_STAMP)}Z",
        f"DTSTART{kind}:{start}",
        f"DTEND{kind}:{end}",
        f"SUMMARY:{_escape(_title(slot))}",
        f"LOCATION:{_escape(f'{slot.watch.city}, {slot.watch.country_from}')}",
        f"DESCRIPTION:{_escape(description)}",
        "STATUS:TENTATIVE",
        "TRANSP:TRANSPARENT",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def google_calendar_link(slot: Slot, duration_minutes: int) -> str:
    """Return a link that opens a pre-filled Google Calendar entry.

    Nothing is sent to Google unless the reader opens the link.
    """
    start, end, _ = _span(slot, duration_minutes)
    query = urllib.parse.urlencode(
        {"action": "TEMPLATE", "text": _title(slot), "dates": f"{start}/{end}"}, safe="/"
    )
    return f"{GOOGLE_CALENDAR_URL}?{query}"
