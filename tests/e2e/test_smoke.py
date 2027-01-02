"""Browser end-to-end smoke test for the static frontend (issue #124).

Automates the manual 2026-07-10 browser verification (#92 task 2): serves
``www/`` locally, intercepts the frontend's data fetches with the committed
synthetic fixture (``tests/e2e/fixture``, built by ``build_fixture.py``),
and drives real headless Chromium across the full render path.

This is a SEPARATE, non-blocking job — marked ``e2e`` and excluded from the fast
``pytest`` run (see pyproject ``addopts``); the e2e CI job opts back in with
``-m e2e``. It needs ``pytest-playwright`` + a Chromium install, so we skip the
whole module cleanly when the plugin isn't present (e.g. the fast job).

Assertions (seeded from the manual run):
  * overview draws rectangles; no ``Infinity``/``NaN``/epoch in any popup (B1–B4)
  * provider toggle works and persists via ``?provider=``
  * city page: Chart.js canvas renders; snapshot ``<select>`` on a multi-run city
  * 0-pano city shows ``—``, not the Unix epoch date (#122 / #69)
  * road-walk street coverage renders from the sidecar manifest, opening on the
    fractional ramp; a city with no walk renders none, silently (#155)
  * that coverage renders into the legend, the layer control and the
    bottom-right chart stack, all keyboard-operable (#104)
  * street coverage is discoverable from the site root: the shared header, the
    streets.html listing, the "Street coverage" overview metric, and the
    always-on popup line
  * console/page-error clean on both pages and providers
"""

import csv
import functools
import gzip
import http.server
import json
import math
import os
import re
import socketserver
import threading
import time
from datetime import UTC, date, datetime

import pytest

pytest.importorskip("pytest_playwright")
from playwright.sync_api import Page, expect  # noqa: E402

from tests.e2e import build_fixture as bf  # noqa: E402

pytestmark = pytest.mark.e2e

HERE = os.path.dirname(os.path.abspath(__file__))
WWW_DIR = os.path.join(os.path.dirname(os.path.dirname(HERE)), "www")
FIXTURE_DIR = os.path.join(HERE, "fixture")

# Latest-run csv.gz filenames the fixture emits (see build_fixture.py).
ALPHA_LATEST = "alpha-city--alphastate--testland_width_100_height_100_step_20_2026-04-15.csv.gz"
# Alpha City's Mapillary series — the fixture's one two-provider city, which
# the pivoted grid/streets tables (#250) need in order to render a Δ at all.
ALPHA_MAPILLARY_LATEST = (
    "alpha-city--alphastate--testland_width_100_height_100_step_20_mapillary_2026-04-15.csv.gz"
)
# ...its Panoramax series (#334) and its KartaView one (#354), which together
# make Alpha City the fixture's FOUR-provider city: every provider in
# naming.KNOWN_PROVIDERS, which is what production carries and therefore the
# widest row the pivoted tables are asked to render. Keeping those two counts
# equal is enforced in the fast suite by tests/test_e2e_fixture.py.
ALPHA_PANORAMAX_LATEST = (
    "alpha-city--alphastate--testland_width_100_height_100_step_20_panoramax_2026-04-15.csv.gz"
)
ALPHA_KARTAVIEW_LATEST = (
    "alpha-city--alphastate--testland_width_100_height_100_step_20_kartaview_2026-04-15.csv.gz"
)
# The OK panoramas in that run (build_fixture.py). Panoramax ids are UUIDs,
# which is what its viewer permalink is addressed by.
ALPHA_PANORAMAX_PANO_IDS = (
    "599c8ad1-3a21-4311-9179-82e31ed23d32",
    "13662235-dd09-4207-a2cc-530f0b908190",
)
ZERO_CITY = "zero-city--zerostate--testland_width_100_height_100_step_20_2026-04-15.csv.gz"
# The published diff detail between Alpha City's two runs (real compute_run_diff
# output: one pano_added row), fetched by the city page's change overlay.
ALPHA_DIFF = "alpha-city--alphastate--testland_diff_2026-01-15_to_2026-04-15.csv.gz"
# Core City, the one fixture city dense enough for a best area (#493): its GSV
# walk has a square and its Mapillary walk, on the same streets, has none.
CORE_LATEST = "core-city--corestate--testland_width_2550_height_2550_step_20_2026-04-15.csv.gz"
CORE_MAPILLARY_LATEST = (
    "core-city--corestate--testland_width_2550_height_2550_step_20_mapillary_2026-04-15.csv.gz"
)
CORE_COVERAGE = (
    "core-city--corestate--testland_width_2550_height_2550_step_20"
    "_streetwalk_sp85_2026-04-15_coverage.json.gz"
)
# Alpha City's harvested capture-history summary (#109), which the aggregate
# names on Alpha's GSV block only.
ALPHA_HISTORY_JSON = (
    "alpha-city--alphastate--testland_width_100_height_100_step_20_gsv_history_2026-04-10.json.gz"
)

# Substrings of expected third-party console noise to ignore (analytics/CDN),
# so "console clean" tracks OUR code, not the network environment. The
# grid-attribution streets artifact is optional by design (issue #24) — the
# fixture has none, so the browser logs a 404 console.error for the
# "_streets.json.gz" fetch that street-coverage.js handles as a silent no-op.
# The streetwalk manifest is NOT in this list: it is rebuilt with the aggregate
# in production, so it always exists and must never 404 (the fixture ships one).
_IGNORABLE_CONSOLE = (
    "favicon",
    "googletagmanager",
    "gtag",
    "google-analytics",
    "doubleclick",
    "_streets.json.gz",
)


@pytest.fixture(scope="session")
def base_url():
    """Serve www/ over http on an ephemeral port for the whole session."""
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=WWW_DIR)

    class QuietServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    httpd = QuietServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture(scope="session")
def dense_cities(tmp_path_factory):
    """Two cities over the city map's RENDER_CAP (issue #77), written once per session.

    Too big to commit, so ``build_fixture.write_dense_city`` writes them into a temp
    dir that the route handler below serves after the committed fixture. Neither is
    in the committed aggregate: each is opened by ``?file=`` alone.
    """
    from tests.e2e.build_fixture import write_dense_city

    out = str(tmp_path_factory.mktemp("dense-cities"))
    return {
        "dir": out,
        "gsv": write_dense_city(out, 60_000),
        "census": write_dense_city(out, 45_000, provider="mapillary", n_flat_only=2_000),
    }


# What the page's columns and Leaflet itself say about its panos, by brute force:
# never through the page's index, planner, or its own record of what it drew
# (`drawn`). Functions, so they read the page's state when called.
_PANOS_JS = """window.__panos = {
  // Ids in the imagery mode, optionally of one year.
  ids: (year = null) => [...panoCols.year.keys()].filter((id) =>
    (showAllGsv || panoCols.official[id] === 1) && (year == null || panoCols.year[id] === year)),
  at: (id) => L.latLng(panoCols.lat[id], panoCols.lon[id]),
  year: (m) => panoCols.year[m.options.panoIdx],
  // The pano markers Leaflet holds on the map, in the order they were added.
  dots: () => {
    const out = [];
    map.eachLayer((l) => { if (l.options.panoIdx != null) out.push(l); });
    return out;
  },
};"""


@pytest.fixture(autouse=True)
def route_fixture_data(page: Page, dense_cities):
    """Fulfill every data fetch from the committed fixture (or the dense cities).

    The frontend hardcodes the production data host (STREETSCAPE_DATA_BASE_URL); rather
    than change prod code, we intercept ``**/streetscape-tracker/data/**`` and serve the
    fixture bytes RAW (no Content-Encoding: gzip) so the page's own pako /
    DecompressionStream("gzip") does the decompression, exactly as in prod.
    """

    def handler(route):
        filename = route.request.url.split("/data/")[-1].split("?")[0]
        path = os.path.join(FIXTURE_DIR, filename)
        if not os.path.isfile(path):
            path = os.path.join(dense_cities["dir"], filename)
        if not os.path.isfile(path):
            route.fulfill(status=404, body=b"not in fixture")
            return
        with open(path, "rb") as f:
            body = f.read()
        route.fulfill(
            status=200,
            body=body,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(body)),
                "Access-Control-Allow-Origin": "*",
            },
        )

    page.route("**/streetscape-tracker/data/**", handler)
    page.add_init_script(_PANOS_JS)
    yield


def _is_ignorable_console(msg) -> bool:
    """Match ignorables against the message text AND its source URL: network
    failures log a generic "Failed to load resource: ... 404" text, so the
    offending URL (e.g. the optional _streets.json.gz fetch) only appears in
    msg.location."""
    url = (msg.location or {}).get("url", "")
    return any(s in msg.text or s in url for s in _IGNORABLE_CONSOLE)


def _capture_errors(page: Page):
    """Attach console-error + pageerror listeners; return the collected list."""
    errors = []
    page.on("pageerror", lambda exc: errors.append(f"pageerror: {exc}"))
    page.on(
        "console",
        lambda msg: (
            errors.append(f"console.{msg.type}: {msg.text}")
            if msg.type == "error" and not _is_ignorable_console(msg)
            else None
        ),
    )
    return errors


# Counts non-transparent pixels on a named Leaflet pane's canvas. city.js
# creates the map with `preferCanvas`, so both the street overlay and the diff
# overlay draw onto their pane's own canvas instead of SVG paths — "did it
# render?" has to be asked in pixels. Yields 0 when the pane or its canvas is
# absent.
def _pane_ink_js(pane: str) -> str:
    return f"""
      const c = document.querySelector('.leaflet-pane.leaflet-{pane}-pane canvas');
      if (!c || !c.width || !c.height) return 0;
      const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
      let n = 0;
      for (let i = 3; i < d.length; i += 4) if (d[i] > 0) n++;
      return n;
    """


_STREET_INK_JS = _pane_ink_js("streetCoverage")


def _street_pane_ink(page: Page) -> int:
    """Non-transparent pixel count on the street-coverage pane canvas."""
    return page.evaluate("() => {" + _STREET_INK_JS + "}")


def _expect_pane_ink(page: Page, pane: str, *, drawn: bool):
    """Wait for a pane's canvas to be drawn / cleared (Leaflet's canvas
    renderer clears on the next animation frame, so poll)."""
    page.wait_for_function(
        "(want) => { const ink = (() => {" + _pane_ink_js(pane) + "})(); "
        "return want ? ink > 0 : ink === 0; }",
        arg=drawn,
    )


def _expect_street_ink(page: Page, *, drawn: bool):
    """Wait for the street overlay to be drawn / cleared.

    Leaflet's canvas renderer clears on the next animation frame, so toggling a
    layer off is not synchronous with the click — poll instead of sampling once.
    """
    page.wait_for_function(
        "(want) => { const ink = (() => {"
        + _STREET_INK_JS
        + "})(); return want ? ink > 0 : ink === 0; }",
        arg=drawn,
    )


def test_overview_renders_without_infinity_or_nan(page: Page, base_url):
    errors = _capture_errors(page)
    page.goto(f"{base_url}/index.html")

    # The GSV cities (Alpha, Core and the 0-pano Zero City) each draw a rectangle. A B1–B4
    # crash on the 0-pano city would abort rendering before this succeeds.
    rects = page.locator("path.leaflet-interactive")
    expect(rects).to_have_count(3)

    # Every popup must be free of the Infinity%/NaN/epoch-date bugs. Open one
    # at a time (close between) so the popup locator stays unambiguous.
    popup = page.locator(".leaflet-popup-content")
    for i in range(rects.count()):
        # Not a click: making room for one popup can pan the next city away.
        page.evaluate("(i) => openCityPopup(mapRectangles[i])", i)
        expect(popup).to_have_count(1)
        text = popup.inner_text()
        for bad in ("Infinity", "NaN", "1969", "1970"):
            assert bad not in text, f"popup {i} contained {bad!r}:\n{text}"
        page.evaluate("() => map.closePopup()")
        expect(popup).to_have_count(0)

    assert errors == []


def test_provider_toggle_persists_via_query_param(page: Page, base_url):
    page.goto(f"{base_url}/index.html")
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)  # gsv default

    page.locator('input[name="provider"][value="mapillary"]').check()
    page.wait_for_url("**provider=mapillary**")
    # Three cities again, but not the same three: Zero City (gsv only) drops
    # out and Map Ville (no gsv) comes in. The
    # provider sets OVERLAP but are not equal, which is what makes the toggle
    # observable at all — Alpha City and Core City are collected by both.
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)

    # The choice survives a reload (persisted in the URL, re-read on load).
    page.reload()
    expect(page.locator('input[name="provider"][value="mapillary"]')).to_be_checked()
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)


def test_metric_toggle_recolors_and_persists_via_query_param(page: Page, base_url):
    errors = _capture_errors(page)
    page.goto(f"{base_url}/index.html")
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)
    legend = page.locator("#legend")
    expect(legend).to_have_attribute("aria-label", "Median age legend")  # default

    page.locator('input[name="metric"][value="coverage"]').check()
    page.wait_for_url("**metric=coverage**")
    # Same cities, recolored: legend switches to coverage deciles, and the
    # popup's always-on coverage line renders a percentage (no NaN/Infinity).
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)
    expect(legend).to_have_attribute("aria-label", "Coverage legend")
    page.locator("path.leaflet-interactive").first.click(force=True)
    popup = page.locator(".leaflet-popup-content")
    expect(popup).to_have_count(1)
    expect(popup.locator("dt").first).to_have_text("Coverage")
    expect(popup.locator("dd").first).to_have_text(re.compile(r"^\d+\.\d%$"))
    page.keyboard.press("Escape")

    # The choice survives a reload (persisted in the URL, re-read on load).
    page.reload()
    expect(page.locator('input[name="metric"][value="coverage"]')).to_be_checked()
    expect(legend).to_have_attribute("aria-label", "Coverage legend")

    assert errors == []


def test_legend_range_filter_slider(page: Page, base_url):
    """The legend's min-max range slider filters (dims) out-of-range buckets,
    persists via ?filter=, and the bars snap the range to one bucket."""
    errors = _capture_errors(page)
    # Coverage metric: the slider span is always the full 10 deciles.
    page.goto(f"{base_url}/index.html?metric=coverage")
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)

    # Keyboard on the max thumb: 9 -> 8 activates a 0-8 decile filter.
    hi = page.locator("#legend-slider-hi")
    expect(hi).to_be_visible()
    hi.focus()
    page.keyboard.press("ArrowLeft")
    page.wait_for_url("**filter=0-8**")
    expect(page.locator("#legend-filter-label")).to_have_text("0–90%")
    # Exactly the 90-100% bar falls outside the range and dims.
    expect(page.locator("button.legend-column.dimmed")).to_have_count(1)

    # A click on a bar snaps the filter to that single bucket...
    page.locator('button.legend-column[data-bucket="0"]').click()
    page.wait_for_url("**filter=0-0**")
    expect(page.locator("#legend-filter-label")).to_have_text("0–10%")
    expect(page.locator("button.legend-column.dimmed")).to_have_count(9)
    # ...and a second click on the sole-selected bar clears the filter.
    page.locator('button.legend-column[data-bucket="0"]').click()
    expect(page.locator("button.legend-column.dimmed")).to_have_count(0)
    assert "filter=" not in page.url
    expect(page.locator("#legend-filter-label")).to_have_text("")

    # A URL-supplied filter is pre-applied on load.
    page.goto(f"{base_url}/index.html?metric=coverage&filter=3-7")
    expect(page.locator("#legend-filter-label")).to_have_text("30–80%")
    expect(page.locator("button.legend-column.dimmed")).to_have_count(5)

    # Dragging the filled window itself slides it, width preserved:
    # 3-7 dragged two deciles right becomes 5-9.
    slider_box = page.locator("#legend .legend-slider").bounding_box()
    fill_box = page.locator("#legend-slider-fill").bounding_box()
    per_decile = slider_box["width"] / 9
    x = fill_box["x"] + fill_box["width"] / 2
    y = fill_box["y"] + fill_box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 2 * per_decile, y, steps=8)
    page.mouse.up()
    page.wait_for_url("**filter=5-9**")
    expect(page.locator("#legend-filter-label")).to_have_text("50–100%")
    expect(page.locator("button.legend-column.dimmed")).to_have_count(5)

    assert errors == []


def test_city_page_multirun_gsv_renders_chart_and_snapshot_select(page: Page, base_url):
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")

    # Chart.js canvas is present and laid out (non-zero size).
    canvas = page.locator("#temporal-plot")
    expect(canvas).to_be_visible()
    box = canvas.bounding_box()
    assert box and box["width"] > 0 and box["height"] > 0

    # Multi-run city → snapshot <select>, one <option> per run (2), filtered to
    # the active (GSV) provider.
    select = page.locator("#run-select")
    expect(select).to_be_visible()
    expect(select.locator("option")).to_have_count(2)

    assert errors == []


def _record_requests(page: Page):
    """Every request URL the page makes, in order."""
    urls = []
    page.on("request", lambda req: urls.append(req.url))
    return urls


def test_city_page_shows_the_harvested_capture_history(page: Page, base_url):
    """Issue #109: the legend's capture-history section, from the summary JSON."""
    errors = _capture_errors(page)
    requests = _record_requests(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")

    canvas = page.locator("#capture-history-chart")
    expect(canvas).to_be_visible()
    # A Chart.js instance on the canvas, not a nonzero box: a bare <canvas>
    # lays out at 300x150 whether or not anything drew on it, which the
    # visibility check above already covers. Polled in the page rather than
    # read once through the locator, because updateLegend swaps the legend's
    # innerHTML on repaint and a canvas replaced between two one-shot reads is
    # gone by the second (issue #458).
    page.wait_for_function(
        """() => {
            const canvas = document.querySelector("#capture-history-chart");
            return !!canvas && !!Chart.getChart(canvas);
        }"""
    )

    legend = page.locator(".legend")
    expect(legend).to_contain_text("across 4 years")
    expect(legend).to_contain_text("unpublished")  # the caveat, verbatim
    # The impossible 2611 date was dropped by the summary AND reported.
    expect(legend).to_contain_text("1 capture date left out")

    # The AT path: the <details> table lists the years WITH imagery.
    page.locator("details.capture-history-table summary").click()
    rows = page.locator("table.capture-history-counts tbody tr")
    expect(rows).to_have_count(4)
    assert "2611" not in page.locator("table.capture-history-counts").inner_text()

    assert sum(url.endswith(ALPHA_HISTORY_JSON) for url in requests) == 1
    assert errors == []


def test_capture_history_chart_is_destroyed_on_every_legend_repaint(page: Page, base_url):
    """Repainting the legend must not leak Chart.js instances (#436 review).

    updateLegend swaps the legend's innerHTML on every map click and year
    toggle; without `previousChart?.destroy()` each repaint strands a Chart
    holding a detached canvas.

    Counts only the capture-history chart's instances, never the page total:
    the street-coverage chart is created AFTER the legend's first paint (it
    waits on the streetwalk manifest and coverage fetches), so a total sampled
    when the canvas first shows can be one short of a total sampled later --
    the race that failed CI with 4 == 3 while no chart leaked.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator("#capture-history-chart")).to_be_visible()

    for _ in range(5):
        page.evaluate("updateLegend()")
    # Exactly one capture-history Chart survives, and it draws on the LIVE canvas.
    assert page.evaluate(
        """() => {
            const live = document.getElementById("capture-history-chart");
            const mine = Object.values(Chart.instances)
                .filter((c) => c.canvas.id === "capture-history-chart");
            return mine.length === 1 && mine[0].canvas === live;
        }"""
    )
    # And no chart on the page, from any repaint path, holds a detached canvas.
    assert page.evaluate(
        "Object.values(Chart.instances).every((c) => document.body.contains(c.canvas))"
    )
    assert errors == []


def test_capture_history_chart_ends_at_the_harvest_year_not_the_viewers(page: Page, base_url):
    """Viewed in 2028, a 2026 harvest's chart still ends at 2026 (#436 review).

    A year after the harvest was never observed, so it gets no (zero) bar.
    """
    page.clock.set_fixed_time("2028-06-01T12:00:00Z")
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator("#capture-history-chart")).to_be_visible()

    labels = page.evaluate(
        "Chart.getChart(document.getElementById('capture-history-chart')).data.labels"
    )
    assert page.evaluate("new Date().getFullYear()") == 2028  # the clock took
    assert labels[0] == "2009"
    assert labels[-1] == "2026", labels
    assert errors == []


def test_city_page_shows_no_capture_history_for_an_unharvested_city(page: Page, base_url):
    """No harvest, no section -- and no fetch at all, so no 404 to log."""
    errors = _capture_errors(page)
    requests = _record_requests(page)
    page.goto(f"{base_url}/city.html?file={ZERO_CITY}")
    expect(page.locator("table.legend-stats")).to_be_visible()  # page finished

    expect(page.locator("#capture-history-chart")).to_have_count(0)
    assert not [url for url in requests if "_gsv_history_" in url]
    assert errors == []


def test_capture_history_is_gated_on_the_provider_not_the_city(page: Page, base_url):
    """Alpha City's Mapillary view: the same city, but not the harvested block."""
    errors = _capture_errors(page)
    requests = _record_requests(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_MAPILLARY_LATEST}")
    expect(page.locator("table.legend-stats")).to_be_visible()  # page finished

    expect(page.locator("#capture-history-chart")).to_have_count(0)
    assert not [url for url in requests if "_gsv_history_" in url]
    assert errors == []


def test_zero_pano_city_shows_dash_not_epoch(page: Page, base_url):
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ZERO_CITY}")

    stats = page.locator("table.legend-stats")
    expect(stats).to_be_visible()
    text = stats.inner_text()
    # The #122 / #69 regression: null oldest/newest dates must render "—", never
    # the Unix epoch from new Date(null).
    assert "—" in text
    for bad in ("1969", "1970"):
        assert bad not in text, f"legend showed epoch date {bad!r}:\n{text}"

    assert errors == []


def _overlay_pane_ink(page: Page) -> int:
    """Non-transparent pixel count on Leaflet's default overlay-pane canvas,
    where the pano dots draw (it is shared with the cyan bounds polygon, so it
    never reaches 0 — callers compare before/after instead)."""
    return page.evaluate("() => {" + _pane_ink_js("overlay") + "}")


def test_city_page_folds_street_coverage_into_the_legend_and_layer_control(page: Page, base_url):
    """
    The road-walk (streetwalk) coverage artifact renders on the city page
    (#155), and since #104 it renders into the page's existing chrome rather
    than a panel of its own: a "Street coverage" section in the main legend, a
    top-left Leaflet layer control (Panoramas + Streets), and the street-type
    chart stacked above the capture-date chart. Alpha City is the only fixture
    city with a walk, so this also proves the manifest lookup found it — the
    artifact filename is NOT derivable from the run filename, which is the
    whole reason the manifest exists.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")

    # One control cluster per job: the old top-left panel is gone, and the
    # section lives inside the main legend.
    section = page.locator(".legend #street-legend-section")
    expect(section).to_be_visible()
    expect(page.locator("#street-coverage-container")).to_have_count(0)

    # Headline reads the streetwalk totals through the key aliasing
    # (edges/edges_any_coverage → segments/covered): 85.1% of street-km covered
    # by length, 2 of 2 edges with some coverage. Stated in the positive — the
    # complement (uncovered_pct_by_length, 14.9) is deliberately NOT quoted.
    headline = section.locator(".street-headline")
    expect(headline).to_contain_text("85.1%")
    expect(headline).to_contain_text("has Google Street View imagery")
    expect(headline).to_contain_text("2 of 2 segments covered")
    # Alpha's default walk is the 'drive' network, named in the header.
    expect(section.locator(".legend-year-header")).to_contain_text("Street coverage · Roads")

    # A fractional artifact opens on the graduated Coverage ramp, not Age. The
    # colour modes are a radiogroup, like the Imagery one above them.
    expect(section.locator('[role="radiogroup"]')).to_have_count(1)
    coverage_btn = page.locator('.street-mode-btn[data-mode="coverage"]')
    age_btn = page.locator('.street-mode-btn[data-mode="age"]')
    expect(coverage_btn).to_have_attribute("aria-checked", "true")
    expect(age_btn).to_have_attribute("aria-checked", "false")
    expect(page.locator("#street-legend")).to_contain_text("partial → full")

    # The edges are drawn into the dedicated pane, which sits BELOW the pano
    # markers (city.js uses preferCanvas, so the lines land on that pane's own
    # canvas rather than as SVG paths — assert pixels, not elements). The exact
    # per-edge ramp colors are unit-tested in www/js/__tests__.
    _expect_street_ink(page, drawn=True)  # pane canvas must not be blank

    # The by-highway chart renders (residential + service) in its own panel,
    # stacked ABOVE the capture-date chart and right-aligned with it.
    chart = page.locator("#street-coverage-chart")
    expect(chart).to_be_visible()
    box = chart.bounding_box()
    assert box and box["width"] > 0 and box["height"] > 0
    chart_box = page.locator("#street-chart-container").bounding_box()
    temporal_box = page.locator("#temporal-plot-container").bounding_box()
    assert chart_box["y"] + chart_box["height"] <= temporal_box["y"], (chart_box, temporal_box)
    chart_right = chart_box["x"] + chart_box["width"]
    temporal_right = temporal_box["x"] + temporal_box["width"]
    assert abs(chart_right - temporal_right) < 2, (chart_box, temporal_box)

    # The stack must not cover the legend's lower sections (where the street
    # section lives): the legend's box ends above the stack, and scrolls.
    stack = page.locator("#bottom-right-panels")
    legend = page.locator(".legend")
    page.wait_for_function(
        "() => document.querySelector('.legend').getBoundingClientRect().bottom"
        " <= document.getElementById('bottom-right-panels').getBoundingClientRect().top"
    )
    section.scroll_into_view_if_needed()
    section_box = section.bounding_box()
    assert section_box["y"] + section_box["height"] <= stack.bounding_box()["y"] + 1
    assert legend.bounding_box()["height"] > 0

    # The layer control: expanded (never hover-to-open, which keyboard and
    # touch users lose), below the fixed header, Panoramas then Streets.
    ctl = page.locator(".leaflet-control-layers")
    expect(ctl).to_have_count(1)
    expect(ctl).to_be_visible()
    expect(ctl).to_have_class(re.compile(r"\bleaflet-control-layers-expanded\b"))
    expect(ctl).to_have_attribute("aria-label", "Map layers")
    boxes = ctl.locator("input.leaflet-control-layers-selector")
    expect(boxes).to_have_count(2)
    expect(boxes.nth(0)).to_be_checked()
    expect(boxes.nth(1)).to_be_checked()
    labels = [t.strip() for t in ctl.locator("label").all_inner_texts()]
    assert labels == ["Panoramas", "Streets"], labels
    header_bottom = page.locator(".site-header").bounding_box()
    header_bottom = header_bottom["y"] + header_bottom["height"]
    assert ctl.bounding_box()["y"] >= header_bottom

    # Streets toggles from the KEYBOARD, both ways.
    streets_cb = ctl.locator("label", has_text="Streets").locator("input")
    streets_cb.focus()
    page.keyboard.press("Space")
    expect(streets_cb).not_to_be_checked()
    _expect_street_ink(page, drawn=False)
    page.keyboard.press("Space")
    expect(streets_cb).to_be_checked()
    _expect_street_ink(page, drawn=True)

    # Panoramas goes through the reconcile model. The dots share the overlay
    # pane's canvas with the bounds polygon, so assert a DROP, then recovery.
    before = _overlay_pane_ink(page)
    assert before > 0
    pano_cb = ctl.locator("label", has_text="Panoramas").locator("input")
    pano_cb.uncheck()
    page.wait_for_function(
        "(b) => (() => {" + _pane_ink_js("overlay") + "})() < b",
        arg=before,
    )
    pano_cb.check()
    page.wait_for_function(
        "(b) => (() => {" + _pane_ink_js("overlay") + "})() >= b",
        arg=before,
    )

    # Switching to Age keeps the overlay alive (the median-age alias path).
    age_btn.click()
    expect(page.locator('.street-mode-btn[data-mode="age"]')).to_have_attribute(
        "aria-checked", "true"
    )
    expect(page.locator('.street-mode-btn[data-mode="coverage"]')).to_have_attribute(
        "aria-checked", "false"
    )
    expect(page.locator("#street-legend")).to_contain_text("newer → older")
    _expect_street_ink(page, drawn=True)

    # "Highlight gaps" from the keyboard: the legend rebuilds on every change,
    # and focus must land back on the checkbox rather than drop to <body>. The
    # no-coverage chip flips to the highlight red and back; the overlay stays
    # drawn throughout.
    gaps = page.locator("#street-gaps-toggle")
    expect(gaps).not_to_be_checked()
    gaps.focus()
    page.keyboard.press("Space")
    expect(page.locator("#street-gaps-toggle")).to_be_checked()
    assert page.evaluate("document.activeElement.id") == "street-gaps-toggle"
    expect(page.locator("#street-legend i.dashed")).to_have_attribute(
        "style", re.compile("#ff5252")
    )
    _expect_street_ink(page, drawn=True)
    page.keyboard.press("Space")
    expect(page.locator("#street-gaps-toggle")).not_to_be_checked()
    assert page.evaluate("document.activeElement.id") == "street-gaps-toggle"
    expect(page.locator("#street-legend i.dashed")).to_have_attribute(
        "style", re.compile("#9aa3ad")
    )
    _expect_street_ink(page, drawn=True)

    # The chart panel collapses on its own, like the capture-date one.
    toggle = page.locator("#street-chart-toggle")
    toggle.click()
    expect(page.locator("#street-chart-container")).to_have_class(re.compile(r"\bcollapsed\b"))
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(chart).to_be_hidden()
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(chart).to_be_visible()

    assert errors == []


# A client point on a street that the pano dots' canvas covers, and what is under
# the pointer there: the longest drawn street's midpoint, over bare map.
_STREET_POINT_JS = """() => {
  let best = null;
  streetController.layer.eachLayer((l) => {
    const [a, b] = l.getLatLngs().flat(Infinity);
    const length = a.distanceTo(b);
    if (!best || length > best.length) best = { a, b, length, highway: l.feature.properties.highway };
  });
  const mid = L.latLng((best.a.lat + best.b.lat) / 2, (best.a.lng + best.b.lng) / 2);
  const p = map.latLngToContainerPoint(mid);
  const box = map.getContainer().getBoundingClientRect();
  const x = box.left + p.x, y = box.top + p.y;
  const pane = document.elementFromPoint(x, y).closest(".leaflet-pane")?.className ?? "none";
  return { x, y, pane, highway: best.highway };
}"""


# A whole-pixel client point on that street's drawn line near its middle, but more than
# 0.7 px from its centre: on a 3 px line, off a 1 px one.
_STREET_EDGE_JS = """([x, y]) => {
  const box = map.getContainer().getBoundingClientRect();
  let best = null;
  streetController.layer.eachLayer((l) => {
    const [a, b] = l.getLatLngs().flat(Infinity);
    const length = a.distanceTo(b);
    if (!best || length > best.length) best = { a, b, length };
  });
  const [a, b] = [best.a, best.b].map((p) => map.latLngToLayerPoint(p));
  for (let dx = -4; dx <= 4; dx++) for (let dy = -4; dy <= 4; dy++) {
    const at = [Math.round(x) + dx, Math.round(y) + dy];
    const p = map.containerPointToLayerPoint([at[0] - box.left, at[1] - box.top]);
    const d = L.LineUtil.pointToSegmentDistance(p, a, b);
    if (d > 0.7 && d < 1.4) return at;
  }
  return null;
}"""


def test_hovering_a_street_opens_its_tooltip_under_the_dots(page: Page, base_url):
    """A street says its type and coverage on hover, though the dots' canvas is on top.

    The canvas of the pano dots (and, while it is shown, the one of the change
    dots) lies over the street pane and takes every pointer event, so the
    tooltip bound to each street never opened.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator("#street-legend-section")).to_be_visible()
    page.wait_for_function("streetController !== null")
    _expect_street_ink(page, drawn=True)
    tooltip = page.locator(".leaflet-tooltip")

    def hover(pane):
        at = page.evaluate(_STREET_POINT_JS)
        assert f"leaflet-{pane}-pane" in at["pane"], at  # precondition: another canvas on top
        page.mouse.move(at["x"] - 1, at["y"])
        page.mouse.move(at["x"], at["y"])
        expect(tooltip).to_have_text(re.compile(rf"^{at['highway']} · covered \d+%"))

    hover("overlay")

    # Under the legend, a street is not under the pointer.
    legend = page.locator(".legend").bounding_box()
    x, y = legend["x"] + 20, legend["y"] + 20
    at = page.evaluate(_STREET_POINT_JS)
    page.evaluate(f"void map.panBy([{at['x'] - x}, {at['y'] - y}], {{animate: false}})")
    page.mouse.move(x - 1, y)
    page.mouse.move(x, y)
    page.wait_for_timeout(100)
    expect(tooltip).to_have_count(0)
    page.evaluate(f"void map.panBy([{x - at['x']}, {y - at['y']}], {{animate: false}})")

    page.locator("#diff-overlay-btn").click()
    _expect_pane_ink(page, "diffOverlay", drawn=True)
    hover("diffOverlay")

    # Off the map altogether.
    page.mouse.move(5, 5)
    expect(tooltip).to_have_count(0)

    # With the layer off there is nothing to name.
    page.get_by_label("Streets", exact=True).uncheck()
    at = page.evaluate(_STREET_POINT_JS)
    page.mouse.move(at["x"], at["y"])
    page.wait_for_timeout(100)
    expect(tooltip).to_have_count(0)
    assert errors == []


