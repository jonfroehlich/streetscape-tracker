#!/usr/bin/env python3
"""
Measure what the city map draws, and what it costs, before and after a change (#77).

Serves one or more copies of ``www/`` from a local HTTP server, opens a dense
synthetic city in headless Chromium (Playwright), and records, per page copy and
per city size:

  * load: navigation to the capture-date chart existing, and the JS heap after a
    forced GC (Chrome DevTools Protocol ``Performance.getMetrics``). That heap
    leaves out typed arrays, so the bytes of the page's per-pano columns and its
    index are recorded beside it;
  * the pano index the page builds (the ``pano-index`` performance measure and
    ``indexByteLength``), where the copy has one;
  * three kinds of move, each timed to the end of the synchronous handler and to
    the second animation frame after it: zoom +2 from the fitted view, a jump to
    street level (zoom 16) at the city's centre, and a run of 300 px pans there;
  * the wide view: back to the fitted view, two pans there, and the biggest
    capture year switched on and off; each tile of squares built during any move
    is timed on its own, where the copy draws squares;
  * "Render all" on and off, with the heap after each, on a city over the cap;
  * after every move, the markers on the map, the markers inside the visible
    map, and (where the copy can say) how many panoramas the view truly holds.

The cities come from ``tests/e2e/build_fixture.write_dense_city``: a 100 m
street lattice with a panorama every 10 m, so density is constant and a larger
city is only a wider one. That is synthetic in the way that matters least for
the dot tier (a street-level view holds about the same number of panoramas at
every size) and most for load (a real city's CSV has more columns and its
streets are not a lattice). ``--id-width 22`` gives the panoramas ids as long as
GSV's, and ``--street-sizes`` opens those sizes a second time with a small street
artifact beside the run, since the street overlay keeps the page's load scope alive.

Markers are counted as Leaflet holds them, so the script drives any copy of the
page whose pano markers carry ``options.panoIdx``. The copies take turns, load by
load, so a change in what else the machine is doing falls on all of them.

**Offline except for the page's own libraries.** The page's scripts load from
cdnjs exactly as in the e2e suite; CARTO basemap tiles and analytics are
aborted. No imagery provider, Overpass or Nominatim is contacted, and no
catalog is read.

Usage:
    python scripts/measure_city_map_render.py \\
        --www before=/path/to/main/www --www after=www \\
        --sizes 60000,200000,1000000 --repeats 3 --work-dir /tmp/dense \\
        --out docs/experiments/city-map-wide-view_metrics.json
"""

import argparse
import functools
import gzip
import http.server
import json
import os
import platform
import shlex
import socketserver
import subprocess
import sys
import threading
import time

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)
sys.path.insert(0, os.path.join(_PROJECT_ROOT, "scripts"))

from experiment_stats import describe  # noqa: E402

VIEWPORT = {"width": 1440, "height": 900}
STREET_ZOOM = 16
N_PANS = 6
PAN_PX = 300

_STATE_JS = """() => {
  const b = map.getBounds();
  let inView = 0;
  let onMap = 0;
  map.eachLayer((l) => {
    if (l.options.panoIdx == null) return;
    onMap++;
    if (b.contains(l.getLatLng())) inView++;
  });
  const plan = typeof lastPlan !== "undefined" ? lastPlan : null;
  return {
    zoom: map.getZoom(),
    on_map: onMap,
    drawn_in_view: inView,
    true_in_view: plan && plan.visible != null ? plan.visible : null,
    tier: typeof mapTier !== "undefined" ? mapTier : null,
  };
}"""

# Timed in the page: the synchronous part (Leaflet fires moveend inside a
# non-animated setView), then two animation frames, by which time the
# renderer has painted what the handler added.
_MOVE_JS = """async (move) => {
  window.__tileMs = [];
  const t0 = performance.now();
  if (move.kind === "zoom") map.setZoom(map.getZoom() + move.dz, { animate: false });
  else if (move.kind === "year") toggleYear(move.year);
  else if (move.kind === "render_all") setRenderAll(move.on);
  else if (move.kind === "view") map.setView(move.center, move.zoom, { animate: false });
  else map.panBy([move.px, 0], { animate: false });
  const t1 = performance.now();
  await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
  return { sync_ms: t1 - t0, paint_ms: performance.now() - t0,
           tile_ms: window.__tileMs };
}"""

# Times each tile of squares as Leaflet asks for it; a copy with none records none.
_TIME_TILES_JS = """() => {
  if (typeof PanoSquaresLayer === "undefined") return;
  const build = PanoSquaresLayer.prototype.createTile;
  PanoSquaresLayer.prototype.createTile = function (...args) {
    const t0 = performance.now();
    const tile = build.apply(this, args);
    window.__tileMs.push(performance.now() - t0);
    return tile;
  };
}"""

