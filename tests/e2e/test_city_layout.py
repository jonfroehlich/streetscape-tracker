"""The city page at every window size, for a small city and the longest one (issue #535).

``test_responsive.py`` does this for the landing page, whose panel, sheet and window
sizes the city page shares. Two cities are opened: the fixture's Alpha City, which has
all four providers, and ``longest``, the same city with the most of everything the page
can be asked to show. ``_assert_longest`` fails a test if that shape is ever lost.
"""

import copy
import csv
import gzip
import io
import itertools
import json
import os
import re

import pytest

pytest.importorskip("pytest_playwright")
from playwright.sync_api import expect  # noqa: E402

from tests.e2e.test_responsive import (  # noqa: E402
    DESKTOP,
    LAPTOP,
    NARROWEST,
    PHONE,
    PHONE_SIDEWAYS,
    SMALL_PHONE,
    TABLET,
    VIEWPORTS,
    _gzipped,
    _ids,
    _overlap,
    _settle,
)
from tests.e2e.test_smoke import (  # noqa: E402, F401
    ALPHA_KARTAVIEW_LATEST,
    ALPHA_LATEST,
    ALPHA_MAPILLARY_LATEST,
    ALPHA_PANORAMAX_LATEST,
    CORE_LATEST,
    FIXTURE_DIR,
    _is_ignorable_console,
    base_url,
)

pytestmark = pytest.mark.e2e

SHORT_LAPTOP = (1280, 720, False)
TINY_SIDEWAYS = (568, 320, True)  # a popup fits beside nothing here
SIZES = [*VIEWPORTS, SHORT_LAPTOP]
every_size = pytest.mark.parametrize("viewport", SIZES, ids=_ids)
both_cities = pytest.mark.parametrize("longest", [False, True], ids=["alpha", "longest"])

ZERO_CITY = "zero-city--zerostate--testland_width_100_height_100_step_20_2026-04-15.csv.gz"
LONG_NAME = "Llanfairpwllgwyngyll-upon-the-Water and Neighbouring Pa"  # 55 characters
YEARS = [y for y in range(2007, 2027) if y not in (2010, 2016)]
STREET_TYPES = """motorway trunk primary secondary tertiary residential unclassified
  living_street service pedestrian track footway path cycleway steps bridleway corridor""".split()
CAP = 1000  # the longest city's RENDER_CAP; it has 90 panoramas a year


def _read(name):
    with gzip.open(os.path.join(FIXTURE_DIR, name), "rt", encoding="utf-8") as f:
        return f.read()


