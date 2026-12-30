"""Open-tee-time heat map: cache, summaries, and background refresh.

The heat map shows where open tee times are over the next few days, across
every Executive and Championship course, to signed-in golfers at /heatmap. One
registered account (HEATMAP_ACCOUNT) runs the same read-only search a golfer
runs, once per day and course type, on the shared golf worker. Results are
cached with their fetch time; page opens read the cache and never wait for the
Villages site. Nothing here books, cancels, or submits a request.

Colors count courses, not percent booked, because the site lists only open
times. Each open time carries its spots left (1 to 4). A slot fits a group when
its spots left are at least the group size. An Executive and a Championship
course with the same name are different courses and count separately.
"""

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from course_metadata import lookup_course_metadata
from golf_service import _GOLF_PIN_DENIED_ERROR, _TVN_DENIED_ERROR, _parse_time, _to_real_hour

logger = logging.getLogger(__name__)

EASTERN = ZoneInfo("America/New_York")
COURSE_TYPES = ("Executive", "Championship")
PARTY_SIZES = (1, 2, 3, 4)
DEFAULT_PARTY = 2

# (key, name, start hour, end hour, hours label, short label). Hours are real
# 24-hour clock hours; a block holds tee times from start:00 to end-1:59.
BLOCKS = (
    ("early-morning", "Early morning", 7, 9, "7 to 9 AM", "7-9 AM"),
    ("mid-morning", "Mid morning", 9, 11, "9 to 11 AM", "9-11 AM"),
    ("late-morning", "Late morning", 11, 13, "11 AM to 1 PM", "11 AM-1 PM"),
    ("early-afternoon", "Early afternoon", 13, 15, "1 to 3 PM", "1-3 PM"),
    ("late-afternoon", "Late afternoon", 15, 17, "3 to 5 PM", "3-5 PM"),
)
BLOCK_KEYS = frozenset(block[0] for block in BLOCKS)

# Green means plenty of choice: this many distinct courses or more have a slot
# that fits the group. 1 to 14 courses is yellow. None is red. Raised from 3 on
# Nov 23, 2026: at 3, every cell on live Nov 23 to 25 data was green.
GREEN_MIN_COURSES = 15

# Nov 22, 2026 probe: the site's play-date list held the next three days only
# (tomorrow through three days out). Same-day and a fourth day both failed.
DEFAULT_DAY_OFFSETS = (1, 2, 3)
MAX_DAYS = 3

# Data older than this is not shown at all; its cells read as not loaded.
MAX_DISPLAY_AGE_SECONDS = 6 * 3600
# A fetch time this far ahead of the clock is treated as invalid, not fresh.
FUTURE_TOLERANCE_SECONDS = 60

# The 7 AM rush: golfers book the moment times open, so no refresh pass starts
# and no fetch begins between these Eastern clock times, however stale the cache.
BLACKOUT_START = (6, 30)
BLACKOUT_END = (7, 30)

# The real tee sheet lists roughly 700 to 1,200 times per day and course type.
# A larger list, or a longer course label, is not a tee sheet.
MAX_SLOTS_PER_FETCH = 5000
MAX_NAME_LENGTH = 200

# A refused sign-in pauses refreshes this long, saved so restarts honor it.
DENIAL_PAUSE_SECONDS = 6 * 3600
# More unreadable rows than this share means the tee sheet changed shape.
MAX_SKIPPED_SHARE = 0.10

DEFAULT_TTL_SECONDS = 1800
MIN_TTL_SECONDS = 300
CACHE_FORMAT = 1

_SPOTS_RE = re.compile(r"\d+")
_CLOCK_RE = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
_DATE_KEY_RE = re.compile(r"\d{8}")


# ── Parsing ───────────────────────────────────────────────────────────────────
def parse_spots(value):
    """Spots left from the site's availability cell, or None unless it is 1 to 4."""
    match = _SPOTS_RE.search(str(value if value is not None else ""))
    if not match:
        return None
    spots = int(match.group(0))
    return spots if 1 <= spots <= 4 else None


def real_clock(site_time):
    """Site time (hours 1-6 are PM, 7-12 are AM) as a real 24-hour "HH:MM", or None."""
    hour, minute = _parse_time(str(site_time or ""))
    if not (1 <= hour <= 12 and 0 <= minute <= 59):
        return None
    return f"{_to_real_hour(hour):02d}:{minute:02d}"


