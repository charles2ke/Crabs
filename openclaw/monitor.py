"""The polling engine: check watches, de-duplicate and alert on new slots."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import random
import tempfile
import time
from uuid import uuid4
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from . import calendar_invite, heartbeat, history, readiness
from .config import Config
from .models import Alert, Slot, WaitlistStatus, Watch, parse_slot_time
from .notifiers import Notifier, NotifierError, build_notifier
from .providers import ChallengeError, ProviderError, RateLimitError, get_provider
from .providers._portal_common import redact_booking_url
from .providers.base import Provider

LOGGER = logging.getLogger("openclaw")

#: Total delivery attempts (first send plus retries on later cycles) per
#: notifier before an undeliverable alert is dropped.
MAX_DELIVERY_ATTEMPTS = 5

#: Longest pause honoured from a portal's ``Retry-After`` header (one day).
MAX_BACKOFF_SECONDS = 24 * 60 * 60


class SeenStore:
    """Remembers which slots have already been alerted on.

    Persisted as JSON so restarts — and scheduled (cron) runs that only ever
    execute a single cycle — do not re-alert on the same appointment. Each
    entry records the watch it belongs to and the appointment date, so stale
    entries for dates in the past can be pruned away.

    Writes are atomic (temp file + :func:`os.replace`), so an interrupted run
    cannot leave a half-written state file behind.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._seen: dict[str, dict[str, str | None]] = {}
        self.meta: dict[str, Any] = {}
        #: True when no usable state file existed, i.e. this is a cold start.
        self.cold = True
        if path and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                LOGGER.warning("ignoring unreadable state file %s", path)
            else:
                self._seen = _parse_state(data)
                if isinstance(data, dict) and isinstance(data.get("_openclaw"), dict):
                    self.meta = dict(data["_openclaw"])
                # A state file made by a command such as --tick, before any
                # poll, is still a cold start for --bootstrap.
                self.cold = self.meta.pop("cold", False) is True

    def __contains__(self, key: str) -> bool:
        return key in self._seen

    def __len__(self) -> int:
        return len(self._seen)

    def add_all(
        self,
        keys: Iterable[str],
        watch_label: str | None = None,
        slot_date: date | None = None,
    ) -> None:
        """Record ``keys`` as already alerted on."""
        entry_date = slot_date.isoformat() if slot_date else None
        self._seen.update(
            (key, {"watch": watch_label, "date": entry_date}) for key in keys
        )
        self.save()

    def add_slots(self, slots: Iterable[Slot], watch_label: str | None = None) -> None:
        """Record ``slots`` as already alerted on, keeping their dates."""
        self._seen.update(
            (
                slot.key,
                {"watch": watch_label, "date": slot.slot_date.isoformat()},
            )
            for slot in slots
        )
        self.save()

    def forget_watch(self, watch_label: str) -> None:
        """Forget the alerted slots of one watch, so open ones alert again.

        Entries from the oldest state format have no watch until its next poll.
        They might belong to this one, and a repeated alert beats a missed one.
        """
        self._seen = {
            key: entry
            for key, entry in self._seen.items()
            if entry.get("watch") not in (None, watch_label)
        }

    def label_slots(self, slots: Iterable[Slot], watch_label: str) -> None:
        """Assign entries from the oldest state format to the watch offering them."""
        for slot in slots:
            entry = self._seen.get(slot.key)
            if entry is not None and entry.get("watch") is None:
                self._seen[slot.key] = {
                    "watch": watch_label,
                    "date": slot.slot_date.isoformat(),
                }

    def prune(
        self,
        valid_keys: Iterable[str],
        failed_watch_labels: Iterable[str] = (),
        today: date | None = None,
    ) -> None:
        """Drop keys that are no longer offered so they can alert again later.

        Entries whose appointment date has already passed are dropped
        unconditionally, so months of scheduled runs cannot grow the state
        file without bound.
        """
        valid = set(valid_keys)
        failed = set(failed_watch_labels)
        today = today or date.today()
        kept: dict[str, dict[str, str | None]] = {}
        for key, entry in self._seen.items():
            if _is_expired(entry.get("date"), today):
                continue
            watch_label = entry.get("watch")
            if key in valid or (failed and (watch_label is None or watch_label in failed)):
                kept[key] = entry
        self._seen = kept
        self.save()

    def save(self) -> bool:
        """Write the state file atomically; return whether it was written."""
        if not self.path:
            return False
        data: dict[str, Any] = {key: self._seen[key] for key in sorted(self._seen)}
        if self.meta:
            data["_openclaw"] = self.meta
        payload = json.dumps(data, sort_keys=True)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=self.path.name + ".",
                suffix=".tmp",
                delete=False,
            ) as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
                tmp_path = Path(handle.name)
            os.replace(tmp_path, self.path)
        except OSError:
            LOGGER.warning("cannot persist state file %s", self.path)
            return False
        return True


def _parse_state(data: object) -> dict[str, dict[str, str | None]]:
    """Read any of the historical state file layouts into the current one."""
    entries: dict[str, dict[str, str | None]] = {}
    if isinstance(data, list):
        return {str(item): {"watch": None, "date": None} for item in data}
    if not isinstance(data, dict):
        return entries
    for key, value in data.items():
        if key == "_openclaw":
            continue
        if isinstance(value, dict):
            watch_label = value.get("watch")
            slot_date = value.get("date")
            entries[str(key)] = {
                "watch": str(watch_label) if watch_label is not None else None,
                "date": str(slot_date) if slot_date is not None else None,
            }
        else:
            entries[str(key)] = {
                "watch": str(value) if value is not None else None,
                "date": None,
            }
    return entries


