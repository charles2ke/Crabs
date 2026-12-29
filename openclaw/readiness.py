"""Document-readiness checklists: definitions, tick-off state, and summaries.

The checklist reminds; it does not verify documents or give legal advice. The
official page of the state being applied to always wins.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Sequence

from .models import ChecklistItem, Watch

ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
MAX_TITLE_LENGTH = 80
#: Most outstanding items named in an alert; the rest are only counted.
MAX_NAMED_ITEMS = 5

READY = "ready"
MISSING = "to do"
EXPIRES = "expires too soon"

#: Items every Schengen short-stay application needs, with whether travellers share them.
DEFAULT_CHECKLIST: tuple[tuple[dict[str, Any], bool], ...] = (
    (
        {
            "id": "passport",
            "title": "Passport",
            "note": (
                "valid at least 3 months after you leave the Schengen area, issued "
                "within the last 10 years, with 2 blank pages"
            ),
            # Counted from the appointment, so this is a minimum: the rule itself
            # counts from the day you leave the Schengen area.
            "valid_days_after": 90,
        },
        False,
    ),
    ({"id": "form", "title": "Application form", "note": "completed and signed"}, False),
    ({"id": "photos", "title": "Photos", "note": "recent, meeting ICAO standards"}, False),
    (
        {
            "id": "insurance",
            "title": "Travel medical insurance",
            "note": "at least EUR 30,000 cover, all Schengen states, whole stay",
        },
        False,
    ),
    (
        {
            "id": "residence",
            "title": "Residence permit",
            "note": "proof that you live legally in the country you apply from",
        },
        False,
    ),
    ({"id": "funds", "title": "Proof of funds", "note": "for the whole stay"}, False),
    ({"id": "accommodation", "title": "Proof of accommodation"}, True),
    (
        {
            "id": "itinerary",
            "title": "Travel plan",
            "note": "purpose of the trip and evidence that you will return",
        },
        True,
    ),
)

_ITEM_KEYS = {"id", "title", "note", "url", "done", "expires", "shared", "valid_days_after"}


def slugify(text: str) -> str:
    """Return a lower-case id made from ``text``; may be empty."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-")


def parse_checklist(raw: Any, travellers: Sequence[str] = ()) -> tuple[ChecklistItem, ...]:
    """Build the items for one watch; raises :class:`ValueError` when invalid.

    With ``travellers``, every item that is not ``shared`` is repeated once per
    person. The separate, reversible name encoding cannot overlap legacy ids.
    """
    if raw is None or raw is False:
        return ()
    if raw is True:
        raw = ["default"]
    if not isinstance(raw, list) or not raw:
        raise ValueError("must be true or a non-empty list")
    parsed: list[tuple[ChecklistItem, bool]] = []
    for entry in raw:
        if entry == "default":
            parsed.extend((ChecklistItem(**item), shared) for item, shared in DEFAULT_CHECKLIST)
        else:
            parsed.append(_parse_item(entry))

    items: list[ChecklistItem] = []
    for item, shared in parsed:
        if shared or not travellers:
            items.append(item)
            continue
        for person in travellers:
            items.append(
                ChecklistItem(
                    id=f"person:{person.encode('utf-8', 'surrogatepass').hex()}:{item.id}",
                    title=f"{item.title} ({person})",
                    note=item.note,
                    url=item.url,
                    done=item.done,
                    expires=item.expires,
                    valid_days_after=item.valid_days_after,
                )
            )
    ids = [item.id for item in items]
    duplicates = sorted({item_id for item_id in ids if ids.count(item_id) > 1})
    if duplicates:
        raise ValueError(f"has duplicate item ids: {', '.join(duplicates)}")
    return tuple(items)