_FITTED_JS = """() => {
  const c = map.getCenter();
  const count = (el) => Number(el.querySelector(".year-count").textContent.replace(/\\D/g, ""));
  const years = [...document.querySelectorAll(".year-item[data-year]")];
  const most = years.reduce((a, b) => (count(b) > count(a) ? b : a));
  return { center: [c.lat, c.lng], zoom: map.getZoom(), year: Number(most.dataset.year),
           over_cap: document.getElementById("render-all-btn") !== null };
}"""

_INDEX_JS = """() => {
  const m = performance.getEntriesByName("pano-index")[0];
  const idx = typeof panoIndex !== "undefined" ? panoIndex : null;
  // Whole buffers, not the views on them: what the page keeps.
  const columns = typeof panoCols !== "undefined" && panoCols
    ? Object.values(panoCols).filter(ArrayBuffer.isView) : [];
  return {
    column_bytes: columns.reduce((sum, c) => sum + c.buffer.byteLength, 0),
    index_ms: m ? m.duration : null,
    index_level: idx ? idx.level : null,
    index_cells: idx ? idx.cellCount : null,
    index_bytes: idx && typeof indexByteLength === "function" ? indexByteLength(idx) : null,
  };
}"""


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def _serve(directory):
    httpd = _Server(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=directory))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _load_average():
    """The 1, 5 and 15 minute load averages, or None on Windows, which has none."""
    return [round(x, 1) for x in os.getloadavg()] if hasattr(os, "getloadavg") else None


