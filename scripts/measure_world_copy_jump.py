#!/usr/bin/env python3
"""
Measure three ways to handle a city-map view on another copy of the world (#478).

Leaflet repeats the basemap across world copies but draws an overlay on one copy
only. This opens ``city.html`` in headless Chromium (Playwright) three times over:

  * ``main``: nothing is done about it (city.js with its handler's call cut);
  * ``worldCopyJump``: the same, plus Leaflet's own option;
  * ``shipped``: city.js as committed, whose ``returnToCityCopy`` moves the view
    back by whole worlds when it ends more than half a world from the city.

It drives the routes onto another copy (a drag, the arrow keys, a wheel-zoom,
fast flings) and records where the view ends, whether the city's dots are in it
and the ink on each overlay's canvas.

``--dense-run`` (optional) times the return on a real run CSV, and ``--catalog``
(optional, opened read-only) counts the cities ``worldCopyJump`` can wrap a view
away from while that view still shows them.

**Offline except for the page's own libraries.** Pages and data come from the
committed e2e fixture, ``build_fixture.write_dense_city`` and the named run; the
libraries load from cdnjs as in the e2e suite; basemap tiles and analytics are
aborted. No imagery provider, Overpass or Nominatim is contacted.

Usage:
    python scripts/measure_world_copy_jump.py --work-dir /tmp/dense \\
        --dense-run data/portland--or_width_28484_height_24489_step_20.csv.gz \\
        --catalog data/streetscape_tracker.db --catalog-label "local dev copy" \\
        --out docs/experiments/city-map-world-copy-jump_metrics.json
"""

import argparse
import json
import math
import os
import platform
import sqlite3
import sys
from pathlib import Path

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)
sys.path.insert(0, os.path.join(_PROJECT_ROOT, "scripts"))

from experiment_stats import describe  # noqa: E402
from measure_city_map_render import VIEWPORT, _git, _portable, _serve  # noqa: E402

# The moveend and the click handler; the "main" variant has neither.
RETURN_LINES = (
    "  if (returnToCityCopy()) return;\n",
    'map.on("click", returnToCityCopy);\n',
)
MAP_OPTIONS = "preferCanvas: true }"
FIXTURE_DIR = os.path.join(_PROJECT_ROOT, "tests", "e2e", "fixture")
ALPHA_RUN = "alpha-city--alphastate--testland_width_100_height_100_step_20_2026-04-15.csv.gz"
LOW_ZOOM = 3
WORLD_PX = 256 * 2**LOW_ZOOM
ARROW_PRESSES = 26  # 80 px each: just over one world at LOW_ZOOM
FLINGS = 7
DENSE_PANOS = 45_000
WEST_PX = 400  # puts the centre at about -191 with the city still well in view
TIMED_MOVES = 10
KM_PER_DEGREE = 111.32