def display_clock(clock):
    """Real "HH:MM" as "8:05 AM" or "1:15 PM"."""
    hour, minute = int(clock[:2]), int(clock[3:])
    suffix = "AM" if hour < 12 else "PM"
    shown = hour % 12 or 12
    return f"{shown}:{minute:02d} {suffix}"


def block_for(clock):
    """The block key for a real "HH:MM", or None outside 7 AM to 5 PM."""
    hour = int(clock[:2])
    for key, _name, start, end, _hours, _short in BLOCKS:
        if start <= hour < end:
            return key
    return None


def ingest_rows(rows):
    """Turn get_available_times rows into stored slots. Rows with an unreadable
    time, spots outside 1 to 4, or no course name are skipped and counted,
    never guessed. Returns (slots, skipped)."""
    slots, skipped = [], 0
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            skipped += 1
            continue
        clock = real_clock(row.get("time"))
        spots = parse_spots(row.get("available"))
        label = str(row.get("course") or "").strip()[:MAX_NAME_LENGTH]
        name = str(row.get("course_name") or label).strip()[:MAX_NAME_LENGTH]
        if clock is None or spots is None or not name:
            skipped += 1
            continue
        slots.append({"course": label or name, "name": name, "time": clock, "spots": spots})
    return slots, skipped


def misfiled_courses(rows, course_type):
    """Sorted tee sheet labels whose catalog match cannot be on this sheet: no
    match, or a Championship course on the Executive sheet or the reverse. The
    Executive sheet includes the Pitch & Putt courses. A label here means a new
    course is missing from data/course_locations.json, or an alias claims it."""
    championship = course_type == "Championship"
    return sorted({
        str(row.get("course") or "")[:MAX_NAME_LENGTH]
        for row in rows if isinstance(row, dict)
        if not row.get("course_type") or (row["course_type"] == "Championship") != championship
    } - {""}) if isinstance(rows, list) else []


def accept_fetch(result):
    """(slots, skipped) for a usable get_available_times result, else None.

    The tee sheet always lists hundreds of times, so a successful result with
    no rows, or with more than 10% of rows unreadable, is a failed read (a site
    or scraper change), never proof that nothing is open. Failing closed keeps
    the older data instead of painting the day red or yellow."""
    if not isinstance(result, dict) or not result.get("success"):
        return None
    times = result.get("times")
    if not isinstance(times, list) or not times or len(times) > MAX_SLOTS_PER_FETCH:
        return None
    slots, skipped = ingest_rows(times)
    if not slots or skipped > len(times) * MAX_SKIPPED_SHARE:
        return None
    return slots, skipped


def parse_day_offsets(raw):
    """Day offsets from HEATMAP_DAY_OFFSETS ("1,2,3"). Up to three distinct
    whole numbers from 0 to 6; anything else falls back to the default."""
    text = str(raw or "").strip()
    if not text:
        return DEFAULT_DAY_OFFSETS
    try:
        values = tuple(int(part) for part in text.split(","))
    except ValueError:
        values = ()
    if (not values or len(values) > MAX_DAYS or len(set(values)) != len(values)
            or any(not 0 <= value <= 6 for value in values)):
        logger.warning("heatmap.bad_day_offsets value=%r using=%s", text, DEFAULT_DAY_OFFSETS)
        return DEFAULT_DAY_OFFSETS
    return tuple(sorted(values))


def parse_ttl(raw):
    try:
        value = int(str(raw or "").strip() or DEFAULT_TTL_SECONDS)
    except ValueError:
        value = DEFAULT_TTL_SECONDS
    return max(MIN_TTL_SECONDS, value)


def window_dates(now_utc, offsets):
    """The play dates shown, as date objects in Eastern time."""
    today = now_utc.astimezone(EASTERN).date()
    return [today + timedelta(days=offset) for offset in offsets]


def date_key(day):
    return day.strftime("%Y%m%d")


def in_blackout(now_utc):
    """True during the morning booking rush (Eastern time)."""
    local = now_utc.astimezone(EASTERN)
    minutes = local.hour * 60 + local.minute
    return BLACKOUT_START[0] * 60 + BLACKOUT_START[1] <= minutes < BLACKOUT_END[0] * 60 + BLACKOUT_END[1]


def is_denial(error):
    """True when the site refused the account's username, password, or PIN."""
    return str(error or "") in (_TVN_DENIED_ERROR, _GOLF_PIN_DENIED_ERROR)


