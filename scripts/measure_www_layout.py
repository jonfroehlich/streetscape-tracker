#!/usr/bin/env python3
"""
Measure how the site's pages are laid out at nine window sizes (#526).

Opens the landing page and the three table pages in headless Chromium
(Playwright) with a real published payload, before and after a change, and
records what a visitor sees first: which floating parts of the landing page
overlap, how much of the window has no map, how many cities are in the open, how
big the cities are drawn, and how far down a table's first row sits. It also records each colour ramp's
contrast with the basemap, and how many cities a finger could mean at each zoom.

**Offline except for the pages' own libraries**, which load from cdnjs as in the
e2e suite; basemap tiles and analytics are aborted. No imagery provider,
Overpass or Nominatim is contacted.

``--data-dir`` needs the four published files the pages read: ``cities``,
``streetwalks``, ``driving_plan`` and ``provider_screen`` (``.json.gz``).

Usage:
    git archive origin/main www | tar x -C /tmp/before
    python scripts/measure_www_layout.py --data-dir /tmp/payload \\
        --before /tmp/before/www --out docs/experiments/www-responsive-layout_metrics.json

    # Only the landing page's plot, with the text about it closed and open (#529).
    python scripts/measure_www_layout.py --data-dir /tmp/payload --plots \\
        --out docs/experiments/landing-plot-pairs_layout.json

    # Only the city page, for a small city and a dense one (#535). The payload also
    # needs each run's .csv.gz and .json.gz, and its walk's coverage file.
    python scripts/measure_www_layout.py --data-dir /tmp/payload --city \\
        --before /tmp/before/www --before-ref 551c88fc \\
        --out docs/experiments/www-responsive-layout_city.json
"""

import argparse
import gzip
import json
import os
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)
sys.path.insert(0, os.path.join(_PROJECT_ROOT, "scripts"))

from experiment_stats import describe  # noqa: E402
from measure_city_map_render import _git, _portable, _serve  # noqa: E402

# (width, height, touch)
VIEWPORTS = [
    (320, 568, True),
    (360, 740, True),
    (390, 844, True),
    (844, 390, True),
    (768, 1024, True),
    (1024, 768, False),
    (1280, 800, False),
    (1440, 900, False),
    (1920, 1080, False),
]
CITY_RUNS = {
    "newport": "newport--kentucky--united-states_width_3892_height_4182_step_20_2026-11-26.csv.gz",
    "zurich": "zurich--zurich--switzerland_width_13399_height_12724_step_20_2026-12-17.csv.gz",
}
TABLE_PAGES = ("grid", "streets", "driving")
SNAP_RADIUS_PX = 22
SNAP_ZOOMS = (0, 2, 4, 6)

