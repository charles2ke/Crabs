"""Availability history: when slots were first noticed, kept in the state file."""

from __future__ import annotations

import html
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from .models import Slot, Watch, parse_slot_time

MAX_OPENINGS = 500
#: Slots kept per opening, soonest first; the rest are only counted.
MAX_SLOTS_PER_OPENING = 20
MAX_AGE = timedelta(days=365)
#: Fewer separate openings than this say nothing about a pattern.
MIN_BATCHES = 5
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
DISCLAIMER = (
    "Times show when Open Claw first noticed a slot, so they are only as precise as "
    "the polling schedule. Past openings do not predict future ones."
)


@dataclass(frozen=True)
class Opening:
    """Slots first noticed in the same poll of one watch."""

    seen: datetime
    slots: tuple[tuple[date, str | None, int], ...]
    more: int = 0

    @property
    def total(self) -> int:
        return len(self.slots) + self.more


def _slot_time_key(raw: str | None) -> tuple[int, int, int, str]:
    clock = parse_slot_time(raw)
    if clock is None:
        return 1, 23, 59, raw or ""
    return 0, clock.hour, clock.minute, raw or ""


def record(
    meta: dict[str, Any], watch: Watch, offered: Iterable[Slot], now: datetime, today: date
) -> None:
    """Add slots that were not on offer at the previous successful poll.

    ``offered`` is unfiltered, so changing a filter never looks like a new
    opening. The first poll only sets the baseline: when those slots appeared
    is unknown.
    """
    histories = meta.get("history")
    if not isinstance(histories, dict):
        histories = meta["history"] = {}
    current = {slot.key: slot for slot in offered if slot.slot_date >= today}
    entry = histories.get(watch.label)
    if not isinstance(entry, dict) or not isinstance(entry.get("open"), list):
        histories[watch.label] = {
            "since": now.isoformat(),
            "open": sorted(current),
            "events": [],
        }
        return
    known = set(entry["open"])
    events = [item for item in _events(entry) if _is_recent(item, now)]
    added = sorted(
        (slot for key, slot in current.items() if key not in known),
        key=lambda slot: (slot.slot_date, *_slot_time_key(slot.slot_time)),
    )
    new_events: list[dict[str, Any]] = [
        {
            "seen": now.isoformat(),
            "date": slot.slot_date.isoformat(),
            "time": slot.slot_time,
            "seats": slot.seats,
        }
        for slot in added[:MAX_SLOTS_PER_OPENING]
    ]
    if len(added) > MAX_SLOTS_PER_OPENING:
        new_events[0]["more"] = len(added) - MAX_SLOTS_PER_OPENING
    events.extend(new_events)
    kept = set(list(dict.fromkeys(str(item["seen"]) for item in events))[-MAX_OPENINGS:])
    entry["events"] = [item for item in events if str(item["seen"]) in kept]
    entry["open"] = sorted(current)