def test_city_page_street_section_names_the_broad_network(page: Page, base_url):
    """
    ``?network=all_public`` draws the broad walk, and the legend header says
    so — a different street-km denominator, which the reader must be told.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}&network=all_public")

    section = page.locator(".legend #street-legend-section")
    expect(section).to_be_visible()
    expect(section.locator(".legend-year-header")).to_contain_text("Roads + paths")
    expect(section.locator(".street-headline")).to_contain_text("85.1%")
    _expect_street_ink(page, drawn=True)

    assert errors == []


def _serve_without_best_area(page: Page) -> None:
    """Serve the fixture's walks as they were before #510: with no ``best_area``
    block in the manifest or in any coverage artifact. This is what production
    publishes until that is deployed and backfilled."""

    def handler(route):
        filename = route.request.url.split("/data/")[-1].split("?")[0]
        with gzip.open(os.path.join(FIXTURE_DIR, filename), "rt", encoding="utf-8") as f:
            payload = json.load(f)
        if "walks" in payload:
            removed = [walk.pop("best_area", None) for walk in payload["walks"]]
        else:
            removed = [payload["properties"]["metadata"].pop("best_area", None)]
        assert any(removed), f"{filename} carried no best_area, so nothing was taken away"
        route.fulfill(
            status=200,
            body=gzip.compress(json.dumps(payload).encode()),
            headers={"Access-Control-Allow-Origin": "*"},
        )

    page.route("**/streetscape-tracker/data/streetwalks.json.gz", handler)
    page.route("**/streetscape-tracker/data/*_coverage.json.gz", handler)


# The best-area outlines on the map, as [[south, west], [north, east]] pairs.
# `map` is city.js's top-level const, so it is in scope for page.evaluate.
_BEST_AREA_RECTS_JS = """() => {
  const found = [];
  map.eachLayer((l) => {
    if (l instanceof L.Rectangle && l.options.pane === "bestArea") {
      const b = l.getBounds();
      found.push([[b.getSouth(), b.getWest()], [b.getNorth(), b.getEast()]]);
    }
  });
  return found;
}"""


def test_city_page_outlines_the_best_area_and_toggles_it(page: Page, base_url):
    """#493: the walk's largest well-covered square is drawn where the artifact
    says it is, from one checkbox in the one layer control, and the one legend
    says in words what the outline shows."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={CORE_LATEST}")
    section = page.locator(".legend #street-legend-section")
    expect(section).to_be_visible()

    with gzip.open(os.path.join(FIXTURE_DIR, CORE_COVERAGE), "rt", encoding="utf-8") as f:
        west, south, east, north = json.load(f)["properties"]["metadata"]["best_area"]["bounds"]
    assert page.evaluate(_BEST_AREA_RECTS_JS) == [[[south, west], [north, east]]]

    line = section.locator(".street-best-area")
    expect(line).to_contain_text("Best area: 2 km")
    expect(line).to_contain_text("100.0% of 49.0 km of street covered")
    expect(line).to_contain_text("64.6% captured within 2 years")
    expect(line.locator("i.best-area")).to_have_count(1)

    ctl = page.locator(".leaflet-control-layers")
    expect(ctl).to_have_count(1)
    assert [t.strip() for t in ctl.locator("label").all_inner_texts()] == [
        "Panoramas",
        "Streets",
        "Best area",
    ]
    # On by default, and toggled from the keyboard without touching the streets.
    box = ctl.locator("label", has_text="Best area").locator("input")
    expect(box).to_be_checked()
    box.focus()
    page.keyboard.press("Space")
    expect(box).not_to_be_checked()
    assert page.evaluate(_BEST_AREA_RECTS_JS) == []
    _expect_street_ink(page, drawn=True)
    page.keyboard.press("Space")
    expect(box).to_be_checked()
    assert len(page.evaluate(_BEST_AREA_RECTS_JS)) == 1

    # The line is re-derived with the rest of the section on a legend rebuild.
    page.locator('.street-mode-btn[data-mode="age"]').click()
    expect(page.locator(".street-best-area")).to_contain_text("Best area: 2 km")

    assert errors == []


@pytest.mark.parametrize(
    ("run", "words"),
    [(CORE_MAPILLARY_LATEST, "none ≥ 90%"), (ALPHA_LATEST, "no urban area")],
)
def test_city_page_says_why_there_is_no_best_area(page: Page, base_url, run, words):
    """A walk with no square gets the reason in the legend, and neither an
    outline nor a checkbox that would toggle nothing."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={run}")
    line = page.locator(".legend .street-best-area")
    expect(line).to_contain_text(f"Best area: {words}")
    expect(line.locator("i.best-area")).to_have_count(0)
    assert page.evaluate(_BEST_AREA_RECTS_JS) == []
    expect(page.locator(".leaflet-control-layers label")).to_have_count(2)
    assert errors == []


def test_city_page_without_a_best_area_block_renders_as_before(page: Page, base_url):
    """An artifact written before #510: no line, no outline, no checkbox."""
    _serve_without_best_area(page)
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={CORE_LATEST}")
    section = page.locator(".legend #street-legend-section")
    expect(section).to_be_visible()
    expect(section.locator(".street-headline")).to_contain_text("80.6%")
    expect(section).not_to_contain_text(re.compile("best area", re.I))
    assert page.evaluate(_BEST_AREA_RECTS_JS) == []
    assert [t.strip() for t in page.locator(".leaflet-control-layers label").all_inner_texts()] == [
        "Panoramas",
        "Streets",
    ]
    assert errors == []


# The legend never yields below this (city.js LEGEND_MIN_HEIGHT_PX) while it
# has that much content; the bottom-right stack yields instead (#104 review).
_LEGEND_FLOOR_PX = 160

# The smallest expanded street-chart body (city.js STREET_CHART_MIN_BODY_PX).
_STREET_CHART_MIN_BODY_PX = 84

# The street-chart wrap height street-coverage.js computes for N street types
# (`types × 30 + 44`). 17 is what an `all_public` walk carries.
_TALL_CHART_ROWS = 17

_LEGEND_CLEAR_OF_STACK_JS = (
    "() => document.querySelector('.legend').getBoundingClientRect().bottom"
    " <= document.getElementById('bottom-right-panels').getBoundingClientRect().top"
)


@pytest.mark.parametrize("viewport", [(1440, 900), (1280, 720)], ids=["1440x900", "1280x720"])
def test_a_tall_street_chart_never_covers_the_legend(page: Page, base_url, viewport):
    """
    The bottom-right stack yields to the legend, never the reverse (#104
    review, finding 1). The fixture's walk has 2 street types; a broad
    ``all_public`` walk has 17, and at that height the old fit let the legend
    keep its 160px floor UNDER the stack (0px of it visible at 1440×900). The
    chart's wrap is grown to the 17-row height the JS computes, and then: the
    legend still ends above the stack with at least its floor, the chart body
    scrolls rather than growing (its last row reachable), and a legend control
    is the topmost element at its own centre — which is what "not covered"
    means to a pointer.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator(".legend #street-legend-section")).to_be_visible()
    expect(page.locator("#street-coverage-chart")).to_be_visible()

    page.evaluate(
        "(rows) => { document.getElementById('street-chart-wrap').style.height ="
        " `${rows * 30 + 44}px`; }",
        _TALL_CHART_ROWS,
    )
    # The stack's ResizeObserver refits on the next frame: wait for the body
    # to have been capped (it scrolls) rather than for any fixed time.
    page.wait_for_function(
        "() => { const b = document.getElementById('street-chart-body');"
        " return b.scrollHeight > b.clientHeight + 1; }"
    )
    page.wait_for_function(_LEGEND_CLEAR_OF_STACK_JS)
    assert page.locator(".legend").bounding_box()["height"] >= _LEGEND_FLOOR_PX - 1

    # Every row is still reachable, by scrolling inside the chart's own panel.
    reach = page.evaluate(
        "() => { const b = document.getElementById('street-chart-body');"
        " b.scrollTop = b.scrollHeight;"
        " return {top: b.scrollTop, client: b.clientHeight, full: b.scrollHeight}; }"
    )
    assert reach["top"] > 0 and reach["top"] + reach["client"] >= reach["full"] - 1, reach

    # The legend's street controls are on top where they are drawn.
    gaps = page.locator("#street-gaps-toggle")
    gaps.scroll_into_view_if_needed()
    hit = page.evaluate(
        "() => { const e = document.getElementById('street-gaps-toggle');"
        " const r = e.getBoundingClientRect();"
        " return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2) === e; }"
    )
    assert hit, "the Highlight-gaps checkbox is covered at its own centre"
    gaps.click(timeout=5000)
    expect(page.locator("#street-gaps-toggle")).to_be_checked()
    page.wait_for_function(_LEGEND_CLEAR_OF_STACK_JS)

    assert errors == []


def test_the_street_chart_starts_collapsed_when_not_even_one_row_fits(page: Page, base_url):
    """
    With less room below the legend's floor than one chart row, the street
    chart starts collapsed and its header says why (#104 review) — never a
    silent collapse, and never persisted: it describes this screen, not a
    preference. Expanding it anyway is honoured with at least one row of body
    (never a padding-only sliver under a "–" button), and still never covers
    the legend: the stack caps and scrolls the rest.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1280, "height": 520})
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator(".legend #street-legend-section")).to_be_visible()

    container = page.locator("#street-chart-container")
    toggle = page.locator("#street-chart-toggle")
    title = page.locator("#street-chart-title")
    expect(container).to_have_class(re.compile(r"\bcollapsed\b"))
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(title).to_contain_text("collapsed to fit this screen")
    stored = page.evaluate("localStorage.getItem('streetscape-street-chart-collapsed')")
    assert stored is None, stored
    page.wait_for_function(_LEGEND_CLEAR_OF_STACK_JS)

    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(title).to_have_text("Coverage by street type (km)")
    stored = page.evaluate("localStorage.getItem('streetscape-street-chart-collapsed')")
    assert stored == "0", stored
    page.wait_for_function(_LEGEND_CLEAR_OF_STACK_JS)
    # One row's worth of body (city.js STREET_CHART_MIN_BODY_PX), not padding.
    page.wait_for_function(
        "(min) => document.getElementById('street-chart-body').clientHeight >= min",
        arg=_STREET_CHART_MIN_BODY_PX,
    )

    assert errors == []


def test_a_capped_stack_scrolls_rather_than_clipping_its_panels(page: Page, base_url):
    """
    Below about 500px of viewport even the capture-date panel does not fit
    under the legend's floor, so the whole stack caps itself (#104 final
    review). It must SCROLL: with the flex default the panels shrank to the
    cap and clipped (1280×420: the stack's scrollHeight equalled its height,
    and 112 of the capture-date chart's 180px were reachable). Scrolled to the
    end, the capture-date canvas's bottom edge must be inside the stack.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1280, "height": 420})
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator(".legend #street-legend-section")).to_be_visible()
    page.wait_for_function(_LEGEND_CLEAR_OF_STACK_JS)
    page.wait_for_function(
        "() => { const s = document.getElementById('bottom-right-panels');"
        " return s.scrollHeight > s.clientHeight + 1; }"
    )
    reach = page.evaluate(
        """() => {
          const s = document.getElementById('bottom-right-panels');
          s.scrollTop = s.scrollHeight;
          const c = document.getElementById('temporal-plot').getBoundingClientRect();
          const r = s.getBoundingClientRect();
          return {canvasBottom: c.bottom, canvasHeight: c.height, stackBottom: r.bottom};
        }"""
    )
    assert reach["canvasHeight"] >= 170, reach  # the 190px body less its padding
    assert reach["canvasBottom"] <= reach["stackBottom"] + 1, reach
    page.wait_for_function(_LEGEND_CLEAR_OF_STACK_JS)

    # Expanding the (auto-collapsed) street chart inside an already-capped
    # stack changes the stack's content but not its box, so the ResizeObserver
    # never fires: the toggle itself must refit, which caps the new body at
    # its one-row floor instead of leaving it at its natural height.
    expect(page.locator("#street-chart-toggle")).to_have_attribute("aria-expanded", "false")
    # A fit while collapsed first, so no cap left over from the pre-collapse
    # fit can stand in for the one the toggle must compute.
    page.evaluate("window.dispatchEvent(new Event('resize'))")
    page.wait_for_function(
        "() => document.getElementById('street-chart-body').style.maxHeight === ''"
    )
    page.locator("#street-chart-toggle").click()
    page.wait_for_function(
        "(min) => { const b = document.getElementById('street-chart-body');"
        " return b.style.maxHeight === `${min}px` && b.clientHeight === min; }",
        arg=_STREET_CHART_MIN_BODY_PX,
    )
    page.wait_for_function(_LEGEND_CLEAR_OF_STACK_JS)

    assert errors == []


def test_a_short_street_chart_does_not_start_collapsed(page: Page, base_url):
    """The negative of the auto-collapse: at the default 1280×720 the fixture's
    2-row chart fits, so it opens expanded with its plain title."""
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator("#street-coverage-chart")).to_be_visible()
    expect(page.locator("#street-chart-toggle")).to_have_attribute("aria-expanded", "true")
    expect(page.locator("#street-chart-title")).to_have_text("Coverage by street type (km)")


def _street_bar_center(page: Page, dataset: int, row: int) -> dict:
    """Viewport coordinates of the middle of one street-chart bar."""
    return page.evaluate(
        """([ds, row]) => {
          const c = streetController.chart;
          const bar = c.getDatasetMeta(ds).data[row];
          const r = c.canvas.getBoundingClientRect();
          return {x: r.left + (bar.x + bar.base) / 2, y: r.top + bar.y};
        }""",
        [dataset, row],
    )


def test_street_chart_click_pins_a_spotlight_that_clear_and_highlight_gaps_unpin(
    page: Page, base_url
):
    """
    The street-type chart's click-to-pin, rewired into the controller by #104
    (review finding 3): a click on a bar pins {type, covered} and shows the
    panel's "clear" button; a second click on the same bar unpins; "Highlight
    gaps" replaces a pinned spotlight rather than leave a clear button for a
    selection the map no longer shows; and the clear button unpins.
    Row 0 is residential, which the fixture walk covers in full.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator("#street-coverage-chart")).to_be_visible()
    clear = page.locator("#street-clear-selection")
    expect(clear).to_be_hidden()
    pinned = {"type": "residential", "covered": True}

    bar = _street_bar_center(page, 0, 0)
    page.mouse.click(bar["x"], bar["y"])
    expect(clear).to_be_visible()
    assert page.evaluate("streetController.selection") == pinned

    page.mouse.click(bar["x"], bar["y"])  # the same bar again: unpin
    expect(clear).to_be_hidden()
    assert page.evaluate("streetController.selection") is None

    page.mouse.click(bar["x"], bar["y"])
    expect(clear).to_be_visible()
    page.locator("#street-gaps-toggle").check()
    expect(clear).to_be_hidden()
    assert page.evaluate("streetController.selection") is None
    page.locator("#street-gaps-toggle").uncheck()

    page.mouse.click(bar["x"], bar["y"])
    expect(clear).to_be_visible()
    clear.click()
    expect(clear).to_be_hidden()
    assert page.evaluate("streetController.selection") is None
    # ...and no street keeps the spotlight's style: Chart.js replays the last mouse
    # event when the chart is redrawn, which once previewed the same bar again.
    widths = page.evaluate("""() => {
      const s = new Set();
      streetController.layer.eachLayer((l) => s.add(l.options.weight));
      return [...s];
    }""")
    assert widths == [3]

    assert errors == []


def test_color_by_radios_keep_focus_and_rove_with_the_arrow_keys(page: Page, base_url):
    """
    The Color-by radiogroup from the keyboard (#104 review, findings 3 and 4).
    Enter on a radio rebuilds the legend, and focus must land back on the SAME
    radio — the colour-mode branch of legendFocusSelectorFor, which nothing
    else pins. The arrow keys check and focus the next/previous radio and wrap,
    as the radio-group pattern its role promises; Tab still leaves the group
    for the Highlight-gaps checkbox.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator(".legend #street-legend-section")).to_be_visible()

    def radio(mode):
        return page.locator(f'.street-mode-btn[data-mode="{mode}"]')

    def focused_mode():
        return page.evaluate("document.activeElement?.dataset?.mode ?? null")

    # The fractional walk opens on "coverage".
    radio("age").focus()
    page.keyboard.press("Enter")
    expect(radio("age")).to_have_attribute("aria-checked", "true")
    assert focused_mode() == "age"

    for key, mode in [
        ("ArrowRight", "coverage"),
        ("ArrowDown", "type"),
        ("ArrowRight", "age"),  # wraps forward
        ("ArrowLeft", "type"),  # wraps back
        ("ArrowUp", "coverage"),
    ]:
        page.keyboard.press(key)
        expect(radio(mode)).to_have_attribute("aria-checked", "true")
        assert focused_mode() == mode, (key, mode, focused_mode())
    expect(page.locator(".street-mode-btn[aria-checked='true']")).to_have_count(1)

    radio("type").focus()
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "street-gaps-toggle"

    assert errors == []


def test_city_page_renders_a_panoramax_run_as_panoramax(page: Page, base_url):
    """
    The defect issue #334 closes, asserted where it was visible rather than at
    the registry: a Panoramax run rendered AS GSV.

    ``getProviderFromFilename`` resolves an unrecognised token to "gsv" rather
    than failing, so before the registry entry existed this page showed
    Google's attribution over Panoramax imagery, the GSV colour ramp, a
    "Google only" toggle whose default mode hid every marker (no row is
    ``© Google``), and a ``google.com/maps/...pano=<uuid>`` link to nothing.
    Nothing on the page looked broken, which is the whole reason this is an
    e2e test and not a unit one.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_PANORAMAX_LATEST}")

    expect(page.locator("table.legend-stats")).to_be_visible()  # page finished

    # The provider's own attribution, and NOT Google's.
    attribution = page.locator(".leaflet-control-attribution")
    expect(attribution).to_contain_text("Panoramax")
    expect(attribution).not_to_contain_text("© Google")

    # No copyright filter: Panoramax publishes a contributor id, not an
    # official-fleet marker, so the Google-only radiogroup must not render at
    # all. Its default mode is what hid every marker.
    expect(page.locator(".gsv-mode-toggle")).to_have_count(0)

    # ...and the flat-only toggle DOES render, because hasFlatImagery is true
    # and the fixture run carries a FLAT_ONLY point. This is the pair: the
    # capability flags decide both, and getting the provider wrong got both
    # backwards.
    expect(page.get_by_role("button", name="Toggle flat-only imagery markers")).to_have_count(1)

    # A marker popup links the federation viewer, addressed by picture id.
    # city.js builds the map with preferCanvas, so a pano marker is painted
    # pixels rather than an element to locate — click where Leaflet put it and
    # let its own canvas hit-testing find it, which is what a reader does.
    at = page.evaluate(
        """() => {
             let found = null;
             map.eachLayer((l) => {
               if (!found && l.getLatLng && l.getPopup && l.getPopup()) found = l;
             });
             if (!found) return null;
             const pt = map.latLngToContainerPoint(found.getLatLng());
             const box = map.getContainer().getBoundingClientRect();
             return { x: box.x + pt.x, y: box.y + pt.y };
           }"""
    )
    assert at, "no pano marker with a popup was drawn"
    page.mouse.click(at["x"], at["y"])
    popup = page.locator(".leaflet-popup-content")
    expect(popup).to_be_visible()
    link = popup.locator("a").first
    expect(link).to_have_text("View in Panoramax")
    href = link.get_attribute("href")
    # The whole permalink, not just its prefix: a prefix match passes on
    # `...&pic=undefined` too, and the id is the only part of this URL that is
    # not a constant. Flat-only markers are off by default (city.js adds them
    # only when the toggle is on), so the marker clicked above is always one of
    # the run's two OK panoramas.
    assert href in {
        f"https://api.panoramax.xyz/?focus=pic&pic={pano}" for pano in ALPHA_PANORAMAX_PANO_IDS
    }, href
    # One link, not two: no fallback, because the viewer works (#312's rule
    # applied in the other direction).
    expect(popup.locator("a")).to_have_count(1)

    assert errors == []


# The fixture's first KartaView pano, and a real KartaView image id: this is
# the (image, sequence, index) triple `streetscape-utils.js` records as probed,
# so the popup link the test below pins is the one a reader would really get.
KARTAVIEW_PANO_ID = "2627370567"


