#!/usr/bin/env python3
"""Capture the user guide screenshots from the synthetic preview server.

Usage: ``.venv/bin/python scripts/capture_guide_screenshots.py [name.jpg ...]``

With no names it writes every screenshot; with names it writes only those.

Starts ``tests/preview_server.py`` on port 8095 with the request watcher off and
synthetic backend maps, drives it with Playwright (installed Chrome), and writes
JPEG files to ``static/guide/``. Nothing here contacts The Villages. The server
is always stopped at the end, even on error. The open tee times are the made-up ones
from ``scripts/heatmap_demo_server.py``.
"""
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generate_vapid_keys  # noqa: E402
import heatmap_demo_server  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "static" / "guide"
PORT = 8095
BASE = f"http://127.0.0.1:{PORT}"
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")
NO_NEWS = "try{localStorage.setItem('vf_heatmap_news_dismissed','1')}catch(e){};"
DISMISS = NO_NEWS + "try{localStorage.setItem('vf_install_card_dismissed','1')}catch(e){}"
CLEAR = NO_NEWS + "try{localStorage.removeItem('vf_install_card_dismissed')}catch(e){}"
WANTED = set(sys.argv[1:])


def ensure_port_free():
    """Refuse to run if something already listens on the port, so the script never drives another server."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            raise SystemExit(f"Port {PORT} is already in use. Stop that process, then run this script again.")


def write_sample_heatmap(path):
    """Fill a heat map cache file with the demo's made-up open times."""
    heatmap_demo_server._store = heatmap_demo_server.heatmap.HeatmapStore(str(path))
    heatmap_demo_server._ensure_fresh(datetime.now(timezone.utc))