# Floating parts of either version of the page; a selector the page lacks, or
# one inside another listed part, is left out.
LANDING_JS = """() => {
  const names = {
    header: ".site-header", search: "#city-search", panel: "#map-panel", stats: "#stats",
    providers: "#provider-toggle", metrics: "#metric-toggle", legend: "#legend",
    charts: ".chart-container", zoom: ".leaflet-control-zoom",
    attribution: ".leaflet-control-attribution",
  };
  const found = Object.entries(names).map(([name, s]) => [name, document.querySelector(s)])
    .filter(([, el]) => el && el.getBoundingClientRect().width > 0);
  const parts = found.filter(([, el]) => !found.some(([, o]) => o !== el && o.contains(el)))
    .map(([name, el]) => [name, el.getBoundingClientRect()]);
  const meet = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 0.5
    && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 0.5;
  const overlaps = [], outside = [];
  parts.forEach(([a, boxA], i) => {
    if (boxA.left < -0.5 || boxA.right > innerWidth + 0.5
      || boxA.top < -0.5 || boxA.bottom > innerHeight + 0.5) outside.push(a);
    parts.slice(i + 1).forEach(([b, boxB]) => { if (meet(boxA, boxB)) overlaps.push(`${a}+${b}`); });
  });
  const sizes = [];
  let open = 0, onScreen = 0;
  // A page that repeats its cities with the map shows a city on any copy of the world.
  const world = map.getPixelWorldBounds().getSize().x;
  const copies = typeof nearestCopy === "undefined" ? [0] : [-2, -1, 0, 1, 2];
  mapRectangles.forEach((r) => {
    const home = map.latLngToContainerPoint(toLatLngBounds(r.city.bounds).getCenter());
    const seen = copies.map((k) => ({ x: home.x + k * world, y: home.y }))
      .filter((p) => p.x >= 0 && p.y >= 0 && p.x <= innerWidth && p.y <= innerHeight);
    if (seen.length) onScreen += 1;
    const dot = (p) => ({ left: p.x - 1, right: p.x + 1, top: p.y - 1, bottom: p.y + 1 });
    if (seen.some((p) => !parts.some(([, box]) => meet(dot(p), box)))) open += 1;
    if (r.isDot) {
      sizes.push(2 * dotRadius(map.getZoom()));
      return;
    }
    const b = r.getBounds();
    const nw = map.project(b.getNorthWest()), se = map.project(b.getSouthEast());
    sizes.push(Math.min(se.x - nw.x, se.y - nw.y));
  });
  const edge = (lat) => map.latLngToContainerPoint([lat, 0]).y;
  return { zoom: map.getZoom(), cities: mapRectangles.length, cities_on_screen: onScreen,
           cities_in_the_open: open,
           // Window height with no map tiles, above and below.
           empty_band_px: [Math.max(0, Math.round(edge(85.0511287))),
                           Math.max(0, Math.round(innerHeight - edge(-85.0511287)))],
           overlaps, outside_the_window: outside, sizes };
}"""

# The city page, either version: what is over the map, and how long its text is.
CITY_JS = """() => {
  const names = {
    header: ".site-header", panel: "#map-panel", legend: ".leaflet-control.legend",
    layers: ".leaflet-control-layers", zoom: ".leaflet-control-zoom",
    streets: "#street-chart-container", dates: "#temporal-plot-container",
    attribution: ".leaflet-control-attribution",
  };
  const panel = document.querySelector("#map-panel");
  const parts = Object.entries(names).map(([name, s]) => [name, document.querySelector(s)])
    .filter(([, el]) => el && (el === panel || !panel?.contains(el)))
    .map(([name, el]) => [name, el.getBoundingClientRect()]).filter(([, box]) => box.width > 0);
  const overlaps = [], outside = [];
  parts.forEach(([a, boxA], i) => {
    if (boxA.left < -0.5 || boxA.right > innerWidth + 0.5
      || boxA.top < -0.5 || boxA.bottom > innerHeight + 0.5) outside.push(a);
    parts.slice(i + 1).forEach(([b, boxB]) => {
      if (Math.min(boxA.right, boxB.right) - Math.max(boxA.left, boxB.left) > 0.5
        && Math.min(boxA.bottom, boxB.bottom) - Math.max(boxA.top, boxB.top) > 0.5) {
        overlaps.push(`${a}+${b}`);
      }
    });
  });
  // The map below the header, sampled every 4px.
  const top = parts.find(([name]) => name === "header")[1].bottom;
  let free = 0, all = 0;
  for (let x = 2; x < innerWidth; x += 4) for (let y = top + 2; y < innerHeight; y += 4) {
    all += 1;
    if (!parts.some(([, b]) => x >= b.left && x < b.right && y >= b.top && y < b.bottom)) free += 1;
  }
  const text = document.querySelector("#map-panel .panel-scroll, .leaflet-control.legend");
  return { zoom: map.getZoom(), map_uncovered_pct: Math.round((1000 * free) / all) / 10,
           overlaps, outside_the_window: outside,
           // 0 where it is closed.
           controls_visible_px: text.clientHeight, controls_full_px: text.clientHeight && text.scrollHeight };
}"""