def _longest_files():
    """Alpha City's files with a strip of 20 capture years, 4 snapshots and 17 street types."""
    cities = json.loads(_read("cities.json.gz"))
    alpha = next(c for c in cities["cities"] if c["city_id"].startswith("alpha"))
    alpha["city"]["name"] = LONG_NAME
    summary_name = ALPHA_LATEST.replace(".csv.gz", ".json.gz")
    summary = json.loads(_read(summary_name))
    summary["city"]["name"] = LONG_NAME
    gsv = alpha["providers"]["gsv"]
    oldest = gsv["runs"][0]
    gsv["runs"] = [{**oldest, "run_date": d} for d in ("2025-04-15", "2025-08-15")] + gsv["runs"]

    rows = list(csv.DictReader(io.StringIO(_read(ALPHA_LATEST))))
    made = []
    for i, year in enumerate(year for year in YEARS for _ in range(90)):
        lat, lon = 44 + (i % 45) * 0.0005, -121 + (i // 45) * 0.0005
        made.append(
            rows[0]
            | {"query_lat": lat, "query_lon": lon, "pano_lat": lat, "pano_lon": lon}
            | {"pano_id": f"made-{i}", "capture_date": f"{year}-06-01"}
            | {"copyright_info": "© Google" if i % 5 else "© Someone"}
        )
    run = io.StringIO()
    writer = csv.DictWriter(run, rows[0].keys())
    writer.writeheader()
    writer.writerows(made)

    walks = json.loads(_read("streetwalks.json.gz"))
    name = next(
        w["coverage_filename"]
        for w in walks["walks"]
        if (w["city_id"], w["provider"], w["network_type"]) == (alpha["city_id"], "gsv", "drive")
    )
    coverage = json.loads(_read(name))
    by_type = coverage["properties"]["metadata"]["coverage_by_highway"]
    street, kind = coverage["features"][0], by_type["residential"]
    by_type.clear()
    coverage["features"] = []
    for i, highway in enumerate(STREET_TYPES):
        by_type[highway] = {**kind, "length_km": 17 - i, "length_km_covered": 10 - i / 2}
        feature = copy.deepcopy(street)
        feature["properties"]["highway"] = highway
        lon = -121.0002 + i * 0.0025
        feature["geometry"]["coordinates"] = [[lon, 44.0], [lon, 44.022]]
        coverage["features"].append(feature)
    return {
        "cities.json.gz": cities,
        summary_name: summary,
        name: coverage,
        ALPHA_LATEST: run.getvalue(),
    }


@pytest.fixture(scope="session")
def longest_files():
    files = _longest_files()
    run = gzip.compress(files.pop(ALPHA_LATEST).encode())
    return {**_gzipped(files), ALPHA_LATEST: run}


def _assert_longest(page):
    got = page.evaluate("""() => ({
      years: stripYears([...panoCols.year], () => 1, String).length, panos: panoCols.length, cap: RENDER_CAP,
      snapshots: document.querySelectorAll("#run-select option").length,
      streets: streetController.chart.data.labels.length,
      history: !!document.getElementById("capture-history-chart"),
      name: document.title })""")
    assert got["years"] >= 20 and got["panos"] > got["cap"], got
    assert got["snapshots"] == 4 and got["streets"] == 17 and got["history"], got
    assert LONG_NAME in got["name"] and len(LONG_NAME) == 55, got


@pytest.fixture
def city(browser, base_url, longest_files):  # noqa: F811
    """Return ``open(viewport, *, longest=False, file=ALPHA_LATEST, edit=None, dots=False)``:
    the loaded city page. ``edit`` changes the served ``{name: object}`` of the files it
    names; ``dots`` opens it with Panoramas on, which is off at first. Teardown fails the test on any console or page error."""
    contexts, errors = [], []

    def open_page(
        viewport, *, longest=False, file=ALPHA_LATEST, edit=None, walk=True, dots=False, query=""
    ):
        query += "&panoramas=1" if dots else ""
        width, height, touch = viewport
        context = browser.new_context(
            viewport={"width": width, "height": height}, has_touch=touch, is_mobile=touch
        )
        contexts.append(context)
        files = dict(longest_files) if longest else {}
        for name, change in (edit or {}).items():
            body = json.loads(_read(name))
            change(body)
            files |= _gzipped({name: body})

        def serve(route):
            name = route.request.url.split("/data/")[-1].split("?")[0]
            path = os.path.join(FIXTURE_DIR, name)
            body = files.get(name)
            if body is None and os.path.isfile(path):
                with open(path, "rb") as f:
                    body = f.read()
            route.fulfill(
                status=404 if body is None else 200,
                body=body or b"",
                headers={"Access-Control-Allow-Origin": "*"},
            )

        def lower_cap(route):
            response = route.fetch()
            body = re.sub(r"const RENDER_CAP = \d+;", f"const RENDER_CAP = {CAP};", response.text())
            route.fulfill(response=response, body=body)

        context.route("**/streetscape-tracker/data/**", serve)
        if longest:
            context.route("**/js/streetscape-utils.js*", lower_cap)
        page = context.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on(
            "console",
            lambda m: (
                errors.append(m.text)
                if m.type == "error" and not _is_ignorable_console(m)
                else None
            ),
        )
        page.goto(f"{base_url}/city.html?file={file}{query}")
        page.wait_for_function("() => document.querySelector('.legend')?.textContent.trim()")
        if walk:
            page.wait_for_function("() => streetController !== null")
        page.evaluate("() => document.fonts.ready.then(() => true)")
        _settle(page)
        if longest:
            _assert_longest(page)
        return page

    yield open_page
    for context in contexts:
        context.close()
    assert errors == []


# ── What floats over the map ──────────────────────────────────────────────────

# Every floating part that is shown, by name, as [left, top, right, bottom].
_CHROME_JS = """() => {
  const parts = { header: ".site-header", panel: "#map-panel", zoom: ".leaflet-control-zoom",
    attribution: ".leaflet-control-attribution", loading: "#progress-container" };
  if (document.querySelector("#bottom-right-panels > *")) {
    parts.streets = "#street-chart-container"; parts.dates = "#temporal-plot-container";
  }
  const found = {};
  for (const [name, selector] of Object.entries(parts)) {
    const r = document.querySelector(selector)?.getBoundingClientRect();
    if (r?.width) found[name] = [r.left, r.top, r.right, r.bottom];
  }
  return found;
}"""

# Where the city's panoramas are, from the page's columns, as [left, top, right, bottom].
_CITY_BOX_JS = """() => {
  const range = (a) => { const v = [...a].slice(0, panoCols.length);
    return [Math.min(...v), Math.max(...v)]; };
  const [south, north] = range(panoCols.lat), [west, east] = range(panoCols.lon);
  const a = map.latLngToContainerPoint([north, west]), b = map.latLngToContainerPoint([south, east]);
  return [a.x, a.y, b.x, b.y];
}"""


def _assert_laid_out(page, what):
    chrome = page.evaluate(_CHROME_JS)
    width, height = page.evaluate("() => [innerWidth, innerHeight]")
    assert {"header", "panel", "zoom", "attribution"} <= set(chrome), what
    for name, box in chrome.items():
        assert box[0] >= -0.5 and box[1] >= -0.5, (what, name, box)
        assert box[2] <= width + 0.5 and box[3] <= height + 0.5, (what, name, box)
    for (a, box_a), (b, box_b) in itertools.combinations(chrome.items(), 2):
        assert not _overlap(box_a, box_b), (what, a, box_a, b, box_b)
    return chrome


def _assert_city_is_clear(page, what):
    """The whole city is on screen with nothing over it."""
    box = page.evaluate(_CITY_BOX_JS)
    width, height = page.evaluate("() => [innerWidth, innerHeight]")
    assert box[0] >= 0 and box[1] >= 0 and box[2] <= width and box[3] <= height, (what, box)
    for name, part in page.evaluate(_CHROME_JS).items():
        assert not _overlap(box, part), (what, box, name, part)


@both_cities
@every_size
def test_nothing_floating_covers_anything_else(city, viewport, longest):
    page = city(viewport, longest=longest)
    toggle = page.locator("#map-panel-toggle")
    for _ in range(2):
        _assert_laid_out(page, f"expanded={toggle.get_attribute('aria-expanded')}")
        toggle.click()
        _settle(page)
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")
    assert page.evaluate("() => document.documentElement.scrollHeight <= innerHeight")


@both_cities
@every_size
def test_the_city_is_in_the_clear_at_first_view(city, viewport, longest):
    page = city(viewport, longest=longest)
    _assert_city_is_clear(page, "first view")


@both_cities
@pytest.mark.parametrize(
    "viewport", [NARROWEST, SMALL_PHONE, PHONE, PHONE_SIDEWAYS, TABLET], ids=_ids
)
def test_a_small_window_opens_on_the_map(city, viewport, longest):
    page = city(viewport, longest=longest)
    expect(page.locator("#map-panel-toggle")).to_have_attribute("aria-expanded", "false")
    chrome = page.evaluate(_CHROME_JS)
    width, height = page.evaluate("() => [innerWidth, innerHeight]")
    sheet = viewport[0] <= 700 and viewport[1] > 500
    head = chrome["panel"][3] - chrome["panel"][1]
    assert head <= (64 if sheet else 52), head
    covered = sum((r - left) * (b - t) for n, (left, t, r, b) in chrome.items() if n != "header")
    free = 1 - covered / (width * (height - chrome["header"][3]))
    assert free >= (0.75 if viewport == NARROWEST else 0.8), free
    # The head says which city, and what the colors on the map mean.
    expect(page.locator("#city-title")).to_be_visible()
    expect(page.locator("#panel-ramp")).to_be_visible()
    expect(page.locator("#map-panel-toggle")).to_have_accessible_name(
        re.compile(r"Streets: partial\s+to\s+full")
    )


# The panel's controls, top to bottom, and the sections after them.
_CONTROLS = ["#year-later", ".gsv-mode-toggle", "#street-gaps-toggle"]
_SECTIONS = ["#city-key", "#city-layers", "#city-panos", "#city-streets", "#city-runs"]


@pytest.mark.parametrize("viewport", [SHORT_LAPTOP, LAPTOP, DESKTOP], ids=_ids)
def test_a_desktop_has_its_controls_in_view(city, viewport):
    page = city(viewport, longest=True)
    body = page.locator(".panel-scroll").bounding_box()
    for selector in _CONTROLS:
        box = page.locator(selector).bounding_box()
        assert box["y"] + box["height"] <= body["y"] + body["height"], (selector, box, body)


@every_size
def test_every_section_can_be_scrolled_to(city, viewport):
    page = city(viewport, longest=True)
    if page.locator("#map-panel-toggle").get_attribute("aria-expanded") == "false":
        page.locator("#map-panel-toggle").click()
        _settle(page)
    # A script can scroll what a finger cannot.
    overflow = "() => getComputedStyle(document.querySelector('.panel-scroll')).overflowY"
    assert page.evaluate(overflow) == "auto"
    charts = ["#temporal-plot", "#street-coverage-chart"]
    for selector in [*_SECTIONS, "#city-history", "#city-details", *charts]:
        at = page.evaluate(
            """(s) => { const e = document.querySelector(s); e.scrollIntoView({ block: "end" });
              const r = e.getBoundingClientRect(), x = r.left + r.width / 2, y = r.bottom - 8;
              return { on: e.contains(document.elementFromPoint(x, y)), y, r: r.toJSON() }; }""",
            selector,
        )
        assert at["on"], (selector, at)
    assert page.evaluate("() => scrollY") == 0


# ── The docked charts ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("viewport", [SHORT_LAPTOP, LAPTOP, DESKTOP], ids=_ids)
def test_the_street_chart_gives_way_to_the_date_chart(city, viewport):
    page = city(viewport, longest=True)
    got = page.evaluate("""() => {
      const box = (s) => document.querySelector(s).getBoundingClientRect().toJSON();
      const body = document.getElementById("street-chart-body");
      const stack = document.getElementById("bottom-right-panels");
      body.scrollTop = body.scrollHeight;
      return { dates: box("#temporal-plot"), body: box("#street-chart-body"),
        end: box("#street-coverage-chart").bottom, scrolled: body.scrollTop,
        overflow: getComputedStyle(body).overflowY,
        stack: stack.scrollHeight - stack.clientHeight };
    }""")
    assert got["dates"]["height"] >= 130 and got["dates"]["bottom"] <= viewport[1], got
    assert got["overflow"] == "auto" and got["scrolled"] > 0, got
    assert got["end"] <= got["body"]["bottom"] + 1, got
    assert got["body"]["height"] >= 84 and got["stack"] <= 1, got


def test_a_street_chart_without_room_for_one_row_starts_collapsed(city):
    """Never a silent collapse, and never stored: it describes this screen, not a
    preference (#104 review). Only a click is stored."""
    page = city((1100, 501, True), longest=True)
    container = page.locator("#street-chart-container")
    toggle = page.locator("#street-chart-toggle")
    title = page.locator("#street-chart-title")
    stored = "() => localStorage.getItem('streetscape-street-chart-collapsed')"
    expect(container).to_have_class(re.compile(r"\bcollapsed\b"))
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(title).to_have_text("Street types · collapsed to fit")

    page.set_viewport_size({"width": 1280, "height": 800})
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(title).to_have_text("Street types")
    assert page.evaluate(stored) is None

    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    assert page.evaluate(stored) == "1"
    page.set_viewport_size({"width": 1440, "height": 900})
    _settle(page)
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(title).to_have_text("Street types")


# ── The sheet, and turning the window ─────────────────────────────────────────


@both_cities
@pytest.mark.parametrize("viewport", [SMALL_PHONE, PHONE], ids=_ids)
def test_the_sheet_has_three_places(city, viewport, longest):
    page = city(viewport, longest=longest)
    panel = page.locator("#map-panel")
    height = viewport[1]
    page.locator("#map-panel-toggle").click()
    _settle(page)
    half = panel.bounding_box()["y"]
    assert half >= 44 + 80, "the map is hidden at half height"
    # Half height ends under the strip's readout, with the figures above it.
    for selector in ("#city-key", "#city-panos .year-columns", "#city-panos .year-readout-row"):
        box = page.locator(selector).bounding_box()
        assert box["y"] >= half and box["y"] + box["height"] <= height + 0.5, (selector, box)
    attribution = page.locator(".leaflet-control-attribution").bounding_box()
    assert abs(attribution["y"] + attribution["height"] - half) <= 1

    page.locator("#map-panel-size").click()
    _settle(page)
    full = panel.bounding_box()["y"]
    assert full < half - 40
    page.locator("#city-details summary").first.scroll_into_view_if_needed()
    page.locator("#city-details summary").first.click()
    expect(page.locator("table.legend-stats")).to_be_visible()

    page.locator("#map-panel-toggle").click()
    _settle(page)
    assert panel.bounding_box()["height"] <= 64


def test_turning_the_window_moves_the_charts_and_the_untouched_map(city):
    page = city(PHONE, longest=True)

    def chart_places():
        return page.evaluate("""() => ["temporal-plot", "street-coverage-chart"].map((id) => {
          const e = document.getElementById(id);
          return !!e.closest("#map-panel") && "panel" || !!e.closest("#bottom-right-panels") && "map";
        })""")

    assert chart_places() == ["panel", "panel"]
    for width, height, where in (
        (844, 390, "panel"),
        (1280, 800, "map"),
        (844, 390, "panel"),
        (390, 844, "panel"),
    ):
        page.set_viewport_size({"width": width, "height": height})
        _settle(page)
        what = f"{width}x{height}"
        assert chart_places() == [where, where], what
        _assert_laid_out(page, what)
        _assert_city_is_clear(page, what)
        if where == "map":
            for chart in ("#temporal-plot", "#street-coverage-chart"):
                box = page.locator(chart).bounding_box()
                assert 250 <= box["width"] <= 320 and box["height"] >= 84, (what, chart, box)
    assert page.evaluate("() => Object.keys(localStorage)") == []


def test_the_map_makes_room_on_a_tablet_until_it_is_moved(city):
    page = city(TABLET, longest=True)
    toggle = page.locator("#map-panel-toggle")
    toggle.click()
    _settle(page)
    _assert_city_is_clear(page, "panel open")
    toggle.click()
    _settle(page)
    _assert_city_is_clear(page, "panel closed")

    page.evaluate("() => void map.panBy([60, 40], { animate: false })")
    view = "() => [map.getCenter().lat, map.getCenter().lng, map.getZoom()]"
    moved = page.evaluate(view)
    toggle.click()
    _settle(page)
    assert page.evaluate(view) == moved, "a moved map was taken back"


@both_cities
@pytest.mark.parametrize("viewport", [NARROWEST, SMALL_PHONE, PHONE], ids=_ids)
def test_the_map_shows_the_city_over_the_half_sheet_until_it_is_moved(city, viewport, longest):
    page = city(viewport, longest=longest)
    toggle, size = page.locator("#map-panel-toggle"), page.locator("#map-panel-size")
    view = "() => [map.getCenter().lat, map.getCenter().lng, map.getZoom()]"
    first = page.evaluate(view)
    toggle.tap()
    _settle(page)
    half = page.evaluate(view)
    if page.evaluate("() => halfSheetHeight()") is None:
        # No room for a third place: a strip of map too low to show a city in.
        assert viewport == NARROWEST and not longest and half == first
        return
    _assert_city_is_clear(page, "half")
    assert half != first
    size.tap()
    _settle(page)
    assert page.evaluate(view) == half, "nobody sees the map under a full sheet"
    size.tap()
    _settle(page)
    _assert_city_is_clear(page, "half again")
    toggle.tap()
    _settle(page)
    assert page.evaluate(view) == pytest.approx(first, abs=1e-6)
    _assert_city_is_clear(page, "closed")
    # Dragged straight to full, then to half by its button.
    page.evaluate("() => togglePanel(true, false)")
    _settle(page)
    size.tap()
    _settle(page)
    _assert_city_is_clear(page, "half from full")
    toggle.tap()
    _settle(page)
    # Two taps before the map has arrived end where the second asks.
    page.evaluate("() => { togglePanel(true); setTimeout(() => togglePanel(false), 60); }")
    page.wait_for_timeout(900)
    assert page.evaluate(view) == pytest.approx(first, abs=1e-6)

    page.evaluate("() => void map.panBy([60, 40], { animate: false })")
    moved = page.evaluate(view)
    for _ in range(2):
        toggle.tap()
        _settle(page)
        assert page.evaluate(view) == moved, "a moved map was taken"


# ── Streets first ─────────────────────────────────────────────────────────────

# The layer's box, the dots and squares on the map, and what the closed head's ramp says.
_LAYERS_JS = """() => ({ on: !!document.querySelector("#city-layers input")?.checked,
  dots: drawn.size, squares: document.querySelectorAll(".pano-squares canvas").length > 0,
  notice: document.getElementById("map-drawn-notice")?.textContent ?? null,
  ramp: [...document.querySelectorAll("#panel-ramp .ramp-end")].map((e) => e.textContent) })"""
_STREETS_ONLY = {
    "on": False,
    "dots": 0,
    "squares": False,
    "notice": None,
    "ramp": ["Streets: partial", "full"],
}


@both_cities
def test_the_page_opens_on_the_streets_and_builds_no_dot(city, longest):
    page = city(LAPTOP, longest=longest)
    assert page.evaluate(_LAYERS_JS) == _STREETS_ONLY
    assert page.evaluate("() => panoIndex") is None
    box = page.get_by_label("Panoramas", exact=True)
    box.check()
    shown = page.evaluate(_LAYERS_JS)
    assert shown["on"] and (shown["squares"] if longest else shown["dots"] == 3), shown
    assert all(re.fullmatch(r"20\d\d", year) for year in shown["ramp"]), shown
    box.uncheck()
    assert page.evaluate(_LAYERS_JS) == _STREETS_ONLY
    assert page.evaluate("() => Object.keys(localStorage)") == []


def test_a_year_picked_before_the_streets_are_drawn_shows_its_dots(city):
    page = city(LAPTOP, walk=False)
    page.wait_for_function("() => mapReady")
    # As at the first plan, when the layer row is not there yet.
    page.evaluate("""() => { const was = streetController; streetController = null;
      toggleYear(yearStrip()[0].year); streetController = was; }""")
    assert page.evaluate("() => drawn.size") == 1


@pytest.mark.parametrize("ask", ["year", "stepper", "date", "imagery"])
def test_a_control_that_acts_on_the_dots_turns_them_on(city, ask):
    page = city(LAPTOP, longest=True)
    if ask == "date":
        page.locator("#temporal-plot").focus()
        page.keyboard.press("End")
    else:
        control = {"year": '[data-year="2024"]', "stepper": "#year-later", "imagery": "#gsv-all"}
        page.locator(control[ask]).click()
    shown = page.evaluate(_LAYERS_JS)
    assert shown["on"] and shown["squares"], shown
    # Turned off by hand it stays off, also when the filter is cleared.
    page.get_by_label("Panoramas", exact=True).uncheck()
    if ask == "date":
        page.locator("#temporal-plot").focus()
        page.keyboard.press("Escape")
    elif ask != "imagery":
        page.locator("#year-clear").click()
    assert page.evaluate(_LAYERS_JS) == _STREETS_ONLY


def test_the_head_keys_what_is_drawn(city):
    page = city(LAPTOP)

    def ramp():
        return page.evaluate("""() => [document.getElementById("panel-ramp").hidden,
          ...[...document.querySelectorAll("#panel-ramp .ramp-end")].map((e) => e.textContent)]""")

    assert ramp() == [False, "Streets: partial", "full"]
    page.locator('.street-mode-btn[data-mode="age"]').click()
    assert ramp() == [False, "Streets: newer", "older"]
    page.locator('.street-mode-btn[data-mode="type"]').click()
    assert ramp()[0], "the street-type chart is that legend"
    page.locator('.street-mode-btn[data-mode="coverage"]').click()
    page.get_by_label("Streets", exact=True).uncheck()
    assert ramp()[0], "nothing is drawn"
    page.get_by_label("Panoramas", exact=True).check()
    assert ramp()[0] is False and ramp()[1].startswith("20"), ramp()


def test_another_snapshot_keeps_the_panoramas_as_they_are(city):
    page = city(LAPTOP)
    went = """() => { const s = document.getElementById("run-select");
      s.value = [...s.options].find((o) => !o.selected).value;
      s.dispatchEvent(new Event("change")); }"""
    page.evaluate(went)
    page.wait_for_url(lambda url: ALPHA_LATEST not in url)
    page.wait_for_function("() => typeof streetController !== 'undefined' && streetController")
    assert "panoramas" not in page.url
    assert page.evaluate(_LAYERS_JS) == _STREETS_ONLY
    page.get_by_label("Panoramas", exact=True).check()
    page.evaluate(went)
    page.wait_for_url(f"**/city.html?file={ALPHA_LATEST}&panoramas=1")
    page.wait_for_function("() => typeof streetController !== 'undefined' && streetController")
    shown = page.evaluate(_LAYERS_JS)
    assert shown["on"] and shown["dots"] == 3, shown


def test_the_dots_show_when_the_streets_cannot(city):
    """No walk, or a layer that could not be drawn: the map is never left empty."""

    def drop_walks(body):
        body["walks"] = []

    page = city(LAPTOP, edit={"streetwalks.json.gz": drop_walks}, walk=False)
    page.wait_for_function("() => temporalChartGlobal !== null")
    assert page.evaluate("() => drawn.size") == 3
    assert page.evaluate(_LAYERS_JS)["ramp"][0].startswith("20")

    def spoil(body):
        body["features"][0]["geometry"]["type"] = "Scribble"

    page = city(LAPTOP, edit={_walk_name(): spoil}, walk=False)
    page.wait_for_function("() => drawn.size === 3")


# ── Pointing at a dot ─────────────────────────────────────────────────────────

# A dot of each kind that lies over a street, or any of it, in the window: with what
# the cursor is there.
_DOT_AT_JS = """(kind) => {
  const is = { pano: (l) => l.options.panoIdx != null, flat: (l) => flatOnlyMarkers.includes(l),
    change: (l) => l.options.pane === "diffOverlay" && !!l.getLatLng }[kind];
  const streets = []; streetController.layer.eachLayer((l) => streets.push(l));
  const found = [];
  map.eachLayer((l) => { if (!is(l)) return;
    const p = map.latLngToContainerPoint(l.getLatLng());
    if (document.elementFromPoint(p.x, p.y)?.tagName !== "CANVAS") return;
    const at = map.containerPointToLayerPoint(p);
    found.push({ x: p.x, y: p.y, street: streets.some((s) => s._containsPoint(at)) }); });
  return found.find((f) => f.street) ?? found[0] ?? null; }"""


def _walk_name():
    """Alpha City's drive walk for GSV, the one its GSV page draws."""
    walks = json.loads(_read("streetwalks.json.gz"))["walks"]
    key = ("gsv", "drive")
    return next(
        w["coverage_filename"]
        for w in walks
        if w["city_id"].startswith("alpha") and (w["provider"], w["network_type"]) == key
    )


def _streets_under_the_dots(body):
    """One street through each panorama: a walk's own streets pass beside them."""
    dots = [
        (float(r["pano_lon"]), float(r["pano_lat"]))
        for r in csv.DictReader(io.StringIO(_read(ALPHA_LATEST)))
        if r["pano_lon"]
    ]
    for feature, (lon, lat) in zip(itertools.cycle(body["features"]), dots, strict=False):
        feature["geometry"]["coordinates"] = [[lon - 0.0004, lat], [lon + 0.0004, lat]]


_CURSOR_JS = "([x, y]) => getComputedStyle(document.elementFromPoint(x, y)).cursor"


@pytest.mark.parametrize(
    ("kind", "says"),
    [
        ("pano", r"\d+/\d+/20\d\d · [\d.]+ (years?|months?) old"),
        ("flat", "Flat photo, no date"),
        ("change", r"(Added|Removed|Re-dated) · .*20\d\d-.*"),
    ],
)
def test_a_dot_says_what_it_is_to_a_mouse(city, kind, says):
    if kind == "flat":
        page = city(LAPTOP, file=ALPHA_PANORAMAX_LATEST, dots=True)
    else:
        page = city(LAPTOP, dots=True, edit={_walk_name(): _streets_under_the_dots})
    if kind == "flat":
        page.locator("#flat-only-toggle").click()
        page.evaluate("() => void map.panTo(flatOnlyMarkers[0].getLatLng(), { animate: false })")
    if kind == "change":
        page.locator("#diff-overlay-btn").click()
        page.wait_for_function("() => diffOverlay.shown")
    _settle(page)
    # One that closes stays in the page for a fifth of a second, and is not seen.
    tooltip = page.locator('.leaflet-tooltip:not([style*="opacity: 0;"])')
    dot = page.evaluate(_DOT_AT_JS, kind)
    if kind == "pano":
        assert dot["street"], "precondition: the dot lies on a street, which has its own tooltip"
    page.mouse.move(dot["x"] - 60, dot["y"] - 45)
    page.wait_for_timeout(60)
    page.mouse.move(dot["x"], dot["y"])
    expect(tooltip).to_have_text(re.compile(rf"^{says}$"))
    assert page.evaluate(_CURSOR_JS, [dot["x"], dot["y"]]) == "pointer"

    expect(tooltip).to_have_count(1)

    # Off it the map can be dragged again, and a street answers for itself.
    page.mouse.move(dot["x"] + 14, dot["y"])
    page.wait_for_timeout(60)
    page.mouse.move(dot["x"] + 15, dot["y"])
    assert page.evaluate(_CURSOR_JS, [dot["x"] + 15, dot["y"]]) == "grab"
    if kind == "pano":
        expect(tooltip).to_have_text(re.compile(r" · (covered|no coverage)"))
    else:
        assert not re.search(says, " ".join(tooltip.all_text_contents()))

    page.mouse.move(dot["x"], dot["y"])
    page.wait_for_timeout(60)
    page.mouse.click(dot["x"], dot["y"])
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    expect(tooltip).to_have_count(0)


def test_a_dot_s_tooltip_goes_with_the_dot(city):
    page = city(LAPTOP, dots=True)
    dot = page.evaluate(_DOT_AT_JS, "pano")
    page.mouse.move(dot["x"] - 60, dot["y"])
    page.wait_for_timeout(60)
    page.mouse.move(dot["x"], dot["y"])
    expect(page.locator(".leaflet-tooltip")).to_have_count(1)
    page.evaluate("() => panoLayer.remove()")
    expect(page.locator(".leaflet-tooltip")).to_have_count(0)
    page.evaluate("() => void panoLayer.addTo(map)")
    page.mouse.move(dot["x"] - 60, dot["y"])
    page.wait_for_timeout(60)
    page.mouse.move(dot["x"], dot["y"])
    expect(page.locator(".leaflet-tooltip")).to_have_count(1)
    # A popup takes its place at once, before the mouse has moved again.
    assert page.evaluate("""() => { const dot = tipDot; dot.openPopup();
      const gone = !map.hasLayer(dotTip); map.closePopup(); return gone; }""")
    page.mouse.move(dot["x"] - 60, dot["y"])
    page.wait_for_timeout(400)
    dot = page.evaluate(_DOT_AT_JS, "pano")
    page.mouse.move(dot["x"], dot["y"])
    expect(page.locator(".leaflet-tooltip")).to_have_count(1)
    page.mouse.move(5, 5)  # the header
    expect(page.locator(".leaflet-tooltip")).to_have_count(0)


def test_a_city_without_streets_names_its_dots_too(city):
    def drop_walks(body):
        body["walks"] = []

    page = city(LAPTOP, edit={"streetwalks.json.gz": drop_walks}, walk=False)
    page.wait_for_function("() => temporalChartGlobal !== null")
    _settle(page)
    dot = page.evaluate(_DOTS_JS)[0]
    page.mouse.move(dot["x"] - 60, dot["y"])
    page.wait_for_timeout(60)
    page.mouse.move(dot["x"], dot["y"])
    expect(page.locator(".leaflet-tooltip")).to_have_text(re.compile(" old$"))


def test_a_finger_gets_the_popup_and_no_tooltip(city):
    page = city(PHONE, dots=True, edit={_walk_name(): _streets_under_the_dots})
    page.evaluate("""() => { window.tips = 0;
      map.on("tooltipopen", () => { window.tips += 1; }); }""")
    dot = page.evaluate(_DOT_AT_JS, "pano")
    assert dot["street"], "precondition: a street lies under it"
    page.touchscreen.tap(dot["x"], dot["y"])
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    assert page.evaluate("() => window.tips") == 0


def test_a_mouse_gets_no_reach_beyond_the_dot(city):
    """8px of it is for a finger; a mouse would open a popup beside its pointer."""
    page = city(LAPTOP, dots=True)
    dot = page.evaluate(_DOTS_JS)[0]
    page.mouse.click(dot["x"], dot["y"] + 6)
    page.wait_for_timeout(200)
    expect(page.locator(".leaflet-popup")).to_have_count(0)
    page.mouse.click(dot["x"], dot["y"] + 2)
    expect(page.locator(".leaflet-popup")).to_have_count(1)


# ── Fingers ───────────────────────────────────────────────────────────────────

# Drawn panorama dots as {id, x, y} in the window.
_DOTS_JS = """() => { const out = []; map.eachLayer((l) => { if (l.options.panoIdx == null) return;
  const p = map.latLngToContainerPoint(l.getLatLng());
  out.push({ id: l.options.panoIdx, x: p.x, y: p.y }); }); return out; }"""


def test_a_finger_opens_the_panorama_it_means(city):
    page = city(PHONE, dots=True)
    dots = page.evaluate(_DOTS_JS)
    assert len(dots) == 3
    gap = min(abs(a["y"] - b["y"]) for a, b in itertools.combinations(dots, 2))
    assert gap > 40, "precondition: the dots are alone"
    page.touchscreen.tap(dots[1]["x"] + 6, dots[1]["y"])
    popup = page.locator(".leaflet-popup-content")
    expect(popup).to_be_visible()
    expect(popup).to_contain_text(page.evaluate("(i) => panoCols.id?.[i] ?? 'a'", dots[1]["id"]))


def test_a_finger_in_a_crowd_opens_a_dot_it_covers(city):
    page = city(PHONE, longest=True, dots=True)
    page.evaluate("() => void map.setZoom(map.getZoom() + 2, { animate: false })")
    page.wait_for_function("() => mapTier === 'complete'")
    dots = page.evaluate(_DOTS_JS)
    x, y = 180, 400
    near = [d for d in dots if (d["x"] - x) ** 2 + (d["y"] - y) ** 2 <= 30**2]
    assert len(near) >= 3, "precondition: a crowd"
    page.touchscreen.tap(near[0]["x"] + 3, near[0]["y"] + 3)
    expect(page.locator(".leaflet-popup")).to_be_visible()
    at = page.evaluate("""() => { const p = map.latLngToContainerPoint(map._popup._latlng);
      return [map._popup._source.options.panoIdx, p.x, p.y]; }""")
    was = next(d for d in dots if d["id"] == at[0])
    reach = ((was["x"] - near[0]["x"] - 3) ** 2 + (was["y"] - near[0]["y"] - 3) ** 2) ** 0.5
    assert reach <= 8 + 3 + 1, reach


def test_a_tap_on_a_bare_street_names_it_and_a_dot_takes_over(city):
    """In Core City, whose grid's outline is as large as the city: a tap inside it is a
    click on the outline, at which Leaflet closes every tooltip on a touch screen."""
    page = city(PHONE, file=CORE_LATEST, dots=True)
    dots = page.evaluate(_DOTS_JS)
    street = page.evaluate(
        """(dots) => { const found = [];
          streetController.layer.eachLayer((l) => { const ll = l.getLatLngs().flat();
            const p = map.latLngToContainerPoint(L.latLngBounds(ll[0], ll[1]).getCenter());
            const near = Math.min(...dots.map((d) => Math.hypot(d.x - p.x, d.y - p.y)));
            const over = document.elementFromPoint(p.x, p.y)?.tagName;
            if (ll.length === 2 && near > 16 && over === "CANVAS") found.push([p.x, p.y]); });
          return found[0] ?? null; }""",
        dots,
    )
    assert street, "precondition: a street with no dot near it"
    tooltip = page.locator(".leaflet-tooltip")
    page.touchscreen.tap(*street)
    page.wait_for_timeout(300)
    expect(tooltip).to_contain_text(re.compile(r"\w+ · (covered|no coverage)"))
    expect(page.locator(".leaflet-popup")).to_have_count(0)
    dot = min(dots, key=lambda d: abs(d["x"] - 195) + abs(d["y"] - 420))
    page.touchscreen.tap(dot["x"], dot["y"])
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    expect(tooltip).to_have_count(0)


@pytest.mark.parametrize("viewport", [NARROWEST, PHONE, PHONE_SIDEWAYS, TABLET], ids=_ids)
@pytest.mark.parametrize("file", [ALPHA_LATEST, ALPHA_PANORAMAX_LATEST], ids=["gsv", "panoramax"])
def test_targets_are_sized_for_a_finger(city, viewport, file):
    page = city(viewport, longest=file == ALPHA_LATEST, file=file)
    if page.locator("#map-panel-toggle").get_attribute("aria-expanded") == "false":
        page.locator("#map-panel-toggle").click()
        _settle(page)
    page.evaluate("() => document.querySelectorAll('details').forEach((d) => { d.open = true; })")
    # A checkbox is as large as its label.
    found = page.evaluate("""() => {
      const all = document.querySelectorAll("#map-panel :is(button, select, summary, label:not([for])), " +
        ".leaflet-control-zoom a");
      return [...all].filter((e) => e.checkVisibility()).map((e) => {
        const r = e.getBoundingClientRect();
        return { what: e.id || e.className || e.textContent.trim(), w: r.width, h: r.height };
      });
    }""")
    assert len(found) >= 12, found
    for target in found:
        # One bar per year cannot be 44px wide: the stepper under it can, and does the same.
        if "year-column" in target["what"]:
            assert target["h"] >= 44, target
            continue
        assert target["h"] >= 44, target
        assert target["w"] >= 44, target


def test_a_finger_reaches_a_change_dot_and_closes_the_sheet(city):
    page = city(PHONE)
    page.evaluate("() => void toggleDiffOverlay()")
    page.wait_for_function("() => diffOverlay.shown")
    page.locator("#map-panel-toggle").tap()
    _settle(page)
    dot = page.evaluate(_DOT_AT_JS, "change")
    page.touchscreen.tap(dot["x"] + 9, dot["y"])  # the dot's radius is 4
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    expect(page.locator("#map-panel-toggle")).to_have_attribute("aria-expanded", "false")


def test_a_finger_reaches_a_street_without_imagery(city):
    def one_gap(body):
        for feature in body["features"]:
            feature["properties"].update(covered=False, coverage_fraction=0)

    page = city(PHONE, edit={_walk_name(): one_gap})
    at = page.evaluate("""() => { const streets = [];
      streetController.layer.eachLayer((l) => streets.push(l));
      const hit = (p, room) => streets.some((l) => { const r = l._renderer.options;
        const was = r.tolerance; r.tolerance = room;
        const over = l._containsPoint(map.containerPointToLayerPoint(p)); r.tolerance = was;
        return over; });
      for (let x = 20; x < 370; x += 2) for (let y = 130; y < 700; y += 2) {
        if (!hit([x, y], 3) && hit([x, y], 7)) return [x, y];
      }
      return null; }""")
    assert at, "precondition: a point beside a street"
    page.touchscreen.tap(*at)
    expect(page.locator(".leaflet-tooltip")).to_have_text(re.compile("no coverage"))


# ── Popups ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("viewport", [SMALL_PHONE, PHONE_SIDEWAYS, LAPTOP, TINY_SIDEWAYS], ids=_ids)
@pytest.mark.parametrize("kind", ["pano", "flat", "change"])
def test_a_popup_opens_in_the_clear(city, viewport, kind):
    file = ALPHA_PANORAMAX_LATEST if kind == "flat" else ALPHA_LATEST
    page = city(viewport, file=file, dots=kind == "pano")
    if kind == "flat":
        page.evaluate("() => document.getElementById('flat-only-toggle').click()")
    if kind == "change":
        page.evaluate("() => document.getElementById('diff-overlay-btn').click()")
        page.wait_for_function("""() => { let n = 0; map.eachLayer((l) => {
          n += l.options.pane === "diffOverlay" && !!l.getLatLng; }); return n > 0; }""")
    _settle(page)
    page.evaluate(
        """(kind) => { let it = null;
          const is = { pano: (l) => l.options.panoIdx != null, flat: (l) => flatOnlyMarkers.includes(l),
            change: (l) => l.options.pane === "diffOverlay" && !!l.getLatLng }[kind];
          map.eachLayer((l) => { if (is(l)) it ??= l; });
          it.openPopup(); }""",
        kind,
    )
    popup = page.locator(".leaflet-popup-content-wrapper")
    expect(popup).to_be_visible()
    page.wait_for_timeout(600)
    box = popup.bounding_box()
    box = [box["x"], box["y"], box["x"] + box["width"], box["y"] + box["height"]]
    assert box[0] >= 0 and box[1] >= 0 and box[2] <= viewport[0] and box[3] <= viewport[1], box
    shown = page.evaluate(_CHROME_JS)
    alone = viewport == TINY_SIDEWAYS and kind != "change"  # that one is small
    assert ("panel" in shown, "zoom" in shown) == (not alone, not alone), shown
    for name, part in shown.items():
        assert not _overlap(box, part), (box, name, part)
    links = popup.locator("a")
    assert links.count() >= 1 or kind == "change"
    for i in range(links.count()):
        link = links.nth(i).bounding_box()
        assert link["x"] >= 0 and link["y"] + link["height"] <= viewport[1], link
    page.evaluate("() => void map.closePopup()")
    _settle(page)
    assert {"panel", "zoom"} <= set(page.evaluate(_CHROME_JS))


# ── The year strip ────────────────────────────────────────────────────────────


def test_the_strip_has_a_bar_for_each_year_in_that_year_s_color(city):
    page = city(LAPTOP, longest=True)
    got = page.evaluate("""() => [...document.querySelectorAll(".year-columns > *")].map((e) => {
      const bar = e.querySelector(".year-bar") ?? e;
      return { year: Number(e.dataset.year ?? e.dataset.emptyYear), button: e.tagName === "BUTTON",
        x: e.getBoundingClientRect().left, label: e.ariaLabel, color: getComputedStyle(bar).backgroundColor,
        want: getColor(new Date().getFullYear() - Number(e.dataset.year), "gsv") };
    })""")
    assert [g["year"] for g in got] == list(range(2007, 2027))
    assert [g["year"] for g in got if not g["button"]] == [2010, 2016], "years with no imagery"
    assert [g["x"] for g in got] == sorted(g["x"] for g in got)
    for g in got:
        if g["button"]:
            numbers = [re.findall(r"\d+", g[k])[:3] for k in ("color", "want")]
            assert numbers[0] == numbers[1], g
            assert re.search(rf"{g['year']}, 72 panoramas$", g["label"]), g


def test_a_bar_reads_its_count_without_filtering_and_a_click_filters(city):
    page = city(LAPTOP, longest=True, dots=True)
    readout = page.locator("#year-readout")
    drawn = """() => [document.querySelector(".year-item[aria-pressed=true]")?.dataset.year,
      document.getElementById("map-drawn-notice").textContent]"""
    before = page.evaluate(drawn)
    bar = page.locator('.year-item[data-year="2024"]')
    bar.hover()
    expect(readout).to_have_text("2024 · 72 panoramas")
    assert page.evaluate(drawn) == before
    page.mouse.move(700, 300)
    expect(readout).to_have_text("All years")
    bar.focus()
    expect(readout).to_have_text("2024 · 72 panoramas")
    assert page.evaluate(drawn) == before

    bar.click()
    expect(bar).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#map-drawn-notice")).to_contain_text("72 of 2024")
    page.locator("#year-later").click()
    expect(page.locator('.year-item[data-year="2025"]')).to_have_attribute("aria-pressed", "true")
    page.locator("#year-clear").click()
    expect(page.locator(".year-item[aria-pressed=true]")).to_have_count(0)
    # From all years the stepper starts at an end, and it skips a year with nothing.
    page.locator("#year-earlier").click()
    expect(page.locator('.year-item[data-year="2026"]')).to_have_attribute("aria-pressed", "true")
    page.locator('.year-item[data-year="2017"]').click()
    page.locator("#year-earlier").click()
    expect(page.locator('.year-item[data-year="2015"]')).to_have_attribute("aria-pressed", "true")


def test_every_year_s_count_is_in_details(city):
    page = city(LAPTOP, longest=True)
    page.locator("#city-details summary").first.click()
    page.locator("#year-counts summary").click()
    rows = page.locator("#year-counts tbody tr")
    expect(rows).to_have_count(len(YEARS))
    expect(rows.first).to_have_text(re.compile(r"2026\s*72"))


# ── Definitions, Escape and focus ─────────────────────────────────────────────


@pytest.mark.parametrize("viewport", [PHONE, LAPTOP], ids=_ids)
def test_definitions_open_by_keyboard_and_outlive_a_rebuild(city, viewport):
    page = city(viewport, longest=True)
    if viewport == PHONE:
        page.locator("#map-panel-toggle").click()
        _settle(page)
    buttons = page.locator("#map-panel .info-button")
    ids = buttons.evaluate_all("(all) => all.map((b) => b.getAttribute('aria-controls'))")
    assert len(ids) == 3 and len(set(ids)) == 3, ids
    for text in ids:
        button = page.locator(f'.info-button[aria-controls="{text}"]')
        assert button.get_attribute("aria-label")
        button.focus()
        page.keyboard.press("Enter")
        expect(page.locator(f"#{text}")).to_be_visible()
        expect(button).to_have_attribute("aria-expanded", "true")
        page.evaluate("() => toggleYear(2024)")
        expect(page.locator(f"#{text}")).to_be_visible()
        expect(button).to_have_attribute("aria-expanded", "true")
        button.focus()
        page.keyboard.press("Escape")
        expect(page.locator(f"#{text}")).to_be_hidden()
        expect(button).to_be_focused()
        expect(page.locator("#map-panel-toggle")).to_have_attribute("aria-expanded", "true")


def test_escape_clears_the_date_before_it_closes_the_panel(city):
    page = city(PHONE)
    toggle = page.locator("#map-panel-toggle")
    toggle.click()
    _settle(page)
    page.locator("#temporal-plot").focus()
    page.keyboard.press("Home")
    assert page.evaluate("() => selectedDate !== null")
    page.keyboard.press("Escape")
    assert page.evaluate("() => selectedDate === null")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("Escape")
    expect(toggle).to_have_attribute("aria-expanded", "false")


# Each control that rebuilds the panel, in a form that still means it afterwards.
_FOCUSED = [
    '.year-item[data-year="2024"]',
    "#year-earlier",
    "#year-later",
    "#gsv-all",
    "#render-all-btn",
    "#diff-overlay-btn",
    '.street-mode-btn[data-mode="age"]',
    "#street-gaps-toggle",
]


@pytest.mark.parametrize("selector", _FOCUSED)
def test_focus_stays_on_a_control_that_rebuilds_the_panel(city, selector):
    page = city(LAPTOP, longest=True, dots=True)
    page.evaluate("(s) => { window.was = document.querySelector(s); was.focus(); }", selector)
    page.keyboard.press("Space")
    page.wait_for_function("() => !was.isConnected")
    _settle(page)
    expect(page.locator(selector)).to_be_focused()


def test_focus_stays_on_the_flat_only_switch(city):
    page = city(LAPTOP, file=ALPHA_PANORAMAX_LATEST)
    switch = page.locator("#flat-only-toggle")
    switch.focus()
    page.keyboard.press("Space")
    expect(switch).to_be_checked()
    expect(switch).to_be_focused()


def test_a_redraw_keeps_the_place_the_lists_and_the_focus_on_a_definition(city):
    page = city(SHORT_LAPTOP, longest=True)
    scroller = page.locator("#map-panel .panel-scroll")
    page.locator("#city-details > summary").click()
    lists = ["#year-counts", "details.capture-history-table[id]:not(#year-counts)"]
    for each in lists:
        page.locator(f"{each} > summary").click()
    # At the very end, where a panel that was shorter for a moment would lose its place.
    at = scroller.evaluate("(e) => { e.scrollTop = 1e6; return e.scrollTop; }")
    assert at > 150
    page.evaluate("""() => document.querySelector('[aria-controls="streets-help"]')
      .focus({ preventScroll: true })""")
    page.evaluate("() => setStreetMode('age')")
    assert scroller.evaluate("(e) => e.scrollTop") == at
    _settle(page)
    for each in lists:
        expect(page.locator(each)).to_have_attribute("open", "")
    assert scroller.evaluate("(e) => e.scrollTop") == at
    expect(page.locator('[aria-controls="streets-help"]')).to_be_focused()


def test_a_change_of_year_is_said(city):
    page = city(LAPTOP, longest=True)
    said = page.locator("#year-status")
    page.locator('[data-year="2024"]').click()
    expect(said).to_have_text("2024 · 72 panoramas")
    page.locator("#year-clear").click()
    expect(said).to_have_text("All years")


@pytest.mark.parametrize("viewport", [SHORT_LAPTOP, DESKTOP, PHONE], ids=_ids)
def test_the_drawn_notice_is_two_lines_at_most(city, viewport):
    page = city(viewport, longest=True, dots=True)
    if viewport == PHONE:
        page.locator("#map-panel-toggle").tap()
        _settle(page)
    # As wide as the largest city's count.
    page.evaluate("""() => { const e = document.getElementById("map-drawn-notice");
      e.textContent = e.textContent.replace(/^[\\d,]+/, "266,219"); }""")
    expect(page.locator("#map-drawn-notice")).to_have_text(re.compile("^266,219 as squares"))
    lines = page.evaluate("""() => { const e = document.getElementById("map-drawn-notice");
      return e.offsetHeight / parseFloat(getComputedStyle(e).lineHeight); }""")
    assert lines <= 2.05, lines


def test_focus_goes_to_the_strip_when_clear_removes_itself(city):
    page = city(LAPTOP, longest=True)
    page.locator('.year-item[data-year="2024"]').click()
    page.locator("#year-clear").focus()
    page.keyboard.press("Enter")
    assert page.evaluate("() => document.activeElement.closest('#city-panos') !== null")


# ── What a city does not have, it does not show ───────────────────────────────


def _shown_sections(page):
    return page.evaluate("""() => [...document.querySelectorAll(".panel-scroll > *")]
      .filter((e) => e.checkVisibility()).map((e) => e.id)""")


@pytest.mark.parametrize(
    ("file", "imagery_switch", "flat_only"),
    [
        (ALPHA_LATEST, True, False),
        (ALPHA_MAPILLARY_LATEST, False, False),
        (ALPHA_KARTAVIEW_LATEST, False, True),
        (ALPHA_PANORAMAX_LATEST, False, True),
    ],
    ids=["gsv", "mapillary", "kartaview", "panoramax"],
)
def test_each_provider_shows_what_it_has(city, file, imagery_switch, flat_only):
    page = city(LAPTOP, file=file)
    sections = ["city-key", "city-layers", "city-panos", "city-streets"]
    sections += ["city-runs", "city-history"] if file == ALPHA_LATEST else []
    assert _shown_sections(page) == [*sections, "city-details"]
    expect(page.locator(".gsv-mode-toggle")).to_have_count(int(imagery_switch))
    expect(page.locator("#flat-only-toggle")).to_have_count(int(flat_only))
    expect(page.locator("#city-key td")).to_have_count(3)


def test_a_city_without_a_walk_has_no_street_controls(city):
    def drop_walks(body):
        body["walks"] = []

    page = city(LAPTOP, edit={"streetwalks.json.gz": drop_walks}, walk=False)
    page.wait_for_function("() => temporalChartGlobal !== null")
    _settle(page)
    shown = _shown_sections(page)
    assert "city-streets" not in shown and "city-layers" not in shown, shown
    expect(page.locator("#city-key td")).to_have_count(2)
    expect(page.locator("#street-chart-container")).to_be_hidden()
    _assert_city_is_clear(page, "no walk")


@pytest.mark.parametrize("viewport", [PHONE, LAPTOP], ids=_ids)
def test_a_city_without_imagery_says_so(city, viewport):
    page = city(viewport, file=ZERO_CITY, walk=False)
    page.wait_for_function("() => document.querySelector('#city-panos')?.textContent.trim()")
    if viewport == PHONE:
        page.locator("#map-panel-toggle").click()
        _settle(page)
    assert _shown_sections(page) == ["city-key", "city-panos", "city-details"]
    expect(page.locator("#city-key")).to_contain_text(re.compile(r"—\s*Median age"))
    expect(page.locator("#city-key")).to_contain_text(re.compile(r"0\s*Panoramas"))
    expect(page.locator("#city-panos")).to_contain_text("No dated panoramas")
    expect(page.locator(".year-columns")).to_have_count(0)
    _assert_laid_out(page, "no imagery")