def start_server(heatmap_cache):
    ensure_port_free()
    # A throwaway key pair, never printed or saved, so the Phone notifications section renders.
    private_key, public_key = generate_vapid_keys.generate()
    env = dict(os.environ, PREVIEW_PORT=str(PORT), DISABLE_REQUEST_WATCHER="1", PREVIEW_OFFLINE_MAPS="1",
               HEATMAP_ACCOUNT="preview", HEATMAP_CACHE_PATH=str(heatmap_cache),
               VAPID_PRIVATE_KEY=private_key, VAPID_PUBLIC_KEY=public_key)
    server = subprocess.Popen([sys.executable, str(ROOT / "tests" / "preview_server.py")], cwd=str(ROOT), env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        if server.poll() is not None:
            raise RuntimeError("preview server exited early")
        try:
            urllib.request.urlopen(BASE + "/healthz", timeout=1)
            return server
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("preview server did not start")


def new_page(browser, user_agent=None, dismissed=True):
    options = dict(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True,
                   color_scheme="light", service_workers="block")
    if user_agent:
        options["user_agent"] = user_agent
    context = browser.new_context(**options)
    context.add_init_script(DISMISS if dismissed else CLEAR)
    return context, context.new_page()


def sign_in(page):
    page.goto(BASE)
    page.fill("#login-user-input", "preview")
    page.fill("#login-pass-input", "preview")
    page.fill("#login-pin-input", "1234")
    page.evaluate("loginUser()")
    page.wait_for_selector("#app .d-card", timeout=15000)
    page.wait_for_timeout(900)


def shot(page, name):
    if WANTED and name not in WANTED:
        return
    page.screenshot(path=str(OUT / name), type="jpeg", quality=80)
    print("wrote", name)


def shot_through(page, name, selector):
    """Capture from the top of the page through the end of one element, so the
    picture never stops partway through a row, a map, or a button."""
    if WANTED and name not in WANTED:
        return
    end = page.locator(selector).evaluate("e => e.getBoundingClientRect().bottom + window.scrollY")
    height = round(end) + 16
    page.screenshot(path=str(OUT / name), type="jpeg", quality=80, full_page=True,
                    clip={"x": 0, "y": 0, "width": page.viewport_size["width"], "height": height})
    print("wrote", name, f"{page.viewport_size['width'] * 2}x{height * 2}")


def shot_whole(page, name, measure, first=None, last=None):
    """Capture a screen on a window tall enough to hold all of it, so the bottom
    menu sits after the content instead of covering it. ``measure`` is a script
    returning the height needed. ``first`` and ``last`` limit the picture to the
    cards between those two elements."""
    if WANTED and name not in WANTED:
        return
    normal = page.viewport_size
    # A map sized to the window would grow with it, so hold it at its normal height.
    page.evaluate("""() => document.querySelectorAll('.course-map').forEach(m => {
        if (m.offsetHeight) m.style.cssText += `;height:${m.offsetHeight}px;min-height:0;max-height:none;aspect-ratio:auto`; })""")
    height = round(page.evaluate(measure))
    page.set_viewport_size({"width": normal["width"], "height": height})
    page.evaluate("window.scrollTo(0,0)")
    page.wait_for_timeout(1200)  # maps redraw for the new size
    page.wait_for_function("() => [...document.querySelectorAll('.leaflet-tile')]"
                           ".every(i => i.complete && i.naturalWidth > 0)", timeout=20000)
    start = round(page.locator(first).evaluate("e => e.getBoundingClientRect().top")) - 10 if first else 0
    end = round(page.locator(last).evaluate("e => e.getBoundingClientRect().bottom")) + 10 if last else height
    page.screenshot(path=str(OUT / name), type="jpeg", quality=80,
                    clip={"x": 0, "y": start, "width": normal["width"], "height": end - start})
    print("wrote", name, f"{normal['width'] * 2}x{(end - start) * 2}")
    page.set_viewport_size(normal)
    page.wait_for_timeout(300)


PAGE_HEIGHT = "document.documentElement.scrollHeight"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    scratch = tempfile.TemporaryDirectory(prefix="villages-guide-")
    heatmap_cache = Path(scratch.name) / "heatmap_cache.json"
    write_sample_heatmap(heatmap_cache)
    server = start_server(heatmap_cache)
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(channel="chrome")
            except Exception:
                browser = playwright.chromium.launch()
            try:
                context, page = new_page(browser, user_agent=IPHONE_UA)
                sign_in(page)
                shot(page, "book.jpg")

                page.goto(BASE + "/heatmap")
                page.wait_for_selector("#heat-body .cell-count", timeout=15000)
                page.wait_for_timeout(500)
                shot_through(page, "open-times.jpg", ".legend")
                # The map images come from The Villages' public map server, as they do in the app.
                page.goto(BASE + "/heatmap/map")
                page.wait_for_selector("#picker button", timeout=15000)
                page.wait_for_function(
                    "() => { const t = [...document.querySelectorAll('.leaflet-tile')];"
                    " return t.length > 0 && t.every(i => i.complete && i.naturalWidth > 0); }", timeout=20000)
                page.wait_for_timeout(800)
                shot_through(page, "open-times-map.jpg", ".legend")
                page.goto(BASE)
                page.wait_for_selector("#app .d-card", timeout=15000)
                page.wait_for_timeout(900)

                page.locator(".d-card").nth(1).click()
                page.locator("#golferList .g-card").first.click()
                page.locator("#t-exec").click()
                page.locator(".t-tile").first.click()
                page.wait_for_timeout(300)
                page.locator("#fetchBtn").click()
                page.wait_for_selector("#timeList .time-row-main", timeout=15000)
                page.wait_for_timeout(700)
                page.locator("#res-header").scroll_into_view_if_needed()
                page.wait_for_timeout(300)
                shot_whole(page, "times.jpg", PAGE_HEIGHT, first="#results-sec")
                page.locator("#res-header").scroll_into_view_if_needed()

                page.locator("#timeList .time-row-main").first.click()
                page.wait_for_selector("#overlay.show", timeout=5000)
                page.wait_for_timeout(500)
                shot(page, "confirm.jpg")
                page.locator("#overlay .cs-cancel").click()  # never book from the guide capture
                page.wait_for_timeout(300)

                page.locator("#tab-mytimes").click()
                page.wait_for_selector("#myTimesList .mytimes-card", timeout=15000)
                page.wait_for_timeout(600)
                page.evaluate("window.scrollTo(0,0)")
                shot(page, "mytimes.jpg")

                page.locator("#tab-request").click()
                page.wait_for_timeout(400)
                page.evaluate("window.scrollTo(0,0)")
                shot_whole(page, "requests.jpg", PAGE_HEIGHT, last="#view-request .sec:has(#rq-date)")
                shot_whole(page, "requests-golfers.jpg", PAGE_HEIGHT, first="#rq-golfers-sec")

                page.locator("#tab-courses").click()
                page.wait_for_timeout(2500)
                page.evaluate("window.scrollTo(0,0)")
                shot_whole(page, "courses.jpg", PAGE_HEIGHT)

                page.locator("#hdr-badge").click()
                page.wait_for_timeout(500)
                page.wait_for_selector("#notify-section:not([hidden])", timeout=5000)
                shot_whole(page, "account.jpg", "document.querySelector('.account-dialog').scrollHeight + 60")
                context.close()

                context, page = new_page(browser, user_agent=IPHONE_UA, dismissed=False)
                sign_in(page)
                page.wait_for_selector("#install-card:not([hidden])", timeout=5000)
                page.evaluate("window.scrollTo(0,0)")
                shot(page, "install-card.jpg")
                context.close()
            finally:
                browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        scratch.cleanup()


if __name__ == "__main__":
    main()