def test_city_page_offers_the_kartaview_map_link_before_the_photo_link(page: Page, base_url):
    """
    #312's rule, asserted where a reader meets it rather than only in node.

    KartaView's ``POST /details`` backend answers ``osv: null`` for every
    sequence probed, their own documented example included, so the photo link
    opens "Ups! Sequence cannot be loaded...". The URL is right anyway — it is
    the form their own SPA writes — so the fix was to offer the map view
    FIRST, and the ORDER is the whole property: both builders were already
    correct while every link a visitor clicked was broken, which is why a test
    over ``viewerUrl`` alone would have stayed green through the bug.

    ``viewerLinksHtml`` has node coverage for that ordering; what only the
    browser shows is that ``city.js`` reaches the reader through it, on a real
    run, with the row's ``sequence_id``/``sequence_index`` in hand. KartaView's
    is the one viewer addressed by the ROW rather than by an image id, so it is
    also the one that cannot be checked from a pano id alone. Unreachable here
    until the fixture gained a KartaView run (#354).
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_KARTAVIEW_LATEST}")

    expect(page.locator("table.legend-stats")).to_be_visible()  # page finished

    # The provider's own attribution, and NOT Google's.
    attribution = page.locator(".leaflet-control-attribution")
    expect(attribution).to_contain_text("KartaView")
    expect(attribution).not_to_contain_text("© Google")

    # The capability pair, as on the Panoramax run above: a contributor id is
    # not an official-fleet marker, so no copyright radiogroup — and KartaView
    # outside the Grab fleet markets is flat dashcam imagery, so the flat-only
    # toggle does render.
    expect(page.locator(".gsv-mode-toggle")).to_have_count(0)
    expect(page.get_by_role("button", name="Toggle flat-only imagery markers")).to_have_count(1)

    # Markers are painted pixels (preferCanvas), so click where Leaflet put one
    # and let its own hit-testing find it — the same approach as the Panoramax
    # test, and the same reason. The marker is chosen by its pano id
    # rather than by taking whichever layer comes first, so the photo
    # link below can be asserted as ONE address: "any of indices 0..2" passes
    # on a `viewerUrl` that hardcodes an index, which is half the property the
    # URL exists for (#360 review).
    at = page.evaluate(
        """(panoId) => {
             let found = null;
             map.eachLayer((l) => {
               if (found || !l.getLatLng || !l.getPopup || !l.getPopup()) return;
               const id = l.options.panoIdx;
               if (id != null && panoDetails.rowFor(id).pano_id === panoId) found = l;
             });
             if (!found) return null;
             const pt = map.latLngToContainerPoint(found.getLatLng());
             const box = map.getContainer().getBoundingClientRect();
             return { x: box.x + pt.x, y: box.y + pt.y };
           }""",
        KARTAVIEW_PANO_ID,
    )
    assert at, "no pano marker with a popup was drawn"
    page.mouse.click(at["x"], at["y"])
    popup = page.locator(".leaflet-popup-content")
    expect(popup).to_be_visible()
    expect(popup).to_contain_text(KARTAVIEW_PANO_ID)  # the marker we meant

    links = popup.locator("a")
    expect(links).to_have_count(2)  # the only provider with a fallback
    expect(links.nth(0)).to_have_text("View location on KartaView map")
    expect(links.nth(1)).to_have_text("Exact photo (KartaView's viewer is often broken)")

    # The map link is keyed on the PANO's own position, at z19.
    assert re.fullmatch(
        r"https://kartaview\.org/map/@-?\d+(\.\d+)?,-?\d+(\.\d+)?,19z",
        links.nth(0).get_attribute("href"),
    ), links.nth(0).get_attribute("href")
    # ...and the photo link on (sequence, index within it), not on the pano id
    # — which is the reason KartaView's viewerUrl takes the whole row. Exactly
    # this address: the fixture's ids are lifted from the real datum
    # `streetscape-utils.js` records (image 2627370567 at sequence 11616154,
    # index 1), so the index is a value carried from the CSV row and not a
    # constant the builder could have supplied.
    expect(links.nth(1)).to_have_attribute("href", "https://kartaview.org/details/11616154/1")

    assert errors == []


def test_city_page_refuses_a_run_from_an_unregistered_provider(page: Page, base_url):
    """
    Issue #338, the general form of #334: a run whose provider token this
    build does not know must FAIL, visibly, instead of rendering as Google's.

    The filename below is exactly what ``naming.generate_run_filename`` emits
    for a provider that has been collected but not registered — which is the
    state Panoramax was in for three PRs. Before the fix,
    ``getProviderFromFilename`` answered "gsv" for it and the page went on to
    fetch, draw and label the run under Google's attribution and colour ramp;
    the only way to notice was to know what the imagery should have looked
    like. So the assertion that matters is the negative one: no map legend,
    no Google attribution, and an error message that names the file.

    No fixture is needed and none exists — refusing before the fetch is part
    of the behaviour, and a 404 would be a different (and much louder) bug.
    """
    errors = _capture_errors(page)
    unregistered = "alpha-city--alphastate--testland_width_100_height_100_step_20_notaprovider_2026-04-15.csv.gz"
    page.goto(f"{base_url}/city.html?file={unregistered}")

    # The explicit refusal, naming the file the reader asked for.
    progress = page.locator("#progress-text")
    expect(progress).to_be_visible()
    expect(progress).to_contain_text(unregistered)
    # ...and NOT the generic "no city specified", which would send the reader
    # looking for a missing parameter rather than an unknown provider.
    expect(progress).not_to_contain_text("No city specified")

    # Nothing rendered: the legend table only appears once a run has loaded,
    # and no provider's attribution — least of all Google's — was added.
    expect(page.locator("table.legend-stats")).to_have_count(0)
    expect(page.locator(".leaflet-control-attribution")).not_to_contain_text("Google")

    assert errors == []


def test_a_rejected_file_param_is_not_rescued_by_a_city_param(page: Page, base_url):
    """
    The hole a review found in the first version of #338's fix: the refusal
    only fired when ``?city=`` was absent, so adding a city query to the same
    URL brought the silent misrender straight back.

    ``?file=<a run this build can't render>&city=Alpha City`` used to discard
    the rejected file and render the CITY match instead — a complete,
    error-free page under Google's attribution, in answer to a URL that named
    a non-Google run, with nothing but a ``console.warn`` to say so. That is
    the same substitution #338 exists to end, reached through a URL shape the
    first fix did not cover.

    Falling back is safe to drop because nothing produces this shape: every
    ``city.html`` link builder in ``www/`` (index.js, grid.js, streets.js,
    driving.js, and city.js's own snapshot selector) emits ``?file=`` alone.
    Only a hand-edited or stale URL gets here, and naming what is wrong with
    it beats quietly rendering something else.
    """
    errors = _capture_errors(page)
    unregistered = "alpha-city--alphastate--testland_width_100_height_100_step_20_notaprovider_2026-04-15.csv.gz"
    page.goto(f"{base_url}/city.html?file={unregistered}&city=Alpha%20City")

    progress = page.locator("#progress-text")
    expect(progress).to_be_visible()
    expect(progress).to_contain_text(unregistered)

    # The city query resolves perfectly well — that is the whole danger, and
    # why these are the assertions. Alpha City's GSV run exists in the fixture,
    # so before the fix this page rendered it completely.
    expect(page.locator("table.legend-stats")).to_have_count(0)
    expect(page.locator(".leaflet-control-attribution")).not_to_contain_text("Google")
    # The legend's <h4> is where the resolved city's name would appear; its
    # absence is what says the city query was refused rather than honoured.
    expect(page.locator("h4", has_text="Alpha City")).to_have_count(0)

    assert errors == []


def test_city_page_refuses_an_aggregate_that_names_an_unknown_provider(page: Page, base_url):
    """
    The OTHER refusal in city.js — the one on the aggregate path — which a
    review found had no coverage at all, node or e2e, and which the docs had
    described as a mid-deploy path it cannot actually be.

    It is not reachable from a URL: ``?file=`` is validated by the same lookup,
    and an aggregate filename is read out of ``providers[<key>].latest`` where
    the key comes from ``Object.keys(PROVIDERS)`` — a frontend that lacks a
    provider never asks for its view. What CAN reach it is a published payload
    whose filename disagrees with the provider block holding it, so that is
    what this serves: the real fixture aggregate with Alpha City's *gsv*
    ``data_file.filename`` rewritten to carry an unregistered token.

    Without this the branch would be dead code that reads correct, which is
    how the #334 misrender survived three PRs in the first place.
    """
    errors = _capture_errors(page)

    with gzip.open(os.path.join(FIXTURE_DIR, "cities.json.gz"), "rt", encoding="utf-8") as f:
        payload = json.load(f)
    poisoned_name = "alpha-city--alphastate--testland_width_100_height_100_step_20_notaprovider_2026-04-15.csv.gz"
    payload["cities"][0]["providers"]["gsv"]["latest"]["data_file"]["filename"] = poisoned_name
    body = gzip.compress(json.dumps(payload).encode("utf-8"))

    # Registered after the autouse fixture's route, so it wins for this one
    # artifact and everything else still comes from the committed fixture.
    page.route(
        "**/streetscape-tracker/data/cities.json.gz",
        lambda route: route.fulfill(
            status=200,
            body=body,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(body)),
                "Access-Control-Allow-Origin": "*",
            },
        ),
    )
    page.goto(f"{base_url}/city.html?city=Alpha%20City")

    progress = page.locator("#progress-text")
    expect(progress).to_be_visible()
    expect(progress).to_contain_text(poisoned_name)
    # The aggregate-path wording, not the ?file= one: this reader supplied no
    # file at all, so telling them their file isn't published would be wrong.
    expect(progress).to_contain_text("the city index lists it")

    expect(page.locator("table.legend-stats")).to_have_count(0)
    expect(page.locator(".leaflet-control-attribution")).not_to_contain_text("Google")

    assert errors == []


def test_the_provider_toggle_offers_every_registered_provider(page: Page, base_url):
    """
    ``?provider=panoramax`` has to survive a reload, which it could not before
    #334: ``isKnownProvider`` reads the registry, so an unregistered provider
    was rewritten to gsv on load and the radio group had no option for it.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/index.html?provider=panoramax")

    radios = page.locator('input[name="provider"]')
    expect(radios).to_have_count(4)  # one per REGISTERED provider
    expect(page.locator('input[name="provider"][value="panoramax"]')).to_be_checked()

    # Alpha City is the fixture's only Panoramax city, so the map narrows to it.
    expect(page.locator("path.leaflet-interactive")).to_have_count(1)

    page.reload()
    expect(page.locator('input[name="provider"][value="panoramax"]')).to_be_checked()
    expect(page.locator("path.leaflet-interactive")).to_have_count(1)

    assert errors == []


def test_site_header_navigates_and_clears_the_floating_panels(page: Page, base_url):
    """
    The shared header is the site's only navigation — before it, street
    coverage had no path from the site root at all. It floats over a
    full-bleed map, so it must also not sit on top of the panels it shares
    the viewport with.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/index.html")

    header = page.locator("header.site-header")
    expect(header).to_be_visible()
    header_box = header.bounding_box()
    assert header_box and header_box["height"] > 0

    # Panels start below the header rather than under it.
    for selector in ("#stats", ".city-search", "#legend"):
        box = page.locator(selector).bounding_box()
        assert box, f"{selector} has no bounding box"
        assert box["y"] >= header_box["y"] + header_box["height"], (
            f"{selector} overlaps the site header (y={box['y']})"
        )

    # The Streets nav item is the entry point to the road-walk listing.
    page.locator('.site-nav a[href="streets.html"]').click()
    page.wait_for_url("**/streets.html")
    expect(page.locator("h1")).to_contain_text("Street-level coverage")

    # The Grid nav item is the tabular counterpart of the overview map.
    page.locator('.site-nav a[href="grid.html"]').click()
    page.wait_for_url("**/grid.html")
    expect(page.locator("h1")).to_contain_text("Grid coverage")

    # The Driving nav item reaches the plan-vs-observed join (issue #176).
    page.locator('.site-nav a[href="driving.html"]').click()
    page.wait_for_url("**/driving.html")
    expect(page.locator("h1")).to_contain_text("Driving plan")

    # The city page carries the same header, and its "Map" item is the way
    # back (it replaced the old standalone #back-link).
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator("header.site-header")).to_be_visible()
    page.locator('.site-nav a[href="index.html"]').click()
    page.wait_for_url("**/index.html")

    assert errors == []


def test_streets_page_lists_published_road_walks(page: Page, base_url):
    """
    streets.html joins the manifest against the aggregate: the manifest has no
    display name and no run filename, so a row can only name Alpha City and
    link to its map if that join worked.

    Since issue #250 a row is a (city, NETWORK) pair with each provider as a
    sub-column — so the fixture's seven 'drive' walks collapse to three rows, and
    the 'all_public' walk is behind the network selector rather than beside
    them (a different street-km denominator must never share a column).
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")

    rows = page.locator("#streets-tbody tr")
    expect(rows).to_have_count(3)  # Alpha City, Core City and Map Ville, on Roads

    # Default sort is best GSV 360° coverage first, so Alpha City (85.1%)
    # leads Core City (80.6%) and Map Ville, which has no GSV walk at all.
    alpha_row = rows.first
    expect(alpha_row).to_contain_text("Alpha City")
    expect(alpha_row).to_contain_text("85.1%")
    expect(alpha_row).to_contain_text("2026-04-15")

    # Alpha City is walked by all four providers. The Δ is deliberately NOT in
    # the default view any more — giving it up is what pays for the Median age
    # group — so the row carries a number per provider and no pairwise
    # comparison. The three census walks are mostly flat imagery, which is why
    # their 360° street-km sits below GSV's 85.1%; that split is the subject of
    # test_streets_page_separates_360_and_any_imagery_coverage.
    # Map Ville is Mapillary-only, so its GSV cell reads absent.
    #
    # FOUR DISTINCT NUMBERS, and that is the assertion. A pivoted cell is
    # identified by nothing but its position, so three providers reading
    # "0.0%" — which is what this fixture used to give them — let the whole
    # e2e suite pass with kartaview and panoramax swapped in
    # `streets.js:walkProviders()` (#360 review). The grid twin below was
    # always discriminating; this one only looked like it.
    expect(alpha_row.locator("td.coverage-cell").nth(0)).to_have_text("85.1%")  # GSV
    expect(alpha_row.locator("td.coverage-cell").nth(1)).to_have_text("0.0%")  # Mapillary
    expect(alpha_row.locator("td.coverage-cell").nth(2)).to_have_text("16.0%")  # KartaView
    expect(alpha_row.locator("td.coverage-cell").nth(3)).to_have_text("42.7%")  # Panoramax
    expect(alpha_row.locator("td.delta-cell")).to_have_count(0)
    expect(rows.nth(1)).to_contain_text("Core City")
    expect(rows.nth(2).locator("td.coverage-cell").nth(0)).to_have_text("—")

    # The link target comes from the aggregate, not the manifest — plus this
    # row's own network type, so the city page draws the walk the row advertises
    # rather than defaulting to 'drive'.
    link = alpha_row.locator("th a.streets-view-link")
    expect(link).to_have_attribute("href", f"city.html?file={ALPHA_LATEST}&network=drive")
    # The link lives on the row's own name cell now (issue #188 follow-up: the
    # separate "View on map" column was folded in) — a whole trailing column
    # existed only to carry the one link every row already has a natural home
    # for. There is no longer a dedicated actions/link header.
    expect(link).to_have_text("Alpha City, Alphastate, Testland")
    expect(page.locator("thead").get_by_text("Link to city map")).to_have_count(0)
    expect(page.locator("#streets-caption")).to_contain_text("3 cities walked on Roads")

    # And it actually lands on the city page with the overlay.
    link.click()
    page.wait_for_url(f"**/city.html?file={ALPHA_LATEST}&network=drive")
    expect(page.locator("#street-legend-section")).to_be_visible()

    assert errors == []


def test_streets_provider_cells_open_that_providers_own_walk(page: Page, base_url):
    """city.html derives its provider from the run filename, so a per-city row
    needs a per-provider way in, and EVERY per-provider cell is one. The
    filename must come from the provider-keyed aggregate entry, never from the
    bare-city_id NAME fallback — that fallback exists so a city walked by a
    provider it has no grid run for still gets a label, and following it would
    open a different provider's series."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")

    alpha = page.locator("#streets-tbody tr", has_text="Alpha City")
    links = alpha.locator("td a.provider-cell-link")
    # 3 groups x 4 providers: coverage, Median age and Walked all survive at
    # four providers now that the default names no Δ, so nothing is trimmed
    # here. The href SET below is still the assertion that matters — a count
    # cannot say WHICH provider's series a cell opens.
    expect(links).to_have_count(12)
    hrefs = links.evaluate_all("els => els.map(e => e.getAttribute('href'))")
    assert set(hrefs) == {
        f"city.html?file={ALPHA_LATEST}&network=drive",
        f"city.html?file={ALPHA_MAPILLARY_LATEST}&network=drive",
        f"city.html?file={ALPHA_KARTAVIEW_LATEST}&network=drive",
        f"city.html?file={ALPHA_PANORAMAX_LATEST}&network=drive",
    }, hrefs
    # A Δ belongs to no one provider, so it is never a link. Asserted in the
    # preset that HAS one: the default builds no Δ cell at all now, and
    # "no links inside td.delta-cell" passes trivially against zero of them.
    page.locator("#table-preset").select_option("kilometres")
    delta = page.locator("#streets-tbody tr", has_text="Alpha City").locator("td.delta-cell")
    expect(delta).to_have_count(1)
    expect(delta.locator("a")).to_have_count(0)
    page.locator("#table-preset").select_option("overview")

    # The broad walk's links carry ITS network, not the default.
    page.locator('select[data-filter="network"]').select_option("all_public")
    broad = page.locator("#streets-tbody tr", has_text="Alpha City")
    expect(broad.locator("td a.provider-cell-link").first).to_have_attribute(
        "href", f"city.html?file={ALPHA_LATEST}&network=all_public"
    )

    assert errors == []


def _shown_histograms(page: Page) -> list:
    """The numeric filters a reader can see, by key."""
    return page.locator("[data-histogram]").evaluate_all(
        "e => e.filter(x => x.offsetParent !== null).map(x => x.dataset.histogram)"
    )


_BEST_AREA_FILTERS = ["bside", "bcov", "bkm", "bage", "bfresh"]


def _serve_manifest(page: Page, edit) -> None:
    """Serve the fixture's street-walk manifest after ``edit(walks)``."""

    def handler(route):
        with gzip.open(
            os.path.join(FIXTURE_DIR, "streetwalks.json.gz"), "rt", encoding="utf-8"
        ) as f:
            payload = json.load(f)
        edit(payload["walks"])
        route.fulfill(
            status=200,
            body=gzip.compress(json.dumps(payload).encode()),
            headers={"Access-Control-Allow-Origin": "*"},
        )

    page.route("**/streetscape-tracker/data/streetwalks.json.gz", handler)


def test_streets_page_shows_each_walks_best_area(page: Page, base_url):
    """#493: the four readings are words, never a 0 and never told apart by
    colour, and the preset's width stays inside the table's own scroller."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/streets.html")

    # Not in the default view, which is the page as it was: its groups, and no
    # best-area filter in the sidebar.
    rows = page.locator("#streets-tbody tr")
    expect(rows).to_have_count(3)
    groups = [t.strip() for t in page.locator("thead th.th-group").all_inner_texts()]
    assert groups == ["360° street-km (%)", "Walked", "Median age (yrs)"]
    assert _shown_histograms(page) == ["cov", "km"]

    page.locator("#table-preset").select_option("bestarea")
    groups = page.locator("thead th.th-group")
    expect(groups).to_have_count(5)
    # Leaf order is provider order: GSV, Mapillary, KartaView, Panoramax.
    core = rows.filter(has_text="Core City").locator("td")
    expect(core).to_have_count(20)
    texts = [t.strip() for t in core.all_inner_texts()]
    assert texts[:4] == ["2 km", "none ≥ 90%", "—", "—"], texts
    assert [texts[i] for i in (4, 8, 12, 16)] == ["100.0%", "49.0 km", "0.9 yrs", "64.6%"], texts
    alpha = rows.filter(has_text="Alpha City").locator("td")
    assert [t.strip() for t in alpha.all_inner_texts()][:4] == ["no urban area"] * 4
    expect(core.first).to_have_attribute("title", re.compile(r"100\.0% of 49\.0 km"))

    # Found, then the two refusals, then not computed, both ways round.
    header = page.locator('th[data-key="bestAreaSide_mapillary"] button')
    for _ in range(2):
        header.click()
        expect(rows.first).to_contain_text("Core City")  # none ≥ 90%, over no urban area

    assert _wrap_overflow(page) > 0, "nothing scrolls, so the next line proves nothing"
    assert (
        page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        <= 0
    )
    # The help text comes with the columns it explains.
    assert page.locator("#streets-best-area-help").evaluate("el => el.hidden") is False
    assert errors == []


def test_streets_best_area_filters_ask_about_one_square(page: Page, base_url):
    """#493: a set filter drops the rows with no square, follows the "Collected
    by" scope, round-trips the URL, and moves in whole kilometres."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html?preset=bestarea&bfresh=50~")
    rows = page.locator("#streets-tbody tr")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Core City")
    legend = page.locator("#f-bfresh-legend")
    expect(legend).to_have_text("Best area ≤ 2 yrs old % — any one provider")
    side = page.locator('.control-histogram[data-histogram="bside"]')
    expect(side.locator(".hist-lo")).to_have_attribute("step", "1")
    # The axis starts at the smallest square there is, not at a default 0 to 1.
    expect(side.locator(".hist-lo")).to_have_attribute("min", "2")
    # One square in the fixture, so one bar, and it counts squares.
    expect(side.locator('.hist-bar[title*="1 square"]')).to_have_count(1)

    # Core City's Mapillary walk has no square, so asked of Mapillary the
    # filter's window is cleared and its rows come back.
    page.locator('select[data-filter="provider"]').select_option("mapillary")
    expect(legend).to_have_text("Best area ≤ 2 yrs old % — Mapillary")
    assert "bfresh" not in page.url
    page.goto(f"{base_url}/streets.html?preset=bestarea&provider=mapillary&bside=1~")
    expect(rows).to_have_count(0)
    assert errors == []


def test_a_best_area_filter_never_narrows_rows_while_it_is_out_of_sight(page: Page, base_url):
    """The five filters are offered only beside a best-area column, and one that
    is not on offer is CLEARED: a link, a preset change or the column picker can
    never leave rows filtered by a control the reader cannot see."""
    errors = _capture_errors(page)
    rows = page.locator("#streets-tbody tr")
    preset = page.locator("#table-preset")

    # A link that carries one without the columns opens every row, and says so.
    page.goto(f"{base_url}/streets.html?bfresh=50~&cov=10~")
    expect(rows).to_have_count(2)  # the coverage filter still holds
    assert _shown_histograms(page) == ["cov", "km"]
    assert "bfresh" not in page.url and "cov=10" in page.url

    # With the columns it filters, and leaving them gives the rows back.
    page.goto(f"{base_url}/streets.html?preset=bestarea&bfresh=50~")
    expect(rows).to_have_count(1)
    assert _shown_histograms(page) == ["cov", "km", *_BEST_AREA_FILTERS]
    preset.select_option("overview")
    expect(rows).to_have_count(3)
    assert "bfresh" not in page.url
    preset.select_option("bestarea")
    expect(rows).to_have_count(3)
    expect(page.locator('[data-filter="bfresh"]').first).to_have_value("")

    # The picker too: one best-area column is enough to keep them, none is not.
    page.goto(f"{base_url}/streets.html?cols=pct_gsv,bestAreaKm_gsv&bfresh=50~")
    expect(rows).to_have_count(1)
    page.locator(".col-picker summary").click()
    page.locator('[data-column="bestAreaKm_gsv"]').uncheck()
    expect(rows).to_have_count(3)
    assert _shown_histograms(page) == ["cov", "km"]
    # Back again, its box says what the rows say: no bound.
    page.locator('[data-column="bestAreaKm_gsv"]').check()
    fresh = page.locator('[data-histogram="bfresh"]')
    expect(fresh).to_be_visible()
    expect(fresh.locator('[data-bound="min"]')).to_have_value("")
    expect(rows).to_have_count(3)

    # And "Reset to preset", which drops the picked column with a filter set.
    page.goto(f"{base_url}/streets.html?cols=pct_gsv,bestAreaKm_gsv&bfresh=50~")
    expect(rows).to_have_count(1)
    page.locator(".col-picker summary").click()
    page.locator(".col-reset").click()
    expect(rows).to_have_count(3)
    assert "bfresh" not in page.url
    assert errors == []


def test_best_area_filters_withdraw_for_a_provider_with_no_block(page: Page, base_url):
    """Mid-backfill: a provider that has walked but carries no block has nothing
    for the sliders to read, so scoping to it takes them away, value and all."""

    def not_yet_backfilled(walks):
        for walk in walks:
            if walk["provider"] == "mapillary":
                assert walk.pop("best_area")

    _serve_manifest(page, not_yet_backfilled)
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html?preset=bestarea&bside=2~3&bfresh=50~")
    rows = page.locator("#streets-tbody tr")
    scope = page.locator('select[data-filter="provider"]')
    expect(rows).to_have_count(1)
    scope.select_option("mapillary")
    expect(rows).to_have_count(3)
    assert _shown_histograms(page) == ["cov", "km"]
    assert "bfresh" not in page.url
    scope.select_option("gsv")
    assert _shown_histograms(page) == ["cov", "km", *_BEST_AREA_FILTERS]
    page.goto(f"{base_url}/streets.html?preset=bestarea&provider=mapillary&bside=2~")
    expect(rows).to_have_count(3)
    assert errors == []


def test_the_best_area_axis_spans_every_providers_square(page: Page, base_url):
    """The slider's axis reads every provider in scope, not the first one, and
    narrowing the scope TO the first one re-seeds it and clears the window."""

    def second_square(walks):
        (gsv,) = [w for w in walks if (w.get("best_area") or {}).get("status") == "found"]
        for walk in walks:
            if (walk["city_id"], walk["provider"]) == (gsv["city_id"], "mapillary"):
                walk["best_area"] = {**gsv["best_area"], "side_km": 5}

    _serve_manifest(page, second_square)
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html?preset=bestarea&bside=4~")
    rows = page.locator("#streets-tbody tr")
    expect(rows).to_have_count(1)
    lo = page.locator('[data-histogram="bside"] .hist-lo')
    expect(lo).to_have_attribute("min", "2")
    expect(lo).to_have_attribute("max", "5")

    page.locator('select[data-filter="provider"]').select_option("gsv")
    expect(rows).to_have_count(2)  # GSV walked two of the cities; none is refused
    assert "bside" not in page.url
    expect(lo).to_have_attribute("max", "3")

    # A window that starts inside the axis, withdrawn through the picker, puts
    # its thumb back at the edge too.
    page.goto(f"{base_url}/streets.html?cols=bestAreaSide_gsv&bside=4~")
    expect(lo).to_have_js_property("value", "4")
    page.locator(".col-picker summary").click()
    column = page.locator('[data-column="bestAreaSide_gsv"]')
    column.uncheck()
    column.check()
    expect(lo).to_be_visible()
    expect(lo).to_have_js_property("value", "2")
    assert errors == []


def test_streets_page_without_best_area_blocks_renders_as_before(page: Page, base_url):
    """The page production serves until #510 is deployed and backfilled: no
    group, preset, filter or help text, and #438's fit at 1920px for EVERY
    preset, the default included."""
    _serve_without_best_area(page)
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1920, "height": 1080})
    page.goto(f"{base_url}/streets.html?preset=bestarea&bside=3~")

    expect(page.locator("#streets-tbody tr")).to_have_count(3)
    presets = page.locator("#table-preset option").evaluate_all("o => o.map(x => x.value)")
    assert presets == ["overview", "kilometres", "change", "network"]
    # A link into a preset and a filter that are not here opens the default.
    expect(page.locator("#table-preset")).to_have_value("overview")
    groups = [t.strip() for t in page.locator("thead th.th-group").all_inner_texts()]
    assert groups == ["360° street-km (%)", "Walked", "Median age (yrs)"]
    keys = page.locator("[data-histogram]").evaluate_all("e => e.map(x => x.dataset.histogram)")
    assert keys == ["cov", "km"]
    assert "best area" not in page.locator("body").inner_text().lower()
    assert page.locator("#streets-best-area-help").evaluate("el => el.hidden") is True
    for preset in presets:
        page.select_option("#table-preset", preset)
        assert _wrap_overflow(page) <= 0, preset
    assert errors == []


def test_streets_page_separates_360_and_any_imagery_coverage(page: Page, base_url):
    """Alpha City's Mapillary walk is flat-imagery-only: 0% by 360° pano, 85.1%
    counting any imagery — the widest version of the split, and the reason
    that walk is the one census walk here with no 360° samples at all (the
    other two carry a few, so that the four providers' cells hold four
    distinct numbers). Pivoted, the split is one provider's two cells in two
    different groups — and the group headers are what keep them from reading
    as one number."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html?preset=kilometres")

    alpha = page.locator("#streets-tbody tr", has_text="Alpha City")
    # Kilometres shows the 360° group only, so switch to the compare preset,
    # which carries both coverage groups.
    page.goto(f"{base_url}/streets.html")
    page.locator(".col-picker summary").click()
    page.locator('input[data-column="pctAny_mapillary"]').check()

    alpha = page.locator("#streets-tbody tr", has_text="Alpha City")
    cells = alpha.locator("td.coverage-cell")
    # GSV 360°, Mapillary 360°, then the Mapillary any-imagery cell just added.
    expect(cells.nth(1)).to_have_text("0.0%")  # Mapillary, 360° only
    expect(cells.last).to_have_text("85.1%")  # Mapillary, including flat imagery

    assert errors == []


def test_streets_network_selector_switches_series_and_round_trips(page: Page, base_url):
    """Two networks are two different street-km denominators, so they are rows
    behind a page-level selector rather than columns. There is deliberately no
    "all networks" option — that would stack incomparable numbers — which is
    why the parameter's ABSENCE means 'drive' rather than "no filter"."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")

    network = page.locator('select[data-filter="network"]')
    expect(network).to_have_value("drive")
    # No blank "any" option: every option is a real network.
    expect(network.locator("option")).to_have_count(2)
    expect(page.locator("#streets-caption")).to_contain_text("walked on Roads")
    # The default is not written into a clean URL.
    assert "network=" not in page.url

    network.select_option("all_public")
    rows = page.locator("#streets-tbody tr")
    expect(rows).to_have_count(1)  # only Alpha City has a broad walk
    expect(rows.first).to_contain_text("Alpha City")
    expect(page.locator("#streets-caption")).to_contain_text("1 city walked on Roads + paths")
    assert "network=all_public" in page.url

    # The broad row's link carries its own network, or the city page would draw
    # the drive walk instead — a different metric under the same name.
    expect(rows.first.locator("th a.streets-view-link")).to_have_attribute(
        "href", f"city.html?file={ALPHA_LATEST}&network=all_public"
    )

    # A cold reload of that URL reproduces the view rather than snapping back.
    page.goto(f"{base_url}/streets.html?network=all_public")
    expect(page.locator('select[data-filter="network"]')).to_have_value("all_public")
    expect(page.locator("#streets-tbody tr")).to_have_count(1)

    assert errors == []


def test_streets_table_sorts_on_header_click(page: Page, base_url):
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")
    rows = page.locator("#streets-tbody tr")
    expect(rows).to_have_count(3)

    # Opens on best-GSV-360°-coverage-first. pctBest has no column of its own,
    # so sorting by it would order the table by something invisible.
    expect(page.locator('th[data-key="pct_gsv"]')).to_have_attribute("aria-sort", "descending")
    expect(rows.first).to_contain_text("Alpha City")

    # Sorting by city name ascending puts Alpha first, descending flips it.
    page.locator('th[data-key="label"] button').click()
    expect(page.locator('th[data-key="label"]')).to_have_attribute("aria-sort", "ascending")
    expect(page.locator('th[data-key="pct_gsv"]')).to_have_attribute("aria-sort", "none")
    expect(rows.first).to_contain_text("Alpha City")

    page.locator('th[data-key="label"] button').click()
    expect(page.locator('th[data-key="label"]')).to_have_attribute("aria-sort", "descending")
    expect(rows.first).to_contain_text("Map Ville")

    # A Δ header sorts too — the head-to-head question the pivot exists for.
    # It is no longer in the DEFAULT view (that width went to Median age), so
    # reach it the way a reader does, through an explicitly chosen preset. The
    # absence assertion first, or this would pass on a page that simply still
    # had the column.
    expect(page.locator('th[data-key="deltaPct"]')).to_have_count(0)
    page.locator("#table-preset").select_option("kilometres")
    page.locator('th[data-key="deltaPct"] button').click()
    expect(page.locator('th[data-key="deltaPct"]')).to_have_attribute("aria-sort", "descending")
    # Map Ville has no GSV walk, so its Δ is absent and sinks in both
    # directions: a missing comparison is not a small one.
    expect(rows.first).to_contain_text("Core City")
    expect(rows.last).to_contain_text("Map Ville")
    page.locator('th[data-key="deltaPct"] button').click()
    expect(rows.first).to_contain_text("Alpha City")
    expect(rows.last).to_contain_text("Map Ville")

    assert errors == []


def test_streets_metric_colors_only_the_walked_cities(page: Page, base_url):
    """
    The "Street coverage" metric reads values merged from the sidecar manifest
    (they are not in cities.json.gz — that is #102). Unwalked cities must fall
    to "No data" rather than borrowing their grid coverage rate.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/index.html?metric=streets")

    expect(page.locator('input[name="metric"][value="streets"]')).to_be_checked()
    expect(page.locator("#legend")).to_have_attribute("aria-label", "Street coverage legend")

    # All three GSV cities still draw; Zero City has no value.
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)
    expect(page.locator("#legend")).to_contain_text("Not measured yet 1")

    assert errors == []


def test_overview_popup_shows_street_coverage_in_the_default_metric(page: Page, base_url):
    """
    The popup line is the main discovery surface — it must appear without the
    visitor first switching to the streets metric, and only for walked cities.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/index.html")  # default age mode

    rects = page.locator("path.leaflet-interactive")
    expect(rects).to_have_count(3)

    popup = page.locator(".leaflet-popup-content")
    with_line = []
    for i in range(rects.count()):
        page.evaluate("(i) => openCityPopup(mapRectangles[i])", i)
        expect(popup).to_have_count(1)
        text = popup.inner_text()
        if "Street coverage" in text:
            with_line.append(text)
        page.evaluate("() => map.closePopup()")
        expect(popup).to_have_count(0)

    assert len(with_line) == 2, "exactly two fixture GSV cities have a road-walk"
    assert any("85.1%" in text for text in with_line)
    assert any("80.6%" in text for text in with_line)

    assert errors == []


def test_city_without_a_walk_falls_back_and_stays_clean(page: Page, base_url):
    """
    A city absent from the manifest must not render a road-walk overlay, and
    the lookup miss must be silent — the manifest is fetched on every city page
    load, so a noisy miss would spam the console for most cities.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ZERO_CITY}")

    expect(page.locator("table.legend-stats")).to_be_visible()  # page finished
    assert _street_pane_ink(page) == 0
    # No walk, no street controls (#104): no legend section, no chart panel,
    # and no layer control at all — a one-entry control would be noise.
    expect(page.locator("#street-legend-section")).to_have_count(0)
    expect(page.locator("#street-chart-container")).to_be_hidden()
    expect(page.locator(".leaflet-control-layers")).to_have_count(0)

    assert errors == []


def test_grid_page_lists_one_row_per_city(page: Page, base_url):
    """
    grid.html is the tabular counterpart of the overview map. Since issue #250
    a row is a CITY, with each provider as a sub-column under a grouped header
    — the pivot that makes "does Mapillary beat GSV here?" readable off one
    line instead of scattered across two rows a metric sort pulls apart.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/grid.html")

    rows = page.locator("#grid-tbody tr")
    expect(rows).to_have_count(4)  # four CITIES, not eight (city, provider) series

    # Default sort is alphabetical (a browsable index).
    expect(page.locator('th[data-key="label"]')).to_have_attribute("aria-sort", "ascending")
    expect(rows.first).to_contain_text("Alpha City")
    expect(rows.nth(1)).to_contain_text("Core City")
    expect(rows.nth(2)).to_contain_text("Map Ville")
    expect(rows.nth(3)).to_contain_text("Zero City")

    # The header is two rows now: a colgroup cell per metric over its
    # per-provider leaves. Only the leaves are sortable.
    expect(page.locator("#grid-thead tr")).to_have_count(2)
    group = page.locator("#grid-thead th.th-group", has_text="Grid coverage")
    expect(group).to_have_count(1)
    # GSV + Mapillary + KartaView + Panoramax, and NO Δ: the default preset
    # names no Δ leaf on either pivoted page since #350, so this is the
    # fixture's provider count exactly rather than that plus one.
    expect(group).to_have_attribute("colspan", "4")
    assert group.evaluate("el => el.hasAttribute('data-key')") is False

    # Alpha City is the four-provider city: every leaf populated, in registry
    # order. Four distinct percentages, so an `nth(i)` here cannot pass by
    # landing on the wrong column. The Δ is a FIXED pair (Mapillary − GSV) and
    # lives in "Compare providers" now, so the default view carries none.
    alpha = rows.first
    expect(alpha.locator("td.coverage-cell").nth(0)).to_have_text("75.0%")  # GSV
    expect(alpha.locator("td.coverage-cell").nth(1)).to_have_text("66.7%")  # Mapillary
    expect(alpha.locator("td.coverage-cell").nth(2)).to_have_text("60.0%")  # KartaView
    expect(alpha.locator("td.coverage-cell").nth(3)).to_have_text("50.0%")  # Panoramax
    expect(alpha.locator("td.delta-cell")).to_have_count(0)

    # Map Ville has no GSV run at all: the union pivot keeps the row and the
    # missing provider reads as absent.
    map_ville = rows.nth(2)
    expect(map_ville.locator("td.coverage-cell").nth(0)).to_have_text("—")
    expect(map_ville.locator("td.coverage-cell").nth(1)).to_have_text("66.7%")

    # Rows link to the city page via a run filename, from the row's own name
    # cell — there is no separate "View on map" column (issue #188 follow-up:
    # folded into City, the one place every row already has).
    expect(alpha.locator("th a.streets-view-link")).to_have_attribute(
        "href", f"city.html?file={ALPHA_LATEST}"
    )
    expect(page.locator("thead").get_by_text("Link to city map")).to_have_count(0)
    # Rows are cities and the underlying data is per-provider series, so both
    # counts are reported: Alpha City's four, Core City's two, and one each
    # for Map Ville and Zero City.
    expect(page.locator("#grid-caption")).to_contain_text("4 cities (8 provider series)")

    # A grouped LEAF header sorts (GSV grid coverage, best first: the 0-pano
    # city sinks, and Map Ville sinks below it because it has no GSV value at
    # all — absent is not small).
    page.locator('th[data-key="pct_gsv"] button').click()
    expect(page.locator('th[data-key="pct_gsv"]')).to_have_attribute("aria-sort", "descending")
    expect(page.locator("#grid-tbody tr").first).to_contain_text("Alpha City")
    expect(page.locator("#grid-tbody tr").last).to_contain_text("Map Ville")

    # ...and so does a Δ header, which is the whole point of the pivot. It is
    # no longer in the DEFAULT view — that width went to "Last collected"
    # (#350) — so reach it the way a reader does, through an explicitly chosen
    # preset. The absence assertion comes first, or this would pass on a page
    # that simply still had the column.
    expect(page.locator('th[data-key="deltaPct"]')).to_have_count(0)
    page.locator("#table-preset").select_option("compare")
    page.locator('th[data-key="deltaPct"] button').click()
    expect(page.locator('th[data-key="deltaPct"]')).to_have_attribute("aria-sort", "descending")
    # Core City's Δ is 0.0 and Alpha City's is negative; the other two have none.
    expect(page.locator("#grid-tbody tr").first).to_contain_text("Core City")
    expect(page.locator("#grid-tbody tr").nth(1)).to_contain_text("Alpha City")
    assert "sort=deltaPct" in page.url
    page.locator("#table-preset").select_option("overview")

    # And it actually lands on the city page.
    page.locator("#grid-tbody tr", has_text="Alpha City").locator("th a.streets-view-link").click()
    page.wait_for_url(f"**/city.html?file={ALPHA_LATEST}")
    expect(page.locator("table.legend-stats")).to_be_visible()

    assert errors == []