def _parse_utc(value):
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def entry_age(entry, now_utc):
    """Seconds since an entry was fetched, or None when the fetch time is
    missing, unreadable, or ahead of the clock (an invalid entry is never fresh)."""
    fetched = _parse_utc(entry.get("fetched_at")) if entry else None
    if fetched is None:
        return None
    age = (now_utc - fetched).total_seconds()
    if age < -FUTURE_TOLERANCE_SECONDS:
        return None
    return max(age, 0.0)


def _valid_slot(slot):
    return (
        isinstance(slot, dict)
        and isinstance(slot.get("name"), str) and 0 < len(slot["name"].strip()) <= MAX_NAME_LENGTH
        and isinstance(slot.get("course"), str) and len(slot["course"]) <= MAX_NAME_LENGTH
        and isinstance(slot.get("time"), str) and _CLOCK_RE.fullmatch(slot["time"]) is not None
        and isinstance(slot.get("spots"), int) and not isinstance(slot.get("spots"), bool)
        and 1 <= slot["spots"] <= 4
    )


# ── Cache ─────────────────────────────────────────────────────────────────────
class HeatmapStore:
    """Fetched open times keyed by (date key, course type), with fetch times,
    plus the credential-denial pause so a restart cannot retry a refused login.

    Entries are replaced whole, never edited in place, so a reader holding a
    snapshot never sees a half-written entry. The file holds tee-time
    availability only: no account, golfer ID, or credentials."""

    def __init__(self, path=None):
        self._path = path
        self._lock = threading.Lock()
        self._fetches = {}
        self._paused_until = None

    def load(self, now_utc=None):
        """Read the cache file. A missing or invalid file leaves the cache empty."""
        if not self._path or not os.path.exists(self._path):
            return
        now_utc = now_utc or datetime.now(timezone.utc)
        try:
            with open(self._path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError) as exc:
            logger.warning("heatmap.cache_unreadable error=%s", exc.__class__.__name__)
            return
        if not isinstance(payload, dict) or payload.get("format") != CACHE_FORMAT:
            logger.warning("heatmap.cache_ignored reason=format")
            return
        loaded = {}
        for entry in payload.get("fetches") or []:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("date") or "")
            course_type = entry.get("course_type")
            fetched_at = _parse_utc(entry.get("fetched_at"))
            slots = entry.get("slots")
            if (not _DATE_KEY_RE.fullmatch(key) or course_type not in COURSE_TYPES
                    or fetched_at is None or not isinstance(slots, list)
                    or len(slots) > MAX_SLOTS_PER_FETCH
                    or (fetched_at - now_utc).total_seconds() > FUTURE_TOLERANCE_SECONDS):
                continue
            try:
                datetime.strptime(key, "%Y%m%d")
            except ValueError:
                continue
            clean = [dict(s) for s in slots if _valid_slot(s)]
            skipped = entry.get("skipped") if isinstance(entry.get("skipped"), int) else 0
            loaded[(key, course_type)] = {
                "date": key, "course_type": course_type, "fetched_at": fetched_at.isoformat(),
                "skipped": max(skipped, 0) + (len(slots) - len(clean)), "slots": clean,
            }
        paused = _parse_utc(payload.get("paused_until"))
        if paused is not None and (paused - now_utc).total_seconds() > DENIAL_PAUSE_SECONDS + 300:
            logger.warning("heatmap.pause_ignored reason=too_far_ahead")
            paused = None
        with self._lock:
            self._fetches = loaded
            self._paused_until = paused
        logger.info("heatmap.cache_loaded entries=%d paused=%s", len(loaded), paused is not None)

    def snapshot(self):
        """A shallow copy of the entries; entries themselves are never mutated."""
        with self._lock:
            return dict(self._fetches)

    def paused_until(self):
        with self._lock:
            return self._paused_until

    def set_paused_until(self, until_utc):
        with self._lock:
            self._paused_until = until_utc
            self._persist_locked()

    def put(self, key, course_type, slots, skipped, fetched_at, keep_from=None):
        """Replace one entry, drop entries for dates before keep_from, and persist."""
        entry = {
            "date": key, "course_type": course_type,
            "fetched_at": fetched_at.astimezone(timezone.utc).isoformat(),
            "skipped": int(skipped), "slots": list(slots),
        }
        with self._lock:
            fetches = dict(self._fetches)
            fetches[(key, course_type)] = entry
            if keep_from:
                fetches = {k: v for k, v in fetches.items() if k[0] >= keep_from}
            self._fetches = fetches
            self._persist_locked()

    def _persist_locked(self):
        if not self._path:
            return
        payload = {"format": CACHE_FORMAT, "fetches": [self._fetches[k] for k in sorted(self._fetches)]}
        if self._paused_until is not None:
            payload["paused_until"] = self._paused_until.isoformat()
        temporary = f"{self._path}.tmp"
        try:
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, separators=(",", ":"))
            os.replace(temporary, self._path)
        except OSError as exc:
            logger.warning("heatmap.cache_write_failed error=%s", exc.__class__.__name__)


