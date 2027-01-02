#!/usr/bin/env python3
"""Retake the README's screenshots from this checkout's ``www/``.

Serves ``www/`` locally and loads it in headless Chromium against the published
data, so the shots show the checked-out code. It contacts the project's public
website, the basemap and the script CDNs, never an imagery provider. Nothing is
written unless every page loads cleanly.

Needs Playwright and Chromium (see tests/e2e/README.md).

Usage:
    python scripts/take_readme_screenshots.py                # every image
    python scripts/take_readme_screenshots.py city           # only city.webp
"""

import argparse
import functools
import gzip
import http.server
import io
import json
import pathlib
import re
import sys
import threading
import urllib.request

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "docs" / "images" / "readme"
CITIES_URL = (
    "https://makeabilitylab.cs.washington.edu/public/streetscape-tracker/data/cities.json.gz"
)
CITY_ID = "cambridge--massachusetts--united-states"
ANALYTICS = re.compile(r"googletagmanager\.com|google-analytics\.com")
LOAD_FAILURE = re.compile(r"Could not load|Failed to load|Error loading|No close matches")
WEBP_QUALITY = 75

TILES_LOADED = """() => {
  const tiles = [...document.querySelectorAll('.leaflet-tile')];
  return tiles.length > 0 && tiles.every((t) => t.classList.contains('leaflet-tile-loaded'));
}"""


@functools.cache
def city_providers():
    """CITY_ID's block for each provider in the published data."""
    with urllib.request.urlopen(CITIES_URL, timeout=60) as response:
        cities = json.loads(gzip.decompress(response.read()))["cities"]
    for city in cities:
        if city["city_id"] == CITY_ID:
            return city["providers"]
    raise RuntimeError(f"{CITY_ID} is not in the published data")


def latest_run(provider):
    """Filename of CITY_ID's newest published run of one provider."""
    return city_providers()[provider]["latest"]["data_file"]["filename"]


def ready_landing(page):
    page.wait_for_function("() => mapRectangles.length > 1000")
    page.wait_for_function(TILES_LOADED)


def ready_city(page):
    page.locator("table.legend-stats").wait_for()
    page.wait_for_function("() => streetController !== null")
    page.wait_for_function(TILES_LOADED)


def ready_grid(page):
    page.locator("#grid-tbody tr").nth(20).wait_for()


def ready_changes(page):
    """The change overlay alone: red there means removed, and on the pano layer it means old."""
    ready_city(page)
    for layer in ("Panoramas", "Streets"):
        page.get_by_role("checkbox", name=layer).uncheck()
    for toggle in ("#street-chart-toggle", "#temporal-plot-toggle"):
        page.locator(toggle).click()
    page.locator("#diff-overlay-btn").click()
    page.locator("#diff-overlay-btn", has_text="Hide changes on map").wait_for()


# name -> (path maker, ready wait, viewport, device scale)
SHOTS = {
    "landing": (lambda: "index.html", ready_landing, (1280, 800), 1.5),
    "city": (lambda: f"city.html?file={latest_run('gsv')}", ready_city, (1600, 1000), 1),
    "grid": (lambda: "grid.html?sort=pct_panoramax&dir=desc", ready_grid, (1280, 800), 1.5),
    "changes": (
        lambda: f"city.html?file={latest_run('mapillary')}",
        ready_changes,
        (1280, 800),
        1.5,
    ),
}


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def shoot(browser, base_url, name):
    """One page's WebP bytes, or RuntimeError when it did not load cleanly."""
    make_path, ready, (width, height), scale = SHOTS[name]
    context = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=scale,
        color_scheme="light",
        reduced_motion="reduce",
        locale="en-US",
        timezone_id="UTC",
    )
    context.route(ANALYTICS, lambda route: route.abort())
    page = context.new_page()
    page.set_default_timeout(90_000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{base_url}/{make_path()}")
    problem = None
    try:
        ready(page)
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1_000)  # the last canvas frame
    except Exception as error:
        problem = error
    if not page.is_closed() and (failure := LOAD_FAILURE.search(page.inner_text("body"))):
        problem = failure.group()
    if errors or problem:
        raise RuntimeError(f"{name}: {errors or problem}")
    png = page.screenshot()
    context.close()
    out = io.BytesIO()
    Image.open(io.BytesIO(png)).convert("RGB").save(out, "WEBP", quality=WEBP_QUALITY, method=6)
    return out.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("names", nargs="*", metavar="NAME", help=f"any of: {', '.join(SHOTS)}")
    names = parser.parse_args().names or list(SHOTS)
    if unknown := set(names) - set(SHOTS):
        parser.error(f"unknown image: {', '.join(sorted(unknown))}")

    handler = functools.partial(QuietHandler, directory=ROOT / "www")
    with (
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server,
        sync_playwright() as p,
    ):
        # The data host sends no CORS header, so a local page may not read it
        # unless the browser is told to allow it.
        browser = p.chromium.launch(args=["--disable-web-security"])
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            images = {
                name: shoot(browser, f"http://127.0.0.1:{server.server_port}", name)
                for name in names
            }
        except Exception as error:
            sys.exit(f"Nothing written. {error}")
        finally:
            browser.close()
            server.shutdown()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, data in images.items():
        path = OUT_DIR / f"{name}.webp"
        path.write_bytes(data)
        print(f"{path.relative_to(ROOT)}: {len(data) / 1000:.0f} KB")


if __name__ == "__main__":
    main()
