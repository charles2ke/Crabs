"""Core data models for the Open Claw Schengen slot watcher."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Mapping

_SLOT_TIME_PATTERN = re.compile(r"\s*(\d{1,2})[:.](\d{2})(?![\d])(?::\d{2})?\s*([ap]m)?", re.I)
_SLOT_TIME_RANGE_PATTERN = re.compile(
    r"\s*(\d{1,2})[:.](\d{2})(?::\d{2})?\s*([ap]m)?\s*[-–]\s*"
    r"(\d{1,2})[:.](\d{2})(?::\d{2})?\s*([ap]m)?\s*",
    re.I,
)


def parse_slot_time(raw: str | None) -> time | None:
    """Return the start time in a portal's free-form slot time, if it has one."""
    text = str(raw or "")
    range_match = _SLOT_TIME_RANGE_PATTERN.fullmatch(text)
    if range_match:
        hour, minute = int(range_match.group(1)), int(range_match.group(2))
        meridiem = (range_match.group(3) or "").lower()
        end_hour = int(range_match.group(4))
        end_meridiem = (range_match.group(6) or "").lower()
        if not meridiem and end_meridiem:
            if not (1 <= hour <= 12 and 1 <= end_hour <= 12):
                return None
            start_clock = hour % 12
            end_clock = end_hour % 12
            meridiem = end_meridiem
            if start_clock > end_clock:
                meridiem = "am" if end_meridiem == "pm" else "pm"
        return _make_slot_time(hour, minute, meridiem)
    if re.match(r"\s*\d{1,2}[:.]\d{2}\s*(?:[ap]m\s*)?[-–]\s*\d", text, re.I):
        return None

    match = _SLOT_TIME_PATTERN.match(text)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    meridiem = (match.group(3) or "").lower()
    return _make_slot_time(hour, minute, meridiem)


def _make_slot_time(hour: int, minute: int, meridiem: str) -> time | None:
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
    try:
        return time(hour, minute)
    except ValueError:
        return None


@dataclass(frozen=True)
class ChecklistItem:
    """One document to have ready before the appointment."""

    id: str
    title: str
    #: Longer guidance, shown by ``--checklist`` but not in alerts.
    note: str | None = None
    url: str | None = None
    done: bool = False
    expires: date | None = None
    #: The document must still be valid this many days after the appointment.
    valid_days_after: int = 0


@dataclass(frozen=True)
class WaitlistStatus:
    """What a provider reports about a waitlist."""

    open: bool
    position: int | None = None


@dataclass(frozen=True)
class Watch:
    """A single thing to watch: a consulate/centre in a source country.

    ``country_from`` is where the applicant applies from (e.g. ``"IE"`` for
    Ireland), ``country_to`` is the Schengen state being applied to
    (e.g. ``"FR"``), and ``city`` is the appointment centre location
    (e.g. ``"Dublin"``).
    """

    country_from: str
    country_to: str
    city: str
    visa_category: str = "short-stay"
    provider: str = "mock"
    # Provider specific settings (endpoint URLs, centre ids, ...).
    options: Mapping[str, Any] = field(default_factory=dict)
    alert_on: tuple[str, ...] = ("new",)
    quiet_hours: Mapping[str, Any] | None = None
    throttle: Mapping[str, Any] = field(default_factory=dict)
    health: Mapping[str, Any] = field(default_factory=dict)
    # Per-watch overrides of the global slot filters; ``None`` inherits the
    # global setting.
    earliest: date | None = None
    latest: date | None = None
    min_seats: int | None = None
    #: Only slots at most this many days after today (UTC) are kept.
    within_days: int | None = None
    #: Allowed slot weekdays as :meth:`datetime.date.weekday` numbers (Monday is 0).
    weekdays: tuple[int, ...] | None = None
    #: ``slots`` watches a calendar; ``waitlist`` watches a waitlist's status.
    mode: str = "slots"
    checklist: tuple[ChecklistItem, ...] = ()
    #: Official guidance page linked from alerts; never requested.
    info_url: str | None = None
    traveller_group: str | None = None
    travellers: tuple[str, ...] = ()
    #: Distance to the centre, used only to rank slots by ``closest``.
    distance_km: float | None = None
    #: IANA timezone of the centre, used for calendar invites and history.
    timezone: str | None = None

    @property
    def label(self) -> str:
        suffix = " waitlist" if self.mode == "waitlist" else ""
        return (
            f"{self.country_to} consulate in {self.city}, {self.country_from} "
            f"({self.visa_category}){suffix}"
        )


@dataclass(frozen=True)
class Slot:
    """An appointment slot advertised by a provider."""

    watch: Watch
    slot_date: date
    slot_time: str | None = None
    booking_url: str | None = None
    seats: int = 1

    @property
    def key(self) -> str:
        """Stable identifier used to avoid alerting twice for the same slot."""
        raw = "|".join(
            [
                self.watch.country_from,
                self.watch.country_to,
                self.watch.city,
                self.watch.visa_category,
                self.slot_date.isoformat(),
                self.slot_time or "",
            ]
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def describe(self) -> str:
        when = self.slot_date.isoformat()
        if self.slot_time:
            when = f"{when} {self.slot_time}"
        text = f"{when} - {self.watch.label} - {self.seats} seat(s)"
        if self.booking_url:
            text = f"{text} - {self.booking_url}"
        return text


@dataclass(frozen=True)
class Alert:
    """A slot-change or provider-health event for one watch."""

    watch: Watch
    slots: tuple[Slot, ...]
    created_at: datetime
    event_type: str = "new"
    message: str | None = None
    #: iCalendar text for the first slot, attached by the email and webhook notifiers.
    calendar: str | None = None

    def to_text(self) -> str:
        if self.event_type == "health":
            return f"Health warning for {self.watch.label}: {self.message or 'provider is stale'}"
        if self.event_type == "test":
            return f"Test alert for {self.watch.label}: {self.message or 'notifications work'}"
        if self.event_type == "waitlist":
            return f"Update for {self.watch.label}: {self.message or 'status changed'}"
        event = {
            "new": "new",
            "disappeared": "disappeared",
            "improved": "improved",
        }.get(self.event_type, self.event_type)
        lines = [f"{len(self.slots)} {event} Schengen slot(s) for {self.watch.label}:"]
        lines.extend(f"  * {slot.describe()}" for slot in self.slots)
        if self.message:
            lines.append(self.message)
        return "\n".join(lines)
