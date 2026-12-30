"""Heat map: parsing, colors, cache, background refresh, and routes.

Synthetic tee sheets only. Nothing here contacts the Villages site: the refresher
gets fake hooks, and the app routes run with DISABLE_REQUEST_WATCHER=1.
"""
import importlib
import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

import heatmap
from course_metadata import lookup_course_metadata
from golf_service import _GOLF_PIN_DENIED_ERROR, _TVN_DENIED_ERROR

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 22, 19, 0, tzinfo=timezone.utc)  # 2:00 PM Eastern, Sunday, Nov 22
DAYS = ["20261123", "20261124", "20261125"]


def slot(name, clock, spots, course=None):
    return {"course": course or name, "name": name, "time": clock, "spots": spots}


def courses_at(clock, count, spots, prefix="Course"):
    """count distinct courses, each with one slot at clock."""
    return [slot(f"{prefix} {n:02d}", clock, spots) for n in range(1, count + 1)]


def entry(day, course_type, slots, fetched=NOW):
    return {"date": day, "course_type": course_type, "fetched_at": fetched.isoformat(), "skipped": 0,
            "slots": slots}


def status(summary, day_index, block, party):
    return summary["days"][day_index]["cells"][block][str(party)]


class ParsingTests(unittest.TestCase):
    def test_block_boundaries_use_the_real_clock(self):
        self.assertIsNone(heatmap.block_for("06:59"))
        self.assertEqual(heatmap.block_for(heatmap.real_clock("07:00")), "early-morning")
        self.assertEqual(heatmap.block_for(heatmap.real_clock("08:59")), "early-morning")
        self.assertEqual(heatmap.block_for(heatmap.real_clock("09:00")), "mid-morning")
        self.assertEqual(heatmap.block_for(heatmap.real_clock("12:30")), "late-morning")
        self.assertEqual(heatmap.block_for(heatmap.real_clock("01:00")), "early-afternoon")
        self.assertEqual(heatmap.block_for(heatmap.real_clock("04:59")), "late-afternoon")
        self.assertIsNone(heatmap.block_for(heatmap.real_clock("05:00")))  # 5 PM
        self.assertEqual(heatmap.real_clock("06:15"), "18:15")  # site hours 1-6 are PM

    def test_real_clock_rejects_unreadable_times(self):
        for value in ("", "ab", "13:00", "00:10", "08:61", None):
            self.assertIsNone(heatmap.real_clock(value), value)

    def test_display_clock(self):
        self.assertEqual(heatmap.display_clock("07:05"), "7:05 AM")
        self.assertEqual(heatmap.display_clock("12:00"), "12:00 PM")
        self.assertEqual(heatmap.display_clock("13:15"), "1:15 PM")

    def test_ingest_keeps_only_readable_rows(self):
        rows = [
            {"course": "Belle Glade", "course_name": "Belle Glade", "time": "08:12", "available": "3"},
            {"course": "Bonita", "time": "02:05", "available": "3 open"},
            {"course": "A", "time": "08:00", "available": ""},
            {"course": "B", "time": "08:00", "available": "0"},
            {"course": "C", "time": "08:00", "available": "5"},
            {"course": "D", "time": "08:00", "available": "abc"},
            {"course": "E", "time": "late", "available": "4"},
            {"course": "", "time": "08:00", "available": "4"},
            "not a row",
        ]
        slots, skipped = heatmap.ingest_rows(rows)
        self.assertEqual(skipped, 7)
        self.assertEqual(slots, [
            {"course": "Belle Glade", "name": "Belle Glade", "time": "08:12", "spots": 3},
            {"course": "Bonita", "name": "Bonita", "time": "14:05", "spots": 3},
        ])
        self.assertEqual(heatmap.ingest_rows(None), ([], 0))

    def test_day_offsets(self):
        self.assertEqual(heatmap.parse_day_offsets(None), (1, 2, 3))
        self.assertEqual(heatmap.parse_day_offsets("0,1,2"), (0, 1, 2))
        self.assertEqual(heatmap.parse_day_offsets("3,1"), (1, 3))
        for bad in ("1,1", "1,2,3,4", "x", "7", "-1", ","):
            self.assertEqual(heatmap.parse_day_offsets(bad), (1, 2, 3), bad)

    def test_window_uses_the_eastern_date(self):
        self.assertEqual([heatmap.date_key(d) for d in heatmap.window_dates(NOW, (1, 2, 3))], DAYS)
        late_evening = datetime(2026, 11, 23, 4, 30, tzinfo=timezone.utc)  # 11:30 PM Nov 22 Eastern
        self.assertEqual(heatmap.date_key(heatmap.window_dates(late_evening, (1,))[0]), "20261123")

    def test_ttl_has_a_floor(self):
        self.assertEqual(heatmap.parse_ttl(None), 1800)
        self.assertEqual(heatmap.parse_ttl("60"), 300)
        self.assertEqual(heatmap.parse_ttl("junk"), 1800)

    def test_denial_matches_only_the_sign_in_errors(self):
        self.assertTrue(heatmap.is_denial(_TVN_DENIED_ERROR))
        self.assertTrue(heatmap.is_denial(_GOLF_PIN_DENIED_ERROR))
        self.assertFalse(heatmap.is_denial("The Villages golf site took too long to respond. Please try again."))
        self.assertFalse(heatmap.is_denial(None))