def test_grid_provider_cells_open_that_providers_own_run(page: Page, base_url):
    """city.html derives its provider from the run filename, so a per-city row
    needs a per-provider way in — otherwise the Mapillary series of a city that
    also has GSV is unreachable from this page. EVERY per-provider cell is that
    way in, not just the date one."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/grid.html")

    alpha = page.locator("#grid-tbody tr", has_text="Alpha City")
    # 3 groups x 4 providers: coverage, Median age and Last collected all
    # survive now that the default trims nothing (#350), so Alpha City's four
    # providers contribute twelve linked cells. The href SET below is still the
    # assertion that matters — a count cannot say WHICH provider's series a
    # cell opens.
    links = alpha.locator("td a.provider-cell-link")
    expect(links).to_have_count(12)
    hrefs = links.evaluate_all("els => els.map(e => e.getAttribute('href'))")
    assert set(hrefs) == {
        f"city.html?file={ALPHA_LATEST}",
        f"city.html?file={ALPHA_MAPILLARY_LATEST}",
        f"city.html?file={ALPHA_KARTAVIEW_LATEST}",
        f"city.html?file={ALPHA_PANORAMAX_LATEST}",
    }, hrefs
    # A Δ belongs to no one provider, so it is never a link. Asserted in the
    # preset that HAS one: the default builds no Δ cell at all now, and "no
    # links inside td.delta-cell" passes trivially against zero of them.
    page.locator("#table-preset").select_option("compare")
    compare_row = page.locator("#grid-tbody tr", has_text="Alpha City")
    expect(compare_row.locator("td.delta-cell").first).to_be_visible()
    expect(compare_row.locator("td.delta-cell a")).to_have_count(0)
    page.locator("#table-preset").select_option("overview")

    # Map Ville has only a Mapillary run: its other providers' cells are
    # plain, not links to nowhere. One per metric group.
    map_ville = page.locator("#grid-tbody tr", has_text="Map Ville")
    expect(map_ville.locator("td a.provider-cell-link")).to_have_count(3)

    # Clicking a Mapillary cell lands on the Mapillary series.
    alpha.locator("td.coverage-cell").nth(1).locator("a").click()
    page.wait_for_url(f"**/city.html?file={ALPHA_MAPILLARY_LATEST}")
    expect(page.locator("table.legend-stats")).to_be_visible()

    assert errors == []


def test_grid_collected_by_filter_replaces_the_multi_provider_checkbox(page: Page, base_url):
    """The old "Multiple providers" checkbox existed only to FIND comparable
    cities, because the un-pivoted layout could not SHOW the comparison. It is
    now an option on the same select the per-provider values live on, so an old
    ?provider= link keeps working and "2+ providers" is one click away."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/grid.html?provider=mapillary")

    rows = page.locator("#grid-tbody tr")
    expect(rows).to_have_count(3)  # Alpha City, Core City and Map Ville
    expect(page.locator('select[data-filter="provider"]')).to_have_value("mapillary")

    page.locator('select[data-filter="provider"]').select_option("multi")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("Alpha City")
    expect(rows.last).to_contain_text("Core City")
    # Alpha City's four series and Core City's two — the series count is summed
    # over the SHOWN rows, so it narrows with them.
    expect(page.locator("#grid-caption")).to_contain_text("2 of 4 cities (6 provider series)")

    assert errors == []


def test_grid_reads_the_provider_screen_as_a_hint_not_a_measure(page: Page, base_url):
    """
    grid.html is the reader of ``provider_screen.json.gz`` (#349). The fixture
    screens Panoramax twice: Alpha City positive (a bound, "≤ 1,234"), Zero
    City a conclusive zero ("0 · none"), Core City and Map Ville never screened
    ("—").
    The column is a hint, so it is NOT in the default view; it lives in its
    own preset, and the zero/positive asymmetry has to survive into the cells.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/grid.html")

    rows = page.locator("#grid-tbody tr")
    expect(rows).to_have_count(4)
    # Never in the default (a hint is not a measure, and the default is the
    # headline read), but the caption names the latest screen's own counts.
    expect(page.locator('th[data-key="screen_panoramax"]')).to_have_count(0)
    expect(page.locator("#grid-caption")).to_contain_text(
        "Panoramax screen 2026-04-20: 1 of 2 cities screened positive (any imagery)"
    )
    # The prose and the series table are shown only because a screen loaded.
    assert page.locator("#grid-screen-about").evaluate("el => el.hidden") is False
    series = page.locator("details.screen-series")
    expect(series).to_have_count(1)
    expect(series.locator("summary")).to_have_text("Panoramax screen over time")
    series.locator("summary").click()
    expect(series.locator("tbody tr")).to_have_count(2)
    expect(series.locator("tbody tr").last).to_contain_text("2026-04-20")

    page.locator("#table-preset").select_option("screen")
    expect(page.locator('th[data-key="screen_panoramax"]')).to_have_count(1)
    expect(
        page.locator("#grid-thead th.th-group", has_text="Growth screen (360°, upper bound)")
    ).to_have_count(1)
    alpha = rows.filter(has_text="Alpha City").locator("td.screen-cell")
    zero = rows.filter(has_text="Zero City").locator("td.screen-cell")
    map_ville = rows.filter(has_text="Map Ville").locator("td.screen-cell")
    expect(alpha).to_have_text("≤ 1,234")
    # The hint's title carries the artifact's OWN caveat, read from the file.
    expect(alpha).to_have_attribute("title", re.compile(r"Upper bounds, not counts\."))
    expect(zero).to_have_text("0 · none")
    expect(zero).to_have_attribute(
        "title", re.compile(r"no imagery of any kind .*a zero is conclusive")
    )
    expect(map_ville).to_have_text("—")

    # The per-provider select keys on the verdict, and round-trips the URL.
    select = page.locator('select[data-filter="screen_panoramax"]')
    select.select_option("none")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Zero City")
    assert "screen_panoramax=none" in page.url
    select.select_option("unscreened")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("Core City")
    expect(rows.last).to_contain_text("Map Ville")

    assert errors == []


def test_grid_renders_as_before_when_the_provider_screen_is_absent(page: Page, base_url):
    """A deployment with no screen published must render grid.html exactly as
    it did before #349: no column, no preset, no filter, no caption clause and
    no screen sections — and no error, since the screen is optional."""
    page.route(
        "**/streetscape-tracker/data/provider_screen.json.gz",
        lambda route: route.fulfill(status=404, body=b"not published"),
    )
    errors = _capture_errors(page)
    page.goto(f"{base_url}/grid.html")

    expect(page.locator("#grid-tbody tr")).to_have_count(4)
    expect(page.locator('#table-preset option[value="screen"]')).to_have_count(0)
    expect(page.locator('select[data-filter="screen_panoramax"]')).to_have_count(0)
    expect(page.locator('th[data-key="screen_panoramax"]')).to_have_count(0)
    expect(page.locator("#grid-caption")).not_to_contain_text("screen")
    assert page.locator("#grid-screen-series").evaluate("el => el.hidden") is True
    assert page.locator("#grid-screen-about").evaluate("el => el.hidden") is True
    # The browser itself logs the 404 as a console error; anything else is ours.
    assert [e for e in errors if "404" not in e] == []


def test_freshness_metric_recolors_by_collection_recency(page: Page, base_url):
    """
    The Freshness metric colors cities by how recently they were collected —
    the direct answer to "which cities were just scraped?". Bucket membership
    shifts as the fixture ages, so assert the fixed bucket set rather than
    which bucket the fixture cities land in today.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/index.html?metric=freshness")

    expect(page.locator('input[name="metric"][value="freshness"]')).to_be_checked()
    expect(page.locator("#legend")).to_have_attribute("aria-label", "Freshness legend")
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)

    # All five recency buckets always render (fixed set, freshest last).
    bars = page.locator("button.legend-column")
    expect(bars).to_have_count(5)
    expect(bars.first).to_have_attribute("aria-label", re.compile("Over 1.5 years"))
    expect(bars.last).to_have_attribute("aria-label", re.compile("Last 3 months"))
    expect(page.locator(".legend-axis")).to_have_text(re.compile(r">18 mo.*3–6\s*<3 mo"))

    # The popup leads with the collected date.
    page.locator("path.leaflet-interactive").first.click(force=True)
    popup = page.locator(".leaflet-popup-content")
    expect(popup).to_have_count(1)
    expect(popup.locator(".popup-collected")).to_contain_text("Collected")

    # The choice survives a reload (persisted in the URL, re-read on load).
    page.keyboard.press("Escape")
    page.reload()
    expect(page.locator('input[name="metric"][value="freshness"]')).to_be_checked()
    expect(page.locator("#legend")).to_have_attribute("aria-label", "Freshness legend")

    assert errors == []


def test_overview_chart_drawer_collapses_and_persists(page: Page, base_url):
    """The scatter plot is docked at the bottom right, open where there is room
    for it (#526), and the collapsed choice persists in
    localStorage."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/index.html")
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)

    body = page.locator("#chart-drawer-body")
    expect(body).to_be_visible()

    page.locator("#chart-drawer-toggle").click()
    expect(body).to_be_hidden()
    # With the drawer collapsed the legend still sits clear of the header.
    header_box = page.locator("header.site-header").bounding_box()
    legend_box = page.locator("#legend").bounding_box()
    assert legend_box["y"] >= header_box["y"] + header_box["height"]

    page.reload()
    expect(page.locator("path.leaflet-interactive")).to_have_count(3)
    expect(page.locator("#chart-drawer-body")).to_be_hidden()

    page.locator("#chart-drawer-toggle").click()
    expect(page.locator("#chart-drawer-body")).to_be_visible()

    assert errors == []


def test_city_page_change_overlay_draws_the_published_diff(page: Page, base_url):
    """
    "Show changes on map" fetches the published diff detail CSV (Alpha City's
    two fixture runs differ by one added pano) and draws it as a dot layer;
    the run-history mini-chart renders alongside the snapshot selector.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator("table.legend-stats")).to_be_visible()

    # Multi-run city: the run-history mini-chart accompanies the selector.
    expect(page.locator("#run-history-chart")).to_be_visible()

    # The change section names the predecessor run.
    expect(page.locator(".legend")).to_contain_text("Since 2026-01-15")

    btn = page.locator("#diff-overlay-btn")
    expect(btn).to_have_text("Show changes on map")
    btn.click()

    # The fetch resolves, counts appear, and the dots land on their own pane.
    status = page.locator("#diff-overlay-status")
    expect(status).to_contain_text("1 added")
    expect(status).to_contain_text("0 removed")
    _expect_pane_ink(page, "diffOverlay", drawn=True)
    expect(page.locator("#diff-overlay-btn")).to_have_text("Hide changes on map")

    # Toggling off clears the pane; back on restores it from the cached layer.
    page.locator("#diff-overlay-btn").click()
    _expect_pane_ink(page, "diffOverlay", drawn=False)
    page.locator("#diff-overlay-btn").click()
    _expect_pane_ink(page, "diffOverlay", drawn=True)

    assert errors == []


# ── Exploration chassis (issue #188) ──────────────────────────────────────────
# The pure logic (filter predicates, URL round-trip, bucketing, preset
# resolution) is unit-tested offline in www/js/__tests__/table-controls.test.js.
# What can only be checked in a real browser is the wiring: that a control
# actually narrows the rendered table, that reloading the URL the page wrote
# reproduces the view, and that the default column set fits without pushing the
# page sideways.


def test_table_search_and_filters_narrow_the_rendered_rows(page: Page, base_url):
    """Typing in the search box and setting a filter must change what is in the
    tbody — and the caption must say "N of M" rather than continuing to report
    the full dataset."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")
    rows = page.locator("#streets-tbody tr")
    expect(rows).to_have_count(3)

    # Free-text search is debounced, so assert on the settled state.
    page.locator("#table-search").fill("map ville")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Map Ville")
    expect(page.locator("#streets-caption")).to_contain_text("1 of 3")

    # Clearing restores every row and the unqualified caption — and puts the
    # network selector back on its DEFAULT rather than blanking it, since a
    # blank network would stack two street-km denominators in one column.
    page.locator(".controls-clear").click()
    expect(rows).to_have_count(3)
    expect(page.locator("#streets-caption")).to_contain_text("3 cities walked on Roads")
    expect(page.locator('select[data-filter="network"]')).to_have_value("drive")

    # A structured filter narrows the same way. Map Ville was never walked by
    # Google Street View.
    page.locator('select[data-filter="provider"]').select_option("gsv")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("Alpha City")
    expect(rows.last).to_contain_text("Core City")

    assert errors == []


def test_range_filter_excludes_rows_with_no_measured_value(page: Page, base_url):
    """A numeric window is a question about a measured quantity: Map Ville's
    only walk is 0.0% by 360° pano, so a 50–100 window must drop it rather
    than treating "no imagery" as somewhere in range."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")
    rows = page.locator("#streets-tbody tr")

    page.locator('input[data-filter="cov"][data-bound="min"]').fill("50")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("Alpha City")
    expect(rows.last).to_contain_text("Core City")

    assert errors == []


def test_the_view_round_trips_through_the_url(page: Page, base_url):
    """The address bar carries the whole view, so a finding can be linked. The
    page writes it with replaceState; reloading that exact URL must reproduce
    the filtered, sorted, preset-selected table."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")
    rows = page.locator("#streets-tbody tr")

    page.locator('select[data-filter="provider"]').select_option("gsv")
    page.locator("#table-preset").select_option("kilometres")
    page.locator('th[data-key="label"] button').click()
    expect(rows).to_have_count(2)

    shared_url = page.url
    assert "provider=gsv" in shared_url
    assert "preset=kilometres" in shared_url
    assert "sort=label" in shared_url

    # Reload the link cold: the controls, the column set and the sort all come
    # back, not just the row filter.
    page.goto(shared_url)
    expect(page.locator("#streets-tbody tr")).to_have_count(2)
    expect(page.locator('select[data-filter="provider"]')).to_have_value("gsv")
    expect(page.locator("#table-preset")).to_have_value("kilometres")
    expect(page.locator('th[data-key="label"]')).to_have_attribute("aria-sort", "ascending")
    # The Kilometres preset shows street length and hides the Walked date.
    expect(page.locator('th[data-key="lengthKm"]')).to_have_count(1)
    expect(page.locator('th[data-key="runDate"]')).to_have_count(0)

    assert errors == []


def test_sorting_survives_a_column_preset_change(page: Page, base_url):
    """The regression the delegated header listener exists for: switching
    presets re-renders the <thead>, which would destroy click handlers bound to
    each button at construction — leaving headers that look sortable and are
    not."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")

    # Kilometres keeps the sorted column (pct_gsv), so the sort carries across
    # the re-render rather than being reset by the drop-the-sorted-column
    # fallback.
    page.locator("#table-preset").select_option("kilometres")
    expect(page.locator('th[data-key="pct_gsv"]')).to_have_attribute("aria-sort", "descending")

    page.locator('th[data-key="label"] button').click()
    expect(page.locator('th[data-key="label"]')).to_have_attribute("aria-sort", "ascending")
    expect(page.locator("#streets-tbody tr").first).to_contain_text("Alpha City")

    page.locator('th[data-key="label"] button').click()
    expect(page.locator('th[data-key="label"]')).to_have_attribute("aria-sort", "descending")
    expect(page.locator("#streets-tbody tr").first).to_contain_text("Map Ville")

    assert errors == []


def test_dropping_the_sorted_column_falls_back_to_a_visible_one(page: Page, base_url):
    """A preset that omits the active sort column must not leave the table
    ordered by something the reader can no longer see."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")
    expect(page.locator('th[data-key="pct_gsv"]')).to_have_attribute("aria-sort", "descending")

    # Network drops the whole coverage group.
    page.locator("#table-preset").select_option("network")
    expect(page.locator('th[data-key="pct_gsv"]')).to_have_count(0)
    expect(page.locator('th[data-key="label"]')).to_have_attribute("aria-sort", "ascending")

    assert errors == []


def test_column_picker_adds_and_drops_columns(page: Page, base_url):
    errors = _capture_errors(page)
    page.goto(f"{base_url}/grid.html")

    # "Grid points" is not in the default Overview preset.
    expect(page.locator('th[data-key="searchPoints"]')).to_have_count(0)
    page.locator(".col-picker summary").click()
    page.locator('input[data-column="searchPoints"]').check()
    expect(page.locator('th[data-key="searchPoints"]')).to_have_count(1)
    # The fixture publishes total_search_points = 4 for Alpha City.
    expect(page.locator("#grid-tbody tr", has_text="Alpha City")).to_contain_text("4")

    # A grouped LEAF is offered under a self-contained name, not the bare
    # provider label its header shows — "GSV" appears under four different
    # metrics and would be four identical checkboxes.
    expect(page.locator(".col-picker")).to_contain_text(
        "Panoramas (per provider — not comparable) — GSV"
    )
    page.locator('input[data-column="panos_gsv"]').check()
    expect(page.locator('th[data-key="panos_gsv"]')).to_have_count(1)
    # Checking ONE leaf of a group still renders the group header over it.
    expect(page.locator("#grid-thead th.th-group", has_text="Panoramas")).to_have_attribute(
        "colspan", "1"
    )

    page.locator(".col-reset").click()
    expect(page.locator('th[data-key="searchPoints"]')).to_have_count(0)
    expect(page.locator('th[data-key="panos_gsv"]')).to_have_count(0)

    assert errors == []


def test_unchecking_every_optional_column_actually_empties_the_table(page: Page, base_url):
    """Regression: resolveVisibleColumns used to treat an explicit "every box
    unchecked" selection the same as "no picker override" and silently kept
    rendering the preset's columns while the checkboxes read unchecked. Only
    the always-on City column (which also carries the row's link, since the
    separate "View on map" column was folded into it) should survive
    unchecking everything, and a reload of the resulting link must reproduce
    that."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/grid.html")

    page.locator(".col-picker summary").click()
    boxes = page.locator("input[data-column]")
    count = boxes.count()
    for i in range(count):
        boxes.nth(i).uncheck()

    # Only the one always-on column remains: City. With no grouped column left
    # visible, the header collapses back to a SINGLE row — the shape
    # driving.html renders permanently, reached here from the other direction.
    expect(page.locator("#grid-thead th")).to_have_count(1)
    expect(page.locator("#grid-thead tr")).to_have_count(1)
    expect(page.locator("#grid-thead th.th-group")).to_have_count(0)
    expect(page.locator('th[data-key="pct_gsv"]')).to_have_count(0)
    for i in range(count):
        expect(boxes.nth(i)).not_to_be_checked()

    # The URL carries the explicit empty selection...
    assert "cols=" in page.url
    reload_url = page.url

    # ...and reloading it cold reproduces the same empty-but-not-default view,
    # rather than snapping back to the preset's columns.
    page.goto(reload_url)
    expect(page.locator("#grid-thead th")).to_have_count(1)
    expect(page.locator("#grid-thead tr")).to_have_count(1)
    page.locator(".col-picker summary").click()
    for i in range(page.locator("input[data-column]").count()):
        expect(page.locator("input[data-column]").nth(i)).not_to_be_checked()

    assert errors == []


@pytest.mark.parametrize("path", ["grid.html", "streets.html", "driving.html"])
def test_the_table_pages_replaced_the_strip_with_per_filter_histograms(page: Page, base_url, path):
    """Issue #250, extended to driving.html. The sorted-column strip is gone
    from the site: it visualized whichever column happened to be sorted, over
    the FILTERED rows, so it silently swapped its metric on a header click and
    collapsed under the very bar-click it invited. Each numeric filter now owns
    one histogram, on one metric, on a fixed axis — and every table page keys
    its coverage filter `cov`, which is why one body covers all three."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/{path}")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    expect(page.locator("#distribution-strip")).to_have_count(0)
    cov = page.locator('.control-histogram[data-histogram="cov"]')
    expect(cov).to_have_count(1)
    expect(cov.locator(".hist-bar").first).to_be_visible()
    # The bars are decorative; the thumbs carry the announced value and the
    # number inputs carry the exact figures.
    expect(cov.locator(".hist-bars")).to_have_attribute("aria-hidden", "true")
    expect(cov.locator(".hist-lo")).to_have_attribute("aria-valuetext", re.compile(r"."))
    expect(cov.locator('input[data-bound="min"]')).to_have_count(1)

    assert errors == []


def test_histogram_slider_narrows_the_table_by_keyboard(page: Page, base_url):
    """The slider must be operable without a pointer, and one keypress has to
    move all three of the things that carry the filter: the rendered rows, the
    precision input beside it, and the URL."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")
    rows = page.locator("#streets-tbody tr")
    expect(rows).to_have_count(3)

    lo = page.locator('.control-histogram[data-histogram="cov"] .hist-lo')
    # The step is derived from the data's own extent (sliderStepFor), so read
    # it rather than hardcoding what today's fixture happens to span.
    step = lo.get_attribute("step")
    lo.press("ArrowRight")

    # Map Ville's walk is flat-imagery-only (0.0% by 360° pano), so any
    # non-zero floor drops it and leaves Alpha City and Core City.
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("Alpha City")
    expect(rows.last).to_contain_text("Core City")
    expect(page.locator('input[data-filter="cov"][data-bound="min"]')).to_have_value(step)
    # URLSearchParams percent-encodes the "~" separator; the wire format itself
    # is unchanged from the plain `range` filter's.
    assert f"cov={step}%7E" in page.url, f"expected cov={step}~ in {page.url}"

    # Full-span is not a filter: arrowing back to the floor clears it from the
    # URL rather than writing an inert "cov=0~".
    lo.press("ArrowLeft")
    expect(rows).to_have_count(3)
    assert "cov=" not in page.url

    assert errors == []


def test_histogram_bars_track_other_controls_but_not_their_own_selection(page: Page, base_url):
    """The crossfilter rule. A histogram is computed over the rows every OTHER
    control has selected: a search query must redraw it, while its own brush
    must not — otherwise the picture collapses under the hand that drew it and
    dragging back out cannot restore bars that are no longer there."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/streets.html")

    def lit_bars():
        """Bars with a non-zero height, i.e. buckets holding rows."""
        return page.evaluate(
            """() => [...document.querySelectorAll(
                 '.control-histogram[data-histogram=cov] .hist-bar')]
                 .filter((b) => parseFloat(b.style.height) > 0).length"""
        )

    before = lit_bars()
    assert before == 3, f"three cities, three distinct coverages: {before} lit bars"

    # Its OWN brush leaves the bars alone — the excluded buckets are dimmed,
    # not removed, and the axis does not rescale. (Typed through the precision
    # input rather than the thumb, which also pins that the two halves of the
    # control stay in step: a bound typed on the right must move the handles
    # and the dimming on the left.)
    page.locator('input[data-filter="cov"][data-bound="min"]').fill("50")
    expect(page.locator("#streets-tbody tr")).to_have_count(2)
    assert lit_bars() == before, "a slider's own selection must not redraw its bars"
    dimmed = page.locator('.control-histogram[data-histogram="cov"] .hist-bar.dimmed')
    expect(dimmed.first).to_be_attached()
    # The buckets holding the surviving rows are NOT dimmed, so dimming reads as
    # "outside the window" rather than "everything but the last bar".
    assert dimmed.count() < 24, "the whole histogram was dimmed"

    # Another control DOES redraw them: the search box is not this filter, so
    # its narrowing is part of the cross-selection the bars are computed over.
    page.locator("#table-search").fill("alpha")
    expect(page.locator("#streets-tbody tr")).to_have_count(1)
    page.wait_for_function(
        """() => [...document.querySelectorAll(
             '.control-histogram[data-histogram=cov] .hist-bar')]
             .filter((b) => parseFloat(b.style.height) > 0).length === 1"""
    )

    assert errors == []


def test_collected_by_scopes_the_numeric_filters(page: Page, base_url):
    """The "Collected by" select is a SCOPE, not merely a row filter (#250).

    A pivoted row holds one number per provider, so "coverage over 10%" is not
    a complete question until you say WHOSE coverage — and before this the two
    controls did not compose at all: the sliders always read a best-across
    field, so on the live catalog "Mapillary + >= 80%" returned 56 cities and
    not one of them had Mapillary coverage over 80. Every one matched on GSV's
    number. This pins the whole interaction in a browser: the field the slider
    reads, the axis it re-seeds to, and the wording that says whose numbers
    these are.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/grid.html")
    rows = page.locator("#grid-tbody tr")
    legend = page.locator("#f-cov-legend")
    cov_min = page.locator('input[data-filter="cov"][data-bound="min"]')
    lo = page.locator('.control-histogram[data-histogram="cov"] .hist-lo')

    # Unscoped it keeps the exists-semantics, with the quantifier spelled out
    # instead of a bare "best" that never said across what.
    expect(legend).to_have_text("Grid coverage % — any provider reaches")
    assert float(lo.get_attribute("max")) >= 75, lo.get_attribute("max")

    # Alpha City qualifies on GSV's 75.0%, Map Ville on Mapillary's 66.7%
    # (and Core City on either):
    # different providers, and either one counts.
    cov_min.fill("10")
    expect(rows).to_have_count(3)

    page.locator('select[data-filter="provider"]').select_option("mapillary")

    # A scope change CLEARS the window rather than carrying it into a domain
    # where it means something else. All three carriers of the filter have to
    # agree it is gone — the rendered rows, the URL, and the precision input,
    # which is the one that used to go on reading "10" after the table had
    # already re-filtered without it.
    expect(cov_min).to_have_value("")
    assert "cov=" not in page.url, page.url
    expect(rows).to_have_count(3)  # every Mapillary city, unfiltered

    # The axis re-seeds to the scoped provider's own range (a deliberate
    # loosening of the fixed-axis rule: a scope change is a different gesture
    # from brushing), and every label moves with it.
    expect(legend).to_have_text("Grid coverage % — Mapillary")
    assert float(lo.get_attribute("min")) > 60, lo.get_attribute("min")
    expect(cov_min).to_have_attribute("aria-label", "Minimum Grid coverage % — Mapillary")
    expect(lo).to_have_attribute("aria-label", "Minimum Grid coverage % — Mapillary")

    # And the slider now reads Mapillary's column: no city reaches 67% on
    # Mapillary (all sit at 66.7), so the honest answer is no rows. Reading
    # best-across here would keep Alpha City on GSV's 75 — a row whose own
    # Mapillary number contradicts the filter that returned it.
    cov_min.fill("67")
    expect(rows).to_have_count(0)

    assert errors == []


def test_a_scoped_window_survives_a_url_restore(page: Page, base_url):
    """Clearing on a scope CHANGE must not clear on a scope ARRIVAL. A shared
    link carries the field and the window together, so the pair is coherent on
    the way in and dropping it would discard the very thing being shared."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/grid.html?provider=mapillary&age=3~")

    rows = page.locator("#grid-tbody tr")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Map Ville")  # 4.0 yrs; the others under 3
    expect(page.locator('input[data-filter="age"][data-bound="min"]')).to_have_value("3")
    expect(page.locator("#f-age-legend")).to_have_text("Median age (yrs) — Mapillary")

    assert errors == []


def test_driving_takes_the_sidebar_without_taking_the_pivot(page: Page, base_url):
    """driving.html shares the chassis, the filter sidebar and the histogram
    filters with grid/streets — but NOT the pivot. Its rows are places, not
    cities-with-a-column-per-provider, so no column declares a `group` and the
    header stays a single <tr>. That makes this the only page whose DEFAULT
    render exercises theadHtml's flat branch, which is why the assertion lives
    here rather than being folded into the shared parametrized tests above.

    Not the branch's only caller, though: it keys off the visible columns, so
    grid.html reaches it too once every grouped column is unchecked (see
    test_unchecking_every_optional_column_actually_empties_the_table). Deleting
    the branch with a future pivoted driving.html would break those pages."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/driving.html")
    expect(page.locator("#driving-table-wrap")).to_be_visible()

    # Shared: the sidebar. (The coverage histogram itself is covered for all
    # three pages by test_the_table_pages_replaced_the_strip_with_per_filter_histograms.)
    expect(page.locator(".table-sidebar")).to_have_count(1)

    # Not shared: the pivot's grouped header, and no Δ cells to go with it —
    # a difference between providers is only a question a pivoted row can ask.
    expect(page.locator("thead th.th-group")).to_have_count(0)
    expect(page.locator("#driving-thead tr")).to_have_count(1)
    expect(page.locator("#driving-tbody td.delta-cell")).to_have_count(0)

    # Re-sorting is still just a sort — and the assertions have to be POSITIVE
    # ones. The strip this replaced was what made a driving.html header click
    # observable (it retargeted itself at the newly sorted column); with the
    # strip gone site-wide, asserting its absence after a click says nothing
    # about the click, and inert header buttons would pass.
    rows = page.locator("#driving-tbody tr")
    expect(page.locator('th[data-key="label"]')).to_have_attribute("aria-sort", "ascending")
    page.locator('th[data-key="coveragePct"] button').click()
    expect(page.locator('th[data-key="coveragePct"]')).to_have_attribute("aria-sort", "descending")
    expect(page.locator('th[data-key="label"]')).to_have_attribute("aria-sort", "none")
    assert "sort=coveragePct" in page.url and "dir=desc" in page.url

    # ...and the ROWS moved, not just the header glyph: the leading row's own
    # coverage figure has to reverse with the direction. Read off the cell
    # rather than matching city names, so the assertion survives a fixture that
    # gains a city.
    def leading_coverage():
        return float(rows.first.locator(".coverage-value").first.inner_text().rstrip("%"))

    most_covered = leading_coverage()
    page.locator('th[data-key="coveragePct"] button').click()
    expect(page.locator('th[data-key="coveragePct"]')).to_have_attribute("aria-sort", "ascending")
    assert leading_coverage() < most_covered

    assert errors == []