def _git(*args):
    try:
        return subprocess.run(
            ["git", *args], cwd=_PROJECT_ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _portable(path):
    """A path as the committed record may hold it: repo-relative, or a placeholder.

    A copy outside the repo (e.g. ``git archive origin/main www`` unpacked into a
    scratch dir) is recorded as ``<outside-repo>``, never by a machine's path.
    """
    if os.path.commonpath([path, _PROJECT_ROOT]) == _PROJECT_ROOT:
        return os.path.relpath(path, _PROJECT_ROOT)
    return "<outside-repo>"


def _heap_bytes(cdp):
    cdp.send("HeapProfiler.collectGarbage")
    metrics = cdp.send("Performance.getMetrics")["metrics"]
    return next(m["value"] for m in metrics if m["name"] == "JSHeapUsedSize")


def _one_load(browser, base, data_dir, city):
    """Open the city once and run every move; returns one repeat's record."""
    context = browser.new_context(viewport=VIEWPORT)
    page = context.new_page()

    def data(route):
        name = route.request.url.split("/data/")[-1].split("?")[0]
        path = os.path.join(data_dir, name)
        if not os.path.isfile(path):
            return route.fulfill(status=404, body=b"")
        with open(path, "rb") as f:
            body = f.read()
        route.fulfill(
            status=200,
            body=body,
            headers={
                "Content-Type": "application/octet-stream",
                "Access-Control-Allow-Origin": "*",
            },
        )

    page.route("**/streetscape-tracker/data/**", data)
    page.route("**/*basemaps.cartocdn.com/**", lambda r: r.abort())
    page.route("**/*googletagmanager.com/**", lambda r: r.abort())
    page.route("**/*google-analytics.com/**", lambda r: r.abort())
    cdp = context.new_cdp_session(page)
    cdp.send("Performance.enable")

    page.goto(f"{base}/city.html?file={city['csv']}")
    page.wait_for_function(
        "() => typeof Chart !== 'undefined' && Chart.getChart(document.getElementById('temporal-plot'))",
        polling="raf",
        timeout=600_000,
    )
    load_ms = page.evaluate("performance.now()")
    # main's fitBounds animates (0.25 s); let any move it started finish.
    page.wait_for_timeout(600)
    if city["streets"]:
        page.wait_for_function("streetController !== null")
    record = {
        "load_ms": load_ms,
        "heap_bytes": _heap_bytes(cdp),
        "fitted": page.evaluate(_STATE_JS),
    }
    record.update(page.evaluate(_INDEX_JS))

    page.evaluate(_TIME_TILES_JS)
    fitted = page.evaluate(_FITTED_JS)
    s, w, n, e = city["bounds"]
    moves = [("zoom_plus_2", {"kind": "zoom", "dz": 2})]
    moves.append(
        ("street_view", {"kind": "view", "center": [(s + n) / 2, (w + e) / 2], "zoom": STREET_ZOOM})
    )
    moves += [(f"pan_{i}", {"kind": "pan", "px": PAN_PX}) for i in range(N_PANS)]
    moves += [
        ("to_fitted", {"kind": "view", "center": fitted["center"], "zoom": fitted["zoom"]}),
        ("wide_pan_0", {"kind": "pan", "px": PAN_PX}),
        ("wide_pan_1", {"kind": "pan", "px": -PAN_PX}),
        ("year_on", {"kind": "year", "year": fitted["year"]}),
        ("year_off", {"kind": "year", "year": fitted["year"]}),
    ]
    record["moves"] = []
    for name, move in moves:
        timing = page.evaluate(_MOVE_JS, move)
        record["moves"].append({"move": name, **timing, **page.evaluate(_STATE_JS)})
    record["heap_bytes_after_moves"] = _heap_bytes(cdp)
    if fitted["over_cap"]:
        for name, on in (("render_all_on", True), ("render_all_off", False)):
            timing = page.evaluate(_MOVE_JS, {"kind": "render_all", "on": on})
            record["moves"].append({"move": name, **timing, **page.evaluate(_STATE_JS)})
            record[f"heap_bytes_{name}"] = _heap_bytes(cdp)
    context.close()
    return record


def _summarize(repeats):
    pans = [m for r in repeats for m in r["moves"] if m["move"].startswith("pan_")]

    def moves_named(name):
        return [m for r in repeats for m in r["moves"] if m["move"] == name]

    out = {
        "load_ms": describe([r["load_ms"] for r in repeats], 1),
        "heap_mb": describe([r["heap_bytes"] / 2**20 for r in repeats], 1),
        "typed_array_mb": describe(
            [(r["column_bytes"] + (r["index_bytes"] or 0)) / 2**20 for r in repeats], 1
        ),
        "heap_mb_after_moves": describe([r["heap_bytes_after_moves"] / 2**20 for r in repeats], 1),
    }
    for name in ("render_all_on", "render_all_off"):
        if f"heap_bytes_{name}" in repeats[0]:
            heaps = [r[f"heap_bytes_{name}"] / 2**20 for r in repeats]
            out[f"heap_mb_{name}"] = describe(heaps, 1)
    if repeats[0]["index_ms"] is not None:
        out["index_ms"] = describe([r["index_ms"] for r in repeats], 2)
    single = ["zoom_plus_2", "street_view", "to_fitted", "year_on", "year_off"]
    if "heap_bytes_render_all_on" in repeats[0]:
        single += ["render_all_on", "render_all_off"]
    wide_pans = [m for r in repeats for m in r["moves"] if m["move"].startswith("wide_pan_")]
    for name, ms in [*((n, moves_named(n)) for n in single), ("wide_pan", wide_pans)]:
        out[name] = {
            "sync_ms": describe([m["sync_ms"] for m in ms], 2),
            "paint_ms": describe([m["paint_ms"] for m in ms], 2),
            "on_map": describe([m["on_map"] for m in ms], 0),
        }
        tiles = [t for m in ms for t in m["tile_ms"]]
        if tiles:
            out[name]["tile_ms"] = describe(tiles, 2)
            out[name]["tiles_per_move"] = describe([len(m["tile_ms"]) for m in ms], 0)
    out["pan"] = {
        "sync_ms": describe([m["sync_ms"] for m in pans], 2),
        "paint_ms": describe([m["paint_ms"] for m in pans], 2),
        "drawn_in_view": describe([m["drawn_in_view"] for m in pans], 0),
    }
    true_counts = [m["true_in_view"] for m in pans if m["true_in_view"] is not None]
    if true_counts:
        out["pan"]["true_in_view"] = describe(true_counts, 0)
    return out


def _write_street_artifact(out_dir, csv_name):
    """A small street artifact beside a dense run, by the real scorer and writer.

    Ten blocks of the lattice's first street: enough for the page to draw an
    overlay and keep its callback, and too few to weigh in the heap themselves.
    """
    import geopandas as gpd
    from shapely.geometry import LineString

    from streetscape_metadata_tracker.fileutils import load_city_csv_file
    from streetscape_metadata_tracker.naming import streets_filename_for_run
    from streetscape_street_analyzer.street_coverage import (
        build_streets_geojson,
        compute_street_coverage,
        select_pano_points,
    )

    panos = load_city_csv_file(os.path.join(out_dir, csv_name)).head(1_000)
    lat, lon = float(panos["query_lat"].iloc[0]), float(panos["query_lon"].iloc[0])
    step = 0.00125  # about 100 m of longitude at 44 degrees north
    lines = [LineString([(lon + i * step, lat), (lon + (i + 1) * step, lat)]) for i in range(10)]
    edges = gpd.GeoDataFrame({"highway": ["residential"] * 10}, geometry=lines, crs="EPSG:4326")
    covered = compute_street_coverage(edges, select_pano_points(panos, "gsv"), "2026-04-15")
    doc = build_streets_geojson(
        covered,
        city_id="dense-city",
        provider="gsv",
        run_date="2026-04-15",
        match_dist_m=25.0,
        source_csv=csv_name,
    )
    path = os.path.join(out_dir, streets_filename_for_run(csv_name))
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(doc, f)


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--www", action="append", required=True, metavar="LABEL=DIR")
    ap.add_argument("--sizes", default="60000,200000,1000000")
    ap.add_argument("--street-sizes", default="", help="sizes also opened with a street artifact")
    ap.add_argument("--id-width", type=int, help="pad the pano ids to this many characters")
    ap.add_argument("--note", help="recorded as is: what else the machine was doing")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--work-dir", required=True, help="where the dense cities are written")
    ap.add_argument("--out", help="JSON output (default: stdout)")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    from tests.e2e.build_fixture import write_dense_city

    copies = []
    for spec in args.www:
        label, _, directory = spec.partition("=")
        copies.append((label, os.path.abspath(directory)))
    sizes = [(int(x), False) for x in args.sizes.split(",")]
    sizes += [(int(x), True) for x in args.street_sizes.split(",") if x]

    cities = {}
    for n, streets in sizes:
        out_dir = os.path.join(args.work_dir, f"{n}-streets" if streets else str(n))
        os.makedirs(out_dir, exist_ok=True)
        t0 = time.perf_counter()
        city = write_dense_city(out_dir, n_panos=n, id_width=args.id_width)
        if streets:
            _write_street_artifact(out_dir, city["csv"])
        city["streets"] = streets
        city["dir"] = out_dir
        city["csv_bytes"] = os.path.getsize(os.path.join(out_dir, city["csv"]))
        cities[n, streets] = city
        print(f"wrote {n:,} panos in {time.perf_counter() - t0:.1f} s", file=sys.stderr, flush=True)

    www_args = " ".join(f"--www {label}={_portable(d)}" for label, d in copies)
    out_arg = f" --out {_portable(os.path.abspath(args.out))}" if args.out else ""
    options = f" --street-sizes {args.street_sizes}" if args.street_sizes else ""
    options += f" --id-width {args.id_width}" if args.id_width else ""
    options += f" --note {shlex.quote(args.note)}" if args.note else ""
    doc = {
        "generated_by": (
            f"python scripts/measure_city_map_render.py {www_args} --sizes {args.sizes}{options}"
            f" --repeats {args.repeats} --work-dir {_portable(os.path.abspath(args.work_dir))}"
            f"{out_arg}"
        ),
        "commit": _git("rev-parse", "HEAD"),
        # The content hash of the committed www/ the "after" copy was served
        # from, so a record committed together with that www/ can be checked
        # (`git rev-parse <commit>:www`) whatever commit it lands in; and
        # whether the working tree's www/ differed from it.
        "www_tree": _git("rev-parse", "HEAD:www"),
        "www_dirty": bool(_git("status", "--porcelain", "--", "www")),
        "main_commit": _git("rev-parse", "origin/main"),
        "platform": f"{platform.system()} {platform.release()} {platform.machine()}",
        "viewport": VIEWPORT,
        "street_zoom": STREET_ZOOM,
        "pans_per_load": N_PANS,
        "pan_px": PAN_PX,
        "id_width": args.id_width,
        "note": args.note,
        "load_average_at_start": _load_average(),
        "copies": [{"label": label, "www": _portable(d)} for label, d in copies],
        "results": [],
    }
    with sync_playwright() as p:
        browser = p.chromium.launch()
        doc["chromium"] = browser.version
        servers = [(label, *_serve(directory)) for label, directory in copies]
        for key in sizes:
            city = cities[key]
            repeats = {label: [] for label, _, _ in servers}
            for k in range(args.repeats):
                for label, _, base in servers:
                    repeats[label].append(_one_load(browser, base, city["dir"], city))
                    ms = repeats[label][-1]["load_ms"]
                    print(f"{label} {key} #{k + 1}: {ms:.0f} ms", file=sys.stderr, flush=True)
            for label, _, _ in servers:
                doc["results"].append(
                    {
                        "copy": label,
                        "n_panos": city["n_panos"],
                        "streets": city["streets"],
                        "csv_bytes": city["csv_bytes"],
                        "summary": _summarize(repeats[label]),
                        "repeats": repeats[label],
                    }
                )
        for _, httpd, _ in servers:
            httpd.shutdown()
        doc["load_average_at_end"] = _load_average()
        browser.close()

    text = json.dumps(doc, indent=1) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
