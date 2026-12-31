#!/usr/bin/env python3
"""
Measure what Leaflet's ``worldCopyJump`` does to the city map, off and on (#478).

Leaflet repeats the basemap across world copies but draws an overlay on one copy
only. This opens ``city.html`` in headless Chromium (Playwright) twice over, once
with the option removed from ``city.js`` as it is served and once as committed,
and drives every route onto another copy: a mouse drag, the arrow keys, a
wheel-zoom over another copy, fast flings, and a programmatic view. After each it
records the centre, the ink on each overlay's canvas, an open popup's position
and the legend's notice.

The option keeps the view's CENTRE within ±180°, so it has a seam of its own: a
view that shows a city from across the antimeridian is wrapped away from it. Two
scenarios drive that, a marker beside the antimeridian and the fixture city at
low zoom, and ``--catalog`` (optional, opened read-only) adds the closest zoom at
which each catalog city can meet it.

**Offline except for the page's own libraries.** Pages and data come from the
committed e2e fixture and ``build_fixture.write_dense_city``; the libraries load
from cdnjs as in the e2e suite; basemap tiles and analytics are aborted. No
imagery provider, Overpass or Nominatim is contacted.

Usage:
    python scripts/measure_world_copy_jump.py --work-dir /tmp/dense \\
        --catalog data/streetscape_tracker.db \\
        --out docs/experiments/city-map-world-copy-jump_metrics.json
"""

import argparse
import json
import math
import os
import platform
import sqlite3
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)
sys.path.insert(0, os.path.join(_PROJECT_ROOT, "scripts"))

from experiment_stats import describe  # noqa: E402
from measure_city_map_render import VIEWPORT, _git, _portable, _serve  # noqa: E402

OPTION_LINE = "  worldCopyJump: true,\n"
FIXTURE_DIR = os.path.join(_PROJECT_ROOT, "tests", "e2e", "fixture")
ALPHA_RUN = "alpha-city--alphastate--testland_width_100_height_100_step_20_2026-04-15.csv.gz"
LOW_ZOOM = 3
WORLD_PX = 256 * 2**LOW_ZOOM
ARROW_PRESSES = 26  # 80 px each: just over one world at LOW_ZOOM
FLINGS = 7
DENSE_PANOS = 45_000
SEAM_LNG = 179.995
SEAM_ZOOM = 14
WEST_PX = 400  # puts the centre at about -191 with the city still well in view
KM_PER_DEGREE = 111.32

_STATE_JS = """() => {
  const ink = (pane) => {
    const c = document.querySelector(`.leaflet-pane.leaflet-${pane}-pane canvas`);
    if (!c || !c.width) return 0;
    const d = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
    let n = 0;
    for (let i = 3; i < d.length; i += 4) if (d[i] > 0) n++;
    return n;
  };
  const b = map.getBounds();
  let inView = 0;
  for (const m of onMap) if (b.contains(m.getLatLng())) inView++;
  const popup = document.querySelector(".leaflet-popup");
  return {
    lng: +map.getCenter().lng.toFixed(3),
    zoom: map.getZoom(),
    dots_drawn_in_view: inView,
    ink: { dots: ink("overlay"), streets: ink("streetCoverage"), changes: ink("diffOverlay") },
    popup_x: popup ? Math.round(popup.getBoundingClientRect().x) : null,
    notice: document.getElementById("map-drawn-notice")?.textContent ?? null,
  };
}"""

# A drag that starts on a control or a popup silently does nothing.
_START_JS = """() => {
  for (let y = 330; y < 700; y += 40) for (let x = 850; x >= 600; x -= 50) {
    const el = document.elementFromPoint(x, y);
    if (el.closest("#map") && !el.closest(".leaflet-control, .leaflet-popup")) return [x, y];
  }
  return null;
}"""


def _start_point(page):
    start = page.evaluate(_START_JS)
    if not start:
        raise RuntimeError("no bare map to start a drag on")
    return start