@pytest.mark.parametrize("path", ["grid.html", "streets.html", "driving.html"])
def test_the_table_and_its_filters_are_on_the_first_screen(page: Page, base_url, path):
    """These pages are instruments, not articles. A screen of preamble pushed
    both the table and the filter sidebar below the fold, so the lead is now one
    sentence and the rest lives in a closed disclosure. The assertion is the
    outcome, not the word count: the table's first row and the search box both
    have to be visible without scrolling. driving.html is the tightest case —
    it also renders the archive-provenance callout above the layout."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/{path}")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    top = page.evaluate(
        """() => ({
             table: document.querySelector('.streets-table-wrap').getBoundingClientRect().top,
             search: document.querySelector('#table-search').getBoundingClientRect().top,
             viewport: window.innerHeight,
           })"""
    )
    assert top["table"] < top["viewport"] / 2, f"table starts at {top['table']}px"
    assert top["search"] < top["viewport"] / 2, f"search starts at {top['search']}px"

    # The long explanation is still there, just closed.
    about = page.locator("details.page-about")
    expect(about).to_have_count(1)
    assert about.evaluate("el => el.open") is False
    expect(about.locator(".page-about-body")).to_be_hidden()
    about.locator("summary").click()
    expect(about.locator(".page-about-body")).to_be_visible()

    assert errors == []


@pytest.mark.parametrize("path", ["grid.html", "streets.html", "driving.html"])
def test_the_filter_sidebar_spans_the_full_viewport_height(page: Page, base_url, path):
    """ "Always there" means it does not scroll away, and "full extent" means it
    is a column rather than a short card with grey below it. Both come from the
    sidebar itself being the full-height panel — a flex chain through the
    <details> does not survive Chromium's ::details-content box. Since #438 it
    is docked: fixed to the window's left edge, directly under the 44px header."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/{path}")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    box = page.evaluate(
        """() => {
             const a = document.querySelector('.table-sidebar');
             const c = getComputedStyle(a);
             const r = a.getBoundingClientRect();
             return {h: r.height, left: r.left, top: r.top, viewport: window.innerHeight,
                     position: c.position, background: c.backgroundColor};
           }"""
    )
    assert box["position"] == "fixed"
    assert box["left"] == 0, f"sidebar is not docked to the window edge (left={box['left']})"
    assert box["top"] == 44, f"sidebar does not start under the header (top={box['top']})"
    assert box["h"] > box["viewport"] * 0.85, f"sidebar is only {box['h']}px of {box['viewport']}px"
    # The container is the panel, so the height is visible rather than notional.
    assert box["background"] not in ("rgba(0, 0, 0, 0)", "transparent"), box["background"]

    # ...and it stays put when the table scrolls past it.
    page.mouse.wheel(0, 1200)
    page.wait_for_timeout(200)
    assert (
        page.evaluate("() => document.querySelector('.table-sidebar').getBoundingClientRect().top")
        < 100
    ), "sidebar scrolled away instead of sticking"

    assert errors == []


@pytest.mark.parametrize("path", ["grid.html", "streets.html", "driving.html"])
def test_filter_sidebar_sits_beside_the_table_and_collapses_on_narrow_screens(
    page: Page, base_url, path
):
    """Issue #250's layout: a ~280px filter column beside the table at desktop
    width (docked to the window's left edge since #438), collapsing to a
    "Filters" disclosure below 900px. The one state that
    must be unreachable is "collapsed, then widened" — the summary is hidden at
    desktop width, so a panel left closed would strand filters that are in the
    URL and cannot be seen or changed."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/{path}")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    aside = page.locator(".table-sidebar")
    table = page.locator(".streets-table-wrap")
    expect(aside).to_be_visible()
    # Beside, not above: the sidebar's right edge is left of the table's left.
    boxes = page.evaluate(
        """() => {
             const a = document.querySelector('.table-sidebar').getBoundingClientRect();
             const t = document.querySelector('.streets-table-wrap').getBoundingClientRect();
             return {aRight: a.right, tLeft: t.left};
           }"""
    )
    gap = boxes["tLeft"] - boxes["aRight"]
    # Beside it, not under it and not drifted away from it: the content offset
    # is 24px past the 280px panel.
    assert 0 <= gap <= 30, f"sidebar-to-table gap is {gap}px"
    # At this width the disclosure is a plain panel, with no toggle to find.
    expect(page.locator(".sidebar-disclosure > summary")).to_be_hidden()
    expect(table).to_be_visible()

    # Narrow: the summary becomes the toggle and closing it hides the filters.
    page.set_viewport_size({"width": 600, "height": 900})
    summary = page.locator(".sidebar-disclosure > summary")
    expect(summary).to_be_visible()
    expect(summary).to_have_text("Filters")
    expect(page.locator("#table-search")).to_be_visible()
    summary.click()
    expect(page.locator("#table-search")).to_be_hidden()

    # Widening re-opens it, rather than leaving a hidden panel with no toggle.
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(page.locator("#table-search")).to_be_visible()
    expect(page.locator(".sidebar-disclosure > summary")).to_be_hidden()

    assert errors == []


def _wrap_overflow(page: Page) -> float:
    """How far the table overflows its scrolling wrap (<= 0 means it fits)."""
    return page.evaluate(
        """() => {
             const wrap = document.querySelector('.streets-table-wrap');
             return wrap.scrollWidth - wrap.clientWidth;
           }"""
    )


@pytest.mark.parametrize("path", ["grid.html", "streets.html", "driving.html"])
def test_the_docked_sidebar_collapses_to_a_rail_and_remembers_it(page: Page, base_url, path):
    """#438: the docked filters collapse to a narrow rail, handing the width to
    the table. The toggle stays in place (so focus is never lost), reports its
    state through aria-expanded, takes the controls out of the tab order, and
    the choice survives a reload."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/{path}")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    toggle = page.locator(".sidebar-toggle")
    wrap_width = "() => document.querySelector('.streets-table-wrap').clientWidth"
    expect(toggle).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(toggle).to_have_attribute("aria-controls", "table-sidebar-panel")
    expect(page.locator("#table-sidebar-panel")).to_have_count(1)
    before = page.evaluate(wrap_width)

    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(toggle).to_be_focused()
    expect(page.locator("#table-search")).to_be_hidden()
    aside_width = page.evaluate(
        "() => document.querySelector('.table-sidebar').getBoundingClientRect().width"
    )
    assert aside_width <= 48, f"collapsed rail is {aside_width}px wide"
    gained = page.evaluate(wrap_width) - before
    assert gained >= 230, f"collapsing gave the table only {gained}px"

    page.reload()
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()
    expect(page.locator(".sidebar-toggle")).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#table-search")).to_be_hidden()

    page.locator(".sidebar-toggle").click()
    expect(page.locator("#table-search")).to_be_visible()

    assert errors == []