def _is_expired(raw_date: str | None, today: date) -> bool:
    """True when ``raw_date`` is a valid date strictly before ``today``."""
    if not raw_date:
        return False
    try:
        return datetime.strptime(raw_date, "%Y-%m-%d").date() < today
    except ValueError:
        return False


def in_window(slot: Slot, earliest: date | None, latest: date | None) -> bool:
    """True when ``slot`` falls inside the configured date window."""
    if earliest and slot.slot_date < earliest:
        return False
    if latest and slot.slot_date > latest:
        return False
    return True


def paused_until(store: SeenStore, label: str, now: datetime) -> datetime | None:
    """Return when the portal allows polling watch ``label`` again, if after ``now``."""
    records = store.meta.get("backoff_until")
    if not isinstance(records, dict) or label not in records:
        return None
    try:
        until = datetime.fromisoformat(str(records[label]))
        return until if until > now else None
    except (TypeError, ValueError):
        return None


def is_snoozed(store: SeenStore, label: str, now: datetime) -> bool:
    """True while watch ``label`` is acknowledged or snoozed."""
    record = _snooze_record(store, label)
    if record is None:
        return False
    if record.get("until") is None:
        return True
    try:
        return datetime.fromisoformat(str(record["until"])) > now
    except (TypeError, ValueError):
        return False


def _snooze_record(store: SeenStore, label: str) -> dict[str, Any] | None:
    records = store.meta.get("snoozed")
    record = records.get(label) if isinstance(records, dict) else None
    return record if isinstance(record, dict) else None


def snooze_text(store: SeenStore, label: str, now: datetime) -> str | None:
    """Describe the snooze of watch ``label``, or ``None`` when it is active."""
    record = _snooze_record(store, label)
    if record is None or not is_snoozed(store, label, now):
        return None
    return str(record.get("until") or "resumed")


def snooze_watch(store: SeenStore, label: str, until: datetime | None) -> None:
    """Silence watch ``label`` until ``until``, or until resumed when ``None``.

    Queued alerts are dropped and its alerted slots forgotten, so whatever is
    still on offer afterwards alerts again.
    """
    records = store.meta.get("snoozed")
    if not isinstance(records, dict):
        records = store.meta["snoozed"] = {}
    records[label] = {"until": until.isoformat() if until else None}
    _restore_best_date(store, label, _drop_pending(store, label))
    store.forget_watch(label)
    waitlists = store.meta.get("waitlist")
    if isinstance(waitlists, dict):
        waitlists.pop(label, None)
    _rearm_health_warning(store, label)


def _drop_pending(
    store: SeenStore,
    label: str,
    *,
    event_type: str | None = None,
) -> list[dict[str, Any]]:
    """Remove and return queued alerts of watch ``label`` matching the filters."""
    pending = store.meta.get("pending_alerts")
    if not isinstance(pending, list):
        return []
    dropped = [
        item
        for item in pending
        if isinstance(item, dict)
        and item.get("watch") == label
        and (event_type is None or item.get("event_type", "new") == event_type)
    ]
    store.meta["pending_alerts"] = [item for item in pending if item not in dropped]
    return dropped


def _restore_best_date(
    store: SeenStore, label: str, dropped: Iterable[Mapping[str, Any]]
) -> None:
    """Restore the baseline that existed before a dropped improved alert."""
    best = store.meta.get("best_dates")
    if not isinstance(best, dict) or label not in best:
        return
    for item in dropped:
        if item.get("event_type") == "improved" and item.get("pre_queue_best"):
            best[label] = str(item["pre_queue_best"])
            return
    dates = []
    for item in dropped:
        if item.get("event_type") != "improved":
            continue
        for slot in item.get("slots") or ():
            try:
                dates.append(date.fromisoformat(str(slot["date"])))
            except (KeyError, TypeError, ValueError):
                continue
    if dates:
        best[label] = (max(dates) + timedelta(days=1)).isoformat()


def resume_watch(store: SeenStore, label: str) -> bool:
    """End the snooze of watch ``label``; return whether there was one."""
    if _snooze_record(store, label) is None:
        return False
    del store.meta["snoozed"][label]
    if not store.meta["snoozed"]:
        del store.meta["snoozed"]
    return True


def _rearm_health_warning(store: SeenStore, label: str) -> None:
    """Let a health problem that outlasts a snooze warn again afterwards."""
    records = store.meta.get("health")
    record = records.get(label) if isinstance(records, dict) else None
    if isinstance(record, dict):
        record["warning_active"] = False
        record["challenge_warning_active"] = False