TABLE_JS = """() => {
  const row = document.querySelector(".streets-table-wrap tbody tr").getBoundingClientRect();
  const html = document.documentElement;
  return { first_row_y: Math.round(row.top), page_scrolls_sideways: html.scrollWidth > innerWidth };
}"""

RAMPS_JS = """() => {
  const probe = document.createElement("canvas").getContext("2d");
  const lum = (css) => {
    probe.fillStyle = css;
    return probe.fillStyle.slice(1).match(/../g).map((h) => parseInt(h, 16) / 255)
      .map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
      .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
  };
  const values = { age: [...Array(21).keys()].map((y) => y + 0.5), freshness: [1, 4, 8, 14, 30] };
  const surface = lum("#0f0f0f") + 0.05;
  return Object.fromEntries(["age", "coverage", "freshness"].map((key) => [key,
    (values[key] ?? [...Array(11).keys()].map((d) => d * 10)).map((v) =>
      Math.round(((lum(METRICS[key].color(v)) + 0.05) / surface) * 100) / 100)]));
}"""

NEIGHBOURS_JS = """([zoom, radius]) => {
  const at = mapRectangles.map((r) => map.project(toLatLngBounds(r.city.bounds).getCenter(), zoom));
  return at.map((p) => at.filter((q) => Math.hypot(p.x - q.x, p.y - q.y) <= radius).length);
}"""


def _context(browser, viewport, data_dir):
    width, height, touch = viewport
    context = browser.new_context(
        viewport={"width": width, "height": height}, has_touch=touch, is_mobile=touch
    )

    def serve(route):
        path = os.path.join(data_dir, route.request.url.split("/")[-1].split("?")[0])
        if os.path.isfile(path):
            route.fulfill(path=path, headers={"Access-Control-Allow-Origin": "*"})
        else:
            route.fulfill(status=404)

    context.route("**/*cartocdn*/**", lambda r: r.abort())
    context.route("**/*googletagmanager*/**", lambda r: r.abort())
    context.route("**/streetscape-tracker/data/**", serve)
    return context


def _measure_plots(browser, www, data_dir):
    """Each plot with its text closed and open, where it is in the first view."""
    httpd, base = _serve(www)
    out = {}
    for viewport in VIEWPORTS:
        context = _context(browser, viewport, data_dir)
        page = context.new_page()
        page.goto(f"{base}/index.html")
        page.wait_for_function("() => mapRectangles.length > 0")
        page.wait_for_timeout(1000)
        info = page.locator("#plot-info")
        views = {} if info.is_visible() else None
        for text in ("closed", "open") if info.is_visible() else ():
            if text == "open":
                info.click()
            for plot in page.evaluate("() => Object.keys(PLOTS)"):
                page.locator("#plot-select").select_option(plot)
                page.wait_for_timeout(400)
                found = page.evaluate(LANDING_JS)
                kept = ("cities_on_screen", "cities_in_the_open", "overlaps", "outside_the_window")
                height = page.locator(".chart-container").bounding_box()["height"]
                views.setdefault(plot, {})[text] = {
                    "plot_height_px": round(height),
                    **{key: found[key] for key in kept},
                }
        out[f"{viewport[0]}x{viewport[1]}"] = views or "the plot is not in the first view"
        context.close()
    httpd.shutdown()
    return out


def _measure_city(browser, www, data_dir):
    """The city page's first view, for each of CITY_RUNS."""
    httpd, base = _serve(www)
    out = {}
    for viewport in VIEWPORTS:
        for city, run in CITY_RUNS.items():
            context = _context(browser, viewport, data_dir)
            page = context.new_page()
            page.goto(f"{base}/city.html?file={run}")
            page.wait_for_function("() => streetController !== null", timeout=120_000)
            page.wait_for_timeout(1000)
            key = f"{viewport[0]}x{viewport[1]}"
            out.setdefault(city, {})[key] = page.evaluate(CITY_JS)
            context.close()
    httpd.shutdown()
    return out