def _shown_entries(fetches, key, now_utc):
    """Entries for one date that are recent enough to show, by course type."""
    shown = {}
    for course_type in COURSE_TYPES:
        entry = fetches.get((key, course_type))
        age = entry_age(entry, now_utc) if entry else None
        if age is not None and age <= MAX_DISPLAY_AGE_SECONDS:
            shown[course_type] = entry
    return shown


def _complete(shown):
    """Every course type loaded with no unreadable rows: only then can a cell be red."""
    return len(shown) == len(COURSE_TYPES) and all(e.get("skipped", 0) == 0 for e in shown.values())


def _fitting_slots(entries, day, block_key, party, now_et):
    """Yield (course_type, slot) pairs that fit the party in this block."""
    today = now_et.date()
    now_clock = now_et.strftime("%H:%M")
    for entry in entries:
        for slot in entry["slots"]:
            if slot["spots"] < party:
                continue
            if day == today and slot["time"] <= now_clock:
                continue
            if block_key is not None and block_for(slot["time"]) != block_key:
                continue
            yield entry["course_type"], slot


def classify(courses, complete, has_data):
    """green, yellow, red, or unknown. Red needs every course type fully loaded."""
    if not has_data:
        return "unknown"
    if courses >= GREEN_MIN_COURSES:
        return "green"
    if courses >= 1:
        return "yellow"
    return "red" if complete else "unknown"


def _clock_label(fetched_iso):
    fetched = _parse_utc(fetched_iso)
    if fetched is None:
        return None
    local = fetched.astimezone(EASTERN)
    return display_clock(local.strftime("%H:%M"))


