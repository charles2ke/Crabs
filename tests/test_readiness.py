"""Offline tests for checklists, calendar entries, history, snooze, and waitlists."""

import dataclasses
import io
import json
import logging
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from openclaw import history, readiness, state_commands
from openclaw.calendar_invite import build_ics, google_calendar_link
from openclaw.cli import EXIT_ALERTS, EXIT_CONFIG_ERROR, EXIT_LOCKED, EXIT_NO_SLOTS, main
from openclaw.config import ConfigError, parse_config
from openclaw.locking import FileLock
from openclaw.models import Alert, Slot, WaitlistStatus, Watch, parse_slot_time
from openclaw.monitor import Monitor, SeenStore, resume_watch, snooze_watch
from openclaw.notifiers import (
    EmailNotifier,
    Notifier,
    NotifierError,
    PushoverNotifier,
    SlackNotifier,
    TelegramNotifier,
    WebhookNotifier,
)
from openclaw.providers import HttpJsonProvider, ProviderError
from openclaw.providers.base import Provider

NOW = datetime(2030, 1, 7, 9, 30, tzinfo=timezone.utc)  # a Monday
SOON = "2030-02-05"
LATER = "2030-02-20"
LABEL = "FR consulate in Dublin, IE (short-stay)"


def make_config(slots=(), top=None, **watch):
    entry = {
        "country_from": "IE",
        "country_to": "FR",
        "city": "Dublin",
        "provider": "mock",
        "options": {"slots": list(slots)},
        **watch,
    }
    return parse_config({"watches": [entry], **(top or {})})


def slot(day, time=None, seats=1):
    return {"date": day, "time": time, "seats": seats}


class Collector(Notifier):
    name = "collector"
    destination_id = "collector"

    def __init__(self):
        self.alerts = []
        self.fail = False

    def send(self, alert):
        if self.fail:
            raise NotifierError("down")
        self.alerts.append(alert)


