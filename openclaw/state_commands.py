"""Commands that read or edit saved state: checklist, snooze, and history.

None of them polls a portal or sends an alert.
"""

from __future__ import annotations

import os
import re
import uuid
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import history, readiness
from .config import Config, ConfigError
from .locking import FileLock, LockError
from .models import Watch
from .monitor import SeenStore, resume_watch, snooze_watch
from .providers._portal_common import redact_booking_url

#: Openings printed per watch by ``--history``.
MAX_LISTED_OPENINGS = 20
MAX_SNOOZE_DAYS = 3650
_DURATION_PATTERN = re.compile(r"(\d{1,5})([dh])", re.I)
_HISTORY_DISABLED_NOTICE = (
    'History recording is disabled; set "history": true at the top level of the config '
    "to record openings."
)


def select_watches(config: Config, wanted: str | None) -> list[Watch]:
    """Return the watches meant by ``--watch``.

    Tried in order: ``all``, the exact label, the destination or traveller
    group, then part of a label. Anything ambiguous is an error, so a command
    never edits a watch the user did not mean.
    """
    watches = list(config.watches)
    if wanted is None:
        if len(watches) == 1:
            return watches
        raise ConfigError(f"choose a watch with --watch: {_labels(watches)}")
    text = wanted.strip().casefold()
    if not text:
        raise ConfigError("--watch must not be empty")
    if text == "all":
        return watches
    tests: tuple[Callable[[Watch], bool], ...] = (
        lambda watch: watch.label.casefold() == text,
        lambda watch: text in (watch.country_to.casefold(), (watch.traveller_group or "").casefold()),
        lambda watch: text in watch.label.casefold(),
    )
    for test in tests:
        found = [watch for watch in watches if text and test(watch)]
        if len(found) == 1:
            return found
        if found:
            raise ConfigError(f"--watch {wanted!r} matches several watches: {_labels(found)}")
    raise ConfigError(f"--watch {wanted!r} matches no watch; choose from: {_labels(watches)}")


def _labels(watches: Iterable[Watch]) -> str:
    return "; ".join(watch.label for watch in watches)


def parse_until(raw: str, now: datetime) -> datetime:
    """Parse ``YYYY-MM-DD``, ``Nd``, or ``Nh`` into a future time."""
    match = _DURATION_PATTERN.fullmatch(raw.strip())
    if match:
        amount = int(match.group(1))
        delta = timedelta(days=amount) if match.group(2).lower() == "d" else timedelta(hours=amount)
        until = now + delta
    else:
        try:
            day = readiness.parse_iso_date(raw.strip())
        except ValueError as exc:
            raise ConfigError("--snooze needs a date (YYYY-MM-DD), days (7d), or hours (12h)") from exc
        until = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    if not now < until <= now + timedelta(days=MAX_SNOOZE_DAYS):
        raise ConfigError("--snooze must end in the future, at most ten years from now")
    return until


def edit_state(config: Config, lock_timeout: float, edit: Callable[[SeenStore], None]) -> None:
    """Apply ``edit`` to the state file while holding its lock."""
    path = config.state_file
    if path is None:
        raise ConfigError("this command needs a state file: set 'state_file' or pass --state")
    with ExitStack() as stack:
        try:
            stack.enter_context(FileLock(path.with_name(path.name + ".lock"), timeout=lock_timeout))
        except LockError as exc:
            raise LockError(
                f"{exc}; retry when it has finished, or stop a continuously running "
                "Open Claw first, change the setting, and start it again"
            ) from exc
        store = SeenStore(path)
        edit(store)
        if store.cold:
            # Nothing has been polled yet, so --bootstrap must still work.
            store.meta["cold"] = True
        if not store.save():
            raise ConfigError(f"cannot write state file {path}")


def snooze(
    config: Config, watches: Sequence[Watch], until: datetime | None, lock_timeout: float
) -> None:
    def edit(store: SeenStore) -> None:
        for watch in watches:
            snooze_watch(store, watch.label, until)

    edit_state(config, lock_timeout, edit)
    how = f"until {until:%Y-%m-%d %H:%M} UTC" if until else "until you run --resume"
    for watch in watches:
        print(f"{watch.label}: no alerts {how}")


def resume(config: Config, watches: Sequence[Watch], lock_timeout: float) -> None:
    resumed: dict[str, bool] = {}

    def edit(store: SeenStore) -> None:
        for watch in watches:
            resumed[watch.label] = resume_watch(store, watch.label)

    edit_state(config, lock_timeout, edit)
    for watch in watches:
        text = "alerts resumed" if resumed[watch.label] else "was not snoozed"
        print(f"{watch.label}: {text}")


