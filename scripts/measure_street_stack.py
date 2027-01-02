#!/usr/bin/env python3
"""
Measure how a city's street lines and capture-year squares cover each other (#77).

Opens runs that have a street layer, from files on disk, in headless Chromium,
and records at each zoom from the fitted view in, while squares are drawn:

  * ``squares_under_full_streets``: the share of lit pixels a covered street's
    line would hide, at its usual width, if the lines lay over the squares;
  * ``edge_full`` and ``edge_thin``: the covered streets' ink that shows beside
    the squares when the lines lie under them, at their usual width and thinned,
    as a share of the lit pixels (ink is weighted by its opacity);
  * ``gaps``: how much of the length of the streets with no imagery runs through
    a lit square, and how many of those streets lie wholly inside lit squares.

And once per city: the time to restyle the streets when squares and dots swap,
and the time one ``mousemove`` takes at street level.

**Offline except for the page's own libraries**, as in
``measure_city_map_render.py``: the basemap and analytics are aborted, and no
imagery provider, Overpass or Nominatim is contacted.

The street layer is whatever the page finds for the run: a road walk, or the
coverage derived from the run itself. ``street_artifact`` records which, because
only a walk can call a street uncovered where the run has a panorama near it.

Usage:
    python scripts/measure_street_stack.py --data-dir data \\
        --city seattle=seattle--wa_..._step_20.csv.gz \\
        --city corvallis=corvallis--..._2026-07-06.csv.gz:8000 \\
        --out docs/experiments/city-map-wide-view_streets.json

A number after the file lowers ``RENDER_CAP`` to it, so that a city under the
real cap draws squares too.
"""

import argparse
import gzip
import json
import os
import platform
import sys

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_PROJECT_ROOT, "scripts"))

from experiment_stats import describe  # noqa: E402
from measure_city_map_render import VIEWPORT, _git, _portable, _serve  # noqa: E402

HOVER_ZOOM = 16
N_SWAPS = 20
N_HOVERS = 100

# The lit pixels of the view, then street ink and gap length read against them.
_STACK_JS = """async () => {
  const frame = () => new Promise((r) => requestAnimationFrame(r));
  const box = map.getContainer().getBoundingClientRect();
  const W = Math.round(box.width), H = Math.round(box.height);
  const lit = new Uint8Array(W * H);
  let nLit = 0;
  for (const { el } of Object.values(squaresLayer._tiles)) {
    const r = el.getBoundingClientRect(), scale = el.width / r.width;
    const px = el.getContext("2d").getImageData(0, 0, el.width, el.height).data;
    const x0 = Math.round(r.left - box.left), y0 = Math.round(r.top - box.top);
    for (let y = Math.max(0, y0); y < Math.min(H, y0 + r.height); y++) {
      for (let x = Math.max(0, x0); x < Math.min(W, x0 + r.width); x++) {
        const i = Math.floor((y - y0) * scale) * el.width + Math.floor((x - x0) * scale);
        if (px[4 * i + 3] && !lit[y * W + x]) { lit[y * W + x] = 1; nLit++; }
      }
    }
  }
  // The covered streets' canvas against them: [lit pixels with ink, ink beside them].
  const ink = async () => {
    await frame(); await frame();
    const el = map.getRenderer({ options: { pane: "streetCoverage" } })._container;
    const r = el.getBoundingClientRect();
    const px = el.getContext("2d").getImageData(0, 0, el.width, el.height).data;
    const x0 = Math.round(r.left - box.left), y0 = Math.round(r.top - box.top);
    let over = 0, beside = 0;
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const a = px[4 * ((y - y0) * el.width + (x - x0)) + 3];
      if (!a) continue;
      if (lit[y * W + x]) over++; else beside += a / 255;
    }
    return [over, beside];
  };
  const [, thin] = await ink();
  streetController.setSquaresDrawn(false); // the usual lines, squares still on the map
  const [over, full] = await ink();
  streetController.setSquaresDrawn(true);

  let px = 0, inLit = 0, streets = 0, hidden = 0;
  streetController.layer.eachLayer((l) => {
    if (l.feature.properties.covered) return;
    const ps = l.getLatLngs().flat(Infinity).map((p) => map.latLngToContainerPoint(p));
    let n = 0, on = 0;
    for (let i = 1; i < ps.length; i++) {
      const steps = Math.max(1, Math.ceil(ps[i - 1].distanceTo(ps[i])));
      for (let j = 0; j < steps; j++) {
        const x = Math.floor(ps[i - 1].x + ((ps[i].x - ps[i - 1].x) * j) / steps);
        const y = Math.floor(ps[i - 1].y + ((ps[i].y - ps[i - 1].y) * j) / steps);
        if (x < 0 || y < 0 || x >= W || y >= H) continue;
        n++;
        on += lit[y * W + x];
      }
    }
    if (!n) return;
    px += n; inLit += on; streets++;
    if (on === n) hidden++;
  });
  return { zoom: map.getZoom(), lit_px: nLit,
           squares_under_full_streets: over / nLit, edge_full: full / nLit, edge_thin: thin / nLit,
           gaps: { streets, length_px: px, share_in_lit_squares: px ? inLit / px : null,
                   streets_wholly_in_lit_squares: hidden } };
}"""