def _parse_item(entry: Any) -> tuple[ChecklistItem, bool]:
    if isinstance(entry, str):
        entry = {"title": entry}
    if not isinstance(entry, Mapping):
        raise ValueError("items must be strings or objects")
    unknown = set(entry) - _ITEM_KEYS
    if unknown:
        raise ValueError(f"has unknown item settings: {', '.join(sorted(map(str, unknown)))}")
    title = entry.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("items need a 'title'")
    title = " ".join(title.split())
    if len(title) > MAX_TITLE_LENGTH:
        raise ValueError(f"item titles must be at most {MAX_TITLE_LENGTH} characters")
    item_id = str(entry.get("id") or slugify(title))
    if not ID_PATTERN.fullmatch(item_id):
        raise ValueError(
            f"item {title!r} needs an 'id' of lower-case letters, digits, '-' or '_'"
        )
    for key in ("done", "shared"):
        if not isinstance(entry.get(key, False), bool):
            raise ValueError(f"item {item_id!r}: '{key}' must be true or false")
    for key in ("note", "url"):
        if entry.get(key) is not None and not isinstance(entry[key], str):
            raise ValueError(f"item {item_id!r}: '{key}' must be a string")
    days = entry.get("valid_days_after", 0)
    if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 3650:
        raise ValueError(f"item {item_id!r}: 'valid_days_after' must be from 0 to 3650")
    expires = entry.get("expires")
    try:
        expiry = parse_iso_date(expires) if expires else None
    except ValueError as exc:
        raise ValueError(f"item {item_id!r}: 'expires' must be YYYY-MM-DD") from exc
    item = ChecklistItem(
        id=item_id,
        title=title,
        note=entry.get("note"),
        url=entry.get("url"),
        done=entry.get("done", False),
        expires=expiry,
        valid_days_after=days,
    )
    return item, bool(entry.get("shared", False))


def parse_iso_date(raw: Any) -> date:
    return datetime.strptime(str(raw), "%Y-%m-%d").date()


def records_for(meta: Mapping[str, Any], label: str) -> Mapping[str, Any]:
    """Return the saved tick-off state of watch ``label``."""
    checklists = meta.get("checklist")
    records = checklists.get(label) if isinstance(checklists, Mapping) else None
    return records if isinstance(records, Mapping) else {}


def item_state(item: ChecklistItem, records: Mapping[str, Any]) -> tuple[bool, date | None]:
    """Return ``(done, expires)``; saved state overrides the config."""
    record = records.get(item.id)
    if not isinstance(record, Mapping):
        if item.id.startswith("person:") and item.id.count(":") == 2:
            item_id = item.id.rsplit(":", 1)[1]
            # An old record could belong to anyone; do not assume config's done=True.
            if any(
                isinstance(key, str)
                and key.count(":") == 1
                and key.endswith(f":{item_id}")
                and isinstance(value, Mapping)
                for key, value in records.items()
            ):
                return False, item.expires
        return item.done, item.expires
    expires = item.expires
    if record.get("expires"):
        try:
            expires = parse_iso_date(record["expires"])
        except ValueError:
            pass
    return record.get("done") is True, expires


def item_status(item: ChecklistItem, records: Mapping[str, Any], on: date) -> str:
    """Return whether ``item`` is ready for an appointment on ``on``."""
    done, expires = item_state(item, records)
    if not done:
        return MISSING
    if expires is not None and expires < on + timedelta(days=item.valid_days_after):
        return EXPIRES
    return READY


def summary(watch: Watch, records: Mapping[str, Any], on: date) -> str | None:
    """Return a one-line readiness summary, or ``None`` without a checklist."""
    if not watch.checklist:
        return None
    outstanding = []
    for item in watch.checklist:
        status = item_status(item, records, on)
        if status == MISSING:
            outstanding.append(item.title)
        elif status == EXPIRES:
            outstanding.append(f"{item.title} ({EXPIRES})")
    total = len(watch.checklist)
    text = f"Documents: {total - len(outstanding)} of {total} ready for {on.isoformat()}"
    if outstanding:
        named = ", ".join(outstanding[:MAX_NAMED_ITEMS])
        more = len(outstanding) - MAX_NAMED_ITEMS
        text = f"{text}; to do: {named}" + (f" and {more} more" if more > 0 else "")
    return text