def tick(
    config: Config,
    watch: Watch,
    item_ids: Sequence[str],
    done: bool,
    expires: str | None,
    lock_timeout: float,
) -> None:
    """Mark checklist items as ready or not, optionally with an expiry date."""
    known = {item.id for item in watch.checklist}
    if not known:
        raise ConfigError(f"{watch.label} has no 'checklist' in the config")
    unknown = sorted(set(item_ids) - known)
    if unknown:
        raise ConfigError(
            f"unknown checklist item(s): {', '.join(unknown)}; "
            f"choose from: {', '.join(item.id for item in watch.checklist)}"
        )
    try:
        expiry = readiness.parse_iso_date(expires).isoformat() if expires else None
    except ValueError as exc:
        raise ConfigError("--expires must be YYYY-MM-DD") from exc

    def edit(store: SeenStore) -> None:
        checklists = store.meta.get("checklist")
        if not isinstance(checklists, dict):
            checklists = store.meta["checklist"] = {}
        records = checklists.get(watch.label)
        if not isinstance(records, dict):
            records = checklists[watch.label] = {}
        for item_id in item_ids:
            record = records.get(item_id)
            if not isinstance(record, dict):
                record = records[item_id] = {}
            record["done"] = done
            if expiry:
                record["expires"] = expiry

    edit_state(config, lock_timeout, edit)
    print_checklists(config, [watch])


def print_checklists(config: Config, watches: Iterable[Watch]) -> None:
    store = SeenStore(config.state_file)
    today = datetime.now(timezone.utc).date()
    for watch in watches:
        if not watch.checklist:
            print(f"{watch.label}: no checklist configured")
            continue
        on = _next_slot_date(store, watch, today) or today
        records = readiness.records_for(store.meta, watch.label)
        print(f"{watch.label}: {readiness.summary(watch, records, on)}")
        for item in watch.checklist:
            status = readiness.item_status(item, records, on)
            _, expires = readiness.item_state(item, records)
            line = f"  [{'x' if status == readiness.READY else ' '}] {item.id}: {item.title}"
            if item.note:
                line += f" - {item.note}"
            if expires:
                line += f" (expires {expires.isoformat()})"
            if status == readiness.EXPIRES:
                line += f" - {status.upper()}"
            item_url = redact_booking_url(item.url)
            if item_url:
                line += f" - {item_url}"
            print(line)
        if watch.info_url:
            info_url = redact_booking_url(watch.info_url)
            if info_url:
                print(f"  Official guidance: {info_url}")


def _next_slot_date(store: SeenStore, watch: Watch, today: date) -> date | None:
    """Return the earliest date on offer at the last poll, if still ahead."""
    current = store.meta.get("current_slots")
    items = current.get(watch.label) if isinstance(current, dict) else None
    dates = []
    for item in items if isinstance(items, list) else []:
        try:
            dates.append(date.fromisoformat(str(item["date"])))
        except (KeyError, TypeError, ValueError):
            continue
    return min((day for day in dates if day >= today), default=None)


def _unique(watches: Iterable[Watch]) -> list[Watch]:
    """Return one watch per label: watches that share a label share a history."""
    return list({watch.label: watch for watch in watches}.values())


def print_history(config: Config, watches: Iterable[Watch]) -> None:
    store = SeenStore(config.state_file)
    for watch in _unique(watches):
        if watch.mode == "waitlist":
            print(f"{watch.label}: waitlists have no slot history")
            continue
        since = history.tracked_since(store.meta, watch)
        if since is None:
            print(f"{watch.label}: no history yet; it starts with the next poll")
            continue
        found = history.openings(store.meta, watch)
        zone = history.zone_name(watch)
        print(f"{watch.label}: {len(found)} opening(s) since {since:%Y-%m-%d %H:%M} {zone}")
        print(f"  When to check: {history.when_to_check(found, watch)}")
        for opening in found[:MAX_LISTED_OPENINGS]:
            print(f"  * {opening.seen:%a %Y-%m-%d %H:%M} - {history.opening_text(opening)}")
        if len(found) > MAX_LISTED_OPENINGS:
            print(f"  ... and {len(found) - MAX_LISTED_OPENINGS} older opening(s)")
    print(history.DISCLAIMER)
    if not config.history_enabled:
        print(_HISTORY_DISABLED_NOTICE)


def write_history_page(config: Config, watches: Iterable[Watch], path: Path) -> None:
    """Write the history page atomically, so a web server never sees half a page."""
    store = SeenStore(config.state_file)
    slot_watches = [watch for watch in _unique(watches) if watch.mode != "waitlist"]
    page = history.render_html(store.meta, slot_watches, datetime.now(timezone.utc))
    if not config.history_enabled:
        page = page.replace(
            "<h1>Visa slot availability history</h1>",
            f"<h1>Visa slot availability history</h1>\n<p>{_HISTORY_DISABLED_NOTICE}</p>",
            1,
        )
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(10):
            candidate = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                output = candidate.open("x", encoding="utf-8")
            except FileExistsError:
                continue
            temporary = candidate
            with output:
                output.write(page)
            break
        else:
            raise FileExistsError("could not create a unique temporary history page")
        assert temporary is not None
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise ConfigError(f"cannot write history page {path}: {exc}") from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
    print(f"History page written to {path}")