# Course labels on the live tee sheets on December 30, 2026.
EXECUTIVE_LABELS = (
    "Amberwood", "Bacall", "Beautyberry", "Bellaire", "Belmont", "Bogart", "Bonita Pass", "Briarwood",
    "Churchill Greens", "El Santiago", "Escambia", "Gray Fox", "Heron", "Honeysuckle", "Laurel Oak",
    "Live Oak P&P", "Loblolly", "Longleaf", "Lowlands", "Marshview P&P", "Oakleigh", "Okeechobee", "Pelican",
    "Pimlico", "Red Fox", "Richmond P&P", "Sandhill", "Sarasota", "Silver Lake", "Southern Star", "Tarpon Boil",
    "The Lakes", "Timberland", "Truman", "Walnut Grove", "Yankee Clipper",
)
CHAMPIONSHIP_LABELS = (
    "Belle Glade, - Tequesta", "Cane Garden, - Allamanda", "Cane Garden, - Hibiscus", "Cane Garden, - Jacaranda",
    "Glenview, - Fox Run", "Glenview, - Stirrup Cup", "Hacienda Hills, - Lakes", "Hacienda Hills, - Oaks",
    "Hacienda Hills, - Palms", "Havana, - Hemingway", "Havana, - Kenya", "Havana, - Kilimanjaro",
    "Mallory Hill, - Amelia", "Mallory Hill, - Caroline", "Mallory Hill, - Virginia", "Nancy Lopez, - Erinn Glenn",
    "Nancy Lopez, - Torri Pines", "Orange Blossom Hills, - Front Nine", "Palmer Legends, - Cherry Hill",
    "Palmer Legends, - Laurel Valley", "Palmer Legends, - Riley Grove", "Shallow Creek", "Southern Oaks",
    "Tierra Del Sol, - Front Nine", "Woodlands",
)