def test_the_collapsed_preference_is_shared_across_pages_but_not_on_narrow_screens(
    page: Page, base_url
):
    """One stored preference for all three pages — it is about the layout, not
    one page's view. Below the breakpoint the <details> owns the filters, so a
    stored "collapsed" must never hide them there."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/grid.html")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()
    page.locator(".sidebar-toggle").click()

    page.goto(f"{base_url}/streets.html")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()
    expect(page.locator(".sidebar-toggle")).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#table-search")).to_be_hidden()

    page.set_viewport_size({"width": 600, "height": 900})
    expect(page.locator(".sidebar-toggle")).to_be_hidden()
    expect(page.locator(".sidebar-disclosure > summary")).to_be_visible()
    expect(page.locator("#table-search")).to_be_visible()

    assert errors == []


def test_the_collapsed_rail_counts_the_filters_it_hides(page: Page, base_url):
    """Collapsed filters still remove rows, so the rail says how many are
    active — and a filter at its default (streets.html's network) is not one."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/streets.html")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()
    toggle = page.locator(".sidebar-toggle")

    toggle.click()
    expect(toggle.locator(".sidebar-badge")).to_have_count(0)

    toggle.click()
    page.fill("#table-search", "a")
    toggle.click()
    expect(toggle.locator(".sidebar-badge")).to_have_text("1 active")

    # A filter that arrives in the URL is applied after the toggle is first
    # painted, so the count has to follow the filters, not just the clicks.
    page.goto(f"{base_url}/streets.html?q=a")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()
    expect(page.locator(".sidebar-toggle .sidebar-badge")).to_have_text("1 active")

    assert errors == []


# The streets preset that carries the best-area columns (#493). At four providers
# it is wider than a 1920px window, so it scrolls inside the wrap; every other
# preset still has to fit (#438). Named exactly, so a second preset outgrowing
# the window fails, and so does this one losing its columns.
_STREETS_PRESETS_THAT_SCROLL = {"bestarea"}


def _presets_that_overflow(overflow: dict) -> set:
    return {preset for preset, px in overflow.items() if px > 0}


def test_collapsing_the_sidebar_fits_every_streets_preset_at_1600px(page: Page, base_url):
    """#438's laptop/scaled-monitor band: at a 1600px window every streets
    preset but Best area must fit unscrolled once the sidebar is collapsed.

    A preset that ALSO fits with the sidebar open proves nothing about the
    collapse, so each preset is measured both ways and the default — the
    preset a reader lands on — is required to be one that only the collapse
    makes fit. The others are still asserted to fit."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1600, "height": 900})
    page.goto(f"{base_url}/streets.html")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    toggle = page.locator(".sidebar-toggle")
    values = page.locator("#table-preset option").evaluate_all("opts => opts.map(o => o.value)")
    assert len(values) >= 2, f"expected several presets, got {values}"
    open_overflow = {}
    collapsed_overflow = {}
    for value in values:
        # The preset picker lives in the panel, so switch while it is open,
        # then collapse it to measure.
        page.select_option("#table-preset", value)
        open_overflow[value] = _wrap_overflow(page)
        toggle.click()
        collapsed_overflow[value] = _wrap_overflow(page)
        toggle.click()

    assert _presets_that_overflow(collapsed_overflow) == _STREETS_PRESETS_THAT_SCROLL, (
        collapsed_overflow
    )
    assert open_overflow[values[0]] > 0, (
        f"the default fits at 1600px with the sidebar open, so the collapse is untested: {open_overflow}"
    )

    assert errors == []


def _store_collapsed(page: Page) -> None:
    """Pre-set the stored "filters collapsed" preference before any page script runs."""
    page.add_init_script("localStorage.setItem('streetscape.sidebarCollapsed', '1')")


@pytest.mark.parametrize("path", ["grid.html", "streets.html", "driving.html"])
def test_a_stored_collapse_applies_before_the_data_loads(page: Page, base_url, path):
    """The sidebar mounts only once the data has loaded, so a collapse read
    there would shift the page 236px sideways on every load (the review of
    #439 measured it). The inline <head> script applies it before first paint;
    the proof is a load whose data NEVER arrives, which must already have the
    collapsed offset, and a full load whose heading sits at the same spot."""
    _store_collapsed(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    h1_left = "() => document.querySelector('.streets-main h1').getBoundingClientRect().left"

    # A NAMED handler, removed by name. unroute(pattern) alone removes every
    # route for the pattern, the autouse fixture route included, and the second
    # load then fetched the live production site: green while it answered, red
    # the day it did not (issue #458).
    def abort(route):
        route.abort()

    page.route("**/streetscape-tracker/data/**", abort)
    page.goto(f"{base_url}/{path}")
    expect(page.locator(".table-sidebar")).to_have_count(0)
    before = page.evaluate(h1_left)
    assert page.evaluate("() => document.documentElement.dataset.sidebar") == "collapsed"
    page.unroute("**/streetscape-tracker/data/**", abort)

    page.goto(f"{base_url}/{path}")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()
    after = page.evaluate(h1_left)
    assert before == after, f"heading moved from {before}px to {after}px once the sidebar mounted"
    assert after < 100, f"collapsed offset not applied (heading at {after}px)"


def test_the_toggle_stays_reachable_when_the_filter_list_scrolls(page: Page, base_url):
    """grid.html's filters are taller than a 900px window, so the panel
    scrolls; the toggle must not scroll away with them."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/grid.html")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    scrolled = page.evaluate(
        """() => {
             const a = document.querySelector('.table-sidebar');
             a.scrollTop = a.scrollHeight;
             return a.scrollTop;
           }"""
    )
    assert scrolled > 0, "the filter panel does not scroll here, so this proves nothing"
    top = page.evaluate(
        "() => document.querySelector('.sidebar-toggle').getBoundingClientRect().top"
    )
    assert 40 <= top <= 50, f"toggle scrolled to top={top}px"
    page.locator(".sidebar-toggle").click()
    expect(page.locator("#table-search")).to_be_hidden()

    assert errors == []


def test_the_content_is_capped_on_an_ultrawide(page: Page, base_url):
    """The table is `width: 100%`, so past the widest preset extra window width
    would only stretch every leaf. The cap is 1760px: driving.html's Plan
    preset, the widest on the site, measured ~1640px on production."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 2560, "height": 1440})
    page.goto(f"{base_url}/streets.html")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    width = page.evaluate("() => document.querySelector('.streets-table-wrap').clientWidth")
    assert width == 1760, f"the table wrap is {width}px at a 2560px window"

    assert errors == []


@pytest.mark.parametrize("collapsed", [False, True])
def test_a_printout_carries_no_sidebar(page: Page, base_url, collapsed):
    """A landscape sheet is wide enough to take the docked branch, and a fixed
    panel repeats on every printed page — so print hides it and drops the
    offset, whichever state the reader left it in."""
    errors = _capture_errors(page)
    if collapsed:
        _store_collapsed(page)
    page.set_viewport_size({"width": 1100, "height": 900})
    page.goto(f"{base_url}/streets.html")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()
    page.emulate_media(media="print")

    expect(page.locator(".table-sidebar")).to_be_hidden()
    left = page.evaluate(
        "() => document.querySelector('.streets-table-wrap').getBoundingClientRect().left"
    )
    assert left <= 30, f"the table starts at {left}px on the printout"

    assert errors == []


@pytest.mark.parametrize(
    "path,artifact",
    [
        ("grid.html", "cities.json.gz"),
        ("streets.html", "streetwalks.json.gz"),
        ("driving.html", "driving_plan.json.gz"),
    ],
)
def test_a_page_with_nothing_published_shows_no_empty_sidebar(page: Page, base_url, path, artifact):
    """Fail the page's own artifact and it must render the status line ALONE.

    Not a defensive branch: every one of these is a real state of a real
    deployment — driving.html before its first `scheduler fetch-driving-plan`,
    streets.html before the first road walk, plus a transient 404 on any of
    them. The sidebar is a full-viewport-height white panel (docked since #438),
    so an unconditional one meant a viewport-tall empty panel beside a
    one-line "nothing published yet" message, and an empty `aria-label`led
    landmark for anyone navigating by landmark.

    The fix is in the chassis rather than in the three pages: `.table-layout`
    is authored `hidden` and only `createTableControls` clears it, and every
    empty/error path returns before reaching it."""
    errors = _capture_errors(page)

    def fail_artifact(route):
        route.fulfill(status=404, body=b"nothing published")

    page.route(f"**/streetscape-tracker/data/{artifact}", fail_artifact)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/{path}")

    status = page.locator(".table-status")
    expect(status).to_be_visible()
    expect(status).not_to_have_text("")
    # No sidebar, no landmark, no filters.
    expect(page.locator(".table-sidebar")).to_have_count(0)
    expect(page.locator('aside[aria-label="Search and filters"]')).to_have_count(0)
    expect(page.locator("#table-search")).to_have_count(0)
    expect(page.locator(".streets-table tbody tr")).to_have_count(0)

    # The page head is still there: this is an empty state, not a broken page.
    expect(page.locator(".page-head h1")).to_be_visible()

    # The `hidden` attribute specifically, asserted on the attribute rather
    # than through to_be_hidden(): an unrendered layout has no content, so it
    # collapses to zero height and Playwright calls it hidden either way. What
    # must hold is that it is DECLARED hidden and stays that way — otherwise a
    # later page that authors trailing content inside .table-content (as
    # driving.html does, with its revision history and limits sections) gets a
    # visible layout with an empty docked-sidebar gutter beside it.
    assert page.locator(".table-layout").get_attribute("hidden") is not None
    assert (
        page.evaluate("() => getComputedStyle(document.querySelector('.table-layout')).display")
        == "none"
    ), "the [hidden] attribute lost to the layout's own display: block"

    # A 404 on driving_plan.json.gz is logged by driving.js on purpose, and
    # streets.html's cities.json.gz path warns; neither is a page error.
    assert [e for e in errors if "404" not in e and "Error loading" not in e] == []


def test_driving_page_joins_the_plan_against_observed_imagery(page: Page, base_url):
    """
    The Driving page's whole reason to exist is the contradiction: Google's
    feed says Alphastate's campaign closed in 2019, while Alpha City's imagery
    was captured in 2024. If that row ever renders as a bare "campaign closed",
    the page is actively misleading — a closed plan entry would read as
    evidence the area was not driven, which is exactly the inference the real
    Israel data disproves.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/driving.html")

    expect(page.locator("#driving-table-wrap")).to_be_visible()
    row = page.locator("tbody tr", has=page.locator("th", has_text="Alpha City"))
    expect(row).to_contain_text("Driven, unplanned")

    # The archive's own thinness is stated, not left for the reader to assume.
    expect(page.locator("#driving-provenance")).to_contain_text("2026-04-20")
    expect(page.locator("#driving-provenance")).to_contain_text("driving distance")

    # A city Google has an open window for reads as such.
    zero = page.locator("tbody tr", has=page.locator("th", has_text="Zero City"))
    expect(zero).to_contain_text("Driving now")

    assert errors == []


def test_driving_page_lists_untracked_plan_areas_as_rows(page: Page, base_url):
    """
    The "Tracked?" column only carries information if untracked places are rows
    too — otherwise it reads "yes" on every row and answers nothing. Chubut is
    in Google's plan and has no city in the fixture, so it must appear as a row
    marked not tracked, with its observed columns empty rather than zeroed.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/driving.html")
    expect(page.locator("#driving-table-wrap")).to_be_visible()

    row = page.locator("tbody tr", has=page.locator("th", has_text="Chubut"))
    expect(row).to_contain_text("Not tracked")
    expect(row).to_contain_text("Driving now")
    # No run to open, so no link out — degrade, don't fabricate.
    expect(row.locator("th a")).to_have_count(0)

    # And the filter can isolate either universe.
    page.select_option("[data-filter='scope']", "area")
    expect(page.locator("tbody tr")).to_have_count(1)

    assert errors == []


def test_driving_page_says_not_on_gsv_rather_than_tracked_with_blank_columns(page: Page, base_url):
    """A city EXCLUDED from gsv is not a city Google has not driven (#301).

    Every Google column on this page is derived from the gsv run, so before
    schema v4 carried `excluded_channels` such a city rendered as "Tracked"
    with all of them blank — under a legend that says blank means "no Google
    imagery" / "no Google drive to date". Map Ville is collected (Mapillary)
    and excluded from both GSV channels, so it must say so.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/driving.html")
    expect(page.locator("#driving-table-wrap")).to_be_visible()

    row = page.locator("tbody tr", has=page.locator("th", has_text="Map Ville"))
    expect(row).to_contain_text("Not on GSV")
    # The label is the whole point: "Tracked" here is the wrong claim, and it
    # is the string that was rendered before.
    assert "Tracked" not in row.inner_text()

    assert errors == []


def test_driving_page_shows_capture_history_and_plan_revisions(page: Page, base_url):
    """
    The two halves of "the past". The sparkline is the observable drive history
    (Alpha City was captured in 2018, 2020 and 2024 — three drives a single
    median age would hide), and the revision log is the archive's own reason to
    exist: Google overwrites the feed in place, so a Yes->No flip is
    unobservable to anyone who was not watching at the time.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/driving.html")
    expect(page.locator("#driving-table-wrap")).to_be_visible()

    row = page.locator("tbody tr", has=page.locator("th", has_text="Alpha City"))
    spark = row.locator(".spark-bar")
    expect(spark.first).to_be_attached()
    # 2018..2024 inclusive is seven year slots, four of them empty.
    assert spark.count() == 7

    revisions = page.locator("#driving-revisions")
    expect(revisions).to_be_visible()
    expect(revisions).to_contain_text("2026-04-10")
    expect(revisions).to_contain_text("1 campaign closed")
    expect(revisions).to_contain_text("Alphastate")

    assert errors == []


def test_driving_page_row_links_to_the_city_page(page: Page, base_url):
    """The artifact carries csv_filename precisely so a row can link out —
    city.html is addressed by run filename, not city_id."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/driving.html")
    expect(page.locator("#driving-table-wrap")).to_be_visible()

    page.locator("tbody th a").first.click()
    page.wait_for_url("**/city.html?file=**")

    assert errors == []


@pytest.mark.parametrize("path", ["grid.html", "streets.html", "driving.html"])
def test_city_name_cell_is_truncated_not_left_to_overflow(page: Page, base_url, path):
    """The committed fixture's city names are short ("Alpha City"), so this
    can't observe an actual ellipsis firing — it instead confirms the CSS rule
    that handles the real worldwide-frame names (60+ chars, issue #115) is
    actually wired onto the live cell, not just sitting unused in the
    stylesheet. Regression: this column used to have no width limit at all, so
    a single long production label could push the whole table into horizontal
    scroll even though the short-named fixture never triggered it."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/{path}")
    cell = page.locator(".streets-table tbody th[scope='row']").first
    expect(cell).to_be_visible()
    style = cell.evaluate(
        "el => { const s = getComputedStyle(el); "
        "return {maxWidth: s.maxWidth, overflow: s.overflow, textOverflow: s.textOverflow}; }"
    )
    assert style["maxWidth"] not in ("none", ""), "city-name cell has no max-width set"
    assert style["overflow"] == "hidden"
    assert style["textOverflow"] == "ellipsis"

    assert errors == []


@pytest.mark.parametrize("path", ["grid.html", "streets.html", "driving.html"])
def test_the_page_itself_never_scrolls_sideways(page: Page, base_url, path):
    """The DOCUMENT must not scroll sideways, on any of the three table pages.

    This is the half of #188's rule that survives #350. A wide table is now
    expected on the two pivoted pages — they carry every metric group at every
    provider count, which is wider than the measure from three providers up —
    but it has to stay inside `.streets-table-wrap`. That containment is a
    real, previously-broken property: the wrap needs `position: relative` or
    the header's absolutely-positioned `.visually-hidden` span resolves against
    the initial containing block and drags the whole page sideways with it.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/{path}")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 0, f"{path} scrolls sideways by {overflow}px at 1440px wide"

    assert errors == []


def test_driving_table_still_fits_its_container(page: Page, base_url):
    """`driving.html` keeps the strict fit that the pivoted pages gave up.

    A driving row is a PLACE, with a flat single-row header and no per-provider
    fan-out, so its width does not grow with the provider count and there is
    nothing forcing it past the measure. Keeping the assertion here is what
    stops #350's relaxation leaking onto a page that never needed it.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/driving.html")
    expect(page.locator("tbody tr").first).to_be_visible()

    table_overflow = page.evaluate(
        """() => {
             const wrap = document.querySelector('.streets-table-wrap');
             return wrap.scrollWidth - wrap.clientWidth;
           }"""
    )
    assert table_overflow <= 0, f"driving.html table overflows its container by {table_overflow}px"

    assert errors == []


def test_every_streets_preset_fits_unscrolled_on_a_large_monitor(page: Page, base_url):
    """At a 1920px window, no streets.html preset but Best area (#493) scrolls
    sideways (#438).

    Until #438 the page was capped at 1500px, so the wrap was 1160px however
    wide the window was and the four-provider default scrolled on a 27"
    monitor beside ~1000px of empty screen. Every preset is walked rather than
    the default alone, since a layout that fit Overview but not Kilometres
    would pass a default-only check.

    A preset that also fits at 1440px is no evidence about the wide layout, so
    each is measured at both widths, and the default is required to be one
    that overflows at 1440px — otherwise the fixture is too narrow to tell the
    old capped layout from this one.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/streets.html")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()
    values = page.locator("#table-preset option").evaluate_all("opts => opts.map(o => o.value)")
    assert len(values) >= 2, f"expected several presets, got {values}"

    narrow_overflow = {}
    for value in values:
        page.select_option("#table-preset", value)
        narrow_overflow[value] = _wrap_overflow(page)
    assert narrow_overflow[values[0]] > 0, (
        f"the default fits at 1440px, so this fixture cannot tell the layouts apart: {narrow_overflow}"
    )

    page.set_viewport_size({"width": 1920, "height": 1080})
    wide_overflow = {}
    for value in values:
        page.select_option("#table-preset", value)
        wide_overflow[value] = _wrap_overflow(page)
    assert _presets_that_overflow(wide_overflow) == _STREETS_PRESETS_THAT_SCROLL, wide_overflow

    assert errors == []


@pytest.mark.parametrize("path", ["grid.html", "streets.html"])
def test_the_city_column_stays_pinned_while_the_table_scrolls(page: Page, base_url, path):
    """The pivoted tables scroll sideways now (#350), so the row header is
    pinned — otherwise a scrolled row has no name, and reading a DATE against a
    named city is the whole reason those columns made the table wide.

    Asserted as behaviour rather than as a CSS declaration: `position: sticky`
    silently does nothing without a scrolling ancestor, and an assertion that
    only read `getComputedStyle` would pass on a page where it never engaged.

    1440×900, the same viewport as every other layout test here. It ran at
    1000px until #354 because the fixture carried three providers where
    production carried four, and three fit 1440px — so the wider viewport
    would have left nothing to scroll and the test would have passed having
    exercised nothing. The fixture is four deep now, which is production's
    count, so the ordinary desktop width is once again the case worth asking
    about.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/{path}")
    expect(page.locator(".streets-table tbody tr").first).to_be_visible()

    wrap = page.locator(".streets-table-wrap")
    scrollable = wrap.evaluate("el => el.scrollWidth - el.clientWidth")
    assert scrollable > 0, (
        f"{path} does not overflow its wrap, so nothing here is under test — "
        "the default preset was trimmed, or the fixture lost a provider"
    )

    city = page.locator("#streets-tbody tr, #grid-tbody tr").first.locator("th").first
    before = city.bounding_box()["x"]
    wrap.evaluate("el => el.scrollLeft = el.scrollWidth - el.clientWidth")
    page.wait_for_timeout(100)
    after = city.bounding_box()["x"]

    assert abs(after - before) <= 1, (
        f"{path}: the city column moved {after - before:.0f}px when the table was "
        "scrolled to its far edge; it should stay pinned"
    )
    # And it has to be opaque, or the scrolled columns show through it.
    bg = city.evaluate("el => getComputedStyle(el).backgroundColor")
    assert "rgba(0, 0, 0, 0)" not in bg, f"{path}: the pinned city cell is transparent ({bg})"

    assert errors == []


def test_streets_default_view_shows_median_age_and_walk_dates(page: Page, base_url):
    """Coverage AND recency are what a Project Sidewalk deployment decision
    reads, so the streets default has to carry Median age — and no other
    streets preset names it, which is what made losing it total rather than
    inconvenient.

    The width gate above cannot catch this, and is the reason it went unnoticed:
    that test was GREEN precisely because #334's trim had dropped the column at
    three providers. "Fits" and "says anything useful" are two assertions, and
    only one of them was being made.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/streets.html")
    expect(page.locator("#streets-tbody tr").first).to_be_visible()

    # The fixture's Alpha City is walked by four providers — production's
    # count, and one past the three at which the old trim fired.
    groups = page.locator("thead th.th-group")
    expect(groups.filter(has_text="Median age")).to_have_count(1)
    expect(groups.filter(has_text="Walked")).to_have_count(1)

    # …and the group is populated, not an empty header: a spanning header with
    # no leaves under it would still satisfy the assertions above.
    ages = page.locator("#streets-tbody td", has_text="yrs")
    assert ages.count() > 0, "Median age header is present but no cell renders an age"
    walked = page.locator("#streets-tbody td", has_text=re.compile(r"^\d{4}-\d{2}-\d{2}$"))
    assert walked.count() > 0, "Walked header is present but no cell renders a date"

    assert errors == []


def test_grid_default_view_shows_when_each_provider_last_collected(page: Page, base_url):
    """The grid twin of the test above, and the page where the loss ran longest.

    "Last collected" was the trailing group of grid's Overview, so #334's trim
    took it from the THIRD provider on — and production has been four deep.
    The Provenance preset answered the same question, which is why this read as
    a deferral rather than a defect for two releases; #350 decided a collection
    date is not something a reader should have to change presets to see.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/grid.html")
    expect(page.locator("#grid-tbody tr").first).to_be_visible()

    groups = page.locator("thead th.th-group")
    expect(groups.filter(has_text="Median age")).to_have_count(1)
    expect(groups.filter(has_text="Last collected")).to_have_count(1)

    collected = page.locator("#grid-tbody td", has_text=re.compile(r"^\d{4}-\d{2}-\d{2}$"))
    assert collected.count() > 0, "Last collected header is present but no cell renders a date"

    assert errors == []


# ── Dots or squares on a dense city (issue #77) ──────────────────────────────

# What the pano layer is drawing against what it could, read from the page's
# own state. Leaflet's bounds are inclusive, as pano-overview.js's are, so a
# brute-force count over the in-mode panos is the exact answer the index
# must give. `onMap` is Leaflet's own count of pano markers and `held` the page's. `DRAWN_AREA_PAD` is city.js's own constant, so the padded count is
# over the very area the tier is counted on.
_DENSE_STATE_FN = """() => {
  const visible = map.getBounds();
  const padded = visible.pad(DRAWN_AREA_PAD);
  const count = (b, ps) => ps.filter((p) => b.contains(p)).length;
  const population = __panos.ids().map(__panos.at);
  const dots = __panos.dots();
  return {
    tier: mapTier,
    mode: lastPlan.mode,
    onMap: dots.length,
    held: drawn.size,
    squareTiles: document.querySelectorAll(".pano-squares canvas").length,
    inViewTotal: count(visible, population),
    paddedTotal: count(padded, population),
    drawnInView: count(visible, dots.map((m) => m.getLatLng())),
    flatsOnMap: flatOnlyMarkers.filter((m) => map.hasLayer(m)).length,
    flatsHeld: [...drawn.values()].filter((m) => flatOnlyMarkers.includes(m)).length,
    notice: document.getElementById("map-drawn-notice")?.textContent ?? null,
    status: document.getElementById("map-tier-status").textContent,
  };
}"""

_COMPLETE = "Every panorama in view is now drawn."
_COMPLETE_YEAR = "Every panorama of this year in view is now drawn."
_OVERVIEW = (
    "Too many panoramas in view to draw each one: the map now shows squares colored by "
    "median capture year. Zoom in to see each panorama."
)

# The square a point falls in, as painted: [r, g, b, a] from the canvas of the
# tile on screen there, or null when there is no tile. The tile and pixel come
# from Leaflet's own projection, not from the page's binning. Waits for the
# tile's fade-in, so a canvas that is never shown is never read as painted.
_SQUARE_JS = """async ([lat, lng]) => {
  const frame = () => new Promise((r) => requestAnimationFrame(r));
  const z = map.getZoom();
  const p = map.project([lat, lng], z).divideBy(256);
  const find = () => squaresLayer?._tiles[`${Math.floor(p.x)}:${Math.floor(p.y)}:${z}`]?.el;
  for (let i = 0; i < 180; i++) {
    const s = find()?.isConnected ? getComputedStyle(find()) : null;
    if (s && s.visibility === "visible" && s.opacity === "1") break;
    await frame();
    if (i === 179) return null;
  }
  const el = find();
  const box = el.getBoundingClientRect();
  const at = map.latLngToContainerPoint([lat, lng]);
  const map0 = map.getContainer().getBoundingClientRect();
  const x = map0.left + at.x, y = map0.top + at.y;
  if (x < box.left - 1 || x > box.right + 1 || y < box.top - 1 || y > box.bottom + 1) return "misplaced";
  const col = Math.floor((p.x % 1) * el.width), row = Math.floor((p.y % 1) * el.height);
  return [...el.getContext("2d").getImageData(col, row, 1, 1).data];
}"""


def _district(col: int, row: int) -> tuple:
    """The middle of a district of the dense cities, on a pano, and its capture year.

    ``build_fixture.write_dense_city`` gives each district one year; the middle is
    three blocks from any other, far more than a square at the fitted zoom.
    """
    x, y = ((d * bf.DENSE_DISTRICT_BLOCKS + 3) * bf.DENSE_BLOCK_M for d in (col, row))
    m_lon = 111_320 * math.cos(math.radians(44.0))
    return [44.0 + (y + 1) / 111_320, -121.0 + x / m_lon], 2008 + (col * 7 + row * 3) % 17


_FULL, _DIM = round(255 * 0.9), round(255 * 0.2)


def _assert_square(page: Page, district: tuple, alpha: int):
    """A district's middle square is painted in its year's colour at ``alpha``, or
    (``alpha`` 0) is transparent."""
    point, year = district
    got = page.evaluate(_SQUARE_JS, point)
    if alpha == 0:
        assert got == [0, 0, 0, 0], (district, got)
        return
    css = page.evaluate(f"getColor(new Date().getFullYear() - {year}, providerGlobal)")
    want = [int(v) for v in re.findall(r"\d+", css)]
    # A canvas stores premultiplied colour, so a faint pixel reads back rounded.
    assert got == pytest.approx([*want, alpha], abs=4), (district, got)


def _log_announcements(page: Page):
    """Keep every text the tier's live region is given from now on."""
    page.evaluate("""() => {
      const el = document.getElementById("map-tier-status");
      window.__said = [];
      new MutationObserver(() => window.__said.push(el.textContent))
        .observe(el, { childList: true, characterData: true, subtree: true });
    }""")


def _said(page: Page) -> list:
    return page.evaluate("new Promise((r) => setTimeout(() => r(window.__said.splice(0))))")


def _dense_state(page: Page) -> dict:
    """The state above; a pano marker exists exactly while it is on the map."""
    s = page.evaluate(_DENSE_STATE_FN)
    assert s["held"] == s["onMap"], s
    return s


def _zoom_by(page: Page, dz: int, tier: str):
    """Zoom about the centre without animation and wait for the planned tier."""
    page.evaluate(f"void map.setZoom(map.getZoom() + ({dz}), {{animate: false}})")
    page.wait_for_function(f"mapTier === '{tier}'")


def test_zooming_into_a_dense_city_draws_every_pano_in_view(page: Page, base_url, dense_cities):
    """Issue #77: above RENDER_CAP, zooming in brings back every dropped pano.

    Before #77 the cap was one GLOBAL spatial sample, so at street level a fully
    covered street still drew about two panos in three here (40,000 of 59,316).
    Asserted as exact equality against a brute-force count, so a dot tier that
    sampled goes red. The wide view counts every pano in squares instead: read
    from their pixels, in districts of one known capture year.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    url = f"{base_url}/city.html?file={dense_cities['gsv']['csv']}"
    page.goto(url)
    expect(page.locator("#map-drawn-notice")).to_be_visible()

    # Fitted to the whole city: too many in view, so squares and no dot at all.
    s = _dense_state(page)
    in_mode = 60_000 - dense_cities["gsv"]["n_contributor"]  # Google-only by default
    assert (s["tier"], s["mode"], s["onMap"]) == ("overview", "squares", 0)
    assert s["notice"] == (
        f"Showing all {in_mode:,} dated panoramas as squares colored by their median capture "
        "year. Zoom in to see each one."
    )
    assert s["status"] == "", "the first plan must not announce anything"
    # Each district in its own year's colour; the one with no imagery is empty.
    for district in ((0, 0), (0, 1), (1, 0), (3, 3)):
        _assert_square(page, _district(*district), _FULL)
    _assert_square(page, _district(*bf.DENSE_EMPTY_DISTRICT), 0)
    # Sized for the city's own latitude: at 44°N a GSV square steps up to 28 m, so
    # a tile has half as many a side as it would on the equator.
    side, want, equator = page.evaluate("""() => {
      const z = map.getZoom();
      return [document.querySelector(".pano-squares canvas").width,
              ...[44, 0].map((lat) => 2 ** (squareLevel(z, lat, "gsv") - z))];
    }""")
    assert side == want != equator
    # Nothing for a screen reader to walk through: the words above say it.
    assert s["squareTiles"] > 0
    expect(page.locator(".pano-squares canvas:not([aria-hidden=true])")).to_have_count(0)

    # A pan keeps the tiles it has: only uncovered ones are built.
    page.evaluate("window.__tiles = Object.values(squaresLayer._tiles).map((t) => t.el)")
    page.evaluate("void map.panBy([200, 0], {animate: false})")
    assert _dense_state(page)["mode"] == "squares"
    assert page.evaluate("window.__tiles.every((el) => el.isConnected)")
    _log_announcements(page)

    # Two levels in: every in-mode pano in the drawn area, exactly.
    _zoom_by(page, 2, "complete")
    s = _dense_state(page)
    assert s["mode"] == "view"
    assert s["inViewTotal"] > 0
    assert s["onMap"] == s["paddedTotal"]
    assert s["drawnInView"] == s["inViewTotal"]
    assert s["notice"] == f"Showing all {s['inViewTotal']:,} panoramas in view."
    assert s["squareTiles"] == 0
    assert _said(page) == [_COMPLETE]

    # A pan inside the tier keeps it complete and draws the new area whole.
    page.evaluate("void map.panBy([400, 250], {animate: false})")
    s = _dense_state(page)
    assert s["tier"] == "complete"
    assert s["drawnInView"] == s["inViewTotal"]
    assert s["onMap"] == s["paddedTotal"]

    # Back out: the squares again, announced once.
    _zoom_by(page, -2, "overview")
    assert _dense_state(page)["onMap"] == 0
    _assert_square(page, _district(0, 1), _FULL)
    assert _said(page) == [_OVERVIEW]

    # The page never scrolls sideways, and nothing touched the URL.
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    assert page.url == url
    assert errors == []


def test_an_open_popup_survives_its_auto_pan_and_a_pan_away(page: Page, base_url, dense_cities):
    """A dot near the edge must not close its own popup (#77 review C6).

    Leaflet closes a layer's popup when the layer is removed, and in the
    every-pano tier a pan removes what leaves the drawn area. The open popup's
    pano is therefore pinned while the map moves, and released on close.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/city.html?file={dense_cities['gsv']['csv']}")
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    _zoom_by(page, 2, "complete")

    # The drawn pano nearest the top edge: its popup opens above it, off-screen,
    # so Leaflet auto-pans to make room.
    before = page.evaluate("""() => {
      const b = map.getBounds();
      let best = null;
      for (const m of __panos.dots()) {
        const ll = m.getLatLng();
        if (b.contains(ll) && (!best || ll.lat > best.getLatLng().lat)) best = m;
      }
      window.__pinTest = best;
      const c = map.getCenter();
      best.openPopup();
      return [c.lat, c.lng];
    }""")
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    page.wait_for_timeout(600)  # the auto-pan animates for 0.25 s
    after = page.evaluate("[map.getCenter().lat, map.getCenter().lng]")
    assert after != before, "precondition: the popup auto-panned the map"
    assert page.evaluate("window.__pinTest.isPopupOpen() && map.hasLayer(window.__pinTest)")
    assert page.evaluate("mapTier") == "complete"

    # Pan far enough south that the pano is outside the drawn area.
    page.evaluate("void map.panBy([0, 2500], {animate: false})")
    assert page.evaluate(
        "!map.getBounds().pad(DRAWN_AREA_PAD).contains(window.__pinTest.getLatLng())"
    )
    assert page.evaluate("window.__pinTest.isPopupOpen() && map.hasLayer(window.__pinTest)")

    # A re-plan that is not a move keeps it too (review 1, finding 2): the
    # legend's "Render all" and back, which redraws everything twice.
    # Real clicks, because a legend button rebuilds the legend inside its own
    # handler, and that once let the click through to the map as a background
    # click, which closes popups (Leaflet's preclick).
    page.locator("#render-all-btn").click()
    page.wait_for_function("lastPlan.mode === 'all'")
    page.locator("#render-all-btn").click()
    page.wait_for_function("lastPlan.mode === 'view'")
    assert page.evaluate("window.__pinTest.isPopupOpen() && map.hasLayer(window.__pinTest)")
    assert page.evaluate(
        "!map.getBounds().pad(DRAWN_AREA_PAD).contains(window.__pinTest.getLatLng())"
    ), "precondition: the pin is all that keeps this pano drawn"

    # Closed, it is an ordinary dot again: the next move drops it.
    page.evaluate("map.closePopup(); void map.panBy([0, 5], {animate: false})")
    assert page.evaluate("!map.hasLayer(window.__pinTest)")
    assert errors == []


def test_a_popup_survives_zooming_out_to_the_squares(page: Page, base_url, dense_cities):
    """An open popup keeps its dot among the squares, the only one, until it closes (#77)."""
    errors = _capture_errors(page)
    _open_census_city(page, base_url, dense_cities)
    _zoom_by(page, 3, "complete")
    page.evaluate("""() => {
      const c = map.getCenter();
      const near = (m) => m.getLatLng().distanceTo(c);
      window.__pin = __panos.dots().reduce((a, b) => (near(b) < near(a) ? b : a));
      window.__pin.openPopup();
    }""")
    page.wait_for_timeout(600)  # any auto-pan is over
    _zoom_by(page, -3, "overview")
    assert page.evaluate(
        "__panos.dots().length === 1 && map.hasLayer(window.__pin) && window.__pin.isPopupOpen()"
    )

    # Closed with its own button, the dot goes at once, not at the next move.
    page.locator(".leaflet-popup-close-button").click()
    assert page.evaluate("__panos.dots().length === 0 && !map.hasLayer(window.__pin)")
    assert _dense_state(page)["mode"] == "squares"

    # A year that excludes the pano closes the popup from inside a plan, which
    # must not start another. Zoomed back in, its pano has a new marker.
    _zoom_by(page, 3, "complete")
    page.evaluate("""() => {
      const id = window.__pin.options.panoIdx;
      window.__pin = __panos.dots().find((m) => m.options.panoIdx === id);
      window.__pin.openPopup();
    }""")
    page.wait_for_timeout(600)
    _zoom_by(page, -3, "overview")
    _log_plans(page)
    other = page.evaluate("[...panoCols.year].find((y) => y !== __panos.year(window.__pin))")
    page.locator(f'.year-item[data-year="{other}"]').click()
    expect(page.locator(".leaflet-popup")).to_have_count(0)
    assert page.evaluate("[__panos.dots().length, window.__planned.length]") == [0, 1]
    assert errors == []


# Bottom to top: what the wide view lies over and under on a city with a road walk.
_WIDE_VIEW_PANES = [
    "tilePane",
    "streetCoverage",
    "panoSquares",
    "streetGaps",
    "bestArea",
    "overlayPane",
]

# The panes named, bottom to top, and the widths the streets are drawn with (every
# street of the fixture's walk is covered).
_STREET_STACK_JS = """(names) => {
  const z = (n) => Number(getComputedStyle(map.getPane(n)).zIndex);
  const widths = new Set();
  streetController.layer.eachLayer((l) => widths.add(l.options.weight));
  return { order: [...names].sort((a, b) => z(a) - z(b)), widths: [...widths],
           squares: Number(getComputedStyle(map.getPane("panoSquares")).opacity) };
}"""


def test_the_squares_keep_their_place_among_the_panes(page: Page, base_url):
    """On a city with streets the squares lie over thinned lines, until the reader asks
    about the streets or dots take over (#77)."""
    errors = _capture_errors(page)
    _route_render_cap(page, 1)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    page.wait_for_function("streetController !== null")
    expect(page.locator(".pano-squares canvas").first).to_be_visible()
    notice = page.locator("#map-drawn-notice")
    gaps = page.locator("#street-gaps-toggle")
    over_streets = re.compile("turn off Panoramas to see those streets' colors")
    below, thin = ["streetCoverage", "panoSquares"], [1]

    def stack(faded=False):
        s = page.evaluate(_STREET_STACK_JS, _WIDE_VIEW_PANES)
        rest = [n for n in s["order"] if n not in below]
        assert rest == ["tilePane", "streetGaps", "bestArea", "overlayPane"], s
        assert s["order"][1:3] in (below, below[::-1]), s
        assert s["squares"] == (0.3 if faded else 1), s
        return s["order"][1:3], s["widths"]

    under, on_top = (below, thin), (below[::-1], [3])
    assert stack() == under
    expect(notice).to_have_text(over_streets)

    # A street still says its type over its whole usual width, which is past the edge of
    # the thinned line.
    at = page.evaluate(_STREET_POINT_JS)
    edge = page.evaluate(_STREET_EDGE_JS, [at["x"], at["y"]])
    page.mouse.move(at["x"] - 40, at["y"] - 40)
    page.wait_for_timeout(100)
    expect(page.locator(".leaflet-tooltip")).to_have_count(0)
    page.mouse.move(*edge)
    expect(page.locator(".leaflet-tooltip")).to_have_text(re.compile(r" · covered \d+%"))

    gaps.check()
    assert stack(faded=True)[0] == on_top[0]
    expect(notice).not_to_have_text(over_streets)
    gaps.uncheck()
    assert stack() == under

    # Pointing at a street type, and leaving the chart; the notice goes with it, though no
    # legend rebuild follows.
    bar = _street_bar_center(page, 0, 0)
    page.mouse.move(bar["x"], bar["y"])
    expect(notice).not_to_have_text(over_streets)
    assert stack(faded=True)[0] == on_top[0]
    page.mouse.move(5, 5)
    expect(notice).to_have_text(over_streets)
    assert stack() == under

    # Pinning one.
    page.mouse.click(bar["x"], bar["y"])
    expect(page.locator("#street-clear-selection")).to_be_visible()
    page.mouse.move(5, 5)
    assert stack(faded=True)[0] == on_top[0]
    expect(notice).not_to_have_text(over_streets)
    page.locator("#street-clear-selection").click()
    page.mouse.move(5, 5)
    assert stack() == under
    expect(notice).to_have_text(over_streets)

    streets = page.get_by_label("Streets", exact=True)
    streets.uncheck()
    expect(notice).not_to_have_text(over_streets)
    # With no street on the map, a question about streets fades nothing.
    gaps.check()
    assert stack()
    streets.check()
    assert stack(faded=True)
    streets.uncheck()
    assert stack()
    gaps.uncheck()
    streets.check()
    expect(notice).to_have_text(over_streets)
    assert stack() == under

    # No squares, by the layer control or by zooming in to dots: today's lines.
    panoramas = page.get_by_label("Panoramas", exact=True)
    panoramas.uncheck()
    assert stack() == on_top
    expect(notice).not_to_have_text(over_streets)
    panoramas.check()
    assert stack() == under
    expect(notice).to_have_text(over_streets)
    page.evaluate(
        "void map.setView(__panos.at(__panos.ids()[0]), map.getMaxZoom(), {animate: false})"
    )
    assert page.evaluate("lastPlan.mode") == "view"
    assert stack() == on_top
    expect(notice).not_to_have_text(over_streets)
    assert errors == []


def _serve_with_a_gap(page: Page) -> None:
    """Serve Alpha City's walk with its longest street uncovered: the fixture's own
    walk covers every street."""

    def handler(route):
        filename = route.request.url.split("/data/")[-1].split("?")[0]
        with gzip.open(os.path.join(FIXTURE_DIR, filename), "rt", encoding="utf-8") as f:
            payload = json.load(f)
        ends = [(f, f["geometry"]["coordinates"]) for f in payload["features"]]
        k = math.cos(math.radians(44))
        longest = max(
            ends, key=lambda e: math.hypot((e[1][-1][0] - e[1][0][0]) * k, e[1][-1][1] - e[1][0][1])
        )[0]
        longest["properties"].update(covered=False, coverage_fraction=0)
        route.fulfill(
            status=200,
            body=gzip.compress(json.dumps(payload).encode()),
            headers={"Access-Control-Allow-Origin": "*"},
        )

    page.route("**/streetscape-tracker/data/*_coverage.json.gz", handler)


def test_a_street_with_no_imagery_is_drawn_over_the_squares(page: Page, base_url):
    """A panorama of a nearby street can light the square a gap runs through, and below
    the squares most of Seattle's gaps could not be found (#77)."""
    errors = _capture_errors(page)
    _route_render_cap(page, 1)
    _serve_with_a_gap(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    page.wait_for_function("streetController !== null")
    expect(page.locator(".pano-squares canvas").first).to_be_visible()
    _expect_pane_ink(page, "streetGaps", drawn=True)

    at = page.evaluate(_STREET_POINT_JS)
    tooltip = page.locator(".leaflet-tooltip")
    page.mouse.move(at["x"] - 1, at["y"])
    page.mouse.move(at["x"], at["y"])
    expect(tooltip).to_have_text(f"{at['highway']} · no coverage")

    # Where it crosses a covered street, the one on top answers, alone.
    both = page.evaluate("""() => {
      const box = map.getContainer().getBoundingClientRect();
      const gaps = [], covered = [];
      streetController.layer.eachLayer((l) =>
        (l.feature.properties.covered ? covered : gaps).push(l));
      const size = map.getSize();
      for (let x = 0; x < size.x; x += 1) for (let y = 0; y < size.y; y += 1) {
        const p = map.containerPointToLayerPoint([x, y]);
        if (!gaps[0]._containsPoint(p) || !covered.some((l) => l._containsPoint(p))) continue;
        const at = [box.left + x, box.top + y];
        if (document.elementFromPoint(...at)?.tagName === "CANVAS") return at;
      }
      return null;
    }""")
    assert both, "precondition: the gap meets a covered street"
    page.mouse.move(at["x"] - 40, at["y"] - 60)
    expect(tooltip).to_have_count(0)
    page.mouse.move(*both)
    expect(tooltip).to_have_text(f"{at['highway']} · no coverage")
    expect(tooltip).to_have_count(1)

    # Off the map altogether.
    page.mouse.move(5, 5)
    expect(tooltip).to_have_count(0)
    assert errors == []


def test_the_squares_follow_the_imagery_mode_the_layer_and_the_date(
    page: Page, base_url, dense_cities
):
    """Each filter redraws the squares, and none of them adds a dot (#77)."""
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/city.html?file={dense_cities['gsv']['csv']}")
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    page.wait_for_function("temporalChartGlobal !== null")
    _log_announcements(page)
    google, contributor = _district(0, 0), _district(*bf.DENSE_CONTRIBUTOR_DISTRICT)

    # Imagery: the contributor district lights up under "All GSV" only.
    _assert_square(page, contributor, 0)
    page.get_by_role("radio", name=re.compile("All GSV")).click()
    _assert_square(page, contributor, _FULL)
    page.get_by_role("radio", name=re.compile("Google only")).click()
    _assert_square(page, contributor, 0)
    _assert_square(page, google, _FULL)

    # The Panoramas layer: off takes the squares with it, on restores them.
    page.evaluate("setPanoLayerVisible(false)")
    s = _dense_state(page)
    assert (s["squareTiles"], s["onMap"]) == (0, 0), s
    assert s["notice"] == "Panoramas are hidden (the Panoramas layer is off)."
    page.evaluate("setPanoLayerVisible(true)")
    _assert_square(page, google, _FULL)

    # A date, chosen from the chart by keyboard: the earliest, in 2008.
    page.locator("#temporal-plot").focus()
    page.keyboard.press("Home")
    assert page.evaluate("selectedDate.getFullYear()") == google[1]
    dated = page.evaluate("""() => {
      const day = dayNumber(selectedDate);
      const { lat, lng } = __panos.at(__panos.ids().find((id) => panoCols.day[id] === day));
      return [lat, lng];
    }""")
    _assert_square(page, (dated, google[1]), _FULL)
    _assert_square(page, _district(0, 1), _DIM)
    s = _dense_state(page)
    assert s["onMap"] == 0
    assert "The brighter squares hold the selected date." in s["notice"]
    page.keyboard.press("Escape")
    _assert_square(page, _district(0, 1), _FULL)
    assert "brighter" not in _dense_state(page)["notice"]
    assert _said(page) == [], "no filter changes the tier"
    assert errors == []


def test_flat_only_points_stay_independent_of_the_panoramas_layer(
    page: Page, base_url, dense_cities
):
    """Flat-only points keep their own path in a city over the cap (#77 review C4).

    They are not pano dots: they never enter the reconcile set (whose restyle
    reads a capture day a flat marker does not carry), and
    the Panoramas layer never hides them. A census city with 2,000 flat points.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/city.html?file={dense_cities['census']['csv']}")
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    assert _dense_state(page)["tier"] == "overview"

    flat_toggle = page.get_by_role("button", name=re.compile(r"Toggle flat-only imagery markers"))
    flat_toggle.click()
    page.evaluate("setPanoLayerVisible(false)")
    s = _dense_state(page)
    assert (s["flatsOnMap"], s["onMap"]) == (2_000, 0)
    assert s["notice"] == "Panoramas are hidden (the Panoramas layer is off)."

    # Moves with the pano layer off, and a flat popup open while they happen.
    page.evaluate("void flatOnlyMarkers[0].openPopup()")
    for dz in (2, -2):
        page.evaluate(f"void map.setZoom(map.getZoom() + ({dz}), {{animate: false}})")
        page.evaluate("void map.panBy([120, 80], {animate: false})")
    assert _dense_state(page)["flatsOnMap"] == 2_000

    # Panoramas back on: dots return, flats stay, and no flat marker is a dot,
    # even with a flat popup open while the map moves.
    page.evaluate("setPanoLayerVisible(true)")
    page.evaluate("void flatOnlyMarkers[1].openPopup()")
    # A flat popup is never pinned (`popupopen` checks `panoIdx`). Asserted on
    # the pin itself: the planner's population check would drop a pinned flat
    # marker anyway under this run's filter, so the drawn set cannot show it.
    assert page.evaluate("flatOnlyMarkers[1].isPopupOpen() && pinnedMarker === null")
    _zoom_by(page, 2, "complete")
    page.evaluate("void map.panBy([60, 40], {animate: false})")
    s = _dense_state(page)
    assert s["onMap"] > 0 and s["flatsOnMap"] == 2_000
    assert s["flatsHeld"] == 0

    flat_toggle.click()
    s = _dense_state(page)
    assert s["flatsOnMap"] == 0 and s["onMap"] > 0
    assert errors == []


def test_a_city_under_the_cap_never_counts_a_view(page: Page, base_url):
    """A city at or under RENDER_CAP keeps its pre-#77 path exactly (#77 review C7).

    No index, no drawn-dots notice, every pano drawn whatever the zoom.
    """
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator("#temporal-plot")).to_be_visible()
    for dz in (2, -3):
        page.evaluate(f"void map.setZoom(map.getZoom() + ({dz}), {{animate: false}})")
    assert page.evaluate("panoIndex === null")
    assert page.evaluate("lastPlan.mode") == "all"
    assert page.evaluate("drawn.size === __panos.ids().length && drawn.size > 0")
    expect(page.locator("#map-drawn-notice")).to_have_count(0)
    assert errors == []


# The drawn set city.js SHOULD hold, re-derived from its columns by brute
# force rather than through the index or the planner: the population (mode and
# year), then the whole of it, the part inside the padded drawn area, or none
# (squares), by the plan's mode; plus a selected date's panos, except among
# squares, and an open popup's. Compared with the markers Leaflet holds (`missing`,
# `extra`) and with the page's own record of them (`unheld`). Also how many drawn
# markers carry the wrong date style, the padded-area count of EVERY year, which
# the tier rule must agree with, and the population in the visible map, which the
# notice must quote.
_DENSE_EXPECTED_FN = """() => {
  const year = activeYears.size ? [...activeYears][0] : null;
  const inMode = __panos.ids(), pop = __panos.ids(year);
  const visible = map.getBounds();
  const padded = visible.pad(DRAWN_AREA_PAD);
  const within = (ids, b) => ids.filter((id) => b.contains(__panos.at(id)));
  const mode = lastPlan.mode;
  const want = new Set(mode === "all" ? pop : mode === "view" ? within(pop, padded) : []);
  const day = selectedDate ? dayNumber(selectedDate) : null;
  if (day && mode !== "squares") for (const id of inMode) if (panoCols.day[id] === day) want.add(id);
  if (pinnedMarker && pop.includes(pinnedMarker.options.panoIdx)) want.add(pinnedMarker.options.panoIdx);
  const dots = __panos.dots(), have = new Set(dots.map((m) => m.options.panoIdx));
  let missing = 0, extra = 0, badStyle = 0;
  for (const id of want) if (!have.has(id)) missing++;
  for (const m of dots) {
    const id = m.options.panoIdx;
    if (!want.has(id)) extra++;
    const s = markerDateStyle(panoCols.day[id], day);
    if (m.options.fillOpacity !== s.fillOpacity || m.options.radius !== s.radius) badStyle++;
  }
  // Every colour seen per year, the year read from the date the popup shows.
  const colours = {};
  for (const m of dots) {
    const y = panoDetails.rowFor(m.options.panoIdx).capture_date.slice(0, 4);
    (colours[y] ??= new Set()).add(m.options.fillColor);
  }
  for (const y in colours) colours[y] = [...colours[y]];
  // Dots on the map the page has no record of, and recorded ones not on the map.
  const held = dots.filter((m) => drawn.get(m.options.panoIdx) === m).length;
  const unheld = (dots.length - held) + (drawn.size - held);
  return { mode, tier: mapTier, cap: RENDER_CAP, popSize: pop.length, modeSize: inMode.length,
           padded: within(inMode, padded).length, visible: within(pop, visible).length,
           notice: document.getElementById("map-drawn-notice").textContent, unheld, colours,
           onMap: dots.length, want: want.size, missing, extra, badStyle, renderAll: renderAllOverride };
}"""


def _gsv_age_colour(year: int) -> list[int]:
    """The documented GSV age ramp, worked out here and not by the page's getColor:
    light yellow for this year, orange halfway, dark red at Street View's launch."""
    stops = [(255, 255, 178), (253, 141, 60), (189, 0, 38)]
    launch = datetime(2007, 5, 25, tzinfo=UTC).timestamp()
    oldest = (time.time() - launch) / (365.25 * 86_400)
    at = min((date.today().year - year) / oldest, 1) * 2
    lo, hi = (stops[0], stops[1]) if at < 1 else (stops[1], stops[2])
    t = at if at < 1 else at - 1
    return [round(a + t * (b - a)) for a, b in zip(lo, hi, strict=True)]


def _assert_drawn_as_expected(page: Page, what: str) -> dict:
    """The drawn set of a GSV city equals the brute-force one, every dot is styled
    for the selected date and coloured for its own year, the tier agrees with the
    padded count, and the notice quotes the population it is about."""
    s = page.evaluate(_DENSE_EXPECTED_FN)
    bad = [s[k] for k in ("missing", "extra", "unheld", "badStyle")]
    assert bad == [0, 0, 0, 0], f"{what}: {s}"
    colours = s.pop("colours")
    for year, seen in colours.items():
        assert len(seen) == 1, f"{what}: {year} is drawn in {seen}"
        # Within 1 a channel: the page read the clock the ramp ends at a little earlier.
        rgb = [int(c) for c in re.findall(r"\d+", seen[0])]
        assert rgb == pytest.approx(_gsv_age_colour(int(year)), abs=1), f"{what}: {year} is {rgb}"
    if s["mode"] == "all":
        assert s["renderAll"] or s["modeSize"] <= s["cap"], f"{what}: {s}"
    elif s["padded"] <= s["cap"]:
        assert s["tier"] == "complete", f"{what}: {s}"
    elif s["padded"] > s["cap"] * 1.25:
        assert s["tier"] == "overview", f"{what}: {s}"
    quoted = s["visible"] if s["mode"] == "view" else s["popSize"]
    assert f" all {quoted:,} " in s["notice"], f"{what}: {s}"
    return s


def _route_render_cap(page: Page, cap: int):
    """Serve streetscape-utils.js with RENDER_CAP lowered, so a single year of the
    60,000-pano dense city (about 3,400) is over the cap and a view can hold whole
    index cells while under it."""

    def handler(route):
        response = route.fetch()
        body = response.text().replace("const RENDER_CAP = 40000;", f"const RENDER_CAP = {cap};")
        route.fulfill(response=response, body=body)

    page.route("**/js/streetscape-utils.js*", handler)


def test_the_dot_tier_wiring_follows_year_date_mode_and_render_all(
    page: Page, base_url, dense_cities
):
    """city.js feeds the planner the right population for every filter (review 1, finding 3).

    The planner's rules are node-tested; this pins the wiring that feeds them —
    the per-cell counts keyed on the year, the date union and its dimming on a
    move, the Google/all mode, and a Render-all round trip — against a brute-force
    drawn set after every step. RENDER_CAP is lowered to 3,000 so a year is over it.
    """
    errors = _capture_errors(page)
    _route_render_cap(page, 3_000)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/city.html?file={dense_cities['gsv']['csv']}")
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    assert page.evaluate("RENDER_CAP") == 3_000, "precondition: the lowered cap was served"
    assert _assert_drawn_as_expected(page, "load")["tier"] == "overview"

    centre = page.evaluate("[map.getCenter().lat, map.getCenter().lng]")
    page.evaluate(f"void map.setView({centre}, 18, {{animate: false}})")
    assert _assert_drawn_as_expected(page, "z18")["tier"] == "complete"

    # A year: its own dots, on the tier the whole mode's count decides.
    year = page.evaluate("""() => {
      const y = map.getCenter();
      let best = null;
      for (const m of __panos.dots()) if (!best || m.getLatLng().distanceTo(y) < best.getLatLng().distanceTo(y)) best = m;
      return __panos.year(best);
    }""")
    page.evaluate(f"toggleYear({year})")
    s = _assert_drawn_as_expected(page, "year at z18")
    assert s["popSize"] > 3_000 and s["mode"] == "view", s
    page.evaluate("void map.setZoom(13, {animate: false})")  # the whole year in view
    assert _assert_drawn_as_expected(page, "year at z13")["tier"] == "overview"

    # A whole index cell in the middle of a view that draws dots: the legend's count is the
    # year's (the per-cell counts of the wrong filter would show here).
    def view_whole_cell(at):
        page.evaluate(f"""() => {{
          const corner = map.project({at}, 16).divideBy(256).floor().add([0.5, 0.5]);
          map.setView(map.unproject(corner.multiplyBy(256), 16), 17, {{animate: false}});
        }}""")

    view_whole_cell(centre)
    assert page.evaluate("panoIndex.level") == 16, "precondition: a cell is 512 px at zoom 17"
    s = _assert_drawn_as_expected(page, "year at z17")
    assert s["tier"] == "complete" and s["visible"] < s["padded"] / 2, s
    # Another year on the same view: its own counts, not the first year's.
    other = page.evaluate(f"""panoCols.year[__panos.ids().find((id) =>
        map.getBounds().contains(__panos.at(id)) && panoCols.year[id] !== {year})]""")
    page.evaluate(f"toggleYear({other})")
    after = _assert_drawn_as_expected(page, "another year at z17")
    assert after["mode"] == "view" and after["visible"] != s["visible"], (s, after)
    page.evaluate(f"toggleYear({year})")
    # Where the year alone fits the cap and the whole run does not, the year does
    # not decide: thick dots for a small year would look like more imagery.
    page.evaluate(f"void map.setView({centre}, 16, {{animate: false}})")
    s = _assert_drawn_as_expected(page, "year at z16")
    in_area = page.evaluate(
        f"__panos.ids({year}).filter((id) => map.getBounds().pad(DRAWN_AREA_PAD).contains(__panos.at(id))).length"
    )
    assert in_area <= 3_000 < s["padded"], (s, in_area)
    assert s["mode"] == "squares"
    page.evaluate(f"void map.setView({centre}, 18, {{animate: false}})")
    page.evaluate("void map.panBy([300, 200], {animate: false})")
    assert _assert_drawn_as_expected(page, "year, panned")["tier"] == "complete"

    # A selected date: its panos join the dots and the rest dim; never re-tiered.
    tier = page.evaluate("mapTier")
    page.evaluate("""() => {
      selectedDate = panoDateOrNull(panoDetails.rowFor(__panos.dots()[0].options.panoIdx).capture_date);
      applyDesired();
    }""")
    assert _assert_drawn_as_expected(page, "date")["tier"] == tier
    page.evaluate("void map.panBy([-500, 0], {animate: false})")
    _assert_drawn_as_expected(page, "date, panned")  # newly added dots dimmed too
    page.evaluate("void map.setZoom(15, {animate: false})")
    assert _assert_drawn_as_expected(page, "date, squares")["mode"] == "squares"
    page.evaluate(f"selectedDate = null; toggleYear({year})")
    _assert_drawn_as_expected(page, "filters cleared")

    # Google only, on the contributors' own year and one of their dates, which
    # official panos share: neither the year's count nor the date's dots take them in.
    page.evaluate("toggleYear(2018)")
    s = _assert_drawn_as_expected(page, "the contributors' year, Google only")
    assert s["mode"] == "squares", "precondition: the notice quotes the year's count"
    district = _district(*bf.DENSE_CONTRIBUTOR_DISTRICT)[0]
    page.evaluate(f"void map.setView({district}, 18, {{animate: false}})")
    shared = page.evaluate("""() => {
      const day = panoCols.day[panoCols.official.indexOf(0)];
      const of = (flag) => panoCols.day.filter((d, id) => d === day && panoCols.official[id] === flag).length;
      selectedDate = panoDateOrNull(panoDetails.rowFor(panoCols.official.indexOf(0)).capture_date);
      applyDesired();
      return [of(0), of(1)];
    }""")
    assert min(shared) > 0, f"precondition: contributors and Google share the date: {shared}"
    s = _assert_drawn_as_expected(page, "the contributors' date, Google only")
    assert s["mode"] == "view" and s["onMap"] >= shared[1], (s, shared)
    page.evaluate(
        f"selectedDate = null; toggleYear(2018); void map.setView({centre}, 15, {{animate: false}})"
    )

    # All GSV: the contributor district joins the population.
    page.evaluate("setGsvMode(true)")
    s = _assert_drawn_as_expected(page, "all GSV")
    assert s["popSize"] == 60_000
    page.evaluate(f"void map.setView({centre}, 18, {{animate: false}})")
    _assert_drawn_as_expected(page, "all GSV, z18")
    page.evaluate("setGsvMode(false)")
    _assert_drawn_as_expected(page, "Google only again")
    # The mode, on a view with a whole cell of the contributor district in it.
    view_whole_cell(_district(*bf.DENSE_CONTRIBUTOR_DISTRICT)[0])
    google = _assert_drawn_as_expected(page, "Google only at z17")
    page.evaluate("setGsvMode(true)")
    s = _assert_drawn_as_expected(page, "all GSV at z17")
    assert google["mode"] == s["mode"] == "view" and s["visible"] > google["visible"], (google, s)
    page.evaluate("setGsvMode(false)")

    # Render all and back.
    page.evaluate("void map.setZoom(15, {animate: false})")
    page.locator("#render-all-btn").click()
    s = _assert_drawn_as_expected(page, "render all")
    assert (s["mode"], s["onMap"]) == ("all", s["popSize"])
    page.locator("#render-all-btn").click()
    assert _assert_drawn_as_expected(page, "limit to view")["tier"] == "overview"
    # Render all under a year draws that year whole, not the run.
    page.evaluate(f"toggleYear({year})")
    page.locator("#render-all-btn").click()
    s = _assert_drawn_as_expected(page, "render all, one year")
    assert (s["mode"], s["onMap"]) == ("all", s["popSize"]) and s["popSize"] < 60_000
    page.locator("#render-all-btn").click()
    _assert_drawn_as_expected(page, "limit to view, one year")
    assert errors == []


def test_a_toggle_while_the_run_streams_decides_no_tier(page: Page, base_url, dense_cities):
    """No tier is decided and nothing announced before the load completes (review 1, finding 6).

    A re-plan mid-stream used to plan an empty population, record "complete", and
    so give the first real plan a previous tier: a dense city then announced a
    change on load. The CSV is held until after the flat-only toggle, which is
    what can still ask for a plan before the run has loaded.
    """
    errors = _capture_errors(page)
    release = _open_with_the_run_held(page, base_url, dense_cities["gsv"]["csv"])
    page.evaluate("toggleFlatOnly(); toggleFlatOnly()")
    assert page.evaluate("mapTier === null && lastPlan === null")
    release()
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    s = _dense_state(page)
    assert s["tier"] == "overview"
    assert s["status"] == "", "the load itself must announce nothing"
    assert errors == []


def _open_with_the_run_held(page: Page, base_url, csv):
    """Open a run whose CSV is held until the returned callable releases it, so
    the test can act while the page is still loading."""
    held = []
    page.route(f"**/streetscape-tracker/data/{csv}", lambda route: held.append(route))
    page.goto(f"{base_url}/city.html?file={csv}")
    for _ in range(200):
        if held:
            break
        page.wait_for_timeout(50)
    assert held, "precondition: the run's CSV was requested"
    return lambda: held[0].fallback()


def test_a_popup_auto_pan_while_the_run_streams_freezes_no_later_move(
    page: Page, base_url, dense_cities
):
    """The auto-pan flag belongs to one move and never outlives it (review 2, finding 1).

    `moveend` returned on `!mapReady` before consuming the flag, so a popup
    that auto-panned while the run streamed left it set, and the first real
    move after load was planned as frozen: at street level it kept the sample
    (4,849 of 7,195 in view) under "Zoom in to see every panorama."
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    release = _open_with_the_run_held(page, base_url, dense_cities["gsv"]["csv"])
    # What Leaflet does for a popup that does not fit: autopanstart, then a pan.
    page.evaluate("map.fire('autopanstart'); void map.panBy([40, 30], {animate: false})")
    release()
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    assert page.evaluate("popupAutoPanning") is False
    assert _dense_state(page)["tier"] == "overview"

    centre = page.evaluate("[map.getCenter().lat, map.getCenter().lng]")
    page.evaluate(f"void map.setView({centre}, 16, {{animate: false}})")
    s = _dense_state(page)
    assert s["tier"] == "complete", s
    assert s["drawnInView"] == s["inViewTotal"] > 0
    assert errors == []


def test_a_year_never_changes_how_the_map_draws(page: Page, base_url, dense_cities):
    """A year filter keeps squares squares and dots dots, and announces nothing (#77).

    Every year of the 45,000-pano city fits the cap. Deciding the tier on the
    year's own count drew a small year as thick dots and a big one as fine
    squares, so less imagery looked like more.
    """
    errors = _capture_errors(page)
    _open_census_city(page, base_url, dense_cities)
    _log_announcements(page)
    mine, other = _district(1, 0), _district(0, 1)

    button = page.locator(f'.year-item[data-year="{mine[1]}"]')
    button.click()
    s = _dense_state(page)
    assert (s["mode"], s["onMap"]) == ("squares", 0), s
    n = page.evaluate(f"__panos.ids({mine[1]}).length")
    assert n < 40_000, "precondition: the year fits the cap"
    assert s["notice"] == (
        f"Showing all {n:,} dated panoramas of this year as squares. Zoom in to see each one."
    )
    _assert_square(page, mine, _FULL)
    _assert_square(page, other, 0)
    button.click()
    _assert_square(page, other, _FULL)
    assert _said(page) == []

    # At street level: that year's dots, and only those.
    page.evaluate(f"void map.setView({mine[0]}, 16, {{animate: false}})")
    assert _said(page) == [_COMPLETE]
    button.click()
    s = _dense_state(page)
    assert s["mode"] == "view" and s["onMap"] > 0, s
    assert page.evaluate(f"__panos.dots().every((m) => __panos.year(m) === {mine[1]})")
    assert _said(page) == []
    # Out again under the year: the words are about the year.
    page.evaluate("void map.setZoom(12, {animate: false})")
    (said,) = _said(page)
    assert "panoramas of this year" in said
    assert errors == []


def test_render_all_leaves_no_band_behind(page: Page, base_url, dense_cities):
    """A whole-population plan earns the view no hysteresis band (review 3, finding 1).

    "Render all" draws all 45,000 panos (mode "all", tier "complete"); limiting to
    the view again used to keep "complete" through the 1.25x band and go on
    drawing every one, at every zoom from then on. The zoom route to the same
    is test_a_zoom_round_trip_leaves_no_band_behind (#478).
    """
    errors = _capture_errors(page)
    _open_census_city(page, base_url, dense_cities)
    page.locator("#render-all-btn").click()
    s = _dense_state(page)
    assert (s["mode"], s["onMap"], s["squareTiles"]) == ("all", 45_000, 0), s
    page.locator("#render-all-btn").click()
    s = _dense_state(page)
    assert (s["tier"], s["mode"], s["onMap"]) == ("overview", "squares", 0), s
    assert s["status"] == _OVERVIEW
    assert errors == []


def _open_census_city(page: Page, base_url, dense_cities):
    """Open the 45,000-pano city, whose whole population fits the leave band, as squares."""
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/city.html?file={dense_cities['census']['csv']}")
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    s = _dense_state(page)
    assert (s["tier"], s["mode"], s["onMap"]) == ("overview", "squares", 0), s


def test_a_zoom_round_trip_leaves_no_band_behind(page: Page, base_url, dense_cities):
    """Zooming in until a view earns "complete" and back out restores the squares (#478).

    The 1.25x leave band is anti-flicker for a pan. Held across a zoom it drew
    all 45,000 panos of this city at every zoom for the rest of the session.
    The node tests pin the rule; this pins city.js handing the planner its zoom.
    """
    errors = _capture_errors(page)
    _open_census_city(page, base_url, dense_cities)

    _zoom_by(page, 2, "complete")
    assert _dense_state(page)["mode"] == "view"

    _zoom_by(page, -2, "overview")
    s = _dense_state(page)
    assert (s["mode"], s["onMap"]) == ("squares", 0), s
    assert s["status"] == _OVERVIEW
    assert errors == []


def test_a_zoom_out_while_the_dots_are_hidden_ends_the_band(page: Page, base_url, dense_cities):
    """Hide the dots, zoom out, show them: the squares, as if they had been shown (#478).

    Moves are not planned while the Panoramas layer is off, so the plan made on
    showing it must be given the map's zoom then, not the last plan's.
    """
    errors = _capture_errors(page)
    _open_census_city(page, base_url, dense_cities)
    _zoom_by(page, 2, "complete")

    page.evaluate("setPanoLayerVisible(false)")
    page.evaluate("void map.setZoom(map.getZoom() - 2, {animate: false})")
    page.evaluate("setPanoLayerVisible(true)")
    s = _dense_state(page)
    assert (s["mode"], s["onMap"]) == ("squares", 0), s
    assert errors == []


def test_a_pan_at_one_zoom_still_holds_the_band(page: Page, base_url, dense_cities):
    """A pan away and back at one zoom keeps the every-pano tier (#478).

    That is the band's purpose, so holding it only while the zoom is unchanged
    must not turn into never holding it: city.js handing the planner a zoom that
    never repeats passes the round-trip test above and fails here.
    """
    errors = _capture_errors(page)
    _open_census_city(page, base_url, dense_cities)

    # Off to one side, few enough are left in the drawn area to earn the tier.
    page.evaluate("void map.panBy([600, 0], {animate: false})")
    s = _dense_state(page)
    assert s["tier"] == "complete", s
    assert s["paddedTotal"] <= 40_000, s

    page.evaluate("void map.panBy([-600, 0], {animate: false})")
    s = _dense_state(page)
    assert (s["tier"], s["mode"]) == ("complete", "view"), s
    assert s["onMap"] == s["paddedTotal"] == 45_000, s
    assert errors == []


def test_the_flat_toggle_acts_on_points_streamed_before_it(page: Page, base_url, dense_cities):
    """The flat-only toggle works while the run streams (review 3, finding 2).

    `applyDesired` plans nothing before `mapReady`, and the stream added flat
    points by `showFlatOnly` without recording `flatOnMap`: toggling on and then
    off mid-stream left the points streamed in between on the map with the
    toggle off. The toggle is driven from inside the stream by wrapping the
    flat popup builder, which the stream calls once per flat point.
    """
    errors = _capture_errors(page)
    release = _open_with_the_run_held(page, base_url, dense_cities["census"]["csv"])
    page.evaluate("""() => {
      const original = buildFlatOnlyPopupHtml;
      let n = 0;
      window.buildFlatOnlyPopupHtml = (...args) => {
        n++;
        if (n === 700 || n === 1400) toggleFlatOnly();
        if (n === 1000) {
          window.flatShownMidStream = flatOnlyMarkers.filter((m) => map.hasLayer(m)).length;
          window.yearsMidStream = [...document.querySelectorAll(".year-item[data-year] .year-count")]
            .reduce((sum, el) => sum + Number(el.textContent.replace(/\\D/g, "")), 0);
        }
        return original(...args);
      };
    }""")
    release()
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    assert page.evaluate("showFlatOnly") is False
    # On at the 700th point: the 699 already streamed are shown at once.
    assert page.evaluate("window.flatShownMidStream") == 999
    # The legend that toggle rebuilt counts the years streamed so far (every pano
    # comes before the flat points in the file).
    assert page.evaluate("window.yearsMidStream") == 45_000
    s = _dense_state(page)
    assert s["flatsOnMap"] == 0, s
    assert errors == []


# ── A marker only while its dot is on the map (issue #77) ───────────────────


# Counts the pano markers the page builds, from before Leaflet has loaded.
_COUNT_BUILT_JS = """(() => {
  let leaflet;
  window.__built = 0;
  Object.defineProperty(window, "L", {
    get: () => leaflet,
    set(value) {
      leaflet = value;
      const make = value.circleMarker;
      value.circleMarker = (at, options) => {
        if (options.panoIdx != null) window.__built++;
        return make(at, options);
      };
    },
  });
})()"""


def test_a_marker_exists_only_while_its_dot_is_on_the_map(page: Page, base_url, dense_cities):
    """Loading builds no marker past the cap, and a view only the ones it shows.

    Every pano used to get a marker as it streamed in, 1.3 KB each. Counted where
    the page calls Leaflet, so a marker built and never drawn is seen too;
    `_dense_state` holds the page's own record to what is on the map.
    """
    errors = _capture_errors(page)
    page.add_init_script(_COUNT_BUILT_JS)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/city.html?file={dense_cities['gsv']['csv']}")
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    assert page.evaluate("window.__built") == 40_000, "the dots shown while the run streams"
    assert _dense_state(page)["onMap"] == 0

    page.evaluate("window.__built = 0; void map.setView(map.getCenter(), 16, {animate: false})")
    s = _dense_state(page)
    assert page.evaluate("window.__built") == s["onMap"] == s["paddedTotal"] > 0, s
    # A pan away takes dots off and back puts them on again.
    for px in (900, -900):
        page.evaluate(f"void map.panBy([{px}, 0], {{animate: false}})")
        after = _dense_state(page)
        assert after["onMap"] == after["paddedTotal"] > 0, after
    assert after["onMap"] == s["onMap"]
    assert errors == []


def _csv_rows(dense_cities, which) -> list:
    path = os.path.join(dense_cities["dir"], dense_cities[which]["csv"])
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _popup_lines(page: Page, row: dict, credit: str) -> list:
    """What a pano's popup must say, from its CSV row."""
    y, m, d = (int(v) for v in row["capture_date"].split("-"))
    day = page.evaluate(f"new Date({y}, {m - 1}, {d}).toLocaleDateString()")
    return [f"Capture Date: {day}", f"Photographer: {credit}", f"Pano ID: {row['pano_id']}"]


def test_each_popup_says_what_its_own_row_says(page: Page, base_url, dense_cities):
    """A dot's popup is its CSV row's, in both imagery modes, contributor dots included.

    The official pano comes after the contributor district in the file, so a store
    that kept only the panos in mode would answer with another row's.
    """
    errors = _capture_errors(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/city.html?file={dense_cities['gsv']['csv']}")
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    rows = _csv_rows(dense_cities, "gsv")
    by_place = {(float(r["pano_lat"]), float(r["pano_lon"])): r for r in rows if r["pano_id"]}
    credits = [r["copyright_info"] for r in rows]

    def check(district, credit):
        """Open the dot in the middle of a district and compare it with its row."""
        page.evaluate(f"void map.setView({_district(*district)[0]}, 18, {{animate: false}})")
        place = page.evaluate("""() => {
          const c = map.getCenter();
          const near = (m) => m.getLatLng().distanceTo(c);
          const dot = __panos.dots().reduce((a, b) => (near(b) < near(a) ? b : a));
          dot.openPopup();
          return [dot.getLatLng().lat, dot.getLatLng().lng];
        }""")
        row = by_place[tuple(place)]
        popup = page.locator(".leaflet-popup-content").last
        for line in _popup_lines(page, row, credit):
            expect(popup).to_contain_text(line)
        expect(popup.locator("a")).to_have_attribute("href", re.compile(f"{row['pano_id']}$"))
        page.evaluate("void map.closePopup()")
        return row

    official = check((0, 2), "Google")
    last_contributor = len(credits) - 1 - credits[::-1].index("© A Contributor")
    assert rows.index(official) > last_contributor, "precondition: after the contributor district"
    page.evaluate("setGsvMode(true)")
    assert check((0, 2), "Google") == official
    theirs = check(bf.DENSE_CONTRIBUTOR_DISTRICT, "© A Contributor")
    assert theirs["copyright_info"] == "© A Contributor"
    assert errors == []


def test_a_popup_opens_with_its_content_while_the_run_streams(page: Page, base_url, dense_cities):
    """A dot on the map before the run has loaded can be clicked, and says what it is.

    The page's columns are finished only at the end, so a popup built from them
    would throw here. Driven from inside the stream, as the flat toggle above.
    """
    errors = _capture_errors(page)
    release = _open_with_the_run_held(page, base_url, dense_cities["census"]["csv"])
    page.evaluate("""() => {
      const original = buildFlatOnlyPopupHtml;
      let n = 0;
      window.buildFlatOnlyPopupHtml = (...args) => {
        if (++n === 1000) {
          const dot = __panos.dots().find((m) => m.options.panoIdx === 1234);
          dot.openPopup();
          window.__midStream = [mapReady, dot.getPopup().getElement().textContent];
        }
        return original(...args);
      };
    }""")
    release()
    expect(page.locator("#map-drawn-notice")).to_be_visible()
    ready, text = page.evaluate("window.__midStream")
    assert ready is False, "precondition: the run had not finished"
    row = _csv_rows(dense_cities, "census")[1234]
    for line in _popup_lines(page, row, row["copyright_info"]):
        assert line in " ".join(text.split()), (line, text)
    assert errors == []


def test_the_newest_dots_are_drawn_on_top(page: Page, base_url, dense_cities):
    """Redrawn whole, a city's dots go on oldest year first (#77).

    So where two overlap the newer one is seen and clicked. The file is in another
    order: its districts of one year each alternate along every row. The cap is
    raised so that the 60,000-pano city is drawn whole.
    """
    errors = _capture_errors(page)
    _route_render_cap(page, 100_000)
    page.goto(f"{base_url}/city.html?file={dense_cities['gsv']['csv']}")
    page.wait_for_function("mapReady && temporalChartGlobal !== null")
    draw_order = """() => {
      let older = 0, n = 0, last = 0;
      const { _drawFirst } = map.getRenderer(__panos.dots()[0]);
      for (let o = _drawFirst; o; o = o.next) {
        if (o.layer.options.panoIdx == null) continue;
        const year = __panos.year(o.layer);
        if (year < last) older++;
        last = year;
        n++;
      }
      return [older, n];
    }"""
    n = 60_000 - dense_cities["gsv"]["n_contributor"]
    page.evaluate("setPanoLayerVisible(false); setPanoLayerVisible(true)")
    assert page.evaluate(draw_order) == [0, n]
    # The oldest year alone, then every year again.
    page.evaluate("toggleYear(2008); toggleYear(2008)")
    assert page.evaluate(draw_order) == [0, n]
    assert errors == []


def test_the_chart_and_the_legend_count_the_same_panos(page: Page, base_url, dense_cities):
    """In each imagery mode the chart, the year rows and the toggle agree (#77)."""
    errors = _capture_errors(page)
    page.goto(f"{base_url}/city.html?file={dense_cities['gsv']['csv']}")
    page.wait_for_function("temporalChartGlobal !== null")
    counts = """() => {
      const figure = (el) => Number(el.textContent.replace(/\\D/g, ""));
      const sum = (ns) => ns.reduce((a, b) => a + b, 0);
      return [
        sum(temporalChartGlobal.data.datasets[0].data.map((point) => point.y)),
        sum([...document.querySelectorAll(".year-item[data-year] .year-count")].map(figure)),
        figure(document.querySelector(".gsv-mode-btn[aria-checked=true] .year-count")),
      ];
    }"""
    google = 60_000 - dense_cities["gsv"]["n_contributor"]
    assert 0 < google < 60_000
    assert page.evaluate(counts) == [google] * 3
    page.get_by_role("radio", name=re.compile("All GSV")).click()
    assert page.evaluate(counts) == [60_000] * 3
    page.get_by_role("radio", name=re.compile("Google only")).click()
    assert page.evaluate(counts) == [google] * 3
    assert errors == []


# ── Panning onto another world copy (issue #478) ────────────────────────────

# Leaflet repeats the basemap across world copies but draws an overlay on one
# copy only, so city.js moves a view that ends more than half a world from the
# city back by whole worlds (`returnToCityCopy`); without that a reader who pans
# one world over at low zoom sees an empty map. One world is 2,048 px at zoom 3.
_WORLD_PX_Z3 = 2048


def _bare_map_point(page: Page) -> list:
    """A point the map itself receives: a drag that starts on a control or a
    popup does nothing, silently, and an open popup travels with the map."""
    point = page.evaluate("""() => {
      for (let y = 330; y < 700; y += 40) for (let x = 850; x >= 600; x -= 50) {
        const el = document.elementFromPoint(x, y);
        if (el.closest('#map') && !el.closest('.leaflet-control, .leaflet-popup')) return [x, y];
      }
      return null;
    }""")
    assert point, "no bare map to start a drag on"
    return point


def _drag_map_east(page: Page, px: int):
    """Move the view ``px`` east (west if negative) with the real mouse, in drags
    of up to 500 px. The pause before each release leaves no inertia."""
    while px:
        step = max(-500, min(500, px))
        px -= step
        x, y = _bare_map_point(page)
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x - step, y, steps=20)
        page.wait_for_timeout(250)
        page.mouse.up()
        page.wait_for_timeout(100)


def _center_lng(page: Page) -> float:
    """The centre once drawn: Leaflet applies a mouse move on the next frame."""
    return page.evaluate("""() => new Promise((done) => requestAnimationFrame(() =>
      requestAnimationFrame(() => done(map.getCenter().lng))))""")


def _log_plans(page: Page):
    """Log each plan of the dots as whether it was made on the city's own copy."""
    page.evaluate("""() => {
      const plan = planMapView;
      window.__planned = [];
      window.planMapView = (s) => {
        window.__planned.push(Math.abs(map.getCenter().lng - cityLng) <= 180);
        return plan(s);
      };
    }""")


def _open_alpha_at_z3(page: Page, base_url):
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/city.html?file={ALPHA_LATEST}")
    expect(page.locator("table.legend-stats")).to_be_visible()
    page.wait_for_function("mapReady")
    _expect_pane_ink(page, "streetCoverage", drawn=True)  # fetched after the dots
    page.evaluate("void map.setZoom(3, {animate: false})")


def test_a_drag_onto_another_world_copy_keeps_every_overlay(page: Page, base_url):
    """Dragging one whole world over ends back on the copy that has the overlays.

    Dots, streets, the change overlay and an open popup, each compared with its
    own state before the drag: without `returnToCityCopy` the centre ends 360
    degrees east, all three canvases are empty and the popup is a world away.
    """
    errors = _capture_errors(page)
    _open_alpha_at_z3(page, base_url)
    page.locator("#diff-overlay-btn").click()
    _expect_pane_ink(page, "diffOverlay", drawn=True)
    page.evaluate("void __panos.dots()[0].openPopup()")
    popup = page.locator(".leaflet-popup")
    expect(popup).to_be_visible()
    page.wait_for_timeout(600)  # any auto-pan animates for 0.25 s

    panes = ("overlay", "streetCoverage", "diffOverlay")

    def ink():
        return {p: page.evaluate("() => {" + _pane_ink_js(p) + "}") for p in panes}

    lng, before, popup_x = _center_lng(page), ink(), popup.bounding_box()["x"]
    # Not the streets: their segments are far under a pixel long at this zoom, and
    # Linux Chromium draws none of them. They are checked zoomed back in, below.
    assert before["overlay"] and before["diffOverlay"], before

    _drag_map_east(page, _WORLD_PX_Z3)
    assert _center_lng(page) == pytest.approx(lng, abs=0.5)
    page.wait_for_timeout(200)  # the canvases repaint on an animation frame
    assert ink() == before
    expect(popup).to_be_visible()
    assert popup.bounding_box()["x"] == pytest.approx(popup_x, abs=2)

    # Not closer: half a pixel of rounding at zoom 3 is 256 px here, 2,048 at 15.
    page.evaluate("void map.setZoom(12, {animate: false})")
    for pane in panes:
        _expect_pane_ink(page, pane, drawn=True)
    assert errors == []


@pytest.mark.parametrize("key, presses", [("ArrowRight", 26), ("ArrowLeft", 5)])
def test_arrow_keys_onto_another_world_copy_keep_the_dots(page: Page, base_url, key, presses):
    """By keyboard, then a drag: neither ends on an empty copy.

    80 px a press, so 26 to the right are 2,080 px, just over one world. Five to
    the left pass the antimeridian with the city still in view, where Leaflet's
    own `worldCopyJump` wrapped the view away from it (review 1 of PR #514).
    """
    errors = _capture_errors(page)
    _open_alpha_at_z3(page, base_url)
    page.evaluate("window.__pans = 0; void map.on('moveend', () => { window.__pans += 1; })")
    page.locator("#map").focus()

    # Leaflet ignores a press while the last one still animates, hence the wait.
    for _ in range(presses):
        n = page.evaluate("window.__pans")
        page.keyboard.press(key)
        page.wait_for_function("(n) => window.__pans > n", arg=n)

    city = page.evaluate("cityLng")
    lng = _center_lng(page)
    moved = {"ArrowRight": 80 * 26 - _WORLD_PX_Z3, "ArrowLeft": -80 * 5}[key]
    assert lng == pytest.approx(city + moved * 360 / _WORLD_PX_Z3, abs=0.5)
    _expect_pane_ink(page, "overlay", drawn=True)
    assert page.evaluate("document.activeElement.id") == "map"

    _drag_map_east(page, 300)
    assert _center_lng(page) == pytest.approx(lng + 300 * 360 / _WORLD_PX_Z3, abs=0.5)
    _expect_pane_ink(page, "overlay", drawn=True)
    assert errors == []


@pytest.mark.parametrize("zoom, pan_px", [(3, -400), (1, 200)])
def test_a_wheel_zoom_on_the_city_lands_on_its_dots(page: Page, base_url, zoom, pan_px):
    """Zooming in with the pointer on the city ends at the city, whichever copy
    of it the pointer was on, and with each zoom animated.

    400 px west at zoom 3 the view is centred past the antimeridian and still
    shows the city; `worldCopyJump` wrapped it onto a copy with no overlays, and
    the zoom then landed on an empty city (review 1, finding 2). At zoom 1 the
    pointer is on the next copy, one world (512 px) east of the city.
    """
    errors = _capture_errors(page)
    _open_alpha_at_z3(page, base_url)
    page.evaluate(f"void map.setZoom({zoom}, {{animate: false}})")
    _drag_map_east(page, pan_px)
    x, y = page.evaluate("""() => {
      const p = map.latLngToContainerPoint(__panos.dots()[0].getLatLng());
      return [p.x, p.y];
    }""")
    # The copy that is on screen, so a wrapped view fails below and not by timeout.
    x = x + 512 if zoom == 1 else x % _WORLD_PX_Z3
    page.mouse.move(x, y)
    # To a zoom, not a number of ticks: Leaflet zooms further per tick on Linux
    # than on macOS, and the pointer's sub-pixel aim is lost if it goes too deep.
    while (z := page.evaluate("map.getZoom()")) < 9:
        page.mouse.wheel(0, -300)
        page.wait_for_function("(z) => map.getZoom() > z && !map._animatingZoom", arg=z)
    assert _center_lng(page) == pytest.approx(page.evaluate("cityLng"), abs=5)
    assert page.evaluate("__panos.dots().every((m) => map.getBounds().contains(m.getLatLng()))")
    _expect_pane_ink(page, "overlay", drawn=True)
    assert errors == []


def test_grabbing_a_map_coasting_onto_another_copy_does_not_jump(page: Page, base_url):
    """A drag that stops a coasting map keeps the view under the pointer (#478).

    Leaflet records where a drag starts, then ends the coast, which fires
    moveend. Moving the view back a world there would shift the map under the
    drag by an arbitrary amount, so it waits for the drag's own end.
    """
    errors = _capture_errors(page)
    _open_alpha_at_z3(page, base_url)
    x, y = _bare_map_point(page)
    page.mouse.move(x, y)
    # A slow coast that crosses half a world from the city, as a fling's does.
    page.evaluate("""() => {
      map.panBy([1000, 0], {animate: false});
      map.panBy([400, 0], {animate: true, duration: 20, easeLinearity: 1});
    }""")
    page.wait_for_function("map.getCenter().lng > cityLng + 190")
    coasting = _center_lng(page)
    page.mouse.down()
    page.mouse.move(x - 10, y)  # past the click tolerance: the drag starts
    lng = _center_lng(page)
    # The coast runs at 20 px (3.5 degrees) a second until the grab.
    assert coasting - 0.5 < lng < coasting + 20, "the view jumped as the drag began"
    page.mouse.move(x - 110, y, steps=5)
    assert _center_lng(page) == pytest.approx(lng + 100 * 360 / _WORLD_PX_Z3, abs=0.5)

    page.wait_for_timeout(250)
    page.mouse.up()
    assert _center_lng(page) == pytest.approx(lng + 100 * 360 / _WORLD_PX_Z3 - 360, abs=0.5)
    assert errors == []


def test_the_dense_city_is_planned_once_on_its_own_copy(page: Page, base_url, dense_cities):
    """Coming back from another copy re-plans the dots once, from the final view.

    Planned on the empty copy first, the dense city would earn "complete" from a
    count of 0 and announce it. An open popup stays open, and a popup's auto-pan
    (`autopanstart`) still freezes the tier when its move is the one that comes
    back: a view 900 px east of the city's holds no pano, so only a frozen plan
    stays the overview there.
    """
    errors = _capture_errors(page)
    _open_census_city(page, base_url, dense_cities)
    _zoom_by(page, 3, "complete")
    page.evaluate("void __panos.dots()[0].openPopup()")
    page.wait_for_timeout(600)
    page.evaluate("void map.setZoom(3, {animate: false})")
    _log_plans(page)
    _log_announcements(page)

    page.evaluate(f"void map.panBy([{_WORLD_PX_Z3}, 0], {{animate: false}})")
    assert page.evaluate("window.__planned") == [True]
    s = _dense_state(page)
    assert (s["tier"], s["onMap"], s["inViewTotal"]) == ("overview", 1, 45_000), s
    assert _said(page) == []
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    assert page.evaluate("pinnedMarker.isPopupOpen() && map.hasLayer(pinnedMarker)")

    page.evaluate("map.fire('autopanstart')")
    page.evaluate(f"void map.panBy([{_WORLD_PX_Z3} + 900, 0], {{animate: false}})")
    s = _dense_state(page)
    assert (s["tier"], s["paddedTotal"]) == ("overview", 0), s
    # The freeze was for that one move.
    page.evaluate("void map.panBy([10, 0], {animate: false})")
    assert _dense_state(page)["tier"] == "complete"
    assert errors == []


def test_a_press_held_while_a_coast_ends_plans_nothing_on_the_empty_copy(
    page: Page, base_url, dense_cities
):
    """A coast that ends on another copy under a still press comes back at release.

    No drag began, so no moveend follows the release and the click has to bring
    the view back. Left on the empty copy, the dense city reads "Showing all
    0 panoramas" and announces that every one is drawn (review 2 of PR #514).
    """
    errors = _capture_errors(page)
    _open_census_city(page, base_url, dense_cities)
    page.evaluate("void map.setZoom(3, {animate: false})")
    _log_plans(page)
    x, y = _bare_map_point(page)
    page.mouse.move(x, y)

    def press_through_a_coast(px):
        page.evaluate(f"void map.panBy([{px}, 0], {{animate: true, duration: 1.5}})")
        page.mouse.down()
        page.wait_for_function("!map._panAnim._inProgress")
        assert _center_lng(page) > page.evaluate("cityLng") + 190  # held: not moved back
        assert page.evaluate("window.__planned") == []
        page.mouse.up()
        assert abs(_center_lng(page) - page.evaluate("cityLng")) <= 180
        assert page.evaluate("window.__planned.splice(0)") == [True]
        return _dense_state(page)

    s = press_through_a_coast(1700)
    assert (s["tier"], s["onMap"], s["inViewTotal"]) == ("overview", 0, 45_000), s
    assert s["status"] == ""

    # A popup's auto-pan that ended under the press does not leave its freeze
    # behind: this view comes back 948 px west of the city, where only a frozen
    # plan stays the overview.
    page.evaluate("void map.setView([map.getCenter().lat, cityLng], 3, {animate: false})")
    page.evaluate("window.__planned = []; void map.fire('autopanstart')")
    s = press_through_a_coast(1100)
    assert (s["tier"], s["paddedTotal"]) == ("complete", 0), s
    assert errors == []


@pytest.mark.parametrize("zoom", [0, 1])
def test_a_view_exactly_half_a_world_away_comes_to_rest(page: Page, base_url, zoom):
    """The move back fires moveend, which must not send the view back again.

    With the city's longitude on the pixel grid, half a world is as far one way
    as the other, and at these zooms the return bounced between the two until the
    stack overflowed (review 2 of PR #514).
    """
    errors = _capture_errors(page)
    _open_alpha_at_z3(page, base_url)
    away = page.evaluate(
        """(zoom) => {
          map.setZoom(zoom, {animate: false});
          map.panBy([10, 0], {animate: false});
          cityLng = map.getCenter().lng;
          return [1, -1].map((way) => {
            map.setView([0, cityLng], zoom, {animate: false});
            map.panBy([way * 128 * 2 ** zoom, 0], {animate: false});
            return Math.abs(map.getCenter().lng - cityLng);
          });
        }""",
        zoom,
    )
    assert away == pytest.approx([180, 180], abs=1.5)  # a pixel at zoom 0 is 1.4 degrees
    assert errors == []


# ── Coverage shapes on the overview (issue #139) ──────────────────────────────

# Alpha City is 0.003 degrees tall with a 6x6 raster: 49 CSS px at zoom 14 (over
# the 40 px a swap needs), 24 at 13 (under the 30 it is kept to), and 19 px a
# raster cell at 15 (over the 16 a cell may be). So 14 is its one shape zoom.
# Core City beside it is 33 px tall at 14, too small for a shape or a request.
_SHAPE_ZOOM = 14


def _go_to(page: Page, lat, lon, zoom=_SHAPE_ZOOM):
    page.evaluate("([a, b, z]) => map.setView([a, b], z, { animate: false })", [lat, lon, zoom])


def _alpha_view(page: Page, zoom=_SHAPE_ZOOM):
    _go_to(page, 44.0015, -121.0, zoom)


def _open_overview(page: Page, base_url, query=""):
    page.goto(f"{base_url}/index.html{query}")
    page.wait_for_function("() => mapRectangles.length > 0")


def _expect_shapes(page: Page, count: int):
    """Exactly ``count`` shapes drawn, and the legend section iff there is one."""
    expect(page.locator(".leaflet-silhouettes-pane canvas")).to_have_count(count)
    expect(page.locator("#silhouette-legend")).to_have_count(1 if count else 0)


# Alpha City's mark, as [its own fill opacity, the canvas's (null: no shape), is it
# a dot, its bounds' south edge].
_ALPHA_STYLE_JS = """() => {
  const r = mapRectangles.find((m) => m.city.city_id.startsWith("alpha"));
  return [r.options.fillOpacity, r.silhouette && r.silhouette.getElement().style.opacity,
          r.isDot, r.getBounds().getSouth()];
}"""


def _record_run_requests(page: Page):
    """Collect every per-run summary JSON the page asks for."""
    seen = []
    page.on(
        "request",
        lambda r: (
            seen.append(r.url.split("/data/")[-1])
            if re.search(r"_step_20[^/]*\.json\.gz$", r.url)
            else None
        ),
    )
    return seen


def _hold_run_json(page: Page, pattern: str):
    """Hold matching per-run JSONs; returns (held, release)."""
    held = []
    page.route(re.compile(pattern), lambda route: held.append(route))

    def release():
        while held:
            held.pop().fallback()

    return held, release


def test_zooming_in_swaps_a_city_for_its_shape_and_back(page: Page, base_url):
    errors = _capture_errors(page)
    requests = _record_run_requests(page)
    _open_overview(page, base_url)
    _alpha_view(page, 13)
    _expect_shapes(page, 0)
    assert page.evaluate(_ALPHA_STYLE_JS) == [1, None, True, 44.0]
    assert requests == [], "nothing is fetched before a city is big enough"

    _alpha_view(page)
    _expect_shapes(page, 1)
    fill, opacity, dot, south = page.evaluate(_ALPHA_STYLE_JS)
    # The rectangle moves to the raster's own bounds, half a grid step further out.
    assert (fill, opacity, dot) == (0, "0.7", False)
    assert south < 44.0
    assert requests == [ALPHA_LATEST.replace(".csv.gz", ".json.gz")]
    expect(page.locator("#silhouette-legend")).to_contain_text("Panorama within 50 m")
    # Ink: only the west column of the 6x6 raster holds points.
    lit = page.evaluate("""() => {
      const c = document.querySelector('.leaflet-silhouettes-pane canvas');
      const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
      const columns = new Set();
      for (let i = 3; i < d.length; i += 4) if (d[i]) columns.add((i >> 2) % c.width);
      return [c.getAttribute('aria-hidden'), Math.min(...columns), Math.max(...columns)];
    }""")
    assert lit == ["true", 0, 3]
    # Over the tiles (200), under the rectangle that takes the pointer (400).
    pane = page.locator(".leaflet-silhouettes-pane")
    assert 200 < int(pane.evaluate("(p) => getComputedStyle(p).zIndex")) < 400

    _alpha_view(page, 15)
    _expect_shapes(page, 0)
    _alpha_view(page)
    # A second city came up to 40px on the way in, and is an area until under 30.
    _expect_shapes(page, 2)
    _alpha_view(page, 13)
    _expect_shapes(page, 0)
    assert page.evaluate(_ALPHA_STYLE_JS) == [1, None, True, 44.0]
    alpha = ALPHA_LATEST.replace(".csv.gz", ".json.gz")
    assert requests.count(alpha) == 1, "the second visit draws from the cache"
    assert errors == []


def test_hover_filter_and_click_act_on_a_swapped_city(page: Page, base_url):
    """None of them may paint the flat fill back over the shape."""
    errors = _capture_errors(page)
    _open_overview(page, base_url)
    _alpha_view(page)
    _expect_shapes(page, 1)

    # A real mouse, on the rectangle whose own fill is now fully transparent.
    box = page.evaluate("""() => {
      const r = mapRectangles.find((m) => m.silhouette);
      const p = map.latLngToContainerPoint(r.getBounds().getCenter());
      const m = map.getContainer().getBoundingClientRect();
      return [m.x + p.x, m.y + p.y];
    }""")
    page.mouse.move(*box)
    ring = page.locator("#city-highlight.area .city-ring")
    expect(ring).to_be_visible()
    size, area = page.evaluate("""() => {
      const r = mapRectangles.find((m) => m.silhouette).getElement().getBoundingClientRect();
      const b = document.querySelector(".city-ring").getBoundingClientRect();
      return [[b.width, b.height], [r.width, r.height]];
    }""")
    assert size == pytest.approx([s + 6 for s in area], abs=1.5), "the ring is round the area"
    assert page.evaluate(_ALPHA_STYLE_JS)[0] == 0
    page.mouse.move(box[0] + 200, box[1])
    expect(ring).to_be_hidden()
    assert page.evaluate(_ALPHA_STYLE_JS)[0] == 0

    page.mouse.click(*box)
    expect(page.locator(".leaflet-popup-content")).to_contain_text("Alpha City")
    page.keyboard.press("Escape")
    page.mouse.move(box[0] + 200, box[1])

    # Filtered in, then out, by the legend: the flat fill stays off both times.
    for low, opacity in ((0, "0.7"), (90, "0.08")):
        page.evaluate("(low) => { filterRange = { min: low, max: low + 50 }; applyFilter(); }", low)
        assert page.evaluate(_ALPHA_STYLE_JS)[0] == 0
        assert opacity == page.locator(".leaflet-silhouettes-pane canvas").evaluate(
            "(c) => getComputedStyle(c).opacity"
        )
    _expect_shapes(page, 1)
    assert errors == []


def test_a_metric_switch_repaints_from_the_cache(page: Page, base_url):
    requests = _record_run_requests(page)
    _open_overview(page, base_url, "?provider=mapillary")
    _alpha_view(page)
    _expect_shapes(page, 1)
    expect(page.locator("#silhouette-legend")).to_contain_text("Has 360° imagery")

    page.locator('input[name="metric"][value="coverage_any"]').check()
    _expect_shapes(page, 1)
    expect(page.locator("#silhouette-legend")).to_contain_text("Has imagery")
    # A share of street length has no grid shape.
    page.locator('input[name="metric"][value="streets"]').check()
    _expect_shapes(page, 0)
    page.locator('input[name="metric"][value="age"]').check()
    _expect_shapes(page, 1)
    assert len(requests) == 1


def test_a_provider_switch_mid_fetch_never_draws_the_old_providers_shape(page: Page, base_url):
    errors = _capture_errors(page)
    held, release = _hold_run_json(page, r"alpha-city[^/]*_step_20_2026-04-15\.json\.gz$")
    _open_overview(page, base_url)
    _alpha_view(page)
    page.wait_for_function("() => silhouettesInFlight.size === 1")
    page.locator('input[name="provider"][value="mapillary"]').check()
    _expect_shapes(page, 1)

    painted = "() => document.querySelector('.leaflet-silhouettes-pane canvas').toDataURL()"
    before = page.evaluate(painted)
    assert len(held) == 1
    release()
    page.wait_for_function("() => silhouettesInFlight.size === 0 && silhouetteCache.size === 2")
    _expect_shapes(page, 1)
    assert page.evaluate(painted) == before
    expect(page.locator("#silhouette-legend")).to_contain_text("Has 360° imagery")
    assert errors == []


def test_leaving_and_returning_mid_fetch_asks_once_and_draws_once(page: Page, base_url):
    requests = _record_run_requests(page)
    held, release = _hold_run_json(page, r"alpha-city[^/]*_step_20_2026-04-15\.json\.gz$")
    _open_overview(page, base_url)
    _alpha_view(page)
    page.wait_for_function("() => silhouettesInFlight.size === 1")
    _go_to(page, 10, 10)
    _alpha_view(page)
    assert len(requests) == 1 and len(held) == 1
    # Released while the city is out of view: kept, not drawn, until it is back.
    _go_to(page, 10, 10)
    release()
    page.wait_for_function("() => silhouetteCache.size === 1")
    _expect_shapes(page, 0)
    _alpha_view(page)
    _expect_shapes(page, 1)
    # A drawn shape goes when its city leaves the view.
    _go_to(page, 10, 10)
    _expect_shapes(page, 0)
    assert len(requests) == 1


@pytest.mark.parametrize("missing", ["flag", "file"])
def test_a_city_without_a_shape_keeps_its_rectangle(page: Page, base_url, missing):
    """No flag: nothing is requested. A flagged file that 404s: asked once, never again."""

    def unflagged(route):
        with gzip.open(os.path.join(FIXTURE_DIR, "cities.json.gz")) as f:
            payload = json.load(f)
        for city in payload["cities"]:
            for block in city["providers"].values():
                block["latest"].pop("has_silhouette", None)
        route.fulfill(
            status=200,
            body=gzip.compress(json.dumps(payload).encode()),
            headers={"Access-Control-Allow-Origin": "*"},
        )

    requests = _record_run_requests(page)
    if missing == "flag":
        page.route(re.compile(r"/data/cities\.json\.gz"), unflagged)
    else:
        page.route(
            re.compile(r"alpha-city[^/]*_step_20_2026-04-15\.json\.gz$"),
            lambda r: r.fulfill(status=404, headers={"Access-Control-Allow-Origin": "*"}),
        )
    _open_overview(page, base_url)
    _alpha_view(page)
    if missing == "file":
        page.wait_for_function("() => silhouetteCache.size === 1")
    _alpha_view(page, 13)
    _alpha_view(page)
    # Opening the popup asks for the file too, under the same two rules.
    page.evaluate("() => mapRectangles.find((m) => m.city.city_id.startsWith('alpha')).openPopup()")
    page.wait_for_timeout(300)
    _expect_shapes(page, 0)
    assert page.evaluate(_ALPHA_STYLE_JS) == [0.7, None, False, 44.0]
    assert len(requests) == (0 if missing == "flag" else 1)


# The colours of a shape's fully opaque pixels, and the city's own colour.
_SHAPE_COLOR_JS = """() => {
  const r = mapRectangles.find((m) => m.silhouette);
  const c = r.silhouette.getElement();
  const d = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
  const seen = new Set();
  for (let i = 0; i < d.length; i += 4) {
    if (d[i + 3] === 255) seen.add([d[i], d[i + 1], d[i + 2]].join());
  }
  const probe = document.createElement("canvas").getContext("2d");
  probe.fillStyle = r.cityColor;
  probe.fillRect(0, 0, 1, 1);
  return [[...seen], [...probe.getImageData(0, 0, 1, 1).data.slice(0, 3)].join()];
}"""


def test_a_shape_is_painted_in_the_citys_colour_under_the_metric(page: Page, base_url):
    _open_overview(page, base_url)
    _alpha_view(page)
    colours = []
    for metric in ("age", "coverage"):
        page.locator(f'input[name="metric"][value="{metric}"]').check()
        _expect_shapes(page, 1)
        painted, own = page.evaluate(_SHAPE_COLOR_JS)
        assert painted == [own], metric
        colours.append(own)
    assert colours[0] != colours[1]


def test_at_most_six_run_files_are_fetched_at_once(page: Page, base_url):
    """Nine copies of Alpha City in one view, so the bound can be exceeded."""
    name = ALPHA_LATEST.replace(".csv.gz", ".json.gz")
    with gzip.open(os.path.join(FIXTURE_DIR, "cities.json.gz")) as f:
        payload = json.load(f)
    alpha = next(c for c in payload["cities"] if c["city_id"].startswith("alpha"))
    payload["cities"] = []
    for i in range(9):
        copy = json.loads(json.dumps(alpha))
        copy["city_id"] = f"alpha-{i}"
        copy["providers"]["gsv"]["latest"]["json_file"] = f"copy-{i}.json.gz"
        payload["cities"].append(copy)
    with open(os.path.join(FIXTURE_DIR, name), "rb") as f:
        run = f.read()
    cors = {"Access-Control-Allow-Origin": "*"}
    page.route(
        re.compile(r"/data/cities\.json\.gz"),
        lambda r: r.fulfill(body=gzip.compress(json.dumps(payload).encode()), headers=cors),
    )
    held = []
    page.route(re.compile(r"/data/copy-\d\.json\.gz"), lambda r: held.append(r))

    _open_overview(page, base_url)
    _alpha_view(page)
    page.wait_for_timeout(300)
    assert len(held) == 6
    held.pop().fulfill(body=run, headers=cors)
    page.wait_for_function("() => silhouetteCache.size === 1 && silhouettesInFlight.size === 6")
    page.wait_for_timeout(100)
    assert len(held) == 6
    # Every freed slot is taken up until all nine are drawn.
    for _ in range(40):
        while held:
            held.pop().fulfill(body=run, headers=cors)
        if page.evaluate("() => silhouetteCache.size") == 9:
            break
        page.wait_for_timeout(50)
    _expect_shapes(page, 9)


def test_a_city_just_outside_the_view_is_fetched_before_it_is_panned_to(page: Page, base_url):
    requests = _record_run_requests(page)
    _open_overview(page, base_url)
    # The view is 0.11 degrees wide at this zoom, so its edge is 0.055 away and
    # the padded edge 0.082.
    _go_to(page, 44.0015, -120.93)
    page.wait_for_function("() => silhouetteCache.size === 1")
    assert page.evaluate("() => map.getBounds().contains([44.0015, -121.0])") is False
    assert len(requests) == 1


# Is the row holding focus the thing you see in the middle of its visible part?
_FOCUSED_ROW_SEEN_JS = """() => {
  const row = document.activeElement;
  const r = row.getBoundingClientRect();
  const panel = row.closest(".panel-scroll").getBoundingClientRect();
  const top = Math.max(r.top, panel.top);
  const bottom = Math.min(r.bottom, panel.bottom);
  const hit = document.elementFromPoint(r.x + r.width / 2, (top + bottom) / 2);
  return bottom - top > 5 && row.contains(hit);
}"""


@pytest.mark.parametrize(
    ("width", "height", "sticks"),
    [
        (1440, 700, True),
        (1440, 540, True),
        (1024, 520, True),
        (1280, 280, False),
        (844, 270, False),
    ],
)
def test_a_focused_legend_bar_is_never_under_the_shape_section(
    page: Page, base_url, width, height, sticks
):
    """The section sticks to the panel's end only where that leaves the rows room.

    The page is resized with the shape already drawn, which does not move the
    map, so it does not re-render the section.
    """
    _open_overview(page, base_url)
    _alpha_view(page)
    _expect_shapes(page, 1)
    page.set_viewport_size({"width": width, "height": height})
    page.wait_for_timeout(300)
    if page.locator("#map-panel.collapsed").count():
        page.locator("#map-panel-toggle").click()
        page.wait_for_timeout(300)
    _expect_shapes(page, 1)
    scroller = page.locator("#map-panel .panel-scroll")
    rows = page.locator("#legend button.legend-column")
    if height < 700:
        assert scroller.evaluate("(l) => l.scrollHeight > l.clientHeight"), "it scrolls"
    sticky = page.locator("#silhouette-legend").evaluate(
        "(s) => getComputedStyle(s).position === 'sticky'"
    )
    assert sticky == sticks
    rows.first.focus()
    for key in ("Tab", "Shift+Tab"):
        for i in range(rows.count()):
            assert page.evaluate(_FOCUSED_ROW_SEEN_JS), (key, i)
            if i < rows.count() - 1:
                page.keyboard.press(key)
    if height == 700:
        # Larger text, with no map move: the reserved room follows.
        before = page.locator("#silhouette-legend").evaluate("(s) => s.offsetHeight + 10")
        page.evaluate("document.getElementById('silhouette-legend').style.fontSize = '26px'")
        page.evaluate(
            "document.querySelectorAll('#silhouette-legend .legend-item')"
            ".forEach((row) => { row.style.font = 'inherit'; })"
        )
        page.wait_for_function(
            """(before) => {
          const s = document.getElementById("silhouette-legend");
          const room = document.querySelector("#map-panel .panel-scroll").style.scrollPaddingBottom;
          return s.offsetHeight > before && room === `${s.offsetHeight}px`;
        }""",
            arg=before,
            timeout=5000,
        )
    # The room it reserves goes with it.
    _alpha_view(page, 13)
    _expect_shapes(page, 0)
    page.wait_for_function(
        "() => !document.querySelector('#map-panel .panel-scroll').style.scrollPaddingBottom",
        timeout=5000,
    )


@pytest.mark.parametrize("failed", [0, 1])
@pytest.mark.parametrize(("zoom", "metric"), [(8, "age"), (_SHAPE_ZOOM, "streets")])
def test_the_popup_names_the_unanswered_share_at_any_zoom_and_metric(
    page: Page, base_url, failed, zoom, metric
):
    """No shape is drawn here, so opening the popup is what asks for the file."""
    name = ALPHA_LATEST.replace(".csv.gz", ".json.gz")
    with gzip.open(os.path.join(FIXTURE_DIR, name)) as f:
        run = json.load(f)
    run["coverage"]["num_points_with_errors"] = failed
    run["search_grid"]["total_search_points"] = 40
    page.route(
        re.compile(re.escape(name) + "$"),
        lambda r: r.fulfill(
            body=gzip.compress(json.dumps(run).encode()),
            headers={"Access-Control-Allow-Origin": "*"},
        ),
    )
    requests = _record_run_requests(page)
    _open_overview(page, base_url, f"?metric={metric}")
    _alpha_view(page, zoom)
    assert requests == []
    line = page.locator(".leaflet-popup-content [data-no-answer-for]")
    for _ in range(2):
        page.evaluate(
            "() => mapRectangles.find((m) => m.city.city_id.startsWith('alpha')).openPopup()"
        )
        page.wait_for_function("() => silhouetteCache.size === 1")
        expect(line).to_be_visible() if failed else expect(line).to_be_hidden()
        page.evaluate("() => map.closePopup()")
    assert len(requests) == 1
    _expect_shapes(page, 0)


def test_an_old_page_without_the_silhouette_script_still_works(page: Page, base_url):
    """A browser can hold a cached index.html beside a new index.js."""
    errors = _capture_errors(page)
    requests = _record_run_requests(page)
    page.route("**/js/silhouette.js*", lambda r: r.fulfill(body="", content_type="text/javascript"))
    _open_overview(page, base_url)
    _alpha_view(page)
    page.evaluate("() => mapRectangles[0].openPopup()")
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    page.wait_for_timeout(300)
    assert page.evaluate(_ALPHA_STYLE_JS)[1:3] == [None, True], "still its dot"
    # Alpha's popup asks for no file the page could not decode.
    assert requests == []
    assert errors == []


def test_an_unanswered_share_is_hatched_and_named_in_the_popup(page: Page, base_url):
    """Popup opened before the file lands (the search box does this): filled in then."""
    name = ALPHA_LATEST.replace(".csv.gz", ".json.gz")
    with gzip.open(os.path.join(FIXTURE_DIR, name)) as f:
        run = json.load(f)
    block = run["silhouette"]
    points = [i for i, c in enumerate(block["pano"]) if c != "."]
    empty = [i for i in points if block["pano"][i] == "0"]
    assert empty, "precondition: a sampled pixel with nothing found"
    block["no_answer"] = "".join(
        "f" if i == empty[0] else ("0" if i in points else ".") for i in range(len(block["pano"]))
    )
    run["coverage"]["num_points_with_errors"] = 1
    run["search_grid"]["total_search_points"] = 40
    held = []
    page.route(re.compile(re.escape(name) + "$"), lambda route: held.append(route))
    requests = _record_run_requests(page)

    _open_overview(page, base_url)
    _alpha_view(page)
    page.wait_for_function("() => silhouettesInFlight.size === 1")
    page.evaluate("() => mapRectangles.find((m) => m.city.city_id.startsWith('alpha')).openPopup()")
    popup = page.locator(".leaflet-popup-content")
    expect(popup).to_be_visible()
    expect(popup.locator("[data-no-answer-for]")).to_be_hidden()
    page.evaluate("""() => {
      window.pans = 0;
      const pan = panPopupIntoView;
      window.panPopupIntoView = (...args) => { window.pans++; pan(...args); };
    }""")
    held.pop().fulfill(
        status=200,
        body=gzip.compress(json.dumps(run).encode()),
        headers={"Access-Control-Allow-Origin": "*"},
    )
    line = popup.locator("[data-no-answer-for]")
    expect(line).to_be_visible()
    expect(line).to_contain_text("2.5% of grid points")
    assert page.evaluate("() => window.pans") == 1, "a taller popup is fitted in again"
    # The popup waited for the request already in flight.
    assert len(requests) == 1
    expect(page.locator("#silhouette-legend")).to_contain_text("Request failed")