class Monitor:
    """Polls every configured watch and alerts on newly available slots."""

    def __init__(
        self,
        config: Config,
        notifiers: Sequence[Notifier] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] | None = None,
        bootstrap: bool = False,
    ) -> None:
        self.config = config
        self.notifiers = list(
            notifiers if notifiers is not None else (build_notifier(spec) for spec in config.notifiers)
        )
        self.sleeper = sleeper
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.state = SeenStore(config.state_file)
        #: Suppress alerts on a cold state store (see :meth:`run_once`).
        self.bootstrap = bootstrap
        #: Labels of watches whose provider failed during the last cycle.
        self.failed_watches: list[str] = []
        self._providers: dict[str, Provider] = {}
        self.stats: dict[str, dict[str, Any]] = {}

    def check_watch(self, watch: Watch, today: date | None = None) -> list[Slot]:
        """Return the bookable slots currently offered for ``watch``.

        Fetches with :meth:`fetch_slots` and filters with :meth:`filter_slots`;
        ``today`` defaults to the monitor clock's date.
        """
        if today is None:
            today = self.clock().date()
        return self.filter_slots(watch, self.fetch_slots(watch), today)

    def fetch_slots(self, watch: Watch) -> list[Slot]:
        """Return every slot the provider offers for ``watch``, unfiltered."""
        return list(self._provider(watch).fetch(watch))

    def fetch_waitlist(self, watch: Watch) -> WaitlistStatus:
        """Return the waitlist status the provider reports for ``watch``."""
        return self._provider(watch).fetch_waitlist(watch)

    def _provider(self, watch: Watch) -> Provider:
        provider = self._providers.get(watch.provider)
        if provider is None:
            provider = get_provider(watch.provider)
            self._providers[watch.provider] = provider
        return provider

    def filter_slots(self, watch: Watch, slots: Iterable[Slot], today: date) -> list[Slot]:
        """Return the ``slots`` matching the watch's filters, best first.

        Best means soonest unless ``prefer`` is configured.

        Slots dated before ``today``, outside the date window (including the
        rolling ``within_days`` horizon), offering fewer seats than
        ``min_seats``, or on a weekday not listed in ``weekdays`` are left out.
        """
        earliest, latest = self._window(watch, today)
        min_seats = self._min_seats(watch)
        weekdays = self._weekdays(watch)
        return sorted(
            (
                slot
                for slot in slots
                if slot.slot_date >= today
                and in_window(slot, earliest, latest)
                and slot.seats >= min_seats
                and (weekdays is None or slot.slot_date.weekday() in weekdays)
            ),
            key=self.rank,
        )

    def rank(self, slot: Slot) -> tuple[Any, ...]:
        """Return the sort key of ``slot``, applying configured preferences in order."""
        clock = parse_slot_time(slot.slot_time)
        distance = slot.watch.distance_km
        time_key = (
            (0, clock.hour, clock.minute)
            if clock is not None
            else (1, 23, 59)
        )
        scores: dict[str, Any] = {
            "earliest": (slot.slot_date, time_key),
            # A slot without a readable time ranks with the non-preferred half.
            "morning": clock is None or clock.hour >= 12,
            "afternoon": clock is None or clock.hour < 12,
            "most_seats": -slot.seats,
            "closest": float("inf") if distance is None else distance,
        }
        preferred = tuple(scores[name] for name in self.config.prefer)
        if "earliest" not in self.config.prefer:
            return (*preferred, slot.slot_date, slot.slot_time or "")
        return (*preferred, slot.slot_date, time_key)

    def backoff_until(self, watch: Watch, now: datetime) -> datetime | None:
        """Return when the portal allows polling ``watch`` again, if after ``now``."""
        return paused_until(self.state, watch.label, now)

    def _window(self, watch: Watch, today: date) -> tuple[date | None, date | None]:
        earliest = watch.earliest if watch.earliest is not None else self.config.earliest
        latest = watch.latest if watch.latest is not None else self.config.latest
        within_days = (
            watch.within_days if watch.within_days is not None else self.config.within_days
        )
        if within_days is not None:
            horizon = today + timedelta(days=within_days)
            latest = horizon if latest is None else min(latest, horizon)
        return earliest, latest

    def _min_seats(self, watch: Watch) -> int:
        seats = watch.min_seats if watch.min_seats is not None else self.config.min_seats
        # One appointment must fit everybody in the traveller group.
        return max(seats, len(watch.travellers))

    def _weekdays(self, watch: Watch) -> frozenset[int] | None:
        weekdays = watch.weekdays if watch.weekdays is not None else self.config.weekdays
        return frozenset(weekdays) if weekdays is not None else None

    def _backoff_records(self) -> dict[str, Any]:
        records = self.state.meta.setdefault("backoff_until", {})
        if not isinstance(records, dict):
            records = {}
            self.state.meta["backoff_until"] = records
        return records

    def _sweep_backoff(self, now: datetime) -> None:
        """Forget pauses that are over (or unreadable)."""
        records = self.state.meta.get("backoff_until")
        if records is None:
            return
        active = (
            {
                label: value
                for label, value in records.items()
                if paused_until(self.state, label, now) is not None
            }
            if isinstance(records, dict)
            else {}
        )
        if records and active == records:
            return
        if active:
            self.state.meta["backoff_until"] = active
        else:
            del self.state.meta["backoff_until"]
        self.state.save()

    def _sweep_snoozes(self, now: datetime) -> None:
        """Forget snoozes that are over (or unreadable)."""
        records = self.state.meta.get("snoozed")
        if records is None:
            return
        active = (
            {label: item for label, item in records.items() if is_snoozed(self.state, label, now)}
            if isinstance(records, dict)
            else {}
        )
        if active:
            self.state.meta["snoozed"] = active
        else:
            del self.state.meta["snoozed"]

    def _record_backoff(self, watch: Watch, retry_after: float | None) -> None:
        """Pause ``watch`` for as long as the portal's ``Retry-After`` asked.

        The pause counts from now, not from the start of the cycle, so time
        spent on earlier watches, logins, or alerts does not shorten it.
        """
        if retry_after is None or retry_after <= 0:
            return
        until = self.clock() + timedelta(seconds=min(retry_after, MAX_BACKOFF_SECONDS))
        self._backoff_records()[watch.label] = until.isoformat()
        self.state.save()
        LOGGER.info(
            "pausing %s until %s as the portal asked (Retry-After)",
            watch.label,
            until.isoformat(),
            extra={"event": "provider_backoff", "watch": watch.label},
        )

    def run_once(self) -> list[Alert]:
        """Poll every watch once and dispatch alerts for new slots.

        In bootstrap mode, a cold (missing) state store is filled with the
        slots that are currently on offer without slot alerts, so a first
        scheduled run does not dump the whole existing backlog at the
        operator. Health warnings may still be sent.
        """
        alerts: list[Alert] = []
        available_keys: list[str] = []
        failed_watch_labels: list[str] = []
        # Watches may share a label, and so a history, when only their portal differs.
        offers: dict[str, tuple[Watch, list[Slot]]] = {}
        bootstrapping = self.bootstrap and self.state.cold
        now = self.clock()
        # One cut-off for the whole cycle: slots before it are neither alerted
        # on nor kept in state, so the filter and the prune can never disagree.
        today = now.date()
        self._sweep_backoff(now)
        self._sweep_snoozes(now)
        # Retain the established start-of-cycle dispatch order for non-waitlist
        # held alerts and retries. Waitlist pending items are reconciled by polls.
        successful_waitlist_labels: set[str] = set()
        waitlist_pending_start = [
            item
            for item in list(self._pending())
            if isinstance(item, dict) and item.get("event_type") == "waitlist"
        ]
        self._flush_pending(now, alerts, excluded_event_types={"waitlist"})
        if bootstrapping:
            LOGGER.info("bootstrap run: recording current slots without slot alerts")
        for watch in self.config.watches:
            until = self.backoff_until(watch, now)
            if until is not None:
                # Not polled, so treated like a failure: its seen slots are
                # kept and the run does not report a clean result.
                LOGGER.info(
                    "skipping %s: the portal asked to wait until %s",
                    watch.label,
                    until.isoformat(),
                    extra={"event": "provider_backoff", "watch": watch.label},
                )
                failed_watch_labels.append(watch.label)
                continue
            snoozed = is_snoozed(self.state, watch.label, now)
            waitlist: WaitlistStatus | None = None
            offered: list[Slot] = []
            try:
                if watch.mode == "waitlist":
                    waitlist = self.fetch_waitlist(watch)
                else:
                    offered = self.fetch_slots(watch)
            except ProviderError as exc:
                challenge = isinstance(exc, ChallengeError)
                LOGGER.warning(
                    "watch %s failed: %s",
                    watch.label,
                    exc,
                    extra={
                        "event": "provider_challenge" if challenge else "provider_error",
                        "watch": watch.label,
                    },
                )
                failed_watch_labels.append(watch.label)
                if isinstance(exc, (RateLimitError, ChallengeError)):
                    self._record_backoff(watch, exc.retry_after)
                warning = self._record_health(
                    watch, now, error=True, challenge=challenge
                )
                if warning:
                    self._deliver_health(warning, alerts, snoozed)
                continue

            if waitlist is not None:
                successful_waitlist_labels.add(watch.label)
                warning = self._record_health(watch, now, waitlist=True)
                if warning:
                    self._deliver_health(warning, alerts, snoozed)
                self._handle_waitlist(
                    watch, waitlist, now, alerts, silent=bootstrapping, snoozed=snoozed
                )
                continue

            if self.config.history_enabled:
                offers.setdefault(watch.label, (watch, []))[1].extend(offered)
            slots = self.filter_slots(watch, offered, today)
            available_keys.extend(slot.key for slot in slots)
            warning = self._record_health(watch, now, slots=slots)
            if warning:
                self._deliver_health(warning, alerts, snoozed)
            self.state.label_slots(slots, watch.label)
            fresh = [slot for slot in slots if slot.key not in self.state]
            previous = self._previous_slots(watch)
            current_keys = {slot.key for slot in slots}
            # Slots that merely expired did not disappear from the portal.
            disappeared = [
                slot
                for slot in previous
                if slot.key not in current_keys and slot.slot_date >= today
            ]
            previous_best = self._best_date(watch)
            improved = (
                [slot for slot in fresh if slot.slot_date < previous_best]
                if previous_best
                else []
            )
            if snoozed:
                # Fresh slots stay unseen, so those still open afterwards alert.
                self._store_current(watch, slots, update_best=False)
                LOGGER.info(
                    "%s is snoozed: %d unannounced slot(s)",
                    watch.label,
                    len(fresh),
                    extra={"event": "watch_snoozed", "watch": watch.label},
                )
                continue
            self._store_current(watch, slots)
            if bootstrapping:
                self.state.add_slots(fresh, watch.label)
                LOGGER.info("bootstrapped %d slot(s) for %s", len(fresh), watch.label)
                continue
            event_slots = {
                "new": fresh,
                "disappeared": disappeared,
                "improved": improved,
            }
            generated = False
            for event_type in watch.alert_on:
                changed = event_slots[event_type]
                if not changed:
                    continue
                alert = Alert(
                    watch=watch,
                    slots=tuple(changed),
                    created_at=now,
                    event_type=event_type,
                )
                pre_queue_best = previous_best if event_type == "improved" else None
                self._deliver_or_hold(alert, alerts, pre_queue_best=pre_queue_best)
                generated = True
            if not generated:
                LOGGER.info("no new slots for %s", watch.label)
            # Record fresh slots even when "new" alerts are disabled or held.
            self.state.add_slots(fresh, watch.label)

        for label, (watch, offered) in offers.items():
            if label not in failed_watch_labels:
                history.record(self.state.meta, watch, offered, now, today)
        reconcilable_waitlist_items = [
            item
            for item in waitlist_pending_start
            if str(item.get("watch")) in successful_waitlist_labels
        ]
        known_watch_labels = {watch.label for watch in self.config.watches}
        reconcilable_waitlist_ids = {id(item) for item in reconcilable_waitlist_items}
        reconcilable_waitlist_ids.update(
            id(item)
            for item in waitlist_pending_start
            if item.get("retry_notifiers") is not None
            and str(item.get("watch")) not in known_watch_labels
        )
        self._flush_pending(
            now,
            alerts,
            event_types={"waitlist"},
            allowed_items=reconcilable_waitlist_ids,
        )
        self.state.prune(available_keys, failed_watch_labels, today=today)
        self.state.cold = False
        self.failed_watches = failed_watch_labels
        self.stats = {
            watch.label: dict(self._health_records().get(watch.label, {}))
            for watch in self.config.watches
        }
        if self.config.heartbeat:
            heartbeat.send_heartbeat(self.config.heartbeat)
        return alerts

    def _deliver_health(self, warning: Alert, delivered: list[Alert], snoozed: bool) -> None:
        if snoozed:
            _rearm_health_warning(self.state, warning.watch.label)
            return
        self._deliver_or_hold(warning, delivered)

    def _handle_waitlist(
        self,
        watch: Watch,
        status: WaitlistStatus,
        now: datetime,
        delivered: list[Alert],
        *,
        silent: bool,
        snoozed: bool,
    ) -> None:
        """Alert when a waitlist opens or the position on it changes."""
        if snoozed:
            return
        records = self.state.meta.get("waitlist")
        if not isinstance(records, dict):
            records = self.state.meta["waitlist"] = {}
        previous = records.get(watch.label)
        if not isinstance(previous, dict):
            previous = {}
        records[watch.label] = {"open": status.open, "position": status.position}
        before = previous.get("position")
        # Queued news is out of date once anything changes; replace it.
        unsent = previous != records[watch.label] and bool(
            _drop_pending(
                self.state,
                watch.label,
                event_type="waitlist",
            )
        )
        self.state.save()
        if status.open and (unsent or previous.get("open") is not True):
            message = "the waitlist is open"
            if status.position is not None:
                message += f" (position {status.position})"
        elif status.position is not None and status.position != before:
            message = f"position is now {status.position}"
            if before is not None and not unsent:
                message += f" (was {before})"
        else:
            LOGGER.info("no waitlist change for %s", watch.label)
            return
        if silent:
            return
        page = redact_booking_url(watch.options.get("booking_url"))
        message += ". Open Claw does not join or confirm for you"
        message += f": {page}" if page else "."
        self._deliver_or_hold(
            Alert(
                watch=watch, slots=(), created_at=now, event_type="waitlist", message=message
            ),
            delivered,
        )

    def _with_notes(self, alert: Alert) -> Alert:
        """Add the checklist summary and calendar entry to a slot alert.

        Done when sending, so held and retried alerts show the current state.
        """
        alert = dataclasses.replace(
            alert,
            slots=tuple(
                dataclasses.replace(slot, booking_url=redact_booking_url(slot.booking_url))
                for slot in alert.slots
            ),
        )
        if alert.event_type not in ("new", "improved") or not alert.slots:
            return alert
        watch = alert.watch
        best = alert.slots[0]
        notes = []
        if watch.traveller_group:
            notes.append(
                f"Fits all {len(watch.travellers)} traveller(s) in {watch.traveller_group!r}"
            )
        summary = readiness.summary(
            watch, readiness.records_for(self.state.meta, watch.label), best.slot_date
        )
        if summary:
            notes.append(summary)
        if watch.info_url:
            info_url = redact_booking_url(watch.info_url)
            if info_url:
                notes.append(f"Official guidance: {info_url}")
        calendar = None
        minutes = self.config.calendar_minutes
        if minutes is not None:
            seen = alert.created_at.astimezone(timezone.utc)
            notes.append(
                f"Book by: as soon as you can; seen {seen:%Y-%m-%d %H:%M} UTC and not held for you"
            )
            link = calendar_invite.google_calendar_link(best, minutes)
            notes.append(f"Add the first slot to your calendar: {link}")
            calendar = calendar_invite.build_ics(best, alert.created_at, minutes)
        if not notes:
            return alert
        return dataclasses.replace(alert, message="\n".join(notes), calendar=calendar)

    def run_forever(self, max_cycles: int | None = None) -> list[Alert]:
        """Poll in a loop, sleeping ``poll_interval`` (plus jitter) between cycles."""
        all_alerts: list[Alert] = []
        failed: list[str] = []
        cycle = 0
        while max_cycles is None or cycle < max_cycles:
            all_alerts.extend(self.run_once())
            failed.extend(label for label in self.failed_watches if label not in failed)
            cycle += 1
            if max_cycles is not None and cycle >= max_cycles:
                break
            delay = self.config.poll_interval
            if self.config.jitter:
                delay += random.uniform(0, self.config.jitter)
            self.sleeper(delay)
        self.failed_watches = failed
        return all_alerts

    @property
    def pending_retries(self) -> int:
        """How many alerts are waiting to be retried after a failed delivery."""
        pending = self.state.meta.get("pending_alerts")
        if not isinstance(pending, list):
            return 0
        return sum(
            1 for item in pending if isinstance(item, dict) and "retry_notifiers" in item
        )

    def _notifier_ids(self) -> list[tuple[str, Notifier]]:
        """Pair each notifier with its stable destination id."""
        occurrences: dict[str, int] = {}
        result: list[tuple[str, Notifier]] = []
        for notifier in self.notifiers:
            destination_id = notifier.destination_id
            if destination_id is None:
                if notifier.runtime_id is None:
                    notifier.runtime_id = uuid4().hex
                destination_id = f"runtime:{notifier.runtime_id}"
            occurrence = occurrences.get(destination_id, 0)
            occurrences[destination_id] = occurrence + 1
            result.append((f"{destination_id}:{occurrence}", notifier))
        return result

    def _dispatch(
        self, alert: Alert, targets: Collection[str] | None = None
    ) -> tuple[int, list[str]]:
        """Send ``alert`` to every notifier, or only to the ``targets`` ids.

        Returns how many notifiers were tried and the ids of those that
        failed, so the failures can be retried on a later cycle.
        """
        attempted = 0
        failed: list[str] = []
        for notifier_id, notifier in self._notifier_ids():
            if targets is not None and notifier_id not in targets:
                continue
            attempted += 1
            try:
                notifier.send(alert)
            except NotifierError as exc:
                failed.append(notifier_id)
                LOGGER.error(
                    "notifier %s failed: %s",
                    notifier.name,
                    exc,
                    extra={"event": "notifier_error", "watch": alert.watch.label},
                )
        return attempted, failed

    def _send(
        self,
        alert: Alert,
        delivered: list[Alert],
        targets: Collection[str] | None = None,
        attempts: int = 0,
        pre_queue_best: date | None = None,
    ) -> dict[str, Any] | None:
        """Dispatch ``alert``; return a pending retry item if any notifier failed.

        The alert counts as delivered when at least one notifier accepted it
        (or none is configured).
        """
        enriched = self._with_notes(alert)
        attempted, failed = self._dispatch(enriched, targets)
        if attempted == 0 or len(failed) < attempted:
            delivered.append(enriched)
        if not failed:
            if attempts:
                LOGGER.info(
                    "delivered %s alert for %s on retry",
                    alert.event_type,
                    alert.watch.label,
                    extra={"event": "alert_retried", "watch": alert.watch.label},
                )
            return None
        attempts += 1
        names = ", ".join(failed)
        if attempts >= MAX_DELIVERY_ATTEMPTS:
            LOGGER.error(
                "giving up on %s alert for %s after %d attempt(s) to %s",
                alert.event_type,
                alert.watch.label,
                attempts,
                names,
                extra={"event": "alert_dropped", "watch": alert.watch.label},
            )
            return None
        LOGGER.warning(
            "will retry %s alert for %s to %s next cycle (attempt %d of %d failed)",
            alert.event_type,
            alert.watch.label,
            names,
            attempts,
            MAX_DELIVERY_ATTEMPTS,
            extra={"event": "alert_retry", "watch": alert.watch.label},
        )
        item = self._serialize_alert(alert)
        if alert.event_type == "improved" and pre_queue_best:
            item["pre_queue_best"] = pre_queue_best.isoformat()
        item["retry_notifiers"] = failed
        item["attempts"] = attempts
        return item

    def _health_records(self) -> dict[str, dict[str, Any]]:
        records = self.state.meta.setdefault("health", {})
        if not isinstance(records, dict):
            records = {}
            self.state.meta["health"] = records
        return records

    def _record_health(
        self,
        watch: Watch,
        now: datetime,
        *,
        slots: Sequence[Slot] = (),
        error: bool = False,
        challenge: bool = False,
        waitlist: bool = False,
    ) -> Alert | None:
        records = self._health_records()
        record = records.setdefault(
            watch.label,
            {
                "consecutive_empty": 0,
                "consecutive_errors": 0,
                "consecutive_challenges": 0,
                "successes": 0,
                "failures": 0,
                "challenges": 0,
                "slots_seen": 0,
                "first_observed": now.isoformat(),
                "warning_active": False,
                "challenge_warning_active": False,
            },
        )
        if error:
            record["consecutive_errors"] = int(record.get("consecutive_errors", 0)) + 1
            record["failures"] = int(record.get("failures", 0)) + 1
            if challenge:
                record["consecutive_challenges"] = (
                    int(record.get("consecutive_challenges", 0)) + 1
                )
                record["challenges"] = int(record.get("challenges", 0)) + 1
                record["last_challenge"] = now.isoformat()
            else:
                record["consecutive_challenges"] = 0
        else:
            record["consecutive_errors"] = 0
            record["consecutive_challenges"] = 0
            record["successes"] = int(record.get("successes", 0)) + 1
            record["last_success"] = now.isoformat()
            record["slots_seen"] = int(record.get("slots_seen", 0)) + len(slots)
            if record.get("challenge_warning_active"):
                record["warning_active"] = False
                record["challenge_warning_active"] = False
            if slots or waitlist:
                # A waitlist has no slots, so any answer counts as a healthy one.
                record["consecutive_empty"] = 0
                record["last_slots_seen"] = now.isoformat()
                record["warning_active"] = False
            else:
                record["consecutive_empty"] = int(record.get("consecutive_empty", 0)) + 1

        settings = dict(self.config.health)
        settings.update(watch.health)
        reasons: list[str] = []
        challenge_limit = int(settings.get("max_consecutive_challenges", 1) or 1)
        challenge_warning = (
            int(record.get("consecutive_challenges", 0)) >= challenge_limit
        )
        if challenge_warning:
            reasons.append(
                f"{record['consecutive_challenges']} consecutive CAPTCHA/anti-bot "
                "challenge(s); the portal needs manual sign-in"
            )
        if settings.get("max_consecutive_empty") and int(
            record.get("consecutive_empty", 0)
        ) >= int(settings["max_consecutive_empty"]):
            reasons.append(f"{record['consecutive_empty']} consecutive empty results")
        if settings.get("max_consecutive_errors") and int(
            record.get("consecutive_errors", 0)
        ) >= int(settings["max_consecutive_errors"]):
            reasons.append(f"{record['consecutive_errors']} consecutive errors")
        if settings.get("max_stale_hours"):
            baseline = record.get("last_slots_seen") or record.get("first_observed")
            try:
                stale_for = now - datetime.fromisoformat(str(baseline))
            except (TypeError, ValueError):
                stale_for = timedelta()
            if stale_for >= timedelta(hours=float(settings["max_stale_hours"])):
                reasons.append(f"no slots seen for {settings['max_stale_hours']} hour(s)")

        if not reasons or record.get("warning_active"):
            self.state.save()
            return None
        record["warning_active"] = True
        record["challenge_warning_active"] = challenge_warning
        self.state.save()
        return Alert(
            watch=watch,
            slots=(),
            created_at=now,
            event_type="health",
            message="; ".join(reasons),
        )

    def _current_records(self) -> dict[str, list[dict[str, Any]]]:
        records = self.state.meta.setdefault("current_slots", {})
        if not isinstance(records, dict):
            records = {}
            self.state.meta["current_slots"] = records
        return records

    def _previous_slots(self, watch: Watch) -> list[Slot]:
        slots: list[Slot] = []
        for item in self._current_records().get(watch.label, []):
            try:
                slots.append(
                    Slot(
                        watch=watch,
                        slot_date=date.fromisoformat(str(item["date"])),
                        slot_time=item.get("time"),
                        booking_url=item.get("booking_url"),
                        seats=int(item.get("seats", 1)),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return slots

    def _store_current(
        self, watch: Watch, slots: Sequence[Slot], update_best: bool = True
    ) -> None:
        self._current_records()[watch.label] = [
            {
                "date": slot.slot_date.isoformat(),
                "time": slot.slot_time,
                "booking_url": slot.booking_url,
                "seats": slot.seats,
            }
            for slot in slots
        ]
        best = self.state.meta.setdefault("best_dates", {})
        if update_best and slots and isinstance(best, dict):
            candidate = min(slot.slot_date for slot in slots)
            old = best.get(watch.label)
            if old is None or candidate < date.fromisoformat(str(old)):
                best[watch.label] = candidate.isoformat()
        self.state.save()

    def _best_date(self, watch: Watch) -> date | None:
        best = self.state.meta.get("best_dates", {})
        if not isinstance(best, dict) or not best.get(watch.label):
            return None
        try:
            result = date.fromisoformat(str(best[watch.label]))
        except ValueError:
            return None
        if result < self.clock().date():
            del best[watch.label]
            return None
        return result

    def _quiet_settings(self, watch: Watch) -> Mapping[str, Any] | None:
        return watch.quiet_hours if watch.quiet_hours is not None else self.config.quiet_hours

    def _is_quiet(self, watch: Watch, now: datetime) -> bool:
        settings = self._quiet_settings(watch)
        if not settings:
            return False
        local = now.astimezone(ZoneInfo(str(settings["timezone"]))).time()
        start = datetime_time.fromisoformat(str(settings["start"]))
        end = datetime_time.fromisoformat(str(settings["end"]))
        if start < end:
            return start <= local < end
        return local >= start or local < end

    def _throttle_settings(self, watch: Watch) -> dict[str, Any]:
        settings = dict(self.config.throttle)
        settings.update(watch.throttle)
        return settings

    def _can_dispatch(self, watch: Watch, now: datetime) -> bool:
        settings = self._throttle_settings(watch)
        history = self.state.meta.setdefault("alert_history", {})
        if not isinstance(history, dict):
            return True
        raw_times = history.setdefault(watch.label, [])
        times: list[datetime] = []
        for raw in raw_times:
            try:
                times.append(datetime.fromisoformat(str(raw)))
            except ValueError:
                continue
        interval = float(settings.get("interval_seconds", 0))
        if interval:
            cutoff = now - timedelta(seconds=interval)
            times = [sent for sent in times if sent >= cutoff]
        elif times:
            times = times[-1:]
        history[watch.label] = [sent.isoformat() for sent in times]
        gap = float(settings.get("minimum_gap_seconds", 0))
        if gap and times and now - times[-1] < timedelta(seconds=gap):
            return False
        maximum = int(settings.get("max_alerts", 0))
        if maximum and interval:
            if len(times) >= maximum:
                return False
        return True

    def _mark_dispatched(self, watch: Watch, now: datetime) -> None:
        history = self.state.meta.setdefault("alert_history", {})
        if isinstance(history, dict):
            if self._throttle_settings(watch).get("interval_seconds"):
                history.setdefault(watch.label, []).append(now.isoformat())
            else:
                history[watch.label] = [now.isoformat()]
        self.state.save()

    @staticmethod
    def _serialize_alert(alert: Alert) -> dict[str, Any]:
        return {
            "watch": alert.watch.label,
            "event_type": alert.event_type,
            "created_at": alert.created_at.isoformat(),
            "message": alert.message,
            "slots": [
                {
                    "date": slot.slot_date.isoformat(),
                    "time": slot.slot_time,
                    "booking_url": redact_booking_url(slot.booking_url),
                    "seats": slot.seats,
                }
                for slot in alert.slots
            ],
        }

    def _pending(self) -> list[dict[str, Any]]:
        pending = self.state.meta.setdefault("pending_alerts", [])
        if not isinstance(pending, list):
            pending = []
            self.state.meta["pending_alerts"] = pending
        return pending

    def _deliver_or_hold(
        self,
        alert: Alert,
        delivered: list[Alert],
        *,
        pre_queue_best: date | None = None,
    ) -> None:
        now = self.clock()
        if self._is_quiet(alert.watch, now) or not self._can_dispatch(alert.watch, now):
            serialized = self._serialize_alert(alert)
            if alert.event_type == "improved" and pre_queue_best:
                serialized["pre_queue_best"] = pre_queue_best.isoformat()
            pending = self._pending()
            if serialized not in pending:
                pending.append(serialized)
                self.state.save()
            LOGGER.info(
                "held %s alert for %s",
                alert.event_type,
                alert.watch.label,
                extra={"event": "alert_held", "watch": alert.watch.label},
            )
            return
        retry = self._send(alert, delivered, pre_queue_best=pre_queue_best)
        self._mark_dispatched(alert.watch, now)
        if retry is not None:
            self._pending().append(retry)
            self.state.save()

    def _flush_pending(
        self,
        now: datetime,
        delivered: list[Alert],
        *,
        event_types: Collection[str] | None = None,
        excluded_event_types: Collection[str] | None = None,
        allowed_items: Collection[int] | None = None,
    ) -> None:
        """Deliver held alerts and retry failed deliveries.

        Held alerts wait for quiet hours and the throttle. Retries (items with
        ``retry_notifiers``) wait only for quiet hours: their dispatch already
        counted against the throttle, and they go only to the notifiers that
        failed. Retries whose watch or notifiers are no longer configured are
        dropped; held alerts for an unknown watch are kept until it returns.
        """
        pending = list(self._pending())
        if not pending:
            return
        watches = {watch.label: watch for watch in self.config.watches}
        known_ids = {notifier_id for notifier_id, _ in self._notifier_ids()}
        remaining: list[dict[str, Any]] = []
        for item in pending:
            event_type = str(item.get("event_type", "new"))
            if allowed_items is not None and id(item) not in allowed_items:
                remaining.append(item)
                continue
            if event_types is not None and event_type not in event_types:
                remaining.append(item)
                continue
            if excluded_event_types is not None and event_type in excluded_event_types:
                remaining.append(item)
                continue
            label = str(item.get("watch"))
            if event_type == "waitlist" and is_snoozed(self.state, label, now):
                continue
            watch = watches.get(label)
            retry_ids = item.get("retry_notifiers")
            is_retry = retry_ids is not None
            if watch is None and is_retry:
                LOGGER.warning(
                    "dropping %s alert retry for %s: its watch is no longer configured",
                    item.get("event_type", "new"),
                    label,
                    extra={"event": "alert_dropped", "watch": label},
                )
                continue
            if (
                watch is None
                or self._is_quiet(watch, now)
                or (not is_retry and not self._can_dispatch(watch, now))
            ):
                remaining.append(item)
                continue
            try:
                alert = Alert(
                    watch=watch,
                    slots=tuple(
                        Slot(
                            watch,
                            date.fromisoformat(str(slot["date"])),
                            slot.get("time"),
                            slot.get("booking_url"),
                            int(slot.get("seats", 1)),
                        )
                        for slot in item.get("slots", [])
                    ),
                    created_at=datetime.fromisoformat(str(item["created_at"])),
                    event_type=str(item.get("event_type", "new")),
                    message=item.get("message"),
                )
                attempts = int(item.get("attempts", 0))
                pre_queue_best = None
                if item.get("pre_queue_best"):
                    try:
                        pre_queue_best = date.fromisoformat(str(item["pre_queue_best"]))
                    except ValueError:
                        pre_queue_best = None
            except (KeyError, TypeError, ValueError):
                continue
            if not is_retry:
                retry = self._send(alert, delivered, pre_queue_best=pre_queue_best)
                self._mark_dispatched(watch, now)
            else:
                targets = (
                    [str(target) for target in retry_ids if str(target) in known_ids]
                    if isinstance(retry_ids, list)
                    else []
                )
                if not targets:
                    LOGGER.warning(
                        "dropping %s alert retry for %s: its notifiers are no longer configured",
                        alert.event_type,
                        watch.label,
                        extra={"event": "alert_dropped", "watch": watch.label},
                    )
                    continue
                retry = self._send(
                    alert,
                    delivered,
                    targets,
                    attempts,
                    pre_queue_best=pre_queue_best,
                )
            if retry is not None:
                remaining.append(retry)
        self.state.meta["pending_alerts"] = remaining
        self.state.save()