class MonitorCase(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.collector = Collector()

    def tearDown(self):
        logging.shutdown()

    def monitor(self, config, **kwargs):
        return Monitor(config, notifiers=[self.collector], clock=lambda: self.now, **kwargs)

    def events(self):
        return [alert.event_type for alert in self.collector.alerts]


class ConfigTests(unittest.TestCase):
    def test_invalid_settings_are_rejected(self):
        for top, watch in (
            ({"prefer": ["cheapest"]}, {}),
            ({"prefer": "earliest"}, {}),
            ({"prefer": ["morning", "afternoon"]}, {}),
            ({"calendar": "yes"}, {}),
            ({"calendar": {"duration_minutes": 0}}, {}),
            ({"timezone": "Mars/Base"}, {}),
            ({"traveller_groups": {"family": []}}, {}),
            ({"traveller_groups": {"family": ["Ada", "Ada"]}}, {}),
            ({}, {"travellers": "family"}),
            ({}, {"travellers": ["family"]}),
            ({}, {"mode": "auto-book"}),
            ({}, {"mode": "waitlist", "alert_on": ["new"]}),
            ({}, {"info_url": "javascript:alert(1)"}),
            ({}, {"distance_km": -1}),
            ({}, {"distance_km": True}),
            ({}, {"checklist": []}),
            ({}, {"checklist": [{"note": "no title"}]}),
            ({}, {"checklist": ["Photos", "Photos"]}),
            ({}, {"checklist": [{"title": "Visa", "expires": "soon"}]}),
            ({}, {"checklist": [{"title": "Visa", "typo": 1}]}),
        ):
            with self.subTest(top=top, watch=watch), self.assertRaises(ConfigError):
                make_config(top=top, **watch)

    def test_defaults_leave_alerts_unchanged(self):
        config = make_config()
        self.assertEqual(config.prefer, ())
        self.assertIsNone(config.calendar_minutes)
        self.assertEqual(config.watches[0].checklist, ())

    def test_watch_timezone_overrides_the_global_one(self):
        top = {"timezone": "Europe/Dublin"}
        self.assertEqual(make_config(top=top).watches[0].timezone, "Europe/Dublin")
        watch = make_config(top=top, timezone="Europe/Paris").watches[0]
        self.assertEqual(watch.timezone, "Europe/Paris")


class ChecklistTests(MonitorCase):
    def test_document_must_outlast_the_appointment(self):
        item = readiness.parse_checklist(
            [{"title": "Passport", "done": True, "expires": "2030-03-01", "valid_days_after": 30}]
        )[0]
        self.assertEqual(readiness.item_status(item, {}, date(2030, 1, 30)), readiness.READY)
        self.assertEqual(readiness.item_status(item, {}, date(2030, 1, 31)), readiness.EXPIRES)
        self.assertEqual(
            readiness.item_status(item, {"passport": {"done": False}}, date(2030, 1, 1)),
            readiness.MISSING,
        )

    def test_group_repeats_personal_items_but_not_shared_ones(self):
        items = readiness.parse_checklist(
            ["Photos", {"title": "Hotel", "shared": True}], ("Ada", "王")
        )
        self.assertEqual(
            [item.id for item in items], ["person:416461:photos", "person:e78e8b:photos", "hotel"]
        )

    def test_traveller_ids_are_unique_and_stable_across_group_changes(self):
        people = ("Ada", "ada", "A da", "A-da", "王", "李", "traveller-5", "a" * 41, "a" * 42)

        def ids(members):
            return {
                item.title: item.id
                for item in readiness.parse_checklist(["Photos"], members)
            }

        original = ids(people)
        self.assertEqual(len(set(original.values())), len(people))
        self.assertEqual(original, ids(tuple(reversed(people))))
        extended = ids(("New", *people))
        self.assertEqual(original, {key: extended[key] for key in original})

    def test_records_follow_the_traveller_after_reordering(self):
        first = readiness.parse_checklist(["Photos"], ("王", "李"))
        records = {first[0].id: {"done": True, "expires": "2035-01-01"}}
        reordered = readiness.parse_checklist(["Photos"], ("李", "王"))
        self.assertEqual(readiness.item_state(reordered[0], records), (False, None))
        self.assertEqual(readiness.item_state(reordered[1], records), (True, date(2035, 1, 1)))

    def test_legacy_traveller_records_are_not_assigned_implicitly(self):
        item = readiness.parse_checklist([{"title": "Photos", "done": True}], ("王",))[0]
        old_record = {"done": True, "expires": "2035-01-01"}
        records = {"traveller-1:photos": old_record}
        self.assertEqual(readiness.item_state(item, {}), (True, None))
        self.assertEqual(readiness.item_state(item, records), (False, None))
        records[item.id] = dict(old_record)
        self.assertEqual(readiness.item_state(item, records), (True, date(2035, 1, 1)))
        self.assertEqual(records["traveller-1:photos"], old_record)
        records[item.id]["done"] = False
        self.assertEqual(readiness.item_state(item, records), (False, date(2035, 1, 1)))

    def test_alert_summarises_readiness_for_the_first_slot(self):
        config = make_config(
            [slot(SOON)], checklist=["Photos", "Insurance"], info_url="https://example.org/visa"
        )
        monitor = self.monitor(config)
        monitor.state.meta["checklist"] = {LABEL: {"photos": {"done": True}}}
        monitor.run_once()
        message = self.collector.alerts[0].message
        self.assertIn(f"Documents: 1 of 2 ready for {SOON}; to do: Insurance", message)
        self.assertIn("https://example.org/visa", message)

    def test_group_needs_a_seat_for_everybody(self):
        config = make_config(
            [slot(SOON, seats=1), slot(LATER, seats=2)],
            top={"traveller_groups": {"family": ["Ada", "Grace"]}},
            travellers="family",
        )
        self.monitor(config).run_once()
        dates = [item.slot_date.isoformat() for item in self.collector.alerts[0].slots]
        self.assertEqual(dates, [LATER])


class RankingTests(MonitorCase):
    def ranked(self, *prefer):
        slots = [slot(SOON, "14:00", 1), slot(LATER, "09:00", 3), slot("2030-02-10", None, 2)]
        monitor = self.monitor(make_config(slots, top={"prefer": list(prefer)}))
        monitor.run_once()
        return [item.slot_date.day for item in self.collector.alerts[-1].slots]

    def test_preferences_order_the_slots(self):
        self.assertEqual(self.ranked(), [5, 10, 20])
        self.assertEqual(self.ranked("morning"), [20, 5, 10])
        self.assertEqual(self.ranked("afternoon"), [5, 10, 20])
        self.assertEqual(self.ranked("most_seats"), [20, 10, 5])

    def test_slot_times(self):
        for raw, hour in (("9:20", 9), ("09:20-09:40", 9), ("2:15 pm", 14), ("12:00 AM", 0)):
            with self.subTest(raw=raw):
                self.assertEqual(parse_slot_time(raw).hour, hour)
        for raw in (None, "", "morning", "25:00", "13:00 pm"):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_slot_time(raw))

    def test_slot_time_ranges_apply_end_meridiem_to_start(self):
        for raw, expected in (
            ("1:00-3:00 PM", 13),
            ("11:00-1:00 PM", 11),
            ("9:00 AM-11:00 AM", 9),
            ("9:00 AM-11:00", 9),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(parse_slot_time(raw).hour, expected)
        self.assertIsNone(parse_slot_time("9:00 - 3 PM"))

    def test_earliest_preference_uses_clock_time_on_the_same_day(self):
        slots = [
            slot(SOON, "10:00", 1),
            slot(SOON, "9:00", 1),
        ]
        monitor = self.monitor(make_config(slots, top={"prefer": ["earliest"]}))
        monitor.run_once()
        self.assertEqual(
            [item.slot_time for item in self.collector.alerts[-1].slots],
            ["9:00", "10:00"],
        )

    def test_secondary_preference_does_not_override_earliest_clock_time(self):
        slots = [
            slot(SOON, "10:00", 4),
            slot(SOON, "9:00", 1),
            slot(SOON, "11:00", 7),
        ]
        monitor = self.monitor(
            make_config(slots, top={"prefer": ["earliest", "most_seats"]})
        )
        monitor.run_once()
        self.assertEqual(
            [item.slot_time for item in self.collector.alerts[-1].slots],
            ["9:00", "10:00", "11:00"],
        )


class CalendarTests(MonitorCase):
    def test_entry_uses_the_timezone_of_the_centre(self):
        watch = Watch("IE", "FR", "Dublin", timezone="Europe/Dublin")
        summer = Slot(watch, date(2030, 7, 1), "09:20", "https://example.org/a;b,c")
        ics = build_ics(summer, NOW, 30)
        self.assertIn("DTSTART:20300701T082000Z\r\n", ics)
        self.assertIn("DTEND:20300701T085000Z\r\n", ics)
        self.assertIn("SUMMARY:NOT BOOKED YET", ics)
        self.assertIn("a\\;b\\,c", ics.replace("\r\n ", ""))
        self.assertTrue(all(len(line.encode()) <= 75 for line in ics.split("\r\n")))
        self.assertIn("dates=20300701T082000Z/20300701T085000Z", google_calendar_link(summer, 30))

    def test_floating_and_all_day_entries(self):
        watch = Watch("IE", "FR", "Dublin")
        self.assertIn(
            "DTSTART:20300701T092000\r\n", build_ics(Slot(watch, date(2030, 7, 1), "09:20"), NOW, 30)
        )
        self.assertIn(
            "DTSTART;VALUE=DATE:20300701\r\nDTEND;VALUE=DATE:20300702\r\n",
            build_ics(Slot(watch, date(2030, 7, 1)), NOW, 30),
        )

    def test_only_slot_openings_get_an_entry(self):
        config = make_config(
            [slot(SOON, "09:20")], top={"calendar": True}, alert_on=["new", "disappeared"]
        )
        monitor = self.monitor(config)
        monitor.run_once()
        monitor.config = make_config(top={"calendar": True}, alert_on=["new", "disappeared"])
        monitor.run_once()
        new, gone = self.collector.alerts
        self.assertIn("BEGIN:VCALENDAR", new.calendar)
        self.assertIn("Book by: as soon as you can", new.message)
        self.assertIsNone(gone.calendar)
        self.assertIsNone(gone.message)

    def test_retried_alert_shows_the_current_checklist(self):
        monitor = self.monitor(make_config([slot(SOON)], top={"calendar": True}, checklist=["Photos"]))
        self.collector.fail = True
        monitor.run_once()
        self.assertIsNone(monitor.state.meta["pending_alerts"][0]["message"])
        self.collector.fail = False
        monitor.state.meta["checklist"] = {LABEL: {"photos": {"done": True}}}
        monitor.run_once()
        self.assertIn("1 of 1 ready", self.collector.alerts[0].message)
        self.assertIn("BEGIN:VCALENDAR", self.collector.alerts[0].calendar)

    def test_legacy_pending_url_is_redacted_before_retry_and_calendar_enrichment(self):
        monitor = self.monitor(make_config(top={"calendar": True}))
        raw_url = (
            "https:" + "//ann:pass@" + "book.invalid/slot"
            "?email=ann@example.invalid&token=hidden&centreKey=DUB"
        )
        safe_url = (
            "https://book.invalid/slot?email=%3Credacted%3E&centreKey=DUB"
        )
        monitor.state.meta["pending_alerts"] = [{
            "watch": LABEL,
            "event_type": "new",
            "created_at": NOW.isoformat(),
            "message": None,
            "slots": [{
                "date": SOON,
                "time": "09:20",
                "booking_url": raw_url,
                "seats": 1,
            }],
        }]

        self.collector.fail = True
        monitor._flush_pending(NOW, [])
        retry = monitor.state.meta["pending_alerts"][0]
        self.assertEqual(retry["slots"][0]["booking_url"], safe_url)
        self.assertNotIn("ann:pass", str(retry))
        self.assertNotIn("hidden", str(retry))
        self.assertNotIn("ann@example.invalid", str(retry))

        self.collector.fail = False
        monitor._flush_pending(NOW, [])
        alert = self.collector.alerts[0]
        self.assertEqual(alert.slots[0].booking_url, safe_url)
        self.assertIn(safe_url, alert.calendar.replace("\r\n ", ""))
        self.assertNotIn("ann:pass", alert.calendar)
        self.assertNotIn("hidden", alert.calendar)
        self.assertNotIn("ann@example.invalid", alert.calendar)


class HistoryTests(MonitorCase):
    def test_records_openings_after_the_first_poll(self):
        monitor = self.monitor(make_config([slot(SOON)], top={"history": True}))
        monitor.run_once()
        watch = monitor.config.watches[0]
        self.assertEqual(history.openings(monitor.state.meta, watch), [])
        self.assertEqual(history.tracked_since(monitor.state.meta, watch), NOW)

        self.now += timedelta(hours=1)
        monitor.config = make_config(
            [slot(SOON), slot(LATER, "10:00", 2)], top={"history": True}
        )
        monitor.run_once()
        monitor.run_once()
        found = history.openings(monitor.state.meta, watch)
        self.assertEqual([opening.slots for opening in found], [((date(2030, 2, 20), "10:00", 2),)])
        self.assertEqual(found[0].seen, self.now)

    def test_filter_changes_are_not_openings(self):
        monitor = self.monitor(
            make_config([slot(SOON, seats=1)], min_seats=2, top={"history": True}),
        )
        monitor.run_once()
        monitor.config = make_config([slot(SOON, seats=1)], top={"history": True})
        monitor.run_once()
        self.assertEqual(history.openings(monitor.state.meta, monitor.config.watches[0]), [])
        self.assertEqual(self.events(), ["new"])

    def test_history_is_bounded(self):
        monitor = self.monitor(make_config(top={"history": True}))
        monitor.run_once()
        self.now += timedelta(hours=1)
        monitor.config = make_config([slot(LATER)], top={"history": True})
        monitor.run_once()
        self.now += timedelta(hours=1)
        many = [slot(SOON, f"{n // 60:02d}:{n % 60:02d}") for n in range(600)]
        monitor.config = make_config([slot(LATER), *many], top={"history": True})
        monitor.run_once()
        watch = monitor.config.watches[0]
        found = history.openings(monitor.state.meta, watch)
        self.assertEqual([opening.total for opening in found], [600, 1])
        self.assertEqual(len(found[0].slots), history.MAX_SLOTS_PER_OPENING)
        self.assertTrue(history.opening_text(found[0]).endswith("and 595 more"))
        with patch.object(history, "MAX_OPENINGS", 1):
            self.now += timedelta(hours=1)
            monitor.config = make_config([slot("2030-03-01")], top={"history": True})
            monitor.run_once()
        self.assertEqual(len(history.openings(monitor.state.meta, watch)), 1)

    def test_watches_sharing_a_label_share_one_history(self):
        first = make_config([slot(SOON)], top={"history": True})
        second = make_config([slot(LATER)], top={"history": True})
        both = dataclasses.replace(first, watches=(*first.watches, *second.watches))
        monitor = self.monitor(both)
        for _ in range(3):
            self.now += timedelta(hours=1)
            monitor.run_once()
        self.assertEqual(history.openings(monitor.state.meta, both.watches[0]), [])

    def test_history_is_not_recorded_by_default(self):
        monitor = self.monitor(make_config([slot(SOON)]))
        monitor.run_once()
        self.now += timedelta(hours=1)
        monitor.config = make_config([slot(SOON), slot(LATER)])
        monitor.run_once()
        self.assertNotIn("history", monitor.state.meta)

    def test_when_to_check_needs_enough_data(self):
        watch = Watch("IE", "FR", "Dublin")
        found = [history.Opening(NOW + timedelta(days=7 * n), ()) for n in range(5)]
        self.assertIn("not enough data", history.when_to_check(found[:4], watch))
        self.assertIn("Monday (5), at 09:00-09:59 (5) UTC", history.when_to_check(found, watch))

    def test_openings_group_and_sort_by_instant_across_dst_fold(self):
        watch = Watch("IE", "FR", "Dublin", timezone="America/New_York")
        day = date(2026, 11, 1)
        meta = {
            "history": {
                watch.label: {
                    "events": [
                        {"seen": "2026-11-01T05:30:00+00:00", "date": day.isoformat()},
                        {"seen": "2026-11-01T06:30:00+00:00", "date": day.isoformat()},
                        {"seen": "2026-11-01T01:30:00-04:00", "date": day.isoformat()},
                    ]
                }
            }
        }

        found = history.openings(meta, watch)

        self.assertEqual(len(found), 2)
        self.assertEqual([opening.seen.fold for opening in found], [1, 0])
        self.assertEqual(
            [opening.seen.astimezone(timezone.utc).isoformat() for opening in found],
            ["2026-11-01T06:30:00+00:00", "2026-11-01T05:30:00+00:00"],
        )
        self.assertEqual([opening.total for opening in found], [1, 2])

    def test_new_openings_sort_slot_times_chronologically_before_the_cap(self):
        watch = Watch("IE", "FR", "Dublin")
        today = date(2030, 1, 1)
        day = date(2030, 2, 1)
        meta = {}
        history.record(meta, watch, [], NOW, today)
        offered = [
            Slot(watch, day, f"10:{minute:02d}")
            for minute in range(history.MAX_SLOTS_PER_OPENING)
        ]
        offered.append(Slot(watch, day, "9:00"))
        offered.append(Slot(watch, day, "unknown"))
        offered.append(Slot(watch, day))

        history.record(meta, watch, offered, NOW + timedelta(hours=1), today)

        events = meta["history"][watch.label]["events"]
        self.assertEqual(len(events), history.MAX_SLOTS_PER_OPENING)
        self.assertEqual(
            [item["time"] for item in events],
            ["9:00", *(f"10:{minute:02d}" for minute in range(19))],
        )
        self.assertEqual(events[0]["more"], 3)
        opening = history.openings(meta, watch)[0]
        self.assertEqual(
            [item[1] for item in opening.slots],
            ["9:00", *(f"10:{minute:02d}" for minute in range(19))],
        )

    def test_page_escapes_text_and_leaves_out_private_data(self):
        config = make_config(
            top={"traveller_groups": {"family": ["Ada"]}},
            city="<b>Dublin</b>",
            travellers="family",
            checklist=["Photos"],
        )
        monitor = self.monitor(config)
        monitor.run_once()
        page = history.render_html(monitor.state.meta, config.watches, NOW)
        self.assertIn("&lt;b&gt;Dublin&lt;/b&gt;", page)
        for text in ("<b>Dublin", "Ada", "family", "Photos", "<script"):
            self.assertNotIn(text, page)

    def test_page_sanitizes_provider_times_in_existing_history(self):
        watch = Watch("IE", "FR", "Dublin")
        for clock, expected in (
            ("09:20 - Ada https://portal.invalid/private", " 09:20"),
            ("Ada https://portal.invalid/private", ""),
            ("25:90 - Ada https://portal.invalid/private", ""),
            ("9:20 PM", " 21:20"),
            ("09:20-10:20", " 09:20"),
            (None, ""),
        ):
            with self.subTest(clock=clock):
                meta = {"history": {watch.label: {"events": [{
                    "seen": NOW.isoformat(), "date": SOON, "time": clock, "seats": 2,
                }]}}}
                page = history.render_html(meta, [watch], NOW)
                self.assertIn(f"{SOON}{expected} (2 seat(s))", page)
                self.assertNotIn("Ada", page)
                self.assertNotIn("portal.invalid", page)
                self.assertNotIn("private", page)


class SnoozeTests(MonitorCase):
    def test_dropped_improvement_restores_prequeue_baseline_for_later_improvement(self):
        extra = {"alert_on": ["improved"]}
        monitor = self.monitor(make_config([slot(LATER)], **extra))
        monitor.run_once()
        quiet = {"start": "09:00", "end": "10:00", "timezone": "UTC"}
        monitor.config = make_config(
            [slot(LATER), slot(SOON)],
            top={"quiet_hours": quiet},
            **extra,
        )
        monitor.run_once()
        held = monitor.state.meta["pending_alerts"]
        self.assertEqual(held[0]["pre_queue_best"], LATER)

        snooze_watch(monitor.state, LABEL, NOW + timedelta(hours=1))
        self.now += timedelta(hours=2)
        monitor.config = make_config([slot(LATER), slot("2030-02-10")], **extra)
        monitor.run_once()
        self.assertEqual(self.events(), ["improved"])
        self.assertEqual(
            [item.slot_date for item in self.collector.alerts[-1].slots],
            [date(2030, 2, 10)],
        )

    def test_bootstrap_before_first_slot_poll_leaves_slots_unseen_when_resumed(self):
        config = make_config([slot(SOON)])
        monitor = self.monitor(config, bootstrap=True)
        snooze_watch(monitor.state, LABEL, NOW + timedelta(hours=1))
        monitor.run_once()
        self.assertEqual(self.events(), [])
        resume_watch(monitor.state, LABEL)
        monitor.run_once()
        self.assertEqual(self.events(), ["new"])

    def test_bootstrap_before_first_waitlist_poll_alerts_when_resumed(self):
        config = make_config(
            mode="waitlist",
            options={"waitlist": {"open": True, "position": 3}},
        )
        monitor = self.monitor(config, bootstrap=True)
        label = config.watches[0].label
        snooze_watch(monitor.state, label, NOW + timedelta(hours=1))
        monitor.run_once()
        self.assertEqual(self.events(), [])
        resume_watch(monitor.state, label)
        monitor.run_once()
        self.assertEqual(self.events(), ["waitlist"])

    def test_snoozed_watch_is_silent_then_reports_what_is_still_open(self):
        monitor = self.monitor(make_config([slot(LATER)]))
        monitor.run_once()
        snooze_watch(monitor.state, LABEL, NOW + timedelta(days=2))
        monitor.config = make_config([slot(LATER), slot(SOON)])
        monitor.run_once()
        self.assertEqual(self.events(), ["new"])

        self.now += timedelta(days=3)
        monitor.run_once()
        self.assertEqual(self.events(), ["new", "new"])
        self.assertEqual(len(self.collector.alerts[-1].slots), 2)
        self.assertNotIn("snoozed", monitor.state.meta)
        monitor.run_once()
        self.assertEqual(len(self.collector.alerts), 2)

    def test_acknowledged_watch_stays_silent_until_resumed(self):
        monitor = self.monitor(make_config([slot(SOON)]))
        snooze_watch(monitor.state, LABEL, None)
        self.now += timedelta(days=20)
        monitor.run_once()
        self.assertEqual(self.events(), [])
        self.assertTrue(resume_watch(monitor.state, LABEL))
        self.assertFalse(resume_watch(monitor.state, LABEL))
        monitor.run_once()
        self.assertEqual(self.events(), ["new"])

    def test_snooze_drops_queued_alerts_and_rearms_health_warnings(self):
        config = make_config(health={"max_consecutive_empty": 1})
        monitor = self.monitor(config)
        monitor.state.meta["pending_alerts"] = [{"watch": LABEL}, {"watch": "other"}]
        snooze_watch(monitor.state, LABEL, NOW + timedelta(days=1))
        self.assertEqual(monitor.state.meta["pending_alerts"], [{"watch": "other"}])
        monitor.run_once()
        self.assertEqual(self.events(), [])
        self.now += timedelta(days=2)
        monitor.run_once()
        self.assertEqual(self.events(), ["health"])


    def test_improvement_held_before_a_snooze_alerts_afterwards(self):
        extra = {"alert_on": ["improved"]}
        monitor = self.monitor(make_config([slot(LATER)], **extra))
        monitor.run_once()
        quiet = {"start": "09:00", "end": "10:00", "timezone": "UTC"}
        slots = [slot(LATER), slot(SOON)]
        monitor.config = make_config(slots, top={"quiet_hours": quiet}, **extra)
        monitor.run_once()
        self.assertEqual(len(monitor.state.meta["pending_alerts"]), 1)
        snooze_watch(monitor.state, LABEL, NOW + timedelta(hours=12))
        self.now += timedelta(hours=13)
        monitor.run_once()
        monitor.run_once()
        self.assertEqual(self.events(), ["improved"])
        self.assertEqual([s.slot_date for s in self.collector.alerts[0].slots], [date(2030, 2, 5)])

    def test_failed_improved_delivery_retains_pre_queue_baseline(self):
        extra = {"alert_on": ["improved"]}
        monitor = self.monitor(make_config([slot(LATER)], **extra))
        monitor.run_once()
        self.collector.fail = True
        monitor.config = make_config([slot(LATER), slot(SOON)], **extra)
        monitor.run_once()
        pending = monitor.state.meta["pending_alerts"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["event_type"], "improved")
        self.assertEqual(pending[0]["pre_queue_best"], LATER)
        snooze_watch(monitor.state, LABEL, NOW + timedelta(hours=1))
        self.assertEqual(monitor.state.meta["best_dates"][LABEL], LATER)

    def test_failed_send_of_released_improvement_retains_baseline_for_retry(self):
        extra = {"alert_on": ["improved"]}
        monitor = self.monitor(make_config([slot(LATER)], **extra))
        monitor.run_once()
        quiet = {"start": "09:00", "end": "10:00", "timezone": "UTC"}
        monitor.config = make_config(
            [slot(LATER), slot(SOON)],
            top={"quiet_hours": quiet},
            **extra,
        )
        monitor.run_once()
        held = monitor.state.meta["pending_alerts"]
        self.assertEqual(held[0]["pre_queue_best"], LATER)

        self.now += timedelta(hours=2)
        self.collector.fail = True
        monitor.run_once()
        retry = monitor.state.meta["pending_alerts"]
        retry_item = next(item for item in retry if "retry_notifiers" in item)
        self.assertEqual(retry_item["pre_queue_best"], LATER)

    def test_slots_from_the_oldest_state_format_alert_after_a_snooze(self):
        config = make_config([slot(SOON)])
        key = Slot(config.watches[0], date(2030, 2, 5)).key
        with TemporaryDirectory() as folder:
            path = Path(folder, "state.json")
            path.write_text(json.dumps([key]), encoding="utf-8")
            monitor = self.monitor(dataclasses.replace(config, state_file=path))
            snooze_watch(monitor.state, LABEL, NOW + timedelta(hours=1))
            self.now += timedelta(hours=2)
            monitor.run_once()
        self.assertEqual(self.events(), ["new"])


class WaitlistTests(MonitorCase):
    def test_waitlist_status_and_pending_alert_survive_interruption_and_restart(self):
        with TemporaryDirectory() as folder:
            state_file = Path(folder, "state.json")
            config = make_config(
                mode="waitlist",
                options={"waitlist": {"open": True, "position": 4}},
                top={"state_file": str(state_file)},
            )
            label = config.watches[0].label

            class InterruptingCollector(Collector):
                def send(inner_self, alert):
                    persisted = json.loads(state_file.read_text(encoding="utf-8"))[
                        "_openclaw"
                    ]
                    self.assertEqual(
                        persisted["waitlist"][label], {"open": True, "position": 4}
                    )
                    self.assertEqual(len(persisted["pending_alerts"]), 1)
                    raise RuntimeError("simulated process interruption")

            with self.assertRaisesRegex(RuntimeError, "simulated process interruption"):
                Monitor(
                    config,
                    notifiers=[InterruptingCollector()],
                    clock=lambda: self.now,
                ).run_once()

            interrupted_state = json.loads(state_file.read_text(encoding="utf-8"))[
                "_openclaw"
            ]
            self.assertEqual(len(interrupted_state["pending_alerts"]), 1)

            restarted_collector = Collector()
            restarted = Monitor(
                config,
                notifiers=[restarted_collector],
                clock=lambda: self.now,
            )
            mark_dispatched = restarted._mark_dispatched

            def verify_pending_during_dispatch(watch, now):
                mark_dispatched(watch, now)
                persisted = json.loads(state_file.read_text(encoding="utf-8"))[
                    "_openclaw"
                ]
                self.assertEqual(len(persisted["pending_alerts"]), 1)
                self.assertIn(label, persisted["alert_history"])

            restarted._mark_dispatched = verify_pending_during_dispatch
            self.assertEqual([a.event_type for a in restarted.run_once()], ["waitlist"])
            self.assertEqual(len(restarted_collector.alerts), 1)
            final_state = json.loads(state_file.read_text(encoding="utf-8"))[
                "_openclaw"
            ]
            self.assertEqual(final_state["pending_alerts"], [])

    def test_waitlist_retry_survives_restart_and_targets_only_failed_notifier(self):
        with TemporaryDirectory() as folder:
            state_file = Path(folder, "state.json")
            config = make_config(
                mode="waitlist",
                options={"waitlist": {"open": True, "position": 4}},
                top={
                    "state_file": str(state_file),
                    "throttle": {"minimum_gap_seconds": 3600},
                },
            )
            first_good = Collector()

            class FlakyCollector(Collector):
                def send(self, alert):
                    if self.fail:
                        raise NotifierError("down")
                    super().send(alert)

            first_flaky = FlakyCollector()
            first_flaky.fail = True
            first = Monitor(
                config,
                notifiers=[first_good, first_flaky],
                clock=lambda: self.now,
            )
            with self.assertLogs("openclaw", level="ERROR"):
                self.assertEqual(
                    [a.event_type for a in first.run_once()],
                    ["waitlist"],
                )
            self.assertEqual(len(first_good.alerts), 1)
            pending = json.loads(state_file.read_text(encoding="utf-8"))[
                "_openclaw"
            ]["pending_alerts"]
            self.assertEqual(pending[0]["retry_notifiers"], ["collector:1"])

            restarted_good = Collector()
            restarted_flaky = FlakyCollector()
            restarted = Monitor(
                config,
                notifiers=[restarted_good, restarted_flaky],
                clock=lambda: self.now,
            )
            self.assertEqual([a.event_type for a in restarted.run_once()], ["waitlist"])
            self.assertEqual(restarted_good.alerts, [])
            self.assertEqual(len(restarted_flaky.alerts), 1)
            self.assertEqual(
                json.loads(state_file.read_text(encoding="utf-8"))["_openclaw"][
                    "pending_alerts"
                ],
                [],
            )

    def test_snoozed_watch_drops_preexisting_pending_waitlist_alert(self):
        config = make_config(mode="waitlist", options={"waitlist": {"open": True}})
        monitor = self.monitor(config)
        label = config.watches[0].label
        monitor.state.meta["snoozed"] = {label: {"until": None}}
        monitor.state.meta["pending_alerts"] = [{
            "watch": label,
            "event_type": "waitlist",
            "created_at": NOW.isoformat(),
            "message": "the waitlist is open",
            "slots": [],
        }]

        monitor.run_once()

        self.assertEqual(self.events(), [])
        self.assertEqual(monitor.state.meta["pending_alerts"], [])

    def test_opening_held_then_closed_is_dropped_when_flushed(self):
        quiet = {"quiet_hours": {"start": "22:00", "end": "07:00", "timezone": "UTC"}}
        monitor = self.monitor(make_config())
        monitor.config = make_config(
            mode="waitlist",
            options={"waitlist": {"open": True, "position": 8}},
            top=quiet,
        )
        self.now = NOW.replace(hour=23)
        monitor.run_once()
        self.assertEqual(len(monitor.state.meta["pending_alerts"]), 1)

        self.now = NOW.replace(hour=8)
        monitor.config = make_config(
            mode="waitlist",
            options={"waitlist": {"open": False}},
            top=quiet,
        )
        monitor.run_once()
        self.assertEqual(self.events(), [])
        self.assertEqual(monitor.state.meta["pending_alerts"], [])

    def test_closing_held_opening_does_not_repeat_unchanged_position(self):
        quiet = {"quiet_hours": {"start": "22:00", "end": "07:00", "timezone": "UTC"}}
        monitor = self.monitor(make_config())
        self.now = NOW.replace(hour=23)
        monitor.config = make_config(
            mode="waitlist",
            options={"waitlist": {"open": False, "position": 8}},
            top=quiet,
        )
        monitor.run_once()
        monitor.config = make_config(
            mode="waitlist",
            options={"waitlist": {"open": True, "position": 8}},
            top=quiet,
        )
        monitor.run_once()
        self.assertEqual(len(monitor.state.meta["pending_alerts"]), 1)

        self.now = NOW.replace(hour=8)
        monitor.config = make_config(
            mode="waitlist",
            options={"waitlist": {"open": False, "position": 8}},
            top=quiet,
        )
        monitor.run_once()
        self.assertEqual(self.events(), [])

    def test_waitlist_reconciliation_drops_waitlist_retries_not_health_retries(self):
        quiet = {"quiet_hours": {"start": "22:00", "end": "07:00", "timezone": "UTC"}}
        monitor = self.monitor(
            make_config(
                mode="waitlist",
                options={"waitlist": {"open": False, "position": 8}},
                top=quiet,
            )
        )
        self.now = NOW.replace(hour=23)
        label = monitor.config.watches[0].label
        monitor.state.meta["waitlist"] = {label: {"open": True, "position": 8}}
        monitor.state.meta["pending_alerts"] = [
            {
                "watch": label,
                "event_type": "waitlist",
                "created_at": NOW.isoformat(),
                "message": "the waitlist is open (position 8)",
                "slots": [],
            },
            {
                "watch": label,
                "event_type": "health",
                "created_at": NOW.isoformat(),
                "message": "provider is stale",
                "slots": [],
            },
            {
                "watch": label,
                "event_type": "waitlist",
                "retry_notifiers": ["0:collector"],
                "created_at": NOW.isoformat(),
                "message": "the waitlist is open (position 7)",
                "slots": [],
            },
            {
                "watch": label,
                "event_type": "health",
                "retry_notifiers": ["0:collector"],
                "created_at": NOW.isoformat(),
                "message": "provider is stale",
                "slots": [],
            },
        ]

        monitor.run_once()

        pending = monitor.state.meta["pending_alerts"]
        self.assertEqual([item["event_type"] for item in pending], ["health", "health"])
        self.assertNotIn("retry_notifiers", pending[0])
        self.assertEqual(pending[1]["retry_notifiers"], ["0:collector"])
        self.assertEqual(self.events(), [])

    def test_pending_waitlist_alert_is_not_flushed_after_failed_poll(self):
        monitor = self.monitor(make_config())
        monitor.config = make_config(
            mode="waitlist",
            options={"waitlist": {"open": True, "position": 4}},
        )
        waitlist_label = monitor.config.watches[0].label
        monitor.state.meta["pending_alerts"] = [{
            "watch": waitlist_label,
            "event_type": "waitlist",
            "created_at": NOW.isoformat(),
            "message": "the waitlist is open",
            "slots": [],
        }]
        monitor.state.save()
        with patch.object(
            monitor,
            "fetch_waitlist",
            side_effect=ProviderError("temporary waitlist failure"),
        ):
            monitor.run_once()
        self.assertEqual(len(monitor.state.meta["pending_alerts"]), 1)
        self.assertEqual(self.events(), [])

    def test_held_alert_is_replaced_and_dropped_when_untrue(self):
        quiet = {"quiet_hours": {"start": "22:00", "end": "07:00", "timezone": "UTC"}}

        def poll(hour, **status):
            self.now = NOW.replace(hour=hour)
            monitor.config = make_config(mode="waitlist", options={"waitlist": status}, top=quiet)
            monitor.run_once()
            return [alert.message for alert in self.collector.alerts]

        monitor = self.monitor(make_config())
        poll(23, open=True, position=9)
        poll(23, open=True, position=8)
        sent = poll(12, open=True, position=8)
        self.assertEqual(len(sent), 1)
        self.assertIn("is open (position 8)", sent[0])
        poll(23, open=False)
        poll(23, open=True)
        poll(23, open=False)
        self.assertEqual(len(poll(12, open=False)), 1)

    def poll(self, monitor, **status):
        monitor.config = make_config(mode="waitlist", options={"waitlist": status})
        before = len(self.collector.alerts)
        monitor.run_once()
        return [alert.message for alert in self.collector.alerts[before:]]

    def test_alerts_when_opened_or_moved(self):
        monitor = self.monitor(make_config())
        self.assertEqual(self.poll(monitor, open=False), [])
        self.assertIn("is open (position 12)", self.poll(monitor, open=True, position=12)[0])
        self.assertEqual(self.poll(monitor, open=True, position=12), [])
        self.assertIn("now 9 (was 12)", self.poll(monitor, open=True, position=9)[0])
        self.assertEqual(self.poll(monitor, open=False, position=9), [])
        self.assertIn("is open", self.poll(monitor, open=True, position=9)[0])
        self.assertEqual(set(self.events()), {"waitlist"})

    def test_bootstrap_records_without_alerting(self):
        monitor = self.monitor(make_config(), bootstrap=True)
        self.assertEqual(self.poll(monitor, open=True, position=3), [])
        self.assertEqual(self.poll(monitor, open=True, position=3), [])
        self.assertEqual(len(self.poll(monitor, open=True, position=2)), 1)

    def test_healthy_waitlist_never_counts_as_empty(self):
        config = make_config(
            mode="waitlist",
            options={"waitlist": {"open": False}},
            health={"max_consecutive_empty": 1, "max_stale_hours": 1},
        )
        monitor = self.monitor(config)
        for _ in range(3):
            self.now += timedelta(hours=2)
            monitor.run_once()
        self.assertEqual(self.events(), [])

    def test_http_json_reads_the_mapped_fields(self):
        provider = HttpJsonProvider()
        settings = {"open_key": "list.state", "open_value": "OPEN", "position_key": "list.place"}
        watch = Watch(
            "IE", "FR", "Dublin", provider="http-json",
            options={"url": "https://example.invalid/x", "waitlist": settings},
        )
        for payload, expected in (
            ({"list": {"state": "OPEN", "place": "4"}}, WaitlistStatus(True, 4)),
            ({"list": {"state": "CLOSED"}}, WaitlistStatus(False)),
        ):
            with patch.object(provider, "_get_json", return_value=payload):
                self.assertEqual(provider.fetch_waitlist(watch), expected)
        for payload in ({}, {"list": {"state": "OPEN", "place": "first"}}):
            with patch.object(provider, "_get_json", return_value=payload):
                with self.assertRaises(ProviderError):
                    provider.fetch_waitlist(watch)

    def test_other_providers_say_it_is_unsupported(self):
        class Plain(Provider):
            def fetch(self, watch):
                return []

        with self.assertRaisesRegex(ProviderError, "does not support waitlist mode"):
            Plain().fetch_waitlist(Watch("IE", "FR", "Dublin", provider="plain"))


class NotifierTests(unittest.TestCase):
    def setUp(self):
        watch = Watch("IE", "FR", "Dublin")
        self.slots = tuple(Slot(watch, date(2030, 2, day), "09:20") for day in range(1, 29)) * 2
        self.alert = Alert(
            watch, self.slots, NOW, message="Documents: ready\n" + "x" * 600, calendar="BEGIN:VCALENDAR"
        )

    def test_notes_never_crowd_out_slots(self):
        notifier = PushoverNotifier("token", "user")
        with patch.object(notifier, "_post") as post:
            notifier.send(self.alert)
        message = post.call_args.args[0]["message"]
        self.assertLessEqual(len(message), 1024)
        self.assertTrue(message.startswith("• 2030-02-01 09:20"))
        self.assertTrue(message.endswith("Documents: ready"))
        self.assertIn("more slot(s)", message)

    def test_calendar_is_attached_to_email_and_webhook(self):
        sent = []

        class Smtp:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def starttls(self, context):
                pass

            def send_message(self, message):
                sent.append(message)

        EmailNotifier("smtp.invalid", ["a@b.c"], sender="a@b.c", smtp_factory=Smtp).send(self.alert)
        attachment = next(sent[0].iter_attachments())
        self.assertEqual(attachment.get_content_type(), "text/calendar")
        self.assertEqual(attachment.get_filename(), "appointment.ics")

        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.getcode.return_value = 200
            WebhookNotifier("https://example.invalid/hook").send(self.alert)
        self.assertEqual(json.loads(urlopen.call_args.args[0].data)["ics"], "BEGIN:VCALENDAR")

    def test_waitlist_alerts_do_not_mention_slots(self):
        alert = Alert(self.alert.watch, (), NOW, "waitlist", "the waitlist is open")
        for text in (
            alert.to_text(),
            SlackNotifier._summary(alert),
            TelegramNotifier("1:a", "2")._format_messages(alert)[0],
        ):
            with self.subTest(text=text):
                self.assertNotIn("slot", text)


class MigrationTests(MonitorCase):
    """State files written before these features existed keep working."""

    def test_older_state_files_are_kept(self):
        config = make_config(
            [slot(SOON)],
            checklist=["Photos"],
            top={"history": True},
        )
        key = Slot(config.watches[0], date.fromisoformat(SOON)).key
        layouts = {
            "list": [key],
            "flat": {key: LABEL},
            "entries": {key: {"watch": LABEL, "date": SOON}},
            "meta": {
                key: {"watch": LABEL, "date": SOON},
                "_openclaw": {
                    "best_dates": {LABEL: SOON},
                    "health": {LABEL: {"successes": 7, "slots_seen": 7}},
                },
            },
        }
        for name, data in layouts.items():
            with self.subTest(layout=name), TemporaryDirectory() as directory:
                path = Path(directory) / "state.json"
                path.write_text(json.dumps(data), encoding="utf-8")
                self.collector.alerts.clear()
                self.monitor(dataclasses.replace(config, state_file=path)).run_once()
                self.assertEqual(self.collector.alerts, [])
                store = SeenStore(path)
                self.assertIn(key, store)
                self.assertFalse(store.cold)
                self.assertEqual(store.meta["history"][LABEL]["events"], [])
                if name == "meta":
                    self.assertEqual(store.meta["health"][LABEL]["successes"], 8)

    def test_malformed_new_sections_are_ignored(self):
        config = make_config([slot(SOON)], checklist=["Photos"])
        monitor = self.monitor(config)
        for section in ("history", "checklist", "snoozed", "waitlist"):
            monitor.state.meta[section] = ["unexpected"]
        monitor.run_once()
        self.assertEqual(self.events(), ["new"])


class CommandTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.state = self.dir / "state.json"
        self.slots = [{"in_days": 20, "time": "09:20"}]
        self.write()

    def tearDown(self):
        logging.shutdown()

    def write(self, **top):
        watch = {"country_from": "IE", "city": "Dublin", "options": {"slots": self.slots}}
        data = {
            "state_file": str(self.state),
            "watches": [
                {**watch, "country_to": "FR", "checklist": ["Photos", "Insurance"]},
                {**watch, "country_to": "ES"},
            ],
            **top,
        }
        self.config = self.dir / "config.json"
        self.config.write_text(json.dumps(data), encoding="utf-8")

    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = main(["--config", str(self.config), *args])
        return code, output.getvalue()

    def test_tick_is_saved_and_shown(self):
        code, output = self.run_cli("--watch", "fr", "--tick", "photos", "--expires", "2099-01-01")
        self.assertEqual(code, EXIT_NO_SLOTS)
        self.assertIn("[x] photos: Photos (expires 2099-01-01)", output)
        self.assertIn("[ ] insurance", output)
        code, output = self.run_cli("--checklist")
        self.assertIn("Documents: 1 of 2 ready", output)
        self.assertIn("no checklist configured", output)
        code, output = self.run_cli("--watch", "fr", "--untick", "photos")
        self.assertIn("[ ] photos", output)

    def test_checklist_command_urls_are_redacted(self):
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["watches"][0]["checklist"] = [
            {
                "id": "passport",
                "title": "Passport",
                "url": (
                    "https:" + "//${ITEM_USER}:${ITEM_PASS}@item.example/apply"
                    "?api_key=${ITEM_KEY}&email=${ITEM_EMAIL}&centreKey=DUB"
                ),
            },
            {"id": "broken-link", "title": "Broken link", "url": "https://[broken.example/path"},
        ]
        data["watches"][0]["info_url"] = (
            "https:" + "//${GUIDE_USER}:${GUIDE_PASS}@guide.example/info"
            "?token=${GUIDE_TOKEN}&phone=${GUIDE_PHONE}&lang=en"
        )
        self.config.write_text(json.dumps(data), encoding="utf-8")

        environment = {
            "ITEM_USER": "item-user",
            "ITEM_PASS": "item-pass",
            "ITEM_KEY": "item-secret",
            "ITEM_EMAIL": "ann@example.invalid",
            "GUIDE_USER": "guide-user",
            "GUIDE_PASS": "guide-pass",
            "GUIDE_TOKEN": "guide-secret",
            "GUIDE_PHONE": "5551234",
        }
        commands = (
            ("--checklist",),
            ("--watch", "FR", "--tick", "passport"),
            ("--watch", "FR", "--untick", "passport"),
        )
        with patch.dict("os.environ", environment):
            for args in commands:
                with self.subTest(args=args):
                    code, output = self.run_cli(*args)
                    self.assertEqual(code, EXIT_NO_SLOTS)
                    self.assertIn(
                        "https://item.example/apply?email=%3Credacted%3E&centreKey=DUB",
                        output,
                    )
                    self.assertIn(
                        "Official guidance: https://guide.example/info"
                        "?phone=%3Credacted%3E&lang=en",
                        output,
                    )
                    self.assertNotIn("https://[broken.example/path", output)
                    for secret in environment.values():
                        self.assertNotIn(secret, output)

    def test_editing_before_the_first_poll_keeps_bootstrap_working(self):
        self.run_cli("--watch", "FR", "--tick", "photos")
        self.run_cli("--watch", "FR", "--tick", "insurance")
        code, _ = self.run_cli("--once", "--bootstrap")
        self.assertEqual(code, EXIT_NO_SLOTS)
        self.assertNotIn("cold", SeenStore(self.state).meta)
        self.assertEqual(self.run_cli("--once")[0], EXIT_NO_SLOTS)

    def test_snooze_ack_and_resume(self):
        self.assertEqual(self.run_cli("--watch", "all", "--ack")[0], EXIT_NO_SLOTS)
        self.assertEqual(self.run_cli("--once")[0], EXIT_NO_SLOTS)
        self.assertIn("snoozed_until=resumed", self.run_cli("--stats")[1])
        self.assertIn("alerts resumed", self.run_cli("--watch", "FR", "--resume")[1])
        self.assertIn("was not snoozed", self.run_cli("--watch", "FR", "--resume")[1])
        self.assertEqual(self.run_cli("--once")[0], EXIT_ALERTS)
        self.assertIn("no alerts until", self.run_cli("--watch", "ES", "--snooze", "12h")[1])

    def test_history_commands(self):
        self.write(history=True)
        self.assertIn("no history yet", self.run_cli("--history")[1])
        self.run_cli("--once", "--bootstrap")
        self.assertIn("0 opening(s) since", self.run_cli("--history")[1])
        page = self.dir / "site" / "index.html"
        self.assertEqual(self.run_cli("--history-html", str(page))[0], EXIT_NO_SLOTS)
        self.assertIn("Visa slot availability history", page.read_text(encoding="utf-8"))
        self.assertEqual([item.name for item in page.parent.iterdir()], ["index.html"])

    def test_history_commands_explain_when_recording_is_disabled(self):
        notice = 'set "history": true at the top level of the config'
        self.assertIn(notice, self.run_cli("--history")[1])
        page = self.dir / "history.html"
        self.assertEqual(self.run_cli("--history-html", str(page))[0], EXIT_NO_SLOTS)
        self.assertIn(notice, page.read_text(encoding="utf-8"))

    def test_concurrent_history_exports_use_separate_temporary_files(self):
        config = parse_config(json.loads(self.config.read_text(encoding="utf-8")))
        page = self.dir / "site" / "index.html"
        replacing = Barrier(2)
        real_replace = state_commands.os.replace

        def wait_then_replace(source, destination):
            replacing.wait(timeout=5)
            return real_replace(source, destination)

        with patch("openclaw.state_commands.os.replace", side_effect=wait_then_replace):
            with patch("builtins.print"):
                with ThreadPoolExecutor(max_workers=2) as workers:
                    exports = [
                        workers.submit(
                            state_commands.write_history_page, config, config.watches, page
                        )
                        for _ in range(2)
                    ]
                    for export in exports:
                        export.result(timeout=10)

        self.assertIn("Visa slot availability history", page.read_text(encoding="utf-8"))
        self.assertEqual([item.name for item in page.parent.iterdir()], ["index.html"])

    def test_history_commands_require_a_state_file(self):
        self.write(state_file=None)
        for args in (("--history",), ("--history-html", str(self.dir / "history.html"))):
            with self.subTest(args=args):
                code, output = self.run_cli(*args)
                self.assertEqual(code, EXIT_CONFIG_ERROR)
                self.assertIn("history commands need a state file", output)

    def test_history_commands_accept_state_override(self):
        self.write(state_file=None)
        code, output = self.run_cli("--state", str(self.state), "--history")
        self.assertEqual(code, EXIT_NO_SLOTS)
        self.assertIn("no history yet", output)

    def test_wrong_use_is_a_config_error(self):
        for args in (
            ("--ack",),
            ("--ack", "--watch", "Dublin"),
            ("--ack", "--watch", "Paris"),
            ("--ack", "--watch", ""),
            ("--snooze", "2020-01-01", "--watch", "FR"),
            ("--snooze", "0d", "--watch", "FR"),
            ("--snooze", "later", "--watch", "FR"),
            ("--snooze", "", "--watch", "FR"),
            ("--tick", "nothing", "--watch", "FR"),
            ("--tick", "photos", "--watch", "ES"),
            ("--tick", "photos", "--watch", "all"),
            ("--tick", "photos", "--watch", "FR", "--expires", "soon"),
            ("--checklist", "--expires", "2030-01-01"),
            ("--once", "--watch", "FR"),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.run_cli(*args)[0], EXIT_CONFIG_ERROR)
        self.assertFalse(self.state.exists())

    def test_explicitly_empty_watch_is_not_treated_as_omitted(self):
        code, output = self.run_cli("--watch", "", "--history")
        self.assertEqual(code, EXIT_CONFIG_ERROR)
        self.assertIn("--watch must not be empty", output)

        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["watches"] = data["watches"][:1]
        self.config.write_text(json.dumps(data), encoding="utf-8")
        code, output = self.run_cli("--watch", "", "--ack")
        self.assertEqual(code, EXIT_CONFIG_ERROR)
        self.assertIn("--watch must not be empty", output)

    def test_edits_need_a_state_file_and_its_lock(self):
        with FileLock(self.state.with_name("state.json.lock")):
            code, output = self.run_cli("--watch", "FR", "--ack")
        self.assertEqual(code, EXIT_LOCKED)
        self.assertIn("continuously running", output)
        self.write(state_file=None)
        self.assertEqual(self.run_cli("--watch", "FR", "--ack")[0], EXIT_CONFIG_ERROR)

    def test_list_slots_names_the_best_match(self):
        self.write(prefer=["closest"])
        data = json.loads(self.config.read_text(encoding="utf-8"))
        data["watches"][0]["distance_km"] = 90
        data["watches"][1]["distance_km"] = 5
        self.config.write_text(json.dumps(data), encoding="utf-8")
        output = self.run_cli("--list-slots")[1]
        self.assertRegex(output, r"Best match \(closest\): .*ES consulate")


if __name__ == "__main__":
    unittest.main()