def _events(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    events = entry.get("events")
    return [item for item in events if isinstance(item, dict)] if isinstance(events, list) else []


def _is_recent(item: Mapping[str, Any], now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(str(item.get("seen"))) <= MAX_AGE
    except (TypeError, ValueError):
        return False


def _entry(meta: Mapping[str, Any], label: str) -> Mapping[str, Any]:
    histories = meta.get("history")
    entry = histories.get(label) if isinstance(histories, Mapping) else None
    return entry if isinstance(entry, Mapping) else {}


def openings(meta: Mapping[str, Any], watch: Watch) -> list[Opening]:
    """Return the recorded openings of ``watch``, newest first."""
    zone = _zone(watch)
    batches: dict[datetime, tuple[datetime, list[tuple[date, str | None, int]]]] = {}
    more: Counter[datetime] = Counter()
    for item in _events(_entry(meta, watch.label)):
        try:
            instant = datetime.fromisoformat(str(item["seen"])).astimezone(timezone.utc)
            seen = instant.astimezone(zone)
            raw_time = item.get("time")
            slot = (
                date.fromisoformat(str(item["date"])),
                str(raw_time) if raw_time else None,
                int(item.get("seats", 1)),
            )
            extra = int(item.get("more", 0))
        except (KeyError, TypeError, ValueError):
            continue
        batches.setdefault(instant, (seen, []))[1].append(slot)
        more[instant] += extra
    return [
        Opening(
            seen,
            tuple(sorted(slots, key=lambda slot: (slot[0], *_slot_time_key(slot[1])))),
            more[instant],
        )
        for instant, (seen, slots) in sorted(
            batches.items(), key=lambda pair: pair[0], reverse=True
        )
    ]


def tracked_since(meta: Mapping[str, Any], watch: Watch) -> datetime | None:
    try:
        since = datetime.fromisoformat(str(_entry(meta, watch.label).get("since")))
    except ValueError:
        return None
    return since.astimezone(_zone(watch))


def _zone(watch: Watch) -> ZoneInfo | timezone:
    return ZoneInfo(watch.timezone) if watch.timezone else timezone.utc


def zone_name(watch: Watch) -> str:
    return watch.timezone or "UTC"


def when_to_check(found: Sequence[Opening], watch: Watch) -> str:
    """Summarise the weekdays and hours in which openings were noticed."""
    total = len(found)
    if total < MIN_BATCHES:
        return f"not enough data yet ({total} opening(s) recorded; {MIN_BATCHES} needed)"
    days = Counter(opening.seen.weekday() for opening in found)
    hours = Counter(opening.seen.hour for opening in found)
    day_text = ", ".join(f"{WEEKDAYS[day]} ({count})" for day, count in _top(days))
    hour_text = ", ".join(
        f"{hour:02d}:00-{hour:02d}:59 ({count})" for hour, count in _top(hours)
    )
    return (
        f"most often noticed on {day_text}, at {hour_text} {zone_name(watch)}, "
        f"out of {total} openings"
    )


def _top(counts: Counter[int]) -> list[tuple[int, int]]:
    return sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:2]


def slot_text(slot: tuple[date, str | None, int]) -> str:
    when, clock, seats = slot
    parsed = parse_slot_time(clock)
    time_text = f" {parsed:%H:%M}" if parsed is not None else ""
    return f"{when.isoformat()}{time_text} ({seats} seat(s))"


def opening_text(opening: Opening, limit: int = 5) -> str:
    text = ", ".join(slot_text(slot) for slot in opening.slots[:limit])
    more = opening.total - min(limit, len(opening.slots))
    return f"{text} and {more} more" if more > 0 else text


_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Visa slot availability history</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 1rem/1.5 system-ui, sans-serif; max-width: 60rem; margin: 2rem auto; padding: 0 1rem; }}
section {{ margin-top: 2.5rem; }}
.scroll {{ overflow-x: auto; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border-bottom: 1px solid #8886; padding: .5rem; text-align: left; vertical-align: top; }}
td:first-child {{ white-space: nowrap; }}
</style>
</head>
<body>
<h1>Visa slot availability history</h1>
<p>{disclaimer}</p>
<p>Generated by Open Claw on {generated}. It never books or holds appointments.</p>
{sections}
</body>
</html>
"""


def render_html(meta: Mapping[str, Any], watches: Iterable[Watch], now: datetime) -> str:
    """Return a self-contained page that is safe to publish.

    It has no scripts, booking links, traveller names, or checklist data.
    """
    sections = []
    for watch in watches:
        found = openings(meta, watch)
        since = tracked_since(meta, watch)
        parts = [f"<section>\n<h2>{html.escape(watch.label)}</h2>"]
        if since is None:
            parts.append("<p>Not polled yet.</p>")
        else:
            parts.append(
                f"<p>Tracked since {since:%Y-%m-%d %H:%M} {html.escape(zone_name(watch))}. "
                f"When to check: {html.escape(when_to_check(found, watch))}.</p>"
            )
        if found:
            rows = "\n".join(
                f"<tr><td>{opening.seen:%a %Y-%m-%d %H:%M}</td>"
                f"<td>{opening.total}</td>"
                f"<td>{html.escape(opening_text(opening, 10))}</td></tr>"
                for opening in found
            )
            parts.append(
                '<div class="scroll"><table>\n<thead><tr>'
                f"<th scope=\"col\">Noticed ({html.escape(zone_name(watch))})</th>"
                '<th scope="col">Slots</th><th scope="col">Appointments</th></tr></thead>\n'
                f"<tbody>\n{rows}\n</tbody></table></div>"
            )
        elif since is not None:
            parts.append("<p>No new openings noticed since then.</p>")
        parts.append("</section>")
        sections.append("\n".join(parts))
    return _PAGE.format(
        disclaimer=html.escape(DISCLAIMER),
        generated=f"{now.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC",
        sections="\n".join(sections),
    )