_SWAP_JS = """(n) => {
  const ms = [];
  streetController.setSquaresDrawn(true); // so that the first timed call is a swap too
  for (let i = 0; i < n; i++) {
    const t = performance.now();
    streetController.setSquaresDrawn(i % 2 === 1);
    ms.push(performance.now() - t);
  }
  streetController.setSquaresDrawn(squaresShown != null);
  return ms;
}"""

# Leaflet ignores a move within 32 ms of the last, so each waits that out.
_HOVER_JS = """async (n) => {
  const size = map.getSize(), box = map.getContainer().getBoundingClientRect(), ms = [];
  for (let i = 0; i < n; i++) {
    const clientX = box.left + size.x * (0.3 + (0.3 * i) / n);
    const clientY = box.top + size.y * (0.3 + 0.4 * ((i * 0.618) % 1));
    const target = document.elementFromPoint(clientX, clientY);
    await new Promise((r) => setTimeout(r, 40));
    const t = performance.now();
    target.dispatchEvent(new MouseEvent("mousemove", { clientX, clientY, bubbles: true }));
    ms.push(performance.now() - t);
  }
  return ms;
}"""


def _rounded(value):
    if isinstance(value, dict):
        return {k: _rounded(v) for k, v in value.items()}
    return round(value, 4) if isinstance(value, float) else value


def _measure(browser, base, data_dir, csv, cap):
    # One canvas pixel per CSS pixel, which _STACK_JS counts on.
    page = browser.new_context(viewport=VIEWPORT, device_scale_factor=1).new_page()
    artifacts = []

    def data(route):
        name = route.request.url.split("/data/")[-1].split("?")[0]
        path = os.path.join(data_dir, name)
        if "/" in name or not os.path.isfile(path):
            return route.fulfill(status=404, body=b"")
        with open(path, "rb") as f:
            body = f.read()
        if name.endswith(("_streets.json.gz", "_coverage.json.gz")):
            metadata = json.loads(gzip.decompress(body))["properties"]["metadata"]
            artifacts.append({"file": name, "kind": metadata.get("kind")})
        route.fulfill(status=200, body=body, headers={"Access-Control-Allow-Origin": "*"})

    def lowered(route):
        response = route.fetch()
        text, was = response.text(), "const RENDER_CAP = 40000;"
        if was not in text:
            raise RuntimeError("RENDER_CAP is no longer spelled as this script expects")
        route.fulfill(response=response, body=text.replace(was, f"const RENDER_CAP = {cap};"))

    page.route("**/streetscape-tracker/data/**", data)
    if cap is not None:
        page.route("**/js/streetscape-utils.js*", lowered)
    for host in ("basemaps.cartocdn.com", "googletagmanager.com", "google-analytics.com"):
        page.route(f"**/*{host}/**", lambda r: r.abort())
    page.goto(f"{base}/city.html?file={csv}&panoramas=1")
    page.wait_for_function("streetController !== null", timeout=600_000)
    page.wait_for_timeout(600)

    zooms = []
    while page.evaluate("lastPlan.mode") == "squares":
        zooms.append(_rounded(page.evaluate(_STACK_JS)))
        if zooms[-1]["zoom"] >= page.evaluate("map.getMaxZoom()"):
            break  # a cap this low draws squares at every zoom
        page.evaluate("void map.setZoom(map.getZoom() + 1, {animate: false})")
        page.wait_for_timeout(600)
    page.evaluate(f"void map.setZoom({HOVER_ZOOM}, {{animate: false}})")
    page.wait_for_timeout(600)
    (artifact,) = artifacts
    out = {
        "csv": csv,
        "street_artifact": artifact,
        "render_cap": 40_000 if cap is None else cap,
        "panos": page.evaluate("totalInMode"),
        "streets": page.evaluate("streetController.layer.getLayers().length"),
        "zooms": zooms,
        "swap_ms": describe(page.evaluate(_SWAP_JS, N_SWAPS), 1),
        "hover_zoom": HOVER_ZOOM,
        "hover_ms": describe(page.evaluate(_HOVER_JS, N_HOVERS), 2),
    }
    page.context.close()
    return out


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--city", action="append", required=True, metavar="LABEL=CSV[:CAP]")
    ap.add_argument("--out", help="JSON output (default: stdout)")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    cities = " ".join(f"--city {c}" for c in args.city)
    doc = {
        "generated_by": (
            f"python scripts/measure_street_stack.py"
            f" --data-dir {_portable(os.path.abspath(args.data_dir))} {cities}"
            + (f" --out {os.path.relpath(args.out, _PROJECT_ROOT)}" if args.out else "")
        ),
        "commit": _git("rev-parse", "HEAD"),
        "www_tree": _git("rev-parse", "HEAD:www"),
        "www_dirty": bool(_git("status", "--porcelain", "--", "www")),
        "platform": f"{platform.system()} {platform.release()} {platform.machine()}",
        "viewport": VIEWPORT,
        "cities": {},
    }
    httpd, base = _serve(os.path.join(_PROJECT_ROOT, "www"))
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            doc["chromium"] = browser.version
            for spec in args.city:
                label, _, rest = spec.partition("=")
                csv, _, cap = rest.partition(":")
                doc["cities"][label] = _measure(
                    browser, base, args.data_dir, csv, int(cap) if cap else None
                )
            browser.close()
    finally:
        httpd.shutdown()

    text = json.dumps(doc, indent=1) + "\n"
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