def _drag_east(page, px):
    """Move the view ``px`` east (west if negative), slowly, with no inertia."""
    while px:
        step = max(-500, min(500, px))
        px -= step
        x, y = _start_point(page)
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x - step, y, steps=20)
        page.wait_for_timeout(250)
        page.mouse.up()
        page.wait_for_timeout(150)


def _fling_east(page):
    """A fast 500 px drag released while moving, then time for it to coast."""
    x, y = _start_point(page)
    page.mouse.move(x, y)
    page.mouse.down()
    for i in range(1, 6):
        page.mouse.move(x - 100 * i, y)
        page.wait_for_timeout(8)
    page.mouse.up()
    page.wait_for_timeout(1500)


def _open(page, base, csv, *, zoom=None):
    page.goto(f"{base}/city.html?file={csv}")
    page.wait_for_function("typeof mapReady !== 'undefined' && mapReady", timeout=120_000)
    page.wait_for_timeout(1000)  # the street overlay loads after the run
    if zoom is not None:
        page.evaluate(f"void map.setZoom({zoom}, {{animate: false}})")
        page.wait_for_timeout(300)


def _measure(page, base, dense_csv, repeats):
    def state():
        return page.evaluate(_STATE_JS)

    out = {"option_on": page.evaluate("map.options.worldCopyJump === true")}

    # 1. One world by mouse, with every overlay and a popup up.
    _open(page, base, ALPHA_RUN)
    url = page.url
    page.locator("#diff-overlay-btn").click()
    page.wait_for_timeout(800)
    page.evaluate(f"void map.setZoom({LOW_ZOOM}, {{animate: false}})")
    page.evaluate("void [...onMap][0].openPopup()")
    page.wait_for_timeout(800)
    drag = {"before": state()}
    _drag_east(page, WORLD_PX)
    drag["after"] = state()
    page.evaluate("void map.setZoom(15, {animate: false})")
    page.wait_for_timeout(500)
    drag["after_zooming_in"] = state()
    drag["url_unchanged"] = page.url == url
    out["drag_one_world"] = drag

    # 2. One world by keyboard.
    _open(page, base, ALPHA_RUN, zoom=LOW_ZOOM)
    page.locator("#map").focus()
    lngs = [round(page.evaluate("map.getCenter().lng"), 1)]
    for _ in range(ARROW_PRESSES):
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(350)
        lngs.append(round(page.evaluate("map.getCenter().lng"), 1))
    out["arrow_keys"] = {
        "lngs": lngs,
        "after": state(),
        "focus_stays_on_map": page.evaluate("document.activeElement.id === 'map'"),
    }

    # 3. The dense city's count.
    _open(page, base, dense_csv, zoom=LOW_ZOOM)
    dense = {"before": state()}
    _drag_east(page, WORLD_PX)
    dense["after"] = state()
    page.evaluate("void map.setZoom(16, {animate: false})")
    page.wait_for_timeout(500)
    dense["after_zooming_in"] = state()
    out["dense_drag_one_world"] = dense

    # 4. Wheel-zoom with the pointer over the next copy, one world (512 px at
    # zoom 1) east of the city.
    _open(page, base, ALPHA_RUN)
    page.evaluate("""() => {
      const c = [...onMap][0].getLatLng();
      map.setView([c.lat, c.lng + 180], 1, {animate: false});
    }""")
    page.wait_for_timeout(300)
    x = page.evaluate("map.latLngToContainerPoint([...onMap][0].getLatLng()).x") + 512
    page.mouse.move(x, 450)
    for _ in range(4):
        page.mouse.wheel(0, -300)
        page.wait_for_timeout(500)
    wheel = {"after": state()}
    _drag_east(page, 20)
    wheel["after_a_20_px_drag"] = state()
    out["wheel_zoom_over_next_copy"] = wheel

    # 5. Flings: the only scenario whose outcome depends on timing, so repeated.
    runs = []
    for _ in range(repeats):
        _open(page, base, ALPHA_RUN, zoom=LOW_ZOOM)
        after = []
        for _ in range(FLINGS):
            _fling_east(page)
            after.append(page.evaluate("+map.getCenter().lng.toFixed(1)"))
        _drag_east(page, 20)
        runs.append({"lng_after_each": after, "lng_after_a_20_px_drag": state()["lng"]})
    every = [lng for r in runs for lng in r["lng_after_each"]]
    out["flings"] = {
        "runs": runs,
        "lng_after_a_fling": describe(every, 1),
        "outside_180": sum(1 for lng in every if abs(lng) > 180),
        "runs_with_one_outside_180": sum(
            1 for r in runs if any(abs(lng) > 180 for lng in r["lng_after_each"])
        ),
        "outside_180_after_the_drag": sum(
            1 for r in runs if abs(r["lng_after_a_20_px_drag"]) > 180
        ),
    }

    # 6. A view set from code, with no zoom change: nothing on this page does it.
    _open(page, base, ALPHA_RUN, zoom=LOW_ZOOM)
    page.evaluate("""() => {
      const c = map.getCenter();
      map.setView([c.lat, c.lng + 360], map.getZoom(), {animate: false});
    }""")
    page.wait_for_timeout(300)
    out["set_view_plus_360"] = {"after": state()}
    page.locator("#map").focus()
    page.keyboard.press("ArrowRight")
    page.wait_for_timeout(500)
    out["set_view_plus_360"]["after_an_arrow_key"] = state()

    # 7. The seam: a marker just west of the antimeridian, the view dragged east.
    _open(page, base, ALPHA_RUN)
    page.evaluate(
        """([lng, zoom]) => {
          L.circleMarker([0, lng], {radius: 12}).addTo(map);
          map.setView([0, lng], zoom, {animate: false});
        }""",
        [SEAM_LNG, SEAM_ZOOM],
    )
    page.wait_for_timeout(500)
    seam = {"before": state()}
    _drag_east(page, 200)
    seam["after_200_px"] = state()
    out["antimeridian_marker"] = seam

    # 8. The same seam from a city nowhere near it: at low zoom the view is wide
    # enough to show the city with its centre already past -180.
    _open(page, base, ALPHA_RUN, zoom=LOW_ZOOM)
    west = {"before": state()}
    _drag_east(page, -WEST_PX)
    west["after"] = state()
    _drag_east(page, WEST_PX)
    west["after_dragging_back"] = state()
    out["low_zoom_drag_west"] = west
    return out