def build_summary(fetches, dates, now_utc):
    """Grid summary for every party size: per day, per block, the status, the
    number of courses with a fitting slot, and the number of fitting times."""
    now_et = now_utc.astimezone(EASTERN)
    today = now_et.date()
    days = []
    oldest = None
    for day in dates:
        key = date_key(day)
        shown = _shown_entries(fetches, key, now_utc)
        complete = _complete(shown)
        has_data = bool(shown)

        courses = {b: {p: set() for p in PARTY_SIZES} for b in BLOCK_KEYS}
        times = {b: {p: 0 for p in PARTY_SIZES} for b in BLOCK_KEYS}
        for course_type, slot in _fitting_slots(shown.values(), day, None, 1, now_et):
            block_key = block_for(slot["time"])
            if block_key is None:
                continue
            for party in PARTY_SIZES:
                if slot["spots"] >= party:
                    courses[block_key][party].add((course_type, slot["name"]))
                    times[block_key][party] += 1

        cells = {}
        for block_key, _name, _start, end, _hours, _short in BLOCKS:
            ended = day == today and now_et.hour >= end
            per_party = {}
            for party in PARTY_SIZES:
                count = len(courses[block_key][party])
                status = "past" if ended else classify(count, complete, has_data)
                per_party[str(party)] = {"status": status, "courses": count, "times": times[block_key][party]}
            cells[block_key] = per_party

        as_of = min((e["fetched_at"] for e in shown.values()), default=None)
        if as_of and (oldest is None or as_of < oldest):
            oldest = as_of
        relative = {0: "Today", 1: "Tomorrow"}.get((day - today).days)
        days.append({
            "date": key,
            "iso": day.isoformat(),
            "label": f"{day.strftime('%a')}, {day.strftime('%b')} {day.day}",
            "weekday": day.strftime("%a"),
            "month_day": f"{day.strftime('%b')} {day.day}",
            "relative": relative,
            "complete": complete,
            "has_data": has_data,
            "missing": [ct for ct in COURSE_TYPES if ct not in shown],
            "as_of": as_of,
            "as_of_label": _clock_label(as_of) if as_of else None,
            "cells": cells,
        })

    next_green = {}
    for party in PARTY_SIZES:
        found = None
        for day in days:
            for block_key, name, _start, _end, hours, _short in BLOCKS:
                cell = day["cells"][block_key][str(party)]
                if cell["status"] == "green":
                    found = {"date": day["date"], "label": day["label"], "relative": day["relative"],
                             "block": block_key, "block_label": name, "hours": hours,
                             "courses": cell["courses"], "times": cell["times"]}
                    break
            if found:
                break
        next_green[str(party)] = found

    age_minutes = None
    if oldest:
        age_minutes = max(0, int((now_utc - _parse_utc(oldest)).total_seconds() // 60))
    return {
        "party_sizes": list(PARTY_SIZES),
        "default_party": DEFAULT_PARTY,
        "green_min_courses": GREEN_MIN_COURSES,
        "blocks": [{"key": b[0], "label": b[1], "hours": b[4], "short": b[5]} for b in BLOCKS],
        "days": days,
        "next_green": next_green,
        "updated_at": oldest,
        "updated_label": _clock_label(oldest) if oldest else None,
        "age_minutes": age_minutes,
    }


def cell_detail(fetches, day, block_key, party, now_utc):
    """Courses with a slot that fits the party in one block, greenest first:
    most fitting times, then most spots, then name. Each lists its times."""
    now_et = now_utc.astimezone(EASTERN)
    shown = _shown_entries(fetches, date_key(day), now_utc)
    groups = {}
    for course_type, slot in _fitting_slots(shown.values(), day, block_key, party, now_et):
        group = groups.setdefault((course_type, slot["name"]), {
            "name": slot["name"], "course_type": course_type, "times": [], "max_spots": 0,
        })
        group["times"].append({
            "time": slot["time"],
            "display_time": display_clock(slot["time"]),
            "spots": slot["spots"],
            "detail": slot["course"] if slot["course"] != slot["name"] else "",
        })
        group["max_spots"] = max(group["max_spots"], slot["spots"])
    courses = []
    for group in groups.values():
        group["times"].sort(key=lambda t: (t["time"], t["detail"]))
        _canonical, metadata = lookup_course_metadata(group["name"])
        group["band"] = metadata.get("band")
        courses.append(group)
    courses.sort(key=lambda g: (-len(g["times"]), -g["max_spots"], g["name"].lower()))
    as_of = min((e["fetched_at"] for e in shown.values()), default=None)
    return {
        "courses": courses,
        "complete": _complete(shown),
        "has_data": bool(shown),
        "missing": [ct for ct in COURSE_TYPES if ct not in shown],
        "as_of": as_of,
        "as_of_label": _clock_label(as_of) if as_of else None,
    }


# ── Refresh ───────────────────────────────────────────────────────────────────
# Golfer-facing wording for the last refresh outcome. Never upstream error text.
PUBLIC_NOTES = {
    "busy": "Golfers are using the booking system, so the refresh is waiting for a quiet moment.",
    "failed": "Some open times could not be refreshed. Showing the most recent times that loaded.",
    "denied": "Open-time updates are paused right now.",
    "paused": "Open-time updates are paused right now.",
    "rush": "Open times refresh again after 7:30 AM, once the morning booking rush is over.",
    "error": "Some open times could not be refreshed. Showing the most recent times that loaded.",
}


class HeatmapRefresher:
    """Runs at most one refresh pass at a time, in the background.

    A pass fetches each (date, course type) in the window that is missing or
    older than the TTL, one at a time, on the shared golf worker. A fetch starts
    only when the worker is idle, no golfer has used a worker route recently,
    and it is not the 6:30 to 7:30 AM Eastern booking rush. A golfer who arrives
    during a fetch still waits for that one fetch (typically 20 to 40 seconds).
    The hooks keep this class free of Flask and Playwright:

    - fetch(date_key, course_type) -> get_available_times result dict
    - account_ready() -> True when the heat map account can be used
    - worker_quiet() -> True when the worker is idle and golfers are not active
    - account_active() -> True when the account's owner is using the site
    - release_session() -> close the account's pooled browser session
    - alert(subject, body) -> optional operator alert on a credential denial
    """

    RETRY_AFTER_DEFERRAL = 120
    RETRY_AFTER_FAILURE = 600
    RETRY_AFTER_DENIAL = DENIAL_PAUSE_SECONDS
    MAX_KEY_BACKOFF = 7200
    QUIET_WAIT_LIMIT = 600
    QUIET_POLL_SECONDS = 5
    MAX_FAILED_DATES = 2

    def __init__(self, store, *, fetch, account_ready, worker_quiet, account_active, release_session,
                 offsets=DEFAULT_DAY_OFFSETS, ttl_seconds=DEFAULT_TTL_SECONDS, alert=None,
                 now=None, sleep=time.sleep, monotonic=time.monotonic):
        self._store = store
        self._fetch = fetch
        self._account_ready = account_ready
        self._worker_quiet = worker_quiet
        self._account_active = account_active
        self._release_session = release_session
        self._alert = alert
        self.offsets = tuple(offsets)
        self.ttl_seconds = int(ttl_seconds)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._running = False
        self._next_allowed = 0.0
        self._last_outcome = None
        self._progress = (0, 0)
        self._key_failures = {}  # (date key, course type) -> (failures in a row, monotonic retry time)
        self._failures_lock = threading.Lock()

    def pending(self, now_utc=None):
        """(date key, course type) pairs in the window that are missing or stale
        and not waiting out their own failure backoff."""
        now_utc = now_utc or self._now()
        fetches = self._store.snapshot()
        clock = self._monotonic()
        keys = [(date_key(day), ct) for day in window_dates(now_utc, self.offsets) for ct in COURSE_TYPES]
        with self._failures_lock:
            for stale_key in set(self._key_failures) - set(keys):
                self._key_failures.pop(stale_key, None)
            retry = {key: value[1] for key, value in self._key_failures.items()}
        todo = []
        for key in keys:
            retry_at = retry.get(key, 0.0)
            if clock < retry_at:
                continue
            age = entry_age(fetches.get(key), now_utc)
            if age is None or age >= self.ttl_seconds:
                todo.append(key)
        return todo

    def _paused(self, now_utc):
        paused = self._store.paused_until()
        return paused is not None and paused > now_utc

    def maybe_start(self, spawn=None):
        """Start a background pass when one is due. Returns True if started."""
        with self._lock:
            now_utc = self._now()
            if (self._running or self._monotonic() < self._next_allowed or in_blackout(now_utc)
                    or self._paused(now_utc) or not self.pending(now_utc)):
                return False
            self._running = True
            self._progress = (0, 0)
        try:
            (spawn or _spawn_thread)(self._pass)
        except Exception:
            logger.exception("heatmap.refresh_spawn_failed")
            with self._lock:
                self._running = False
                self._next_allowed = self._monotonic() + self.RETRY_AFTER_FAILURE
            return False
        return True

    def run_pass(self):
        """Run one pass on this thread (tests and tools). False if one is running."""
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._progress = (0, 0)
        self._pass()
        return True

    def public_status(self):
        """Progress plus a public note. A saved pause or the morning rush is
        reported even before this process has run a pass."""
        now_utc = self._now()
        paused = self._paused(now_utc)
        rush = in_blackout(now_utc)
        with self._lock:
            done, total = self._progress
            running = self._running
            last = self._last_outcome
        if paused:
            note = PUBLIC_NOTES["paused"]
        elif rush and not running:
            note = PUBLIC_NOTES["rush"]
        else:
            note = PUBLIC_NOTES.get(last)
        return {"running": running, "done": done, "total": total, "note": note}

    def _window_keys(self, now_utc):
        return {date_key(d) for d in window_dates(now_utc, self.offsets)}

    def _wait_for_quiet(self, deadline):
        while not self._worker_quiet():
            if self._monotonic() >= deadline:
                return False
            self._sleep(self.QUIET_POLL_SECONDS)
        return True

    def _note_key_failure(self, key):
        with self._failures_lock:
            count = self._key_failures.get(key, (0, 0.0))[0] + 1
            delay = min(self.RETRY_AFTER_FAILURE * 2 ** (count - 1), self.MAX_KEY_BACKOFF)
            self._key_failures[key] = (count, self._monotonic() + delay)

    def _clear_key_failure(self, key):
        with self._failures_lock:
            self._key_failures.pop(key, None)

    def _pass(self):
        """One refresh pass. The caller has already marked it running."""
        outcome, used_worker = "ok", False
        started = self._monotonic()
        try:
            if not self._account_ready():
                outcome = "not_configured"
                return
            if self._paused(self._now()):
                outcome = "paused"
                return
            if self._account_active():
                outcome = "deferred"
                return
            todo = self.pending()
            with self._lock:
                self._progress = (0, len(todo))
            logger.info("heatmap.refresh_start pending=%d", len(todo))
            # One deadline for the whole pass, counted from its start (fetch time
            # included): a pass that cannot find quiet ends, and the next one
            # starts after RETRY_AFTER_DEFERRAL.
            deadline = self._monotonic() + self.QUIET_WAIT_LIMIT
            failed_dates = set()
            for index, (key, course_type) in enumerate(todo):
                with self._lock:
                    self._progress = (index, len(todo))
                now_utc = self._now()
                # The window can roll past midnight during a pass; never fetch outside it.
                if key not in self._window_keys(now_utc) or key in failed_dates:
                    continue
                if in_blackout(now_utc) or not self._wait_for_quiet(deadline) or in_blackout(self._now()):
                    outcome = "busy"
                    break
                if key not in self._window_keys(self._now()):  # midnight passed while waiting
                    continue
                if self._account_active():
                    outcome = "deferred"
                    break
                used_worker = True
                fetch_started = self._monotonic()
                result = self._fetch(key, course_type)
                elapsed_ms = int((self._monotonic() - fetch_started) * 1000)
                accepted = accept_fetch(result)
                rows = result.get("times") if isinstance(result, dict) else None
                row_count = len(rows) if isinstance(rows, list) else 0
                if accepted:
                    slots, skipped = accepted
                    now_utc = self._now()
                    self._store.put(key, course_type, slots, skipped, now_utc,
                                    keep_from=date_key(now_utc.astimezone(EASTERN).date()))
                    self._clear_key_failure((key, course_type))
                    logger.info(
                        "heatmap.fetch date=%s course_type=%s success=True rows=%d slots=%d skipped=%d duration_ms=%d",
                        key, course_type, row_count, len(slots), skipped, elapsed_ms,
                    )
                    continue
                error = result.get("error") if isinstance(result, dict) else None
                denied = is_denial(error)
                logger.warning(
                    "heatmap.fetch date=%s course_type=%s success=False rows=%d denied=%s duration_ms=%d",
                    key, course_type, row_count, denied, elapsed_ms,
                )
                self._note_key_failure((key, course_type))
                failed_dates.add(key)
                if denied:
                    outcome = "denied"
                    break
                outcome = "failed"
                if len(failed_dates) >= self.MAX_FAILED_DATES:
                    break
            else:
                with self._lock:
                    self._progress = (len(todo), len(todo))
        except Exception:
            logger.exception("heatmap.refresh_error")
            outcome = "error"
        finally:
            self._finish(outcome, used_worker, started)

    def _finish(self, outcome, used_worker, started):
        if used_worker:
            try:
                if not self._account_active():
                    self._release_session()
            except Exception:
                logger.exception("heatmap.release_session_failed")
        if outcome == "denied":
            until = self._now() + timedelta(seconds=self.RETRY_AFTER_DENIAL)
            try:
                self._store.set_paused_until(until)
            except Exception:
                logger.exception("heatmap.pause_save_failed")
            logger.error("heatmap.paused reason=credentials_refused until=%s", until.isoformat())
            if self._alert:
                try:
                    self._alert(
                        "Heat map paused: Villages sign-in refused",
                        "The heat map account's TVN username, password, or golf PIN was refused. "
                        "Open-time refreshes are paused for 6 hours, across restarts. Register the "
                        "account again with its current password and PIN; refreshes resume when the "
                        "pause ends.",
                    )
                except Exception:
                    logger.exception("heatmap.alert_failed")
        delay = {
            "ok": 0, "deferred": self.RETRY_AFTER_DEFERRAL, "busy": self.RETRY_AFTER_DEFERRAL,
            "denied": self.RETRY_AFTER_DENIAL,
        }.get(outcome, self.RETRY_AFTER_FAILURE)
        with self._lock:
            self._running = False
            self._last_outcome = outcome
            self._next_allowed = self._monotonic() + delay
        logger.info("heatmap.refresh_done outcome=%s duration_s=%d", outcome, int(self._monotonic() - started))


def _spawn_thread(target):
    threading.Thread(target=target, name="heatmap-refresh", daemon=True).start()
