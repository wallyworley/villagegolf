#!/usr/bin/env python3
"""Public sample-data demo of the open-tee-time heat map (grid and map views).

Serves only the two heat map pages, the static files they use, and the two
heat map APIs and the course list (all of which need a sign-in in the real app), filled with made-up open times that change every 30
minutes. It never contacts the Villages booking site, has no sign-in or
booking pages, and saves nothing. Visitors' browsers load the map images from
The Villages' public map server, the same as the app's Courses tab.

Run: .venv/bin/gunicorn --chdir scripts -b 127.0.0.1:8092 --workers 1 --threads 4 heatmap_demo_server:app
Or:  .venv/bin/python scripts/heatmap_demo_server.py   (Flask's server, same port)
"""
import json
import os
import random
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from flask import Flask, Response, abort, jsonify, redirect, request, send_from_directory  # noqa: E402

import heatmap  # noqa: E402

PORT = int(os.environ.get("HEATMAP_DEMO_PORT", "8092"))
SLOT_SECONDS = 1800  # made-up times change every 30 minutes
STATIC_ALLOWED = ("css/heatmap.css", "js/heatmap.js", "heatmap-map-mockup/", "vendor/leaflet/", "icons/")

PAGES = {
    "/heatmap": ROOT / "templates" / "heatmap.html",
    "/heatmap/map": ROOT / "static" / "heatmap-map-mockup" / "index.html",
}
DEMO_STYLE = """<style>
.demo-banner { background: #fff4cc; color: #3a2c00; border-bottom: 1px solid #e6cf7a; padding: 10px 16px; font-size: 15px; line-height: 1.4; }
.demo-banner div { max-width: 720px; margin: 0 auto; }
.demo-off { margin: 0; text-align: center; font-weight: 800; color: var(--muted); }
@media (prefers-color-scheme: dark) { .demo-banner { background: #3a3110; color: #f6e7b0; border-color: #5c4d1a; } }
</style>
</head>"""
DEMO_BANNER = ('</header>\n<div class="demo-banner" role="note"><div><strong>Sample data.</strong> These tee times '
               'are made up to show how the page works. They are not real open times, and booking is turned off.'
               '</div></div>')
# (original, replacement, required). Required edits fail loudly if a page changes,
# so a booking link can never slip through to the public demo.
EDITS = (
    ("</head>", DEMO_STYLE, True),
    ("</header>", DEMO_BANNER, True),
    ('<a class="band-link" href="/">Book a time</a>', '<span class="band-link">Sample</span>', True),
    ('<a class="book-link" href="/">Book a time</a>', '<p class="demo-off">Booking is turned off in this sample.</p>', True),
    ('<link rel="manifest" href="/manifest.webmanifest">', "", False),
)

app = Flask(__name__, static_folder=None)
_store = heatmap.HeatmapStore(None)
_state = {"slot": None}
_lock = threading.Lock()


def _catalog():
    with open(ROOT / "data" / "course_locations.json", encoding="utf-8") as handle:
        courses = json.load(handle)
    return courses


_CATALOG = _catalog()
_COURSES = [(c["name"], c["course_type"]) for c in _CATALOG if c["course_type"] in heatmap.COURSE_TYPES]
# Courses with any open time per block start hour, before day-to-day jitter.
# Mid-morning is the scarce block, as on the live tee sheet in November 2026.
_SHAPE = {7: 38, 9: 12, 11: 24, 13: 34, 15: 44}


def _make_slots(rng, picked_by_block):
    slots = []
    for start, names in picked_by_block.items():
        for name in names:
            for _ in range(rng.randint(1, 4)):
                hour = rng.choice((start, start + 1))
                minute = rng.choice(range(0, 60, 8))
                spots = rng.choice((1, 1, 2)) if start == 9 else rng.choice((1, 2, 3, 4, 4))
                slots.append({"course": name, "name": name, "time": f"{hour:02d}:{minute:02d}", "spots": spots})
    return slots


def _ensure_fresh(now_utc):
    """Regenerate the made-up open times when a new 30-minute slot starts."""
    slot = int(now_utc.timestamp()) // SLOT_SECONDS
    with _lock:
        if _state["slot"] == slot:
            return
        fetched_at = datetime.fromtimestamp(slot * SLOT_SECONDS, timezone.utc)
        days = heatmap.window_dates(now_utc, heatmap.DEFAULT_DAY_OFFSETS)
        for offset, day in enumerate(days):
            key = heatmap.date_key(day)
            rng = random.Random(f"{key}-{slot}")
            picked = {ct: {} for ct in heatmap.COURSE_TYPES}
            for start, count in _SHAPE.items():
                # Later days have a little more room than tomorrow.
                wanted = max(0, min(len(_COURSES), count + offset * 3 + rng.randint(-4, 4)))
                chosen = rng.sample(_COURSES, wanted)
                for course_type in heatmap.COURSE_TYPES:
                    picked[course_type][start] = [name for name, ct in chosen if ct == course_type]
            for course_type in heatmap.COURSE_TYPES:
                _store.put(key, course_type, _make_slots(rng, picked[course_type]), 0, fetched_at,
                           keep_from=heatmap.date_key(days[0]))
        _state["slot"] = slot


def _page(path):
    html = path.read_text(encoding="utf-8")
    for original, replacement, required in EDITS:
        if original not in html:
            if required:
                raise RuntimeError(f"demo page edit no longer matches: {original!r}")
            continue
        html = html.replace(original, replacement)
    return Response(html, mimetype="text/html")


@app.route("/")
def home():
    return redirect("/heatmap")


@app.route("/heatmap")
def grid_page():
    return _page(PAGES["/heatmap"])


@app.route("/heatmap/map")
def map_page():
    return _page(PAGES["/heatmap/map"])


@app.route("/static/<path:filename>")
def static_files(filename):
    if not filename.startswith(STATIC_ALLOWED):
        abort(404)
    return send_from_directory(ROOT / "static", filename)


@app.route("/api/heatmap")
def summary():
    now = datetime.now(timezone.utc)
    _ensure_fresh(now)
    data = heatmap.build_summary(_store.snapshot(), heatmap.window_dates(now, heatmap.DEFAULT_DAY_OFFSETS), now)
    data.update(success=True, configured=True, sample=True,
                refresh={"running": False, "done": 0, "total": 0, "note": None})
    return jsonify(data)


@app.route("/api/courses")
def courses():
    return jsonify({"success": True, "courses": _CATALOG})


@app.route("/api/heatmap/cell")
def cell():
    key = (request.args.get("date") or "").strip()
    block = (request.args.get("block") or "").strip()
    party = (request.args.get("party") or "").strip()
    if not (len(key) == 8 and key.isdigit()) or block not in heatmap.BLOCK_KEYS or party not in {"1", "2", "3", "4"}:
        return jsonify({"success": False, "error": "Choose a day, a time, and a group size on the heat map."}), 400
    now = datetime.now(timezone.utc)
    _ensure_fresh(now)
    days = {heatmap.date_key(d): d for d in heatmap.window_dates(now, heatmap.DEFAULT_DAY_OFFSETS)}
    if key not in days:
        return jsonify({"success": False, "error": "That day is no longer shown. Reload the page."}), 404
    detail = heatmap.cell_detail(_store.snapshot(), days[key], block, int(party), now)
    detail.update(success=True, date=key, block=block, party=int(party))
    return jsonify(detail)


@app.after_request
def headers(response):
    if not request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    else:
        response.headers["Cache-Control"] = "public, max-age=300"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