def _run_variant(browser, base, city_js, data, dense_csv, repeats):
    """Every scenario against the page with ``city_js`` served as its city.js."""
    context = browser.new_context(viewport=VIEWPORT)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/streetscape-tracker/data/**", data)
    page.route("**/*basemaps.cartocdn.com/**", lambda r: r.abort())
    page.route("**/*googletagmanager.com/**", lambda r: r.abort())
    page.route("**/*google-analytics.com/**", lambda r: r.abort())
    page.route("**/js/city.js", lambda r: r.fulfill(body=city_js, content_type="text/javascript"))
    _open(page, base, ALPHA_RUN)
    result = _measure(page, base, dense_csv, repeats)
    result["page_errors"] = errors
    context.close()
    return result


def seam_zooms(path, n=2):
    """The closest zoom at which each catalog city can meet the option's seam.

    The seam shows only while the view's centre is past the antimeridian and the
    city is still in view, so at most at the zoom where the gap from the city's
    grid to ±180° is half the map's width.
    """
    con = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT city_id, center_lat, center_lon, grid_width_m FROM cities"
    ).fetchall()
    con.close()
    cities = []
    for city_id, lat, lng, width_m in rows:
        width = width_m / 1000 / (KM_PER_DEGREE * math.cos(math.radians(lat)))
        gap = 180 - abs(lng) - width / 2
        px_per_degree = 256 / 360
        zoom = (
            math.floor(math.log2(VIEWPORT["width"] / 2 / (gap * px_per_degree)))
            if gap > 0
            else None
        )
        cities.append(
            {
                "city_id": city_id,
                "gap_degrees": round(gap, 2),
                "max_zoom_the_seam_can_show": zoom,
                "city_width_px_there": None
                if zoom is None
                else round(width * px_per_degree * 2**zoom, 1),
            }
        )
    cities.sort(key=lambda c: c["gap_degrees"])
    zooms = [c["max_zoom_the_seam_can_show"] for c in cities if c["gap_degrees"] > 0]
    widths = [c["city_width_px_there"] for c in cities if c["gap_degrees"] > 0]
    return {
        "catalog": "local dev copy, not production",
        "cities": len(cities),
        "straddling": sum(1 for c in cities if c["gap_degrees"] <= 0),
        "max_zoom_the_seam_can_show": describe(zooms, 1),
        "cities_by_that_zoom": {str(z): zooms.count(z) for z in sorted(set(zooms))},
        "city_width_px_there": describe(widths, 1),
        "nearest": cities[:n],
    }


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--work-dir", required=True, help="where the dense city is written")
    ap.add_argument("--catalog", help="a catalog DB, opened read-only (optional)")
    ap.add_argument("--repeats", type=int, default=5, help="fling runs per variant")
    ap.add_argument("--out", help="JSON output (default: stdout)")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    from tests.e2e.build_fixture import write_dense_city

    www = os.path.join(_PROJECT_ROOT, "www")
    with open(os.path.join(www, "js", "city.js"), encoding="utf-8") as f:
        city_js = f.read()
    if city_js.count(OPTION_LINE) != 1:
        sys.exit(f"www/js/city.js does not hold {OPTION_LINE.strip()!r} on a line of its own")

    os.makedirs(args.work_dir, exist_ok=True)
    dense = write_dense_city(args.work_dir, DENSE_PANOS, provider="mapillary", n_flat_only=2_000)

    def data(route):
        name = route.request.url.split("/data/")[-1].split("?")[0]
        for directory in (FIXTURE_DIR, args.work_dir):
            path = os.path.join(directory, name)
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    body = f.read()
                return route.fulfill(
                    status=200,
                    body=body,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Access-Control-Allow-Origin": "*",
                    },
                )
        return route.fulfill(status=404, body=b"")

    command = f"python scripts/measure_world_copy_jump.py --work-dir {_portable(os.path.abspath(args.work_dir))}"
    if args.catalog:
        command += f" --catalog {_portable(os.path.abspath(args.catalog))}"
    command += f" --repeats {args.repeats}"
    if args.out:
        command += f" --out {_portable(os.path.abspath(args.out))}"
    doc = {
        "generated_by": command,
        "commit": _git("rev-parse", "HEAD"),
        "www_tree": _git("rev-parse", "HEAD:www"),
        "www_dirty": bool(_git("status", "--porcelain", "--", "www")),
        "platform": f"{platform.system()} {platform.release()} {platform.machine()}",
        "viewport": VIEWPORT,
        "low_zoom": LOW_ZOOM,
        "world_px": WORLD_PX,
        "arrow_presses": ARROW_PRESSES,
        "flings_per_run": FLINGS,
        "west_px": WEST_PX,
        "dense_panos": DENSE_PANOS,
        "variants": {},
    }
    httpd, base = _serve(www)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        doc["chromium"] = browser.version
        for variant, body in (("off", city_js.replace(OPTION_LINE, "")), ("on", city_js)):
            result = _run_variant(browser, base, body, data, dense["csv"], args.repeats)
            if result["option_on"] != (variant == "on"):
                sys.exit(f"variant {variant!r} was served with option_on={result['option_on']}")
            doc["variants"][variant] = result
            print(f"{variant}: done", file=sys.stderr, flush=True)
        browser.close()
    httpd.shutdown()
    if args.catalog:
        doc["catalog_cities"] = seam_zooms(args.catalog)

    text = json.dumps(doc, indent=1) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