class CourseNameTests(unittest.TestCase):
    @staticmethod
    def rows(labels):
        return [{"course": label, "course_type": lookup_course_metadata(label)[1].get("course_type")}
                for label in labels]

    def test_every_live_label_matches_a_course_on_its_own_sheet(self):
        self.assertEqual(heatmap.misfiled_courses(self.rows(EXECUTIVE_LABELS), "Executive"), [])
        self.assertEqual(heatmap.misfiled_courses(self.rows(CHAMPIONSHIP_LABELS), "Championship"), [])
        names = [lookup_course_metadata(label)[0] for label in EXECUTIVE_LABELS]
        self.assertEqual(len(set(names)), len(EXECUTIVE_LABELS))

    def test_the_lakes_is_its_own_course_and_not_hacienda_hills(self):
        name, metadata = lookup_course_metadata("The Lakes")
        self.assertEqual((name, metadata["band"]), ("The Lakes", "South of the Turnpike"))
        self.assertEqual(lookup_course_metadata("Hacienda Hills, - Lakes")[0], "Hacienda Hills")
        self.assertIsNone(lookup_course_metadata("The Palms")[0])
        self.assertEqual(lookup_course_metadata("Timberland")[1]["band"], "South of the Turnpike")

    def test_misfiled_courses_are_named(self):
        rows = [{"course": "Brand New", "course_type": None}, {"course": "Bonifay", "course_type": "Championship"},
                {"course": "Heron", "course_type": "Executive"}, {"course": "Richmond P&P", "course_type": "Pitch & Putt"}]
        self.assertEqual(heatmap.misfiled_courses(rows, "Executive"), ["Bonifay", "Brand New"])
        self.assertEqual(heatmap.misfiled_courses(None, "Executive"), [])


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.dates = heatmap.window_dates(NOW, (1, 2, 3))

    def test_colors_count_courses_that_fit_the_group(self):
        fetches = {
            ("20261123", "Executive"): entry("20261123", "Executive", [
                slot("Alpha", "07:10", 4), *courses_at("08:00", 14, 2),
                slot("Delta", "11:00", 4), slot("Echo", "12:00", 4),
            ]),
            ("20261123", "Championship"): entry("20261123", "Championship", []),
        }
        summary = heatmap.build_summary(fetches, self.dates, NOW)
        self.assertEqual(status(summary, 0, "early-morning", 1), {"status": "green", "courses": 15, "times": 15})
        self.assertEqual(status(summary, 0, "early-morning", 2)["status"], "green")
        self.assertEqual(status(summary, 0, "early-morning", 3), {"status": "yellow", "courses": 1, "times": 1})
        self.assertEqual(status(summary, 0, "mid-morning", 1), {"status": "red", "courses": 0, "times": 0})
        self.assertEqual(status(summary, 0, "late-morning", 4), {"status": "yellow", "courses": 2, "times": 2})
        self.assertTrue(summary["days"][0]["complete"])
        self.assertEqual(status(summary, 1, "early-morning", 1)["status"], "unknown")  # nothing fetched

    def test_green_needs_fifteen_courses(self):
        self.assertEqual(heatmap.GREEN_MIN_COURSES, 15)
        for courses, expected in ((0, "red"), (1, "yellow"), (14, "yellow"), (15, "green"), (40, "green")):
            self.assertEqual(heatmap.classify(courses, True, True), expected, courses)
        self.assertEqual(heatmap.classify(0, False, True), "unknown")
        self.assertEqual(heatmap.classify(15, False, True), "green")
        self.assertEqual(heatmap.classify(15, True, False), "unknown")

    def test_fourteen_courses_is_yellow_and_fifteen_is_green(self):
        fetches = {
            ("20261123", "Executive"): entry("20261123", "Executive", [
                *courses_at("07:30", 14, 4), slot("Alpha", "08:10", 1),
                *courses_at("09:30", 14, 4, "Mid"),
            ]),
            ("20261123", "Championship"): entry("20261123", "Championship", [
                slot("Mid 01", "10:30", 4),  # same name, other course type: a 15th course
            ]),
        }
        summary = heatmap.build_summary(fetches, self.dates, NOW)
        self.assertEqual(status(summary, 0, "early-morning", 1), {"status": "green", "courses": 15, "times": 15})
        self.assertEqual(status(summary, 0, "early-morning", 2), {"status": "yellow", "courses": 14, "times": 14})
        self.assertEqual(status(summary, 0, "mid-morning", 4), {"status": "green", "courses": 15, "times": 15})

    def test_partial_day_never_shows_red(self):
        fetches = {("20261124", "Executive"): entry("20261124", "Executive", [
            slot("Alpha", "09:10", 4), slot("Bravo", "10:10", 4), *courses_at("11:10", 15, 4),
        ])}
        summary = heatmap.build_summary(fetches, self.dates, NOW)
        day = summary["days"][1]
        self.assertFalse(day["complete"])
        self.assertEqual(day["missing"], ["Championship"])
        self.assertEqual(day["cells"]["early-morning"]["1"]["status"], "unknown")
        self.assertEqual(day["cells"]["mid-morning"]["1"]["status"], "yellow")
        self.assertEqual(day["cells"]["late-morning"]["1"]["status"], "green")

    def test_championship_nines_of_one_course_count_once(self):
        fetches = {
            ("20261123", "Executive"): entry("20261123", "Executive", []),
            ("20261123", "Championship"): entry("20261123", "Championship", [
                slot("Mallory Hill", "07:10", 4, "Mallory Hill - Virginia, hole 10"),
                slot("Mallory Hill", "07:10", 4, "Mallory Hill - Chula Vista, hole 1"),
            ]),
        }
        cell = status(heatmap.build_summary(fetches, self.dates, NOW), 0, "early-morning", 1)
        self.assertEqual(cell, {"status": "yellow", "courses": 1, "times": 2})

    def test_next_green_is_the_earliest_green_cell(self):
        fetches = {
            ("20261123", "Executive"): entry("20261123", "Executive", [
                slot("Alpha", "07:10", 4), *courses_at("09:30", 14, 4, "Mid"),
                *courses_at("13:10", 15, 2),
            ]),
            ("20261123", "Championship"): entry("20261123", "Championship", []),
        }
        summary = heatmap.build_summary(fetches, self.dates, NOW)
        self.assertEqual(status(summary, 0, "mid-morning", 1)["status"], "yellow")  # 14 courses is not green
        self.assertEqual(summary["next_green"]["1"]["block"], "early-afternoon")
        self.assertEqual(summary["next_green"]["1"]["date"], "20261123")
        self.assertEqual(summary["next_green"]["1"]["relative"], "Tomorrow")
        self.assertEqual(summary["next_green"]["2"]["courses"], 15)
        self.assertIsNone(summary["next_green"]["3"])

    def test_today_skips_ended_blocks_and_past_times(self):
        dates = heatmap.window_dates(NOW, (0, 1))  # 2:00 PM Eastern on Nov 22
        fetches = {
            ("20261122", "Executive"): entry("20261122", "Executive", [
                *courses_at("08:10", 15, 4, "Early"),  # green if the block had not ended
                *courses_at("13:30", 15, 4),  # green if past times counted
                slot("Echo", "14:30", 4),
            ]),
            ("20261122", "Championship"): entry("20261122", "Championship", []),
        }
        summary = heatmap.build_summary(fetches, dates, NOW)
        self.assertEqual(status(summary, 0, "early-morning", 1)["status"], "past")
        self.assertEqual(status(summary, 0, "early-afternoon", 1), {"status": "yellow", "courses": 1, "times": 1})
        self.assertIsNone(summary["next_green"]["1"])
        self.assertEqual(summary["days"][0]["relative"], "Today")

    def test_data_older_than_six_hours_is_not_shown(self):
        old = NOW - timedelta(hours=7)
        fetches = {(DAYS[0], ct): entry(DAYS[0], ct, [slot("Alpha", "07:10", 4)], old)
                   for ct in heatmap.COURSE_TYPES}
        summary = heatmap.build_summary(fetches, self.dates, NOW)
        self.assertFalse(summary["days"][0]["has_data"])
        self.assertEqual(status(summary, 0, "early-morning", 1)["status"], "unknown")
        self.assertIsNone(summary["updated_at"])

    def test_updated_at_is_the_oldest_shown_fetch(self):
        fetches = {
            (DAYS[0], "Executive"): entry(DAYS[0], "Executive", [], NOW - timedelta(minutes=40)),
            (DAYS[0], "Championship"): entry(DAYS[0], "Championship", [], NOW - timedelta(minutes=5)),
        }
        summary = heatmap.build_summary(fetches, self.dates, NOW)
        self.assertEqual(summary["age_minutes"], 40)
        self.assertEqual(summary["updated_label"], "1:20 PM")
        self.assertEqual(summary["days"][0]["as_of_label"], "1:20 PM")

    def test_unreadable_rows_keep_a_day_from_showing_red(self):
        fetches = {(DAYS[0], ct): entry(DAYS[0], ct, []) for ct in heatmap.COURSE_TYPES}
        fetches[(DAYS[0], "Executive")] = dict(fetches[(DAYS[0], "Executive")], skipped=3)
        summary = heatmap.build_summary(fetches, self.dates, NOW)
        self.assertFalse(summary["days"][0]["complete"])
        self.assertEqual(status(summary, 0, "mid-morning", 1)["status"], "unknown")

    def test_executive_and_championship_courses_with_one_name_are_two_courses(self):
        fetches = {
            (DAYS[0], "Executive"): entry(DAYS[0], "Executive", [slot("Alpha", "07:10", 4)]),
            (DAYS[0], "Championship"): entry(DAYS[0], "Championship", [slot("Alpha", "07:20", 4)]),
        }
        cell = status(heatmap.build_summary(fetches, self.dates, NOW), 0, "early-morning", 1)
        self.assertEqual(cell["courses"], 2)

    def test_future_fetch_times_are_neither_shown_nor_fresh(self):
        future = NOW + timedelta(days=2)
        fetches = {(DAYS[0], ct): entry(DAYS[0], ct, [slot("Alpha", "07:10", 4)], future)
                   for ct in heatmap.COURSE_TYPES}
        summary = heatmap.build_summary(fetches, self.dates, NOW)
        self.assertFalse(summary["days"][0]["has_data"])
        store = heatmap.HeatmapStore(None)
        store.put(DAYS[0], "Executive", [], 0, future)
        refresher = heatmap.HeatmapRefresher(
            store, fetch=None, account_ready=None, worker_quiet=None, account_active=None,
            release_session=None, now=lambda: NOW)
        self.assertIn((DAYS[0], "Executive"), refresher.pending())

    def test_day_headers_have_short_parts(self):
        day = heatmap.build_summary({}, self.dates, NOW)["days"][2]
        self.assertEqual((day["weekday"], day["month_day"], day["label"]), ("Wed", "Nov 25", "Wed, Nov 25"))

    def test_cell_detail_ranks_greenest_first(self):
        fetches = {
            (DAYS[0], "Executive"): entry(DAYS[0], "Executive", [
                slot("Zulu", "09:40", 2), slot("Yankee", "09:30", 4),
                slot("Xray", "10:50", 3), slot("Xray", "09:05", 4), slot("Xray", "10:00", 2),
                slot("Whiskey", "09:15", 1), slot("Victor", "11:00", 4),
            ]),
            (DAYS[0], "Championship"): entry(DAYS[0], "Championship", [
                slot("Mallory Hill", "09:20", 2, "Mallory Hill - Virginia, hole 10"),
            ]),
        }
        detail = heatmap.cell_detail(fetches, self.dates[0], "mid-morning", 2, NOW)
        self.assertEqual([c["name"] for c in detail["courses"]], ["Xray", "Yankee", "Mallory Hill", "Zulu"])
        self.assertEqual([t["time"] for t in detail["courses"][0]["times"]], ["09:05", "10:00", "10:50"])
        self.assertEqual(detail["courses"][2]["times"][0]["detail"], "Mallory Hill - Virginia, hole 10")
        self.assertEqual(detail["courses"][2]["course_type"], "Championship")
        self.assertEqual(detail["courses"][1]["times"][0]["display_time"], "9:30 AM")
        self.assertTrue(detail["complete"])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "heatmap_cache.json")

    def test_round_trip_holds_no_account_details(self):
        store = heatmap.HeatmapStore(self.path)
        store.put(DAYS[0], "Executive", [slot("Alpha", "07:10", 4)], 2, NOW)
        again = heatmap.HeatmapStore(self.path)
        again.load()
        self.assertEqual(again.snapshot(), store.snapshot())
        self.assertEqual(again.snapshot()[(DAYS[0], "Executive")]["skipped"], 2)
        with open(self.path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(set(payload), {"format", "fetches"})
        self.assertEqual(set(payload["fetches"][0]), {"date", "course_type", "fetched_at", "skipped", "slots"})
        self.assertFalse(os.path.exists(self.path + ".tmp"))

    def test_corrupt_or_foreign_files_load_empty(self):
        for content in ("{not json", json.dumps({"format": 99, "fetches": []}), json.dumps([1, 2])):
            with open(self.path, "w", encoding="utf-8") as handle:
                handle.write(content)
            store = heatmap.HeatmapStore(self.path)
            store.load()
            self.assertEqual(store.snapshot(), {}, content)

    def test_invalid_entries_and_slots_are_dropped(self):
        good = entry(DAYS[0], "Executive", [slot("Alpha", "07:10", 4), slot("Bad", "7:10", 4),
                                            slot("Bad", "07:10", 9), {"name": "x"}])
        bad_type = entry(DAYS[1], "Par 3", [])
        naive = dict(entry(DAYS[2], "Executive", []), fetched_at="2026-11-22T19:00:00")
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({"format": 1, "fetches": [good, bad_type, naive, "x"]}, handle)
        store = heatmap.HeatmapStore(self.path)
        store.load()
        snapshot = store.snapshot()
        self.assertEqual(list(snapshot), [(DAYS[0], "Executive")])
        self.assertEqual(snapshot[(DAYS[0], "Executive")]["slots"], [slot("Alpha", "07:10", 4)])
        self.assertEqual(snapshot[(DAYS[0], "Executive")]["skipped"], 3)

    def test_load_rejects_future_and_oversized_entries(self):
        future = entry(DAYS[0], "Executive", [], NOW + timedelta(hours=1))
        huge = entry(DAYS[1], "Executive", [slot("Alpha", "07:10", 4)] * 5001)
        long_name = entry(DAYS[2], "Executive", [slot("A" * 201, "07:10", 4)])
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({"format": 1, "fetches": [future, huge, long_name]}, handle)
        store = heatmap.HeatmapStore(self.path)
        store.load(now_utc=NOW)
        self.assertEqual(list(store.snapshot()), [(DAYS[2], "Executive")])
        self.assertEqual(store.snapshot()[(DAYS[2], "Executive")]["slots"], [])
        self.assertEqual(store.snapshot()[(DAYS[2], "Executive")]["skipped"], 1)

    def test_load_ignores_a_pause_beyond_six_hours(self):
        for hours, kept in ((5, True), (8, False)):
            with open(self.path, "w", encoding="utf-8") as handle:
                json.dump({"format": 1, "fetches": [],
                           "paused_until": (NOW + timedelta(hours=hours)).isoformat()}, handle)
            store = heatmap.HeatmapStore(self.path)
            store.load(now_utc=NOW)
            self.assertEqual(store.paused_until() is not None, kept, hours)

    def test_long_upstream_names_are_trimmed(self):
        slots, skipped = heatmap.ingest_rows([{"course": "B" * 500, "time": "08:00", "available": "4"}])
        self.assertEqual((len(slots[0]["name"]), len(slots[0]["course"]), skipped), (200, 200, 0))

    def test_put_prunes_past_dates(self):
        store = heatmap.HeatmapStore(None)
        store.put("20261121", "Executive", [], 0, NOW)
        store.put(DAYS[0], "Executive", [], 0, NOW, keep_from="20261122")
        self.assertEqual(list(store.snapshot()), [(DAYS[0], "Executive")])


class FakeClock:
    """Monotonic and wall clocks that move together when the code sleeps."""

    def __init__(self, start=NOW):
        self.start = start
        self.value = 1000.0

    def monotonic(self):
        return self.value

    def now(self):
        return self.start + timedelta(seconds=self.value - 1000.0)

    def sleep(self, seconds):
        self.value += seconds


GOOD = {"success": True, "times": [{"course": "Alpha", "time": "08:00", "available": "4"}]}


class RefresherTests(unittest.TestCase):
    def setUp(self):
        self.store = heatmap.HeatmapStore(None)
        self.clock = FakeClock()
        self.calls = []
        self.results = {}
        self.fetch_seconds = 0
        self.quiet = Mock(return_value=True)
        self.active = Mock(return_value=False)
        self.ready = Mock(return_value=True)
        self.release = Mock()
        self.alert = Mock()

    def fetch(self, key, course_type):
        self.calls.append((key, course_type))
        self.clock.value += self.fetch_seconds
        result = self.results.get((key, course_type), GOOD)
        if isinstance(result, Exception):
            raise result
        return result

    def refresher(self, **changes):
        options = dict(fetch=self.fetch, account_ready=self.ready, worker_quiet=self.quiet,
                       account_active=self.active, release_session=self.release, alert=self.alert,
                       offsets=(1, 2, 3), ttl_seconds=1800, now=self.clock.now,
                       sleep=self.clock.sleep, monotonic=self.clock.monotonic)
        options.update(changes)
        return heatmap.HeatmapRefresher(self.store, **options)

    def test_full_pass_fetches_each_day_and_type_in_order(self):
        refresher = self.refresher()
        self.assertTrue(refresher.maybe_start(spawn=lambda target: target()))
        self.assertEqual(self.calls, [(d, ct) for d in DAYS for ct in ("Executive", "Championship")])
        self.assertEqual(len(self.store.snapshot()), 6)
        self.release.assert_called_once_with()
        self.assertEqual(refresher.public_status(), {"running": False, "done": 6, "total": 6, "note": None})
        self.assertFalse(refresher.maybe_start(spawn=lambda target: target()))  # everything is fresh

    def test_fresh_entries_are_skipped_and_stale_ones_refetched(self):
        for ct in heatmap.COURSE_TYPES:
            self.store.put(DAYS[0], ct, [], 0, NOW - timedelta(minutes=10))
        self.store.put(DAYS[1], "Executive", [], 0, NOW - timedelta(seconds=1800))
        self.assertTrue(self.refresher().run_pass())
        self.assertEqual(self.calls, [(DAYS[1], "Executive"), (DAYS[1], "Championship"),
                                      (DAYS[2], "Executive"), (DAYS[2], "Championship")])

    def test_denial_stops_the_pass_and_pauses_across_restarts(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "heatmap_cache.json")
        self.store = heatmap.HeatmapStore(path)
        self.results[(DAYS[0], "Executive")] = {"success": False, "error": _TVN_DENIED_ERROR}
        refresher = self.refresher()
        refresher.run_pass()
        self.assertEqual(self.calls, [(DAYS[0], "Executive")])
        self.alert.assert_called_once()
        self.assertEqual(refresher.public_status()["note"], heatmap.PUBLIC_NOTES["denied"])
        self.clock.value += 3600
        self.assertFalse(refresher.maybe_start(spawn=lambda target: target()))
        # A restart forgets the in-memory backoff but reads the saved pause.
        self.store = heatmap.HeatmapStore(path)
        self.store.load(now_utc=self.clock.now())
        restarted = self.refresher()
        self.assertFalse(restarted.maybe_start(spawn=lambda target: target()))
        self.assertTrue(restarted.run_pass())  # a direct pass also respects the pause
        self.assertEqual(len(self.calls), 1)
        self.clock.value += heatmap.HeatmapRefresher.RETRY_AFTER_DENIAL
        self.assertTrue(restarted.maybe_start(spawn=lambda target: None))

    def test_failed_dates_keep_older_data_and_end_the_pass(self):
        old = NOW - timedelta(hours=1)
        self.store.put(DAYS[0], "Executive", [slot("Old", "08:00", 4)], 0, old)
        for day in DAYS[:2]:
            self.results[(day, "Executive")] = {"success": False, "error": "The Villages golf site took too long."}
        refresher = self.refresher()
        refresher.run_pass()
        self.assertEqual(self.calls, [(DAYS[0], "Executive"), (DAYS[1], "Executive")])  # two dates failed
        kept = self.store.snapshot()[(DAYS[0], "Executive")]
        self.assertEqual(kept["slots"], [slot("Old", "08:00", 4)])
        self.assertEqual(kept["fetched_at"], old.isoformat())
        self.assertEqual(refresher.public_status()["note"], heatmap.PUBLIC_NOTES["failed"])
        self.assertFalse(refresher.maybe_start(spawn=lambda target: target()))
        self.clock.value += heatmap.HeatmapRefresher.RETRY_AFTER_FAILURE
        self.assertTrue(refresher.maybe_start(spawn=lambda target: None))

    def test_one_failing_date_does_not_block_the_others(self):
        self.results[(DAYS[0], "Executive")] = {"success": False, "error": "The Villages site said no."}
        refresher = self.refresher()
        refresher.run_pass()
        self.assertEqual(self.calls, [(DAYS[0], "Executive"), (DAYS[1], "Executive"), (DAYS[1], "Championship"),
                                      (DAYS[2], "Executive"), (DAYS[2], "Championship")])
        self.assertEqual(len(self.store.snapshot()), 4)
        # The failed pair backs off on its own: 10 minutes, then 20.
        self.clock.value += 600
        self.assertEqual(refresher.pending(), [(DAYS[0], "Executive"), (DAYS[0], "Championship")])
        refresher.run_pass()
        self.clock.value += 600
        self.assertEqual(refresher.pending(), [(DAYS[0], "Championship")])
        self.clock.value += 600
        self.assertIn((DAYS[0], "Executive"), refresher.pending())

    def test_a_single_failure_still_finishes_the_pass(self):
        self.results[(DAYS[0], "Championship")] = {"success": False, "error": "Could not fetch tee times."}
        refresher = self.refresher()
        refresher.run_pass()
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(len(self.store.snapshot()), 5)
        self.assertEqual(refresher.public_status()["note"], heatmap.PUBLIC_NOTES["failed"])

    def test_unreadable_or_empty_tee_sheets_are_failures(self):
        self.store.put(DAYS[0], "Executive", [slot("Old", "08:00", 4)], 0, NOW - timedelta(hours=1))
        self.results[(DAYS[0], "Executive")] = {"success": True, "times": [
            {"course": "Alpha", "time": "08:00", "available": "Open"}] * 40}
        self.results[(DAYS[1], "Executive")] = {"success": True, "times": []}
        refresher = self.refresher()
        refresher.run_pass()
        self.assertEqual(self.store.snapshot()[(DAYS[0], "Executive")]["slots"], [slot("Old", "08:00", 4)])
        self.assertNotIn((DAYS[1], "Executive"), self.store.snapshot())
        self.assertEqual(refresher.public_status()["note"], heatmap.PUBLIC_NOTES["failed"])

    def test_accept_fetch(self):
        self.assertIsNone(heatmap.accept_fetch(None))
        self.assertIsNone(heatmap.accept_fetch({"success": False, "times": GOOD["times"]}))
        self.assertIsNone(heatmap.accept_fetch({"success": True, "times": "nope"}))
        self.assertIsNone(heatmap.accept_fetch({"success": True, "times": []}))
        self.assertIsNone(heatmap.accept_fetch({"success": True, "times": GOOD["times"] * 5001}))
        good_rows = [{"course": "Alpha", "time": "08:00", "available": "4"}] * 9
        self.assertIsNotNone(heatmap.accept_fetch({"success": True, "times": good_rows + [{"time": "x"}]}))
        self.assertIsNone(heatmap.accept_fetch({"success": True, "times": good_rows[:8] + [{"time": "x"}] * 2}))
        self.assertEqual(heatmap.accept_fetch(GOOD), ([slot("Alpha", "08:00", 4)], 0))

    def test_only_one_pass_runs_at_a_time(self):
        started = []
        refresher = self.refresher()
        self.assertTrue(refresher.maybe_start(spawn=started.append))
        self.assertFalse(refresher.maybe_start(spawn=started.append))
        self.assertFalse(refresher.run_pass())
        self.assertEqual(len(started), 1)
        self.assertEqual(self.calls, [])
        self.assertTrue(refresher.public_status()["running"])

    def test_waits_for_a_quiet_worker(self):
        self.quiet.side_effect = [False, False] + [True] * 10
        self.refresher().run_pass()
        self.assertEqual(self.clock.value, 1010.0)  # two 5-second waits
        self.assertEqual(len(self.calls), 6)

    def test_gives_up_when_golfers_keep_the_worker_busy(self):
        self.quiet.return_value = False
        refresher = self.refresher()
        refresher.run_pass()
        self.assertEqual(self.calls, [])
        self.release.assert_not_called()
        self.assertEqual(refresher.public_status()["note"], heatmap.PUBLIC_NOTES["busy"])

    def test_wait_limit_covers_the_whole_pass(self):
        self.quiet.side_effect = [False] * 80 + [True] + [False] * 1000
        refresher = self.refresher()
        refresher.run_pass()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.clock.value, 1600.0)  # 400 s, a fetch, then 200 s more: 600 s in all
        self.assertEqual(refresher.public_status()["note"], heatmap.PUBLIC_NOTES["busy"])
        self.release.assert_called_once_with()

    def test_no_refresh_during_the_morning_rush(self):
        for minute, expected in ((29, False), (30, True), (89, True), (90, False)):
            moment = datetime(2026, 11, 23, 11, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)  # 6:00 AM ET + minute
            self.assertEqual(heatmap.in_blackout(moment), expected, minute)
        self.clock = FakeClock(datetime(2026, 11, 23, 11, 45, tzinfo=timezone.utc))  # 6:45 AM Eastern
        refresher = self.refresher()
        self.assertFalse(refresher.maybe_start(spawn=lambda target: target()))
        refresher.run_pass()
        self.assertEqual(self.calls, [])

    def test_a_pass_that_reaches_the_rush_stops(self):
        self.clock = FakeClock(datetime(2026, 11, 23, 11, 28, tzinfo=timezone.utc))  # 6:28 AM Eastern
        self.fetch_seconds = 90
        self.refresher().run_pass()
        self.assertEqual(len(self.calls), 2)  # 6:28 and 6:29:30; 6:31 is inside the rush

    def test_a_pass_that_crosses_midnight_stays_in_the_window(self):
        self.clock = FakeClock(datetime(2026, 11, 23, 4, 59, 30, tzinfo=timezone.utc))  # 11:59:30 PM Nov 22
        self.fetch_seconds = 30
        self.refresher().run_pass()
        self.assertEqual(self.calls, [("20261123", "Executive"), ("20261124", "Executive"),
                                      ("20261124", "Championship"), ("20261125", "Executive"),
                                      ("20261125", "Championship")])

    def test_midnight_during_the_wait_skips_the_old_date(self):
        self.clock = FakeClock(datetime(2026, 11, 23, 4, 58, tzinfo=timezone.utc))  # 11:58 PM Nov 22 Eastern
        self.quiet.side_effect = [False] * 36 + [True] * 20  # 180 s of golfers, then quiet
        self.refresher().run_pass()
        self.assertNotIn(("20261123", "Executive"), self.calls)
        self.assertNotIn(("20261123", "Championship"), self.calls)
        self.assertEqual(self.calls[0], ("20261124", "Executive"))

    def test_key_backoff_is_capped_at_two_hours(self):
        refresher = self.refresher()
        key = (DAYS[0], "Executive")
        for _ in range(6):
            refresher._note_key_failure(key)
        self.clock.value += 7199
        self.assertNotIn(key, refresher.pending())
        self.clock.value += 1
        self.assertIn(key, refresher.pending())

    def test_public_note_explains_the_rush_and_a_saved_pause(self):
        self.clock = FakeClock(datetime(2026, 11, 23, 11, 45, tzinfo=timezone.utc))  # 6:45 AM Eastern
        self.assertEqual(self.refresher().public_status()["note"], heatmap.PUBLIC_NOTES["rush"])
        self.clock = FakeClock()
        self.store.set_paused_until(NOW + timedelta(hours=2))
        status = self.refresher().public_status()  # a fresh process, before any pass
        self.assertEqual(status["note"], heatmap.PUBLIC_NOTES["paused"])
        self.assertFalse(status["running"])

    def test_defers_while_the_account_owner_is_active(self):
        self.active.return_value = True
        refresher = self.refresher()
        refresher.run_pass()
        self.assertEqual(self.calls, [])
        self.release.assert_not_called()
        self.assertFalse(refresher.maybe_start(spawn=lambda target: target()))
        self.clock.value += heatmap.HeatmapRefresher.RETRY_AFTER_DEFERRAL
        self.assertTrue(refresher.maybe_start(spawn=lambda target: None))

    def test_owner_returning_mid_pass_stops_it_and_keeps_their_session(self):
        answers = iter([False, False])
        self.active.side_effect = lambda: next(answers, True)  # returns before the second fetch
        self.refresher().run_pass()
        self.assertEqual(self.calls, [(DAYS[0], "Executive")])
        self.release.assert_not_called()

    def test_unconfigured_account_fetches_nothing(self):
        self.ready.return_value = False
        self.refresher().run_pass()
        self.assertEqual(self.calls, [])

    def test_a_raising_fetch_ends_the_pass_cleanly(self):
        self.results[(DAYS[0], "Executive")] = RuntimeError("worker exploded")
        refresher = self.refresher()
        refresher.run_pass()
        status = refresher.public_status()
        self.assertFalse(status["running"])
        self.assertEqual(status["note"], heatmap.PUBLIC_NOTES["error"])
        self.release.assert_called_once_with()
        self.assertFalse(refresher.maybe_start(spawn=lambda target: target()))
        self.clock.value += heatmap.HeatmapRefresher.RETRY_AFTER_FAILURE
        self.assertTrue(refresher.maybe_start(spawn=lambda target: None))


class HeatmapRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.environment = patch.dict(os.environ, {
            "SECRET_KEY": "test-only-session-key", "USER_DB_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "DISABLE_REQUEST_WATCHER": "1", "SESSION_COOKIE_SECURE": "0", "TRUST_PROXY": "0",
        })
        cls.environment.start()
        with patch("dotenv.load_dotenv"):
            cls.api = importlib.import_module("app")
        cls.api.app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)

    @classmethod
    def tearDownClass(cls):
        cls.environment.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.api.user_store._DB_PATH = self.tmp.name + "/users.db"
        self.api.user_store._initialized = False
        self.api.user_store._fernet = Fernet(Fernet.generate_key())
        self.api.user_store.set_user("heatmapowner", {
            "tvn_password": "fixture", "golf_password": "1234",
            "primary": {"id": "654321", "name": "Fixture Owner"}, "buddies": [],
        })
        now = datetime.now(timezone.utc)
        self.days = [heatmap.date_key(d) for d in heatmap.window_dates(now, (1, 2, 3))]
        self.store = heatmap.HeatmapStore(None)
        self.store.put(self.days[0], "Executive", [
            slot("Alpha", "07:10", 4), slot("Bravo", "07:20", 4), slot("Charlie", "08:00", 2),
            *courses_at("08:30", 12, 2),  # 15 courses fit a group of 2, only Alpha and Bravo fit 3
        ], 0, now)
        self.store.put(self.days[0], "Championship", [], 0, now)
        self.refresher = Mock(offsets=(1, 2, 3))
        self.refresher.public_status.return_value = {"running": False, "done": 0, "total": 0, "note": None}
        for name, value in (("_heatmap_store", self.store), ("_heatmap_refresher", self.refresher),
                            ("_HEATMAP_ACCOUNT", "heatmapowner")):
            patcher = patch.object(self.api, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.api._heatmap_configured_memo.update(account=None, until=0.0, value=False)
        self.api.user_store.set_user("viewer", {
            "tvn_password": "viewerpass", "golf_password": "9999", "buddies": [],
        })
        self.client = self.api.app.test_client()
        with self.client.session_transaction() as session:
            session["auth"] = True
            session["username"] = "viewer"

    def assert_heatmap_refused(self, client):
        for page in ("/heatmap", "/heatmap/map"):
            response = client.get(page)
            self.assertEqual((response.status_code, response.headers["Location"]), (302, "/"), page)
            self.assertEqual(response.headers["Cache-Control"], "no-cache")
        cell = f"/api/heatmap/cell?date={self.days[0]}&block=early-morning&party=2"
        for path in ("/api/heatmap", cell):
            response = client.get(path)
            self.assertEqual(response.status_code, 401, path)
            self.assertEqual(response.get_json(), {"success": False, "error": "Not authenticated"})

    def test_signed_out_visitors_see_nothing_and_start_nothing(self):
        with patch.object(self.api, "_HEATMAP_REFRESH_ENABLED", True):
            self.assert_heatmap_refused(self.api.app.test_client())
        self.refresher.maybe_start.assert_not_called()

    def test_a_removed_profile_loses_access(self):
        with self.client.session_transaction() as session:
            session["username"] = "removed"
        self.assert_heatmap_refused(self.client)

    def test_booking_page_link_follows_the_heatmap_setup(self):
        self.assertIs(self.client.get("/api/session").get_json()["heatmap"], True)
        login = self.api.app.test_client().post("/api/login-user", json={
            "username": "viewer", "password": "viewerpass", "golf_pin": "9999"})
        self.assertIs(login.get_json()["heatmap"], True)
        with patch.object(self.api, "_HEATMAP_ACCOUNT", ""):
            self.assertIs(self.client.get("/api/session").get_json()["heatmap"], False)

    def test_demo_page_edits_still_match(self):
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            demo = importlib.import_module("heatmap_demo_server")
        client = demo.app.test_client()
        self.assertTrue(client.get("/api/courses").get_json()["success"])
        for page in ("/heatmap", "/heatmap/map"):
            response = client.get(page)
            self.assertEqual(response.status_code, 200, page)
            self.assertNotIn('href="/"', response.get_data(as_text=True))

    def test_configured_lookup_is_remembered_briefly(self):
        with patch.object(self.api, "_heatmap_account", wraps=self.api._heatmap_account) as lookup:
            for _ in range(3):
                self.client.get("/api/heatmap")
        self.assertEqual(lookup.call_count, 1)

    def test_page_loads_for_golfers_and_revalidates(self):
        response = self.client.get("/heatmap")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        page = response.get_data(as_text=True)
        self.assertIn('/static/js/heatmap.js', page)
        self.assertIn('/static/css/heatmap.css', page)
        response.close()
        for asset in ("/static/js/heatmap.js", "/static/css/heatmap.css"):
            asset_response = self.client.get(asset)
            self.assertEqual(asset_response.status_code, 200, asset)
            asset_response.close()

    def test_color_key_matches_the_green_threshold(self):
        green, top_yellow = heatmap.GREEN_MIN_COURSES, heatmap.GREEN_MIN_COURSES - 1
        response = self.client.get("/heatmap")
        page = response.get_data(as_text=True)
        response.close()
        self.assertIn(f"Green: {green} or more courses have room", page)
        self.assertIn(f"Yellow: 1 to {top_yellow} courses have room", page)
        script_response = self.client.get("/static/js/heatmap.js")
        script = script_response.get_data(as_text=True)
        script_response.close()
        self.assertIn(f"Nothing has {green} or more courses with room", script)
        self.assertIn(f"Yellow boxes still have 1 to {top_yellow} courses with room", script)

    def test_summary_never_names_the_account(self):
        response = self.client.get("/api/heatmap")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        data = response.get_json()
        self.assertTrue(data["success"])
        self.assertTrue(data["configured"])
        self.assertEqual([d["date"] for d in data["days"]], self.days)
        self.assertEqual(data["days"][0]["cells"]["early-morning"]["2"]["courses"], 15)
        self.assertEqual(data["days"][0]["cells"]["early-morning"]["2"]["status"], "green")
        self.assertEqual(data["days"][0]["cells"]["early-morning"]["3"]["status"], "yellow")
        self.assertEqual(data["green_min_courses"], 15)
        self.assertEqual(data["next_green"]["2"]["block"], "early-morning")
        text = response.get_data(as_text=True)
        for secret in ("heatmapowner", "654321", "fixture", "1234\""):
            self.assertNotIn(secret, text)

    def test_previews_never_start_a_refresh(self):
        self.assertTrue(self.client.get("/api/heatmap").get_json()["configured"])
        self.refresher.maybe_start.assert_not_called()

    def test_enabled_refresh_starts_from_a_page_load(self):
        with patch.object(self.api, "_HEATMAP_REFRESH_ENABLED", True):
            self.client.get("/api/heatmap")
        self.refresher.maybe_start.assert_called_once_with()

    def test_unregistered_account_is_not_configured(self):
        with patch.object(self.api, "_HEATMAP_ACCOUNT", "nobody"), \
                patch.object(self.api, "_HEATMAP_REFRESH_ENABLED", True):
            data = self.client.get("/api/heatmap").get_json()
        self.assertFalse(data["configured"])
        self.refresher.maybe_start.assert_not_called()
        with patch.object(self.api, "_HEATMAP_ACCOUNT", ""):
            self.assertFalse(self.client.get("/api/heatmap").get_json()["configured"])

    def test_cell_detail_validates_input(self):
        for query in ({"date": "2026-11-23", "block": "early-morning", "party": "2"},
                      {"date": self.days[0], "block": "noon", "party": "2"},
                      {"date": self.days[0], "block": "early-morning", "party": "5"},
                      {"date": self.days[0], "block": "early-morning"}):
            self.assertEqual(self.client.get("/api/heatmap/cell", query_string=query).status_code, 400, query)
        outside = self.client.get("/api/heatmap/cell", query_string={
            "date": "20200101", "block": "early-morning", "party": "2"})
        self.assertEqual(outside.status_code, 404)

    def test_cell_detail_lists_ranked_courses(self):
        response = self.client.get("/api/heatmap/cell", query_string={
            "date": self.days[0], "block": "early-morning", "party": "3"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual([c["name"] for c in data["courses"]], ["Alpha", "Bravo"])
        self.assertEqual(data["party"], 3)
        self.assertNotIn("heatmapowner", response.get_data(as_text=True))

    def test_fetch_runs_one_golfer_read_only_search(self):
        worker = Mock()
        worker.call.return_value = {"success": True, "times": []}
        with patch.object(self.api, "get_worker", return_value=worker):
            self.api._heatmap_fetch(self.days[0], "Championship")
        method = worker.call.call_args.args[0]
        kwargs = worker.call.call_args.kwargs
        self.assertEqual(method, "get_available_times")
        self.assertEqual(kwargs["golfer_ids"], ["654321"])
        self.assertEqual((kwargs["num_golfers"], kwargs["has_guests"], kwargs["guest_count"]), (1, False, 0))
        self.assertEqual((kwargs["region_filter"], kwargs["time_filter"]), ("all", "all"))
        self.assertEqual(kwargs["date_str"], self.days[0])

    def test_fetch_warns_about_a_course_the_catalog_does_not_know(self):
        worker = Mock()
        worker.call.return_value = {"success": True, "times": [{"course": "Brand New", "course_type": None}]}
        with patch.object(self.api, "get_worker", return_value=worker), \
                self.assertLogs(self.api.app.logger, "WARNING") as logs:
            self.api._heatmap_fetch(self.days[0], "Executive")
        self.assertIn("Brand New", logs.output[0])

    def test_worker_quiet_waits_for_golfers(self):
        with patch.dict(self.api._worker_activity, {"someone": time.time()}, clear=True):
            self.assertFalse(self.api._heatmap_worker_quiet())
        with patch.dict(self.api._worker_activity, {"someone": time.time() - 301}, clear=True), \
                patch.object(self.api, "_worker", None):
            self.assertTrue(self.api._heatmap_worker_quiet())

    def test_busy_worker_is_never_quiet(self):
        busy = Mock()
        busy.is_idle.return_value = False
        with patch.dict(self.api._worker_activity, {}, clear=True), patch.object(self.api, "_worker", busy):
            self.assertFalse(self.api._heatmap_worker_quiet())

    def test_owner_activity_defers_refresh(self):
        with patch.dict(self.api._worker_activity, {"heatmapowner": time.time()}, clear=True):
            self.assertTrue(self.api._heatmap_owner_active())
        with patch.dict(self.api._worker_activity, {}, clear=True):
            self.assertFalse(self.api._heatmap_owner_active())

    def test_worker_is_idle_only_with_no_running_or_queued_job(self):
        worker = object.__new__(self.api.GolfWorker)
        worker._current_lock = threading.Lock()
        worker._current = {"started": 0.0, "method": None}
        worker._job_q = queue.Queue()
        self.assertTrue(worker.is_idle())
        worker._job_q.put(("get_available_times", {}, {}))
        self.assertFalse(worker.is_idle())
        worker._job_q.get()
        worker._current = {"started": 1.0, "method": "book_tee_time"}
        self.assertFalse(worker.is_idle())


if __name__ == "__main__":
    unittest.main()