# The pano markers on the map, as Leaflet holds them, oldest added first.
_DOTS_JS = """window.__dots = () => {
  const out = [];
  map.eachLayer((l) => { if (l.options.panoIdx != null) out.push(l); });
  return out;
};"""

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
  for (const m of window.__dots()) if (b.contains(m.getLatLng())) inView++;
  const popup = document.querySelector(".leaflet-popup");
  return {
    lng: +map.getCenter().lng.toFixed(3),
    zoom: map.getZoom(),
    // How many worlds the view's centre is from the copy with the overlays.
    copy: Math.round((map.getCenter().lng - cityLng) / 360) + 0,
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


def _rest(page):
    """Wait until a fling has stopped coasting (up to about 4 s for a fast one)."""
    page.wait_for_timeout(100)  # the coast starts on the next animation frame
    page.wait_for_function("!(map._panAnim && map._panAnim._inProgress)")


def _fling_east(page):
    """A fast 500 px drag, released while moving."""
    x, y = _start_point(page)
    page.mouse.move(x, y)
    page.mouse.down()
    for i in range(1, 6):
        page.mouse.move(x - 100 * i, y)
        page.wait_for_timeout(8)
    page.mouse.up()


def _wheel_in(page, x, y, steps=4):
    page.mouse.move(x, y)
    for _ in range(steps):
        page.mouse.wheel(0, -300)
        page.wait_for_timeout(500)


# Timed in the page: the synchronous part, which holds the return and the re-plan,
# then two animation frames, by which time the renderer has painted.
_TIMED_JS = """async (worlds) => {
  let plans = 0;
  const plan = planMapView;
  planMapView = (s) => { plans++; return plan(s); };
  const c = map.getCenter();
  const px = 256 * 2 ** map.getZoom() * worlds;
  const t0 = performance.now();
  // The 40 px keep a zero-world move a real pan, for comparison.
  map.panBy([px + 40, 0], { animate: false });
  const t1 = performance.now();
  await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  const out = { sync_ms: t1 - t0, paint_ms: performance.now() - t0, plans };
  planMapView = plan;
  map.setView([c.lat, c.lng], map.getZoom(), { animate: false });
  return out;
}"""


def _measure_dense_run(page, base, csv):
    """What coming back one world costs on a real city, beside a plain pan."""
    _open(page, base, csv)
    fitted = page.evaluate("[map.getCenter().lat, map.getCenter().lng]")
    out = {"csv": csv, "panos": page.evaluate("panoCols.length")}
    for name, zoom in (("overview", LOW_ZOOM), ("complete", 16)):
        page.evaluate(
            "([c, zoom]) => { map.setView(c, zoom, { animate: false }); }", [fitted, zoom]
        )
        page.wait_for_timeout(500)
        view = {"tier": page.evaluate("mapTier"), "dots": page.evaluate("__dots().length")}
        for label, worlds in (("pan", 0), ("one_world", 1)):
            moves = [page.evaluate(_TIMED_JS, worlds) for _ in range(TIMED_MOVES)]
            view[label] = {
                "plans": sorted({m["plans"] for m in moves}),
                "sync_ms": describe([m["sync_ms"] for m in moves], 1),
                "paint_ms": describe([m["paint_ms"] for m in moves], 1),
            }
        out[name] = view
    return out


def _arrow(page, key, presses):
    page.locator("#map").focus()
    for _ in range(presses):
        page.keyboard.press(key)
        page.wait_for_timeout(350)  # a press during the last one's pan is ignored


def _open(page, base, csv, *, zoom=None):
    page.goto(f"{base}/city.html?file={csv}")
    page.wait_for_function("typeof mapReady !== 'undefined' && mapReady", timeout=180_000)
    page.wait_for_timeout(1000)  # the street overlay loads after the run
    if zoom is not None:
        page.evaluate(f"void map.setZoom({zoom}, {{animate: false}})")
        page.wait_for_timeout(300)


def _measure(page, base, dense_csv, repeats):
    def state():
        return page.evaluate(_STATE_JS)

    out = {}

    # 1. One world by mouse, with every overlay and a popup up.
    _open(page, base, ALPHA_RUN)
    page.locator("#diff-overlay-btn").click()
    page.wait_for_timeout(800)
    page.evaluate(f"void map.setZoom({LOW_ZOOM}, {{animate: false}})")
    page.evaluate("void __dots()[0].openPopup()")
    page.wait_for_timeout(800)
    before = state()
    _drag_east(page, WORLD_PX)
    out["drag_one_world"] = {"before": before, "after": state()}

    # 2. One world by keyboard.
    _open(page, base, ALPHA_RUN, zoom=LOW_ZOOM)
    _arrow(page, "ArrowRight", ARROW_PRESSES)
    out["arrow_keys_one_world"] = {
        "after": state(),
        "focus_stays_on_map": page.evaluate("document.activeElement.id === 'map'"),
    }

    # 3. Past the antimeridian by keyboard, then back by mouse.
    _open(page, base, ALPHA_RUN, zoom=LOW_ZOOM)
    _arrow(page, "ArrowLeft", 5)
    keys = {"after_keys": state(), "after_each_300_px_drag": []}
    for _ in range(6):
        _drag_east(page, 300)
        keys["after_each_300_px_drag"].append(state())
    out["arrow_keys_west_then_drag_back"] = keys

    # 4. Past the antimeridian by mouse, then zoom in on the city as shown.
    _open(page, base, ALPHA_RUN, zoom=LOW_ZOOM)
    _drag_east(page, -WEST_PX)
    west = {"after_drag": state()}
    x, y = page.evaluate("""() => {
      const c = __dots()[0].getLatLng();
      for (const k of [0, 1, -1]) {
        const p = map.latLngToContainerPoint([c.lat, c.lng + 360 * k]);
        if (p.x > 0 && p.x < map.getSize().x) return [p.x, p.y];
      }
    }""")
    _wheel_in(page, x, y, steps=5)
    west["after_zooming_in_on_the_city"] = state()
    out["drag_west_then_wheel_zoom"] = west

    # 5. Wheel-zoom with the pointer over the next copy, one world (512 px at
    # zoom 1) east of the city.
    _open(page, base, ALPHA_RUN, zoom=1)
    _drag_east(page, 200)
    x, y = page.evaluate("""() => {
      const p = map.latLngToContainerPoint(__dots()[0].getLatLng());
      return [p.x + 512, p.y];
    }""")
    _wheel_in(page, x, y)
    out["wheel_zoom_over_next_copy"] = {"after": state()}

    # 6. The dense city's count.
    _open(page, base, dense_csv, zoom=LOW_ZOOM)
    before = state()
    _drag_east(page, WORLD_PX)
    out["dense_drag_one_world"] = {"before": before, "after": state()}

    # 7. Flings, read at rest. Where one lands depends on timing, so repeated;
    # then as many again without waiting, each grabbing a map still coasting.
    runs, chains = [], []
    for _ in range(repeats):
        _open(page, base, ALPHA_RUN, zoom=LOW_ZOOM)
        after = []
        for _ in range(FLINGS):
            _fling_east(page)
            _rest(page)
            s = state()
            after.append([s["lng"], s["copy"]])
        runs.append(after)
        for _ in range(FLINGS):
            _fling_east(page)
            page.wait_for_timeout(300)
        _rest(page)
        s = state()
        chains.append([s["lng"], s["copy"]])
    copies = [copy for run in runs for _, copy in run]
    out["flings"] = {
        "lng_and_copy_after_each": runs,
        "n": len(copies),
        "on_another_copy": sum(1 for copy in copies if copy),
        "lng_and_copy_after_a_chain": chains,
    }
    return out


def _run_variant(browser, base, city_js, data, dense_csv, dense_run, repeats):
    """Every scenario against the page with ``city_js`` served as its city.js."""
    context = browser.new_context(viewport=VIEWPORT)
    page = context.new_page()
    page.add_init_script(_DOTS_JS)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/streetscape-tracker/data/**", data)
    page.route("**/*basemaps.cartocdn.com/**", lambda r: r.abort())
    page.route("**/*googletagmanager.com/**", lambda r: r.abort())
    page.route("**/*google-analytics.com/**", lambda r: r.abort())
    page.route("**/js/city.js*", lambda r: r.fulfill(body=city_js, content_type="text/javascript"))
    result = _measure(page, base, dense_csv, repeats)
    if dense_run:
        result["dense_real_run"] = _measure_dense_run(page, base, dense_run)
    result["page_errors"] = errors
    context.close()
    return result


def wrapped_away_zooms(path, n=2):
    """The closest zoom at which ``worldCopyJump`` can wrap a view off each city.

    With the option the centre stays within ±180°. A view centred on the
    antimeridian shows the city if the gap from ±180° to its near edge is under
    half the map's width, and is wrapped away from it if, from the other side,
    its far edge is beyond half the map's width. Zoomed further out than that the
    city stays on screen either way, so a city may have no such zoom at all.
    """
    con = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT city_id, center_lat, center_lon, grid_width_m FROM cities"
    ).fetchall()
    con.close()
    cities, straddling = [], 0
    for city_id, lat, lng, width_m in rows:
        width = width_m / 1000 / (KM_PER_DEGREE * math.cos(math.radians(lat)))
        gap = 180 - abs(lng) - width / 2
        if gap <= 0:
            straddling += 1
            continue
        half_map_at_zoom_0 = VIEWPORT["width"] / 2 / (256 / 360)
        zoom = math.floor(math.log2(half_map_at_zoom_0 / gap))
        if 360 - gap - width <= half_map_at_zoom_0 / 2**zoom:
            zoom = None
        cities.append((gap, zoom, city_id))
    cities.sort()
    zooms = [zoom for _, zoom, _ in cities if zoom is not None]
    return {
        "cities": len(rows),
        "straddling": straddling,
        "never": len(cities) - len(zooms),
        "cities_by_closest_zoom": {str(z): zooms.count(z) for z in sorted(set(zooms))},
        "nearest": [
            {"city_id": city_id, "gap_degrees": round(gap, 2), "closest_zoom": zoom}
            for gap, zoom, city_id in cities[:n]
        ],
    }


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--work-dir", required=True, help="where the dense city is written")
    ap.add_argument("--catalog", help="a catalog DB, opened read-only (optional)")
    ap.add_argument("--catalog-label", help="what that catalog is, for the record")
    ap.add_argument(
        "--dense-run", help="a real run CSV, its JSON beside it, to time the return on (optional)"
    )
    ap.add_argument("--repeats", type=int, default=5, help="fling runs per variant")
    ap.add_argument("--out", help="JSON output (default: stdout)")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    from tests.e2e.build_fixture import write_dense_city

    www = os.path.join(_PROJECT_ROOT, "www")
    with open(os.path.join(www, "js", "city.js"), encoding="utf-8") as f:
        city_js = f.read()
    for text in (*RETURN_LINES, MAP_OPTIONS):
        if city_js.count(text) != 1:
            sys.exit(f"www/js/city.js does not hold {text.strip()!r} once")
    main_js = city_js.replace(RETURN_LINES[0], "").replace(RETURN_LINES[1], "")
    variants = {
        "main": main_js,
        "worldCopyJump": main_js.replace(
            MAP_OPTIONS, MAP_OPTIONS.replace(" }", ", worldCopyJump: true }")
        ),
        "shipped": city_js,
    }

    os.makedirs(args.work_dir, exist_ok=True)
    dense = write_dense_city(args.work_dir, DENSE_PANOS, provider="mapillary", n_flat_only=2_000)

    def data(route):
        name = route.request.url.split("/data/")[-1].split("?")[0]
        paths = [os.path.join(d, name) for d in (FIXTURE_DIR, args.work_dir)]
        # The page fetches the run's summary JSON, beside its CSV, as well.
        if args.dense_run and name.split(".")[0] == os.path.basename(args.dense_run).split(".")[0]:
            paths.append(os.path.join(os.path.dirname(args.dense_run), name))
        for path in paths:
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
    if args.catalog_label:
        command += f" --catalog-label {args.catalog_label!r}"
    if args.dense_run:
        command += f" --dense-run {_portable(os.path.abspath(args.dense_run))}"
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
        for variant, body in variants.items():
            run = os.path.basename(args.dense_run) if args.dense_run else None
            doc["variants"][variant] = _run_variant(
                browser, base, body, data, dense["csv"], run, args.repeats
            )
            print(f"{variant}: done", file=sys.stderr, flush=True)
        browser.close()
    httpd.shutdown()
    if args.catalog:
        doc["catalog"] = {"label": args.catalog_label, **wrapped_away_zooms(args.catalog)}

    text = json.dumps(doc, indent=1) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