def _measure(browser, www, data_dir, pages):
    httpd, base = _serve(www)
    out = {}
    for viewport in VIEWPORTS:
        key = f"{viewport[0]}x{viewport[1]}"
        context = _context(browser, viewport, data_dir)
        for name in pages:
            page = context.new_page()
            page.goto(f"{base}/{name}.html")
            if name == "index":
                page.wait_for_function("() => mapRectangles.length > 0")
                page.wait_for_timeout(1000)  # fonts, and any opening animation
                result = page.evaluate(LANDING_JS)
                result["city_short_side_px"] = describe(result.pop("sizes"), digits=2)
                if "ramp_contrast" not in out:
                    out["ramp_contrast"] = page.evaluate(RAMPS_JS)
                    out["cities_within_a_fingertip"] = {
                        f"zoom {z}": describe(page.evaluate(NEIGHBOURS_JS, [z, SNAP_RADIUS_PX]))
                        for z in SNAP_ZOOMS
                    }
            else:
                page.wait_for_selector(".streets-table-wrap tbody tr")
                page.wait_for_timeout(500)
                result = page.evaluate(TABLE_JS)
            out.setdefault(name, {})[key] = result
            page.close()
        context.close()
    httpd.shutdown()
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data-dir", required=True, help="the published .json.gz files")
    parser.add_argument("--before", help="the www/ directory to compare with")
    parser.add_argument(
        "--plots", action="store_true", help="measure only the landing page's plot, as it is now"
    )
    parser.add_argument("--city", action="store_true", help="measure only the city page")
    parser.add_argument("--before-ref", default="origin/main", help="the commit --before is from")
    parser.add_argument("--out", help="write the JSON here instead of to stdout")
    args = parser.parse_args()
    if args.plots == bool(args.before):
        parser.error("give one of --before and --plots")
    if args.plots and args.city:
        parser.error("give one of --plots and --city")
    from playwright.sync_api import sync_playwright

    with gzip.open(os.path.join(args.data_dir, "cities.json.gz")) as f:
        payload = json.load(f)
    command = f"python scripts/measure_www_layout.py --data-dir {_portable(os.path.abspath(args.data_dir))}"
    if args.plots:
        command += " --plots"
    else:
        command += " --city" if args.city else ""
        command += f" --before {_portable(os.path.abspath(args.before))}"
        command += f" --before-ref {args.before_ref}"
    if args.out:
        command += f" --out {_portable(os.path.abspath(args.out))}"
    doc = {
        "generated_by": command,
        "payload": {
            "generated_at": payload["generated_at"],
            "cities": payload["cities_count"],
        },
        **(
            {}
            if args.plots
            else {
                "snap_radius_px": SNAP_RADIUS_PX,
                "before_commit": _git("rev-parse", args.before_ref),
            }
        ),
        "after_commit": _git("rev-parse", "HEAD"),
        "after_www_dirty": bool(_git("status", "--porcelain", "--", "www")),
    }
    with sync_playwright() as p:
        browser = p.chromium.launch()
        doc["chromium"] = browser.version
        www = os.path.join(_PROJECT_ROOT, "www")
        if args.plots:
            doc["plots"] = _measure_plots(browser, www, args.data_dir)
        elif args.city:
            doc["city_runs"] = CITY_RUNS
            del doc["snap_radius_px"]
            doc["before"] = _measure_city(browser, args.before, args.data_dir)
            doc["after"] = _measure_city(browser, www, args.data_dir)
        else:
            pages = ("index", *TABLE_PAGES)
            doc["before"] = _measure(browser, args.before, args.data_dir, pages)
            doc["after"] = _measure(browser, www, args.data_dir, pages)
        browser.close()
    text = json.dumps(doc, indent=1) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
