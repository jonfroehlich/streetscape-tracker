"""The overview page at every window size, with production's shape of data (issue #526).

``test_smoke.py`` checks that features work at one size. This file checks that the
page is *laid out*: nothing covers anything else, every control is on screen, a
finger can use it, and the map fills the window and opens where the cities are,
from a 320px phone to a desktop.

The committed fixture has four cities, and a four-city page fits anywhere: its
legend has a handful of buckets and no crowd to tap into. So each test serves
about 1,300 cities made from the fixture's four-provider one, as skewed as
production's: most in three age buckets, single cities in old ones, empty buckets
between. ``landing`` fails the test if that shape is ever lost.
"""

import copy
import gzip
import itertools
import json
import math
import os
import re
import time

import pytest

pytest.importorskip("pytest_playwright")
from playwright.sync_api import expect  # noqa: E402

from tests.e2e.test_smoke import (  # noqa: E402, F401
    FIXTURE_DIR,
    _is_ignorable_console,
    base_url,
)

pytestmark = pytest.mark.e2e

# (width, height, a finger rather than a mouse)
NARROWEST = (320, 568, True)
SMALL_PHONE = (360, 740, True)
PHONE = (390, 844, True)
PHONE_SIDEWAYS = (844, 390, True)
TABLET = (768, 1024, True)
TABLET_SIDEWAYS = (1024, 768, False)
LAPTOP = (1280, 800, False)
DESKTOP = (1440, 900, False)
LARGE = (1920, 1080, False)
VERY_LARGE = (2560, 1440, False)
VIEWPORTS = [
    NARROWEST,
    SMALL_PHONE,
    PHONE,
    PHONE_SIDEWAYS,
    TABLET,
    TABLET_SIDEWAYS,
    LAPTOP,
    DESKTOP,
    LARGE,
]


def _ids(viewport):
    return f"{viewport[0]}x{viewport[1]}"


every_viewport = pytest.mark.parametrize("viewport", VIEWPORTS, ids=_ids)

# ── Data with production's shape ──────────────────────────────────────────────

# Cities per whole year of median age, GSV, production 2026-12-31 (rounded).
AGE_COUNTS = {0: 370, 1: 390, 2: 390, 3: 35, 4: 32, 5: 10, 6: 1, 7: 4, 8: 1, 9: 1}
AGE_COUNTS |= {11: 4, 12: 4, 13: 5, 14: 7, 15: 5, 17: 1, 18: 3, 19: 1}  # none at 10 or 16
NO_AGE = 30
# 60 characters with the state and country: as long as a real label gets.
LONG_NAME = "Llanfairpwllgwyngyll-upon-the-Water and Neighbouring Par"
LONELY = {"name": "Lonely Island", "lat": -25.0, "lon": 80.0}


def _places():
    """Yield (lat, lon): the world's corners, the world, then a crowded country."""
    yield from [(70.4, -156.0), (-40.5, 175.5), (60.0, -170.0)]
    # Nothing a finger could mean instead of the lonely city: at a phone's first
    # view a degree is about one pixel.
    world = itertools.product(range(-34, 62, 8), range(-75, 145, 11))
    yield from ((lat, lon) for lat, lon in world if abs(lat + 25) > 45 or abs(lon - 80) > 65)
    for i in itertools.count():
        yield (30 + (i * 0.618034 % 1) * 18, -121 + (i * 0.754878 % 1) * 45)


def _vary_for_plots(city, walk, i):
    """Give city ``i`` values of its own on every plot, over and under the minimums.

    Returns its walks, one per provider: the fixture's has a single short class.
    """
    for block in city["providers"].values():
        latest = block["latest"]
        for stats in ("all_panos_age_stats", "google_panos_age_stats"):
            if stats in latest:
                oldest = latest[stats]["median_pano_age_years"]
                if oldest is not None:
                    oldest += (i * 0.381966 % 1) * (19.5 - oldest)
                latest[stats]["age_percentiles_years"] = {"p90": oldest}
        # 1 to 14 years, and one with too few panoramas to count.
        counts = {str(2024 - y): 100 for y in range(1 + i % 14)} | {"2007": 1 if i % 14 else 0}
        for histogram in latest["histogram_of_capture_dates_by_year"].values():
            histogram["counts"] = counts

    def road(km, share, years):
        return {
            "length_km": km,
            "length_km_covered": km * share,
            "median_covered_age_years": years if share else None,
        }

    walks = []
    for p, provider in enumerate(city["providers"]):
        part = (i * 0.618034 + p * 0.29) % 1 if i else 0.5
        side = part * (0.3 + (i * 0.754878 % 1) * 0.7)
        main_km = 0.9 if i % 13 == 12 else 8  # here and there too little to say anything
        classes = {
            "primary": road(main_km, part, 1 + i % 7 if i else 12),
            "tertiary": road(main_km / 20, 1, 15),
            "residential": road(20, side, 2 + i % 11 + p if i else 18),
            "unclassified": road(30, 1 - part, 9),
        }
        km = sum(c["length_km"] for c in classes.values())
        covered = sum(c["length_km_covered"] for c in classes.values())
        its = {"city_id": city["city_id"], "provider": provider, "coverage_by_highway": classes}
        walks.append({**walk, **its, "coverage_pct_by_length": round(100 * covered / km, 1)})
    return walks


def _production_payloads():
    """Build (cities.json, streetwalks.json) from the fixture's four-provider city."""
    with gzip.open(os.path.join(FIXTURE_DIR, "cities.json.gz")) as f:
        cities = json.load(f)
    with gzip.open(os.path.join(FIXTURE_DIR, "streetwalks.json.gz")) as f:
        walks = json.load(f)
    alpha = next(c for c in cities["cities"] if c["city_id"].startswith("alpha"))
    alpha_walk = next(w for w in walks["walks"] if w["city_id"] == alpha["city_id"])
    for block in alpha["providers"].values():
        block["latest"].pop("has_silhouette", None)  # no per-run files to fetch here

    ages = [year for year, n in AGE_COUNTS.items() for _ in range(n)] + [None] * NO_AGE
    made, made_walks = [], []
    places = _places()
    for i, age in enumerate([8, *ages]):
        city = copy.deepcopy(alpha)
        city["city_id"] = f"made-{i}"
        if i == 0:
            name, lat, lon = LONELY["name"], LONELY["lat"], LONELY["lon"]
        else:
            name = LONG_NAME if i % 50 == 0 else f"Made {i}"
            lat, lon = next(places)
        half = 0.05 + (i % 7) * 0.02
        city["city"]["name"] = name
        city["city"]["center"] = {"latitude": lat, "longitude": lon}
        city["city"]["bounds"] = {
            "min_lat": lat - half,
            "max_lat": lat + half,
            "min_lon": lon - half,
            "max_lon": lon + half,
        }
        for block in city["providers"].values():
            latest = block["latest"]
            latest["coverage_rate_percent"] = (i * 37) % 100
            for key in latest["panorama_counts"]:
                latest["panorama_counts"][key] = round(10 ** (1 + (i * 0.618034 % 1) * 5))
            # Spread along the plot, where the lonely city is alone too.
            latest["search_area_km2"] = round(10 ** ((i * 0.618034 % 1) * 4 - 1), 3) if i else 1e5
            for stats in ("all_panos_age_stats", "google_panos_age_stats"):
                if stats in latest:
                    latest[stats]["median_pano_age_years"] = None if age is None else age + 0.5
        made.append(city)
        # One in ten is not walked yet, which the street metric fades.
        its_walks = _vary_for_plots(city, alpha_walk, i)
        if i == 0 or i % 10:
            made_walks.extend(its_walks)
    cities["cities"] = made
    walks["walks"] = made_walks
    return {"cities.json.gz": cities, "streetwalks.json.gz": walks}


@pytest.fixture(scope="session")
def made():
    """The payloads as objects; a test that changes them works on a copy."""
    return _production_payloads()


def _gzipped(bodies):
    return {name: gzip.compress(json.dumps(body).encode(), 1) for name, body in bodies.items()}


@pytest.fixture(scope="session")
def payloads(made):
    return _gzipped(made)


@pytest.fixture
def landing(browser, base_url, payloads):  # noqa: F811
    """Return ``open(viewport, query="", **context)``: the loaded overview page.

    ``fixture=True`` serves the committed four-city fixture instead, ``served``
    other payloads in the form of ``made``. ``setup``
    is called with the browser context before the page opens, and ``drawn=False``
    returns without waiting for the cities. Teardown fails the test on any
    console or page error.
    """
    contexts, errors = [], []

    def open_page(
        viewport, query="", *, fixture=False, served=None, setup=None, drawn=True, **options
    ):
        width, height, touch = viewport
        context = browser.new_context(
            viewport={"width": width, "height": height},
            has_touch=touch,
            is_mobile=touch,
            **options,
        )
        contexts.append(context)
        files = _gzipped(served) if served else payloads

        def serve(route):
            name = route.request.url.split("/data/")[-1].split("?")[0]
            path = os.path.join(FIXTURE_DIR, name)
            body = None if fixture else files.get(name)
            if body is None and os.path.isfile(path):
                with open(path, "rb") as f:
                    body = f.read()
            route.fulfill(
                status=404 if body is None else 200,
                body=body or b"",
                headers={"Access-Control-Allow-Origin": "*"},
            )

        context.route("**/streetscape-tracker/data/**", serve)
        if setup:
            setup(context)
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
        page.goto(f"{base_url}/index.html{query}")
        if not drawn:
            return page
        page.wait_for_function("() => mapRectangles.length > 0")
        page.evaluate("() => document.fonts.ready.then(() => true)")
        if not fixture and not served:
            # The guards: what the small fixture cannot show.
            n, buckets, empty = page.evaluate("""() => {
              const c = [...document.querySelectorAll("#legend button.legend-column")];
              return [mapRectangles.length, c.length,
                      c.filter((b) => b.ariaLabel.includes("no cities")).length];
            }""")
            assert n >= 1000
            if "metric=" not in query:
                assert buckets >= 20 and empty >= 1
            distinct = page.evaluate("""() => Object.values(PLOTS).map((plot) => new Set(
              plotPoints(mapRectangles.map((r) => r.city), plot, METRICS[currentMetric], {
                provider: currentProvider,
                walkOf: (provider, id) => walksByKey.get(`${provider}|${id}`) ?? null,
              }).map(({ x, y }) => `${x} ${y}`)).size)""")
            assert len(distinct) == len(_PLOTS) and min(distinct) >= 50, distinct
        return page

    yield open_page
    for context in contexts:
        context.close()
    assert errors == []


# ── What floats over the map ──────────────────────────────────────────────────

# Every floating part, by name, as [left, top, right, bottom].
_CHROME_JS = """() => {
  const parts = {
    header: ".site-header", search: "#city-search-input", panel: "#map-panel",
    zoom: ".leaflet-control-zoom", attribution: ".leaflet-control-attribution",
  };
  // Inside the panel the plots are part of it.
  if (!document.querySelector("#map-panel .chart-container")) parts.charts = ".chart-container";
  return Object.fromEntries(Object.entries(parts).map(([name, selector]) => {
    const r = document.querySelector(selector).getBoundingClientRect();
    return [name, [r.left, r.top, r.right, r.bottom]];
  }));
}"""


def _settle(page):
    """Let the panel's 160ms transition and the map's own animations end."""
    page.wait_for_timeout(350)


def _overlap(a, b):
    return min(a[2], b[2]) - max(a[0], b[0]) > 0.5 and min(a[3], b[3]) - max(a[1], b[1]) > 0.5


def _assert_laid_out(page, what):
    chrome = page.evaluate(_CHROME_JS)
    width, height = page.evaluate("() => [innerWidth, innerHeight]")
    for name, box in chrome.items():
        assert box[2] > box[0] and box[3] > box[1], (what, name, "has no size")
        assert box[0] >= -0.5 and box[1] >= -0.5, (what, name, box)
        assert box[2] <= width + 0.5 and box[3] <= height + 0.5, (what, name, box)
    for (a, box_a), (b, box_b) in itertools.combinations(chrome.items(), 2):
        assert not _overlap(box_a, box_b), (what, a, box_a, b, box_b)
    return chrome


@every_viewport
def test_nothing_floating_covers_anything_else(landing, viewport):
    page = landing(viewport)
    toggle = page.locator("#map-panel-toggle")
    for _ in range(2):
        _settle(page)
        _assert_laid_out(page, f"expanded={toggle.get_attribute('aria-expanded')}")
        toggle.click()
    assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")


# ── The opening view ──────────────────────────────────────────────────────────

# Gap in px between the window's top and bottom edges and the map's: positive is
# a band with no tiles. 85.0511 is where Web Mercator's tiles end.
_BANDS_JS = """() => [
  map.latLngToContainerPoint([85.0511287, 0]).y,
  map.getSize().y - map.latLngToContainerPoint([-85.0511287, 0]).y,
]"""


def _assert_no_band(page, what):
    top, bottom = page.evaluate(_BANDS_JS)
    assert top <= 0.5 and bottom <= 0.5, (what, top, bottom)


@pytest.mark.parametrize("viewport", [*VIEWPORTS, VERY_LARGE], ids=_ids)
def test_the_map_fills_the_window_top_to_bottom(landing, viewport):
    page = landing(viewport)
    _assert_no_band(page, "on load")

    for _ in range(4):
        page.evaluate("() => document.querySelector('.leaflet-control-zoom-out').click()")
        _settle(page)
        _assert_no_band(page, "zooming out")
    expect(page.locator(".leaflet-control-zoom-out")).to_have_class(re.compile("leaflet-disabled"))

    width, height = viewport[:2]
    x, middle = width * 0.75, height / 2
    for zoomed_in in (False, True):
        if zoomed_in:
            page.evaluate("() => map.setView([70, -40], map.getMinZoom() + 1, {animate: false})")
        for way in (1, -1):
            page.mouse.move(x, middle)
            page.mouse.down()
            for step in range(1, 9):
                page.mouse.move(x, middle + way * step * height / 20, steps=2)
                _assert_no_band(page, ("dragging", zoomed_in, way, step))
            page.mouse.up()
            _settle(page)
            _assert_no_band(page, ("let go", zoomed_in, way))


@every_viewport
def test_the_map_opens_where_the_cities_are(landing, viewport):
    """All of them where the world fits the width, else the most that any place shows.

    ``best`` moves the same view around the world and counts at each stop.
    """
    page = landing(viewport)
    chrome = list(page.evaluate(_CHROME_JS).values())
    shown, best, total = page.evaluate(
        """(chrome) => {
      const size = map.getSize();
      const zoom = map.getZoom();
      const at = mapRectangles.map((r) => map.project(r.getBounds().getCenter(), zoom));
      const count = (origin) => at.filter((p) => {
        const x = p.x - origin.x, y = p.y - origin.y;
        return x >= 0 && y >= 0 && x <= size.x && y <= size.y &&
          !chrome.some(([l, t, r, b]) => x >= l && x <= r && y >= t && y <= b);
      }).length;
      const origin = map.project(map.getCenter(), zoom).subtract(size.divideBy(2));
      let best = 0;
      for (let x = -size.x; x < 256 * 2 ** zoom; x += 4) {
        best = Math.max(best, count({ x, y: origin.y }));
      }
      return [count(origin), best, at.length];
    }""",
        chrome,
    )
    assert shown >= 0.97 * best, (shown, best)
    if viewport in (PHONE_SIDEWAYS, DESKTOP, LARGE):
        assert shown == total
    elif viewport is LAPTOP:
        assert shown >= 0.99 * total, "the open plot may cover a handful"
    else:
        assert shown >= 0.55 * total, (shown, total)


_VIEW_JS = "() => [map.getZoom(), map.getCenter().lat, map.getCenter().lng]"


@pytest.mark.parametrize("viewport", [PHONE, LAPTOP], ids=_ids)
def test_reset_goes_back_to_the_opening_view(landing, viewport):
    page = landing(viewport, reduced_motion="reduce")
    opened = page.evaluate(_VIEW_JS)
    page.evaluate("() => map.setView([51, 0], 9, { animate: false })")
    page.locator("#city-search-reset").click()
    assert page.evaluate(_VIEW_JS) == pytest.approx(opened, abs=0.01)


def test_a_resized_window_gets_the_view_a_fresh_one_would(landing):
    """Until the visitor moves the map: then it keeps their place."""
    small, tall = {"width": 1110, "height": 620}, {"width": 1110, "height": 1000}
    page = landing(LARGE)
    page.set_viewport_size(small)
    _settle(page)
    fresh = landing((1110, 620, False))
    assert page.evaluate(_VIEW_JS) == pytest.approx(fresh.evaluate(_VIEW_JS), abs=0.5)
    assert page.evaluate("() => map.getMinZoom()") == fresh.evaluate("() => map.getMinZoom()")

    page.evaluate("() => map.setView([51, 0], 6, { animate: false })")
    page.set_viewport_size(tall)
    _settle(page)
    zoom, lat, lon = page.evaluate(_VIEW_JS)
    assert zoom == 6 and lat == pytest.approx(51, abs=0.1) and lon == pytest.approx(0, abs=0.1)
    # Zoomed right out, a taller window still has to be filled.
    page.evaluate("() => map.setView([0, 100], map.getMinZoom(), { animate: false })")
    page.set_viewport_size({"width": 1110, "height": 1300})
    _settle(page)
    _assert_no_band(page, "taller")


_ZOOM_OUT = ".leaflet-control-zoom-out"


# Heights at which the smallest zoom is not near the half step below it, which the
# nine standard sizes all happen to be.
@pytest.mark.parametrize(
    "viewport",
    [
        (412, 915, True),
        (430, 932, True),
        (390, 664, True),
        (360, 640, True),
        (600, 3000, True),
        (1280, 890, False),
        (1280, 1018, False),
    ],
    ids=_ids,
)
def test_the_opening_view_is_the_computed_one_at_any_height(landing, viewport):
    page = landing(viewport)
    zoom, asked, untouched, least, off = page.evaluate("""() => [
      map.getZoom(), openingView.zoom, isAtOpeningView(), map.getMinZoom(),
      map.project(map.getCenter()).distanceTo(map.project(openingView.center)),
    ]""")
    assert zoom == asked and untouched and off <= 1.5, (zoom, asked, off)
    button = page.locator(_ZOOM_OUT)
    expect(button).to_have_attribute("aria-disabled", "true" if zoom == least else "false")

    # Turned round, it is what a fresh visitor gets.
    width, height, touch = viewport
    page.set_viewport_size({"width": height, "height": width})
    _settle(page)
    fresh = landing((height, width, touch))
    assert page.evaluate(_VIEW_JS) == pytest.approx(fresh.evaluate(_VIEW_JS), abs=0.5)


@pytest.mark.parametrize("viewport", [(568, 232, True), (700, 260, True)], ids=_ids)
def test_a_window_of_controls_alone_still_opens_on_the_world(landing, viewport):
    """No room is left between them for any city: a bounds fit would zoom in for ever."""
    page = landing(viewport)
    assert page.evaluate("() => map.getZoom() === map.getMinZoom()")
    assert page.evaluate("() => Math.abs(map.getCenter().lat)") < 86
    page.locator("#city-search-input").fill("lonely")
    page.locator("#city-search-results li").first.click()
    expect(page.locator(".leaflet-popup h3")).to_contain_text(LONELY["name"])
    assert page.evaluate("() => map.getZoom()") < 12


def test_every_window_height_has_its_own_smallest_zoom(landing):
    """One page, resized: a visitor who leaves the map alone stays at its opening view."""
    page = landing((1280, 500, False))
    heights = range(560, 1460, 45)
    fractions = set()
    for height in heights:
        page.set_viewport_size({"width": 700, "height": height})
        page.wait_for_function("(h) => map.getSize().y > h - 80", arg=height)
        page.wait_for_timeout(60)
        zoom, least, untouched = page.evaluate(
            "() => [map.getZoom(), map.getMinZoom(), isAtOpeningView()]"
        )
        assert untouched, height
        assert zoom == least, (height, "the world is wider than 700px at any of these")
        fractions.add(int(zoom % 0.5 * 8))
        _assert_no_band(page, height)
    assert fractions == {0, 1, 2, 3}, "heights from all over the half step"


def test_a_window_dragged_smaller_keeps_up_all_the_way(landing):
    page = landing(LAPTOP)
    for step in range(1, 41):
        page.set_viewport_size({"width": 1280 - 7 * step, "height": 800 - 3 * step})
        page.wait_for_timeout(30)
    _settle(page)
    fresh = landing((1000, 680, False))
    assert page.evaluate(_VIEW_JS) == pytest.approx(fresh.evaluate(_VIEW_JS), abs=0.5)


def test_a_sideways_drag_counts_as_moving_the_map(landing):
    page = landing(PHONE)
    _touch(page, ((300, 300), (220, 300)))
    _settle(page)
    lon = page.evaluate("() => map.getCenter().lng")
    page.set_viewport_size({"width": 844, "height": 390})
    _settle(page)
    assert page.evaluate("() => map.getCenter().lng") == pytest.approx(lon, abs=1)
    # At zoom 1.73 in a window whose smallest is 0.62, there is further out to go.
    expect(page.locator(_ZOOM_OUT)).to_have_attribute("aria-disabled", "false")


def test_a_pinch_never_shows_past_the_map(landing):
    """Out near the top edge, while the fingers are down; and at the smallest zoom."""
    page = landing(PHONE)
    page.evaluate("""() => {
      map.setView([75, -40], map.getMinZoom() + 2, { animate: false });
      window.worst = [0, 1e9];
      map.on("zoom move zoomanim", () => {
        const top = map.latLngToContainerPoint([85.0511287, 0]).y;
        const bottom = map.getSize().y - map.latLngToContainerPoint([-85.0511287, 0]).y;
        window.worst = [Math.max(worst[0], top, bottom), Math.min(worst[1], map.getZoom())];
      });
    }""")
    for _ in range(2):  # the second starts at the smallest zoom already
        _touch(page, ((195, 200), (195, 290)), ((195, 500), (195, 310)))
        _settle(page)
    band, lowest = page.evaluate("() => window.worst")
    assert band <= 1
    least = page.evaluate("() => map.getMinZoom()")
    assert lowest == least, "no bounce past the limit"
    assert page.evaluate("() => map.getZoom()") == least


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_the_map_moves_smoothly_unless_asked_not_to(landing, motion):
    page = landing(PHONE, reduced_motion=motion)
    smooth = motion == "no-preference"
    moved = page.evaluate("""() => {
      const moves = [];
      const { flyTo, panBy } = map;
      map.flyTo = (c, z, o) => { moves.push(["reset", o.animate]); return flyTo.call(map, c, z, o); };
      map.panBy = (d, o) => { if (o) moves.push(["popup", o.animate]); return panBy.call(map, d, o); };
      document.getElementById("city-search-reset").click();
      map.stop();
      const edge = mapRectangles.find((r) => !map.getBounds().pad(-0.05).contains(r.getCenter()));
      openCityPopup(edge);
      return moves;
    }""")
    assert ["reset", smooth] in moved and ["popup", smooth] in moved
    assert all(animate == smooth for _, animate in moved)


# ── The phone's sheet ─────────────────────────────────────────────────────────


def _open_sheet(page, full=True):
    """Open the phone's sheet: half way, or all the way where that is another place."""
    page.locator("#map-panel-toggle").click()
    size = page.locator("#map-panel-size")
    if full and size.is_visible():
        size.click()
    _settle(page)


_SHEET_JS = """() => {
  const panel = document.getElementById("map-panel");
  const top = panel.getBoundingClientRect().top;
  return [panel.classList.contains("collapsed") ? "closed"
            : panel.classList.contains("half") ? "half" : "full", top];
}"""


# What a browser's own bars leave of a phone's screen.
PHONES_WITH_BARS = [
    (360, 640, True),
    (375, 629, True),
    (375, 667, True),
    (390, 664, True),
    (393, 659, True),
]
# Here no sheet has room for every choice.
LOW_SHEETS = [NARROWEST, (667, 375, True), (568, 320, True), (700, 400, True)]
# Share of each choice, and of the sentence, that the sheet shows.
_CHOICES_JS = """() => {
  const sheet = document.querySelector(".panel-scroll").getBoundingClientRect();
  return [...document.querySelectorAll("#provider-toggle label, #metric-toggle label, #metric-help")]
    .map((e) => {
      const b = e.getBoundingClientRect();
      const shown = Math.min(b.bottom, sheet.bottom, innerHeight) - Math.max(b.top, sheet.top);
      return [e.textContent, Math.max(0, shown) / b.height];
    });
}"""


@pytest.mark.parametrize("viewport", [PHONE, SMALL_PHONE, *PHONES_WITH_BARS], ids=_ids)
def test_the_half_sheet_shows_every_choice_and_still_a_map(landing, viewport):
    page = landing(viewport)
    page.locator("#map-panel-toggle").tap()
    _settle(page)
    chrome = _assert_laid_out(page, "half open")
    assert page.evaluate(_SHEET_JS)[0] == "half"
    choices = page.evaluate(_CHOICES_JS)
    assert len(choices) == 10 and all(share > 0.99 for _, share in choices), choices
    assert chrome["panel"][1] - chrome["zoom"][3] >= 76, "a strip of map under the controls"


@pytest.mark.parametrize("viewport", LOW_SHEETS, ids=_ids)
def test_a_sheet_too_low_for_every_choice_cuts_none_in_half(landing, viewport):
    page = landing(viewport)
    page.locator("#map-panel-toggle").tap()
    _settle(page)
    choices = page.evaluate(_CHOICES_JS)
    assert all(share > 0.99 or share == 0 for _, share in choices), choices
    assert choices[0][1] and not choices[-1][1]
    # The rest is a scroll away.
    for place in ("#metric-toggle label:last-child", "#metric-help"):
        page.locator(place).evaluate("(e) => e.scrollIntoView({ block: 'end' })")
    assert page.evaluate(_CHOICES_JS)[-1][1] > 0.99


@pytest.mark.parametrize("viewport", [PHONE, SMALL_PHONE], ids=_ids)
def test_the_sheet_opens_half_way_with_the_map_answering_above(landing, viewport):
    page = landing(viewport)
    page.locator("#map-panel-toggle").tap()
    _settle(page)
    place, top = page.evaluate(_SHEET_JS)
    assert place == "half" and top >= viewport[1] / 2 - 1
    # Every choice is on screen, and nothing else is under the map's share.
    for label in page.locator("#provider-toggle label, #metric-toggle label, #metric-help").all():
        box = label.bounding_box()
        assert box["y"] > top and box["y"] + box["height"] <= viewport[1], label.inner_text()
    in_view = """() => mapRectangles.filter((r) => {
      const b = r.getElement().getBoundingClientRect();
      return b.left > 0 && b.right < innerWidth && b.bottom > 150 &&
        b.top < document.getElementById("map-panel").getBoundingClientRect().top;
    }).map((r) => r.cityColor)"""
    before = page.evaluate(in_view)
    assert len(before) > 300
    page.locator("#metric-toggle label", has_text="Coverage").first.tap()
    after = page.evaluate(in_view)
    assert len(after) == len(before) and set(after).isdisjoint(before)
    assert page.evaluate(_SHEET_JS)[0] == "half"
    expect(page.locator("#map-panel-toggle .panel-title")).to_have_text(
        "Google Street View · Coverage"
    )


def test_the_sheet_s_buttons_say_what_they_do_and_work_from_the_keyboard(landing):
    page = landing(PHONE)
    toggle = page.locator("#map-panel-toggle")
    size = page.get_by_role("button", name="Full height")
    expect(size).to_have_count(0)
    toggle.focus()
    page.keyboard.press("Enter")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(size).to_have_attribute("aria-pressed", "false")
    page.keyboard.press("Tab")
    expect(size).to_be_focused()
    page.keyboard.press("Space")
    _settle(page)
    expect(size).to_have_attribute("aria-pressed", "true")
    place, top = page.evaluate(_SHEET_JS)
    assert place == "full" and top < PHONE[1] * 0.35
    page.keyboard.press("Space")
    assert page.evaluate(_SHEET_JS)[0] == "half"
    page.keyboard.press("Escape")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(toggle).to_be_focused()
    # It opens half way again, whatever it was before.
    page.keyboard.press("Enter")
    assert page.evaluate(_SHEET_JS)[0] == "half"


def test_the_sheet_follows_a_finger_on_its_head(landing):
    page = landing(PHONE)
    head = page.locator(".panel-head")

    def drag(to, steps=10, hold=True):
        box = head.bounding_box()
        y = box["y"] + 20
        _touch(page, ((120, y), (120, to)), steps=steps, hold=hold)
        during = page.evaluate(_SHEET_JS)[1]
        _settle(page)
        return during, page.evaluate(_SHEET_JS)[0]

    full_top = 844 * 0.28
    during, place = drag(560)
    assert place == "half"
    assert during == pytest.approx(540, abs=60), "it is where the finger left it, then settles"
    assert drag(300)[1] == "full"
    assert page.evaluate(_SHEET_JS)[1] == pytest.approx(full_top, abs=8)
    assert drag(20)[1] == "full", "no further than full"
    assert drag(500)[1] == "half"
    assert drag(800)[1] == "closed"
    # A short flick is enough, and the tap at its end opens nothing by itself.
    top = head.bounding_box()["y"]
    assert drag(top - 50, steps=3, hold=False)[1] == "half"
    top = head.bounding_box()["y"]
    assert drag(top + 70, steps=3, hold=False)[1] == "closed"
    # Less than a drag is a tap.
    page.touchscreen.tap(120, head.bounding_box()["y"] + 20)
    assert page.evaluate(_SHEET_JS)[0] == "half"


def test_a_fast_mouse_can_drag_the_sheet_too(landing):
    page = landing((390, 844, False))
    page.locator("#map-panel-toggle").click()
    _settle(page)
    page.mouse.move(*_middle(page, "#metric-label"))  # not the head
    page.mouse.down()
    page.mouse.move(120, 250, steps=8)
    page.wait_for_timeout(120)
    page.mouse.up()
    _settle(page)
    assert page.evaluate(_SHEET_JS)[0] == "half"
    y = page.locator(".panel-head").bounding_box()["y"] + 20
    page.mouse.move(120, y)
    page.mouse.down()
    page.mouse.move(120, 250, steps=8)
    page.wait_for_timeout(120)
    page.mouse.up()
    _settle(page)
    assert page.evaluate(_SHEET_JS)[0] == "full"


def test_selected_text_does_not_stop_a_drag_of_the_sheet(landing):
    """A slow press on selected text starts a drag of the text, which ends ours."""
    page = landing((390, 844, False))
    page.locator("#map-panel-toggle").click()
    _settle(page)
    page.evaluate("() => getSelection().selectAllChildren(document.body)")
    y = page.locator(".panel-head").bounding_box()["y"] + 20
    page.mouse.move(120, y)
    page.mouse.down()
    page.wait_for_timeout(400)
    page.mouse.move(120, 250, steps=8)
    page.wait_for_timeout(120)
    page.mouse.up()
    _settle(page)
    assert page.evaluate(_SHEET_JS)[0] == "full"


def test_only_one_finger_or_the_main_button_drags_the_sheet(landing):
    page = landing((390, 844, False))
    _open_sheet(page, full=False)
    y = page.locator(".panel-head").bounding_box()["y"] + 20
    page.mouse.move(120, y)
    page.mouse.down(button="right")
    page.mouse.move(120, 250, steps=8)
    page.mouse.up(button="right")
    _settle(page)
    assert page.evaluate(_SHEET_JS)[0] == "half"

    page = landing(PHONE)
    _open_sheet(page, full=False)
    y = page.locator(".panel-head").bounding_box()["y"] + 20
    _touch(page, ((60, 300), (60, 300)), ((120, y), (120, 250)))
    _settle(page)
    assert page.evaluate(_SHEET_JS)[0] == "half", "the first finger is on the map"


def test_the_phone_s_sheet_is_opaque(landing):
    """Much text scrolls there; everything else that floats lets the map through."""
    look = """(s) => { const c = getComputedStyle(document.querySelector(s));
      return [c.backgroundColor, c.backdropFilter]; }"""
    ground, effect = landing(PHONE).evaluate(look, "#map-panel")
    assert ground.startswith("rgb(") and effect == "none"
    ground, effect = landing(DESKTOP).evaluate(look, "#map-panel")
    assert ground.startswith("rgba(") and "blur" in effect


def test_the_search_counts_the_cities_of_the_provider_shown(landing):
    page = landing(DESKTOP, fixture=True)
    counts = {}
    for provider in ("gsv", "panoramax", "gsv"):
        page.locator(f'input[name="provider"][value="{provider}"]').check()
        n = counts[provider] = page.evaluate("() => mapRectangles.length")
        expect(page.locator("#city-search-input")).to_have_attribute(
            "placeholder", re.compile(rf"^Search {n} cit")
        )
    assert counts["gsv"] != counts["panoramax"]


def test_only_the_head_moves_the_sheet(landing):
    """What it holds scrolls and has a slider and a plot, each with its own gesture."""
    page = landing(PHONE)
    page.locator("#map-panel-toggle").tap()
    _settle(page)
    x, y = _middle(page, "#metric-label")
    page.locator("#map-panel .panel-scroll").evaluate("(e) => { e.scrollTop = 0; }")
    _touch(page, ((x, y), (x, y - 120)))
    _settle(page)
    assert page.evaluate("() => document.querySelector('.panel-scroll').scrollTop") > 60
    assert page.evaluate(_SHEET_JS)[0] == "half"
    _touch(page, ((x, y - 100), (x, y + 60)))
    _settle(page)
    assert page.evaluate(_SHEET_JS)[0] == "half"


@pytest.mark.parametrize("viewport", [(667, 375, True), (568, 320, True)], ids=_ids)
def test_a_small_phone_on_its_side_has_two_places(landing, viewport):
    page = landing(viewport)
    page.locator("#map-panel-toggle").tap()
    _settle(page)
    expect(page.locator("#map-panel-size")).to_be_hidden()
    chrome = _assert_laid_out(page, "open")
    assert chrome["panel"][1] < viewport[1] * 0.6
    page.locator("#map-panel-toggle").tap()
    _settle(page)
    assert page.evaluate(_SHEET_JS)[0] == "closed"


def test_the_sheet_keeps_its_place_when_its_contents_grow(landing):
    page = landing(PHONE)
    _open_sheet(page, full=False)
    before = page.evaluate(_SHEET_JS)[1]
    page.locator("#info-toggle").tap()
    _settle(page)
    place, top = page.evaluate(_SHEET_JS)
    assert place == "half" and top < before
    page.locator("#info-toggle").tap()
    _settle(page)
    assert page.evaluate(_SHEET_JS)[1] == before
    # Nor does it leave less of the map than a strip in a window that gets lower.
    page.set_viewport_size({"width": PHONE[0], "height": 560})
    _settle(page)
    place, top = page.evaluate(_SHEET_JS)
    assert place == "half" and top >= 268


def test_the_sheet_jumps_for_those_who_asked_for_less_motion(landing):
    page = landing(PHONE, reduced_motion="reduce")
    top = page.evaluate("""() => {
      setPanelOpen(true);
      return document.getElementById("map-panel").getBoundingClientRect().top;
    }""")
    _settle(page)
    assert page.evaluate(_SHEET_JS)[1] == top


def test_a_tap_leaves_no_hover_behind(landing):
    page = landing(PHONE)
    page.locator("#map-panel-toggle").tap()
    page.locator("#map-panel-toggle").tap()
    assert (
        page.locator("#map-panel-toggle").evaluate("(e) => getComputedStyle(e).backgroundColor")
        == "rgba(0, 0, 0, 0)"
    )


@pytest.mark.parametrize("viewport", [TABLET, TABLET_SIDEWAYS], ids=_ids)
def test_a_tablet_starts_on_the_map(landing, viewport):
    page = landing(viewport)
    toggle = page.locator("#map-panel-toggle")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    _settle(page)
    # The view uses the width beside the closed panel too.
    left = page.evaluate("""() => Math.min(...mapRectangles.map((r) =>
      map.latLngToContainerPoint(boundsNear(r.city.bounds).getCenter()).x).filter((x) => x > 0))""")
    assert left < 200
    toggle.click()
    expect(page.locator("#legend")).to_be_visible()
    page.keyboard.press("Escape")
    expect(toggle).to_have_attribute("aria-expanded", "false")


_OPEN_CITIES_JS = """() => {
  const covers = ["#map-panel", ".site-header", "#city-search-input", ".leaflet-control-zoom"]
    .map((s) => document.querySelector(s).getBoundingClientRect());
  const inTheOpen = ({ x, y }) => x > 0 && y > 0 && x < innerWidth && y < innerHeight &&
    !covers.some((c) => x >= c.left && x <= c.right && y >= c.top && y <= c.bottom);
  return mapRectangles.filter((r) => {
    const { lat, lng } = boundsNear(r.city.bounds).getCenter();
    return [-360, 0, 360].some((copy) => inTheOpen(map.latLngToContainerPoint([lat, lng + copy])));
  }).length;
}"""


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
@pytest.mark.parametrize("viewport", [TABLET, TABLET_SIDEWAYS], ids=_ids)
def test_an_untouched_map_makes_room_for_a_tablet_s_panel(landing, viewport, motion):
    page = landing(viewport, reduced_motion=motion)
    toggle = page.locator("#map-panel-toggle")
    _settle(page)
    closed = page.evaluate("() => [map.getCenter(), map.getZoom()]")
    toggle.evaluate("(e) => e.click()")
    at_once = page.evaluate("() => isAtOpeningView()")
    assert at_once == (motion == "reduce"), "a journey, unless asked for less motion"
    page.wait_for_timeout(900)
    assert page.evaluate("() => isAtOpeningView()")
    assert page.evaluate(_OPEN_CITIES_JS) > 700, "the crowded country is beside the panel"
    _assert_no_band(page, "with the panel open")
    # Closed again, it is where it started; also if that is before it got there.
    toggle.evaluate("(e) => e.click()")
    page.wait_for_timeout(900)
    toggle.evaluate("(e) => e.click()")
    page.wait_for_timeout(100)
    toggle.focus()
    page.keyboard.press("Escape")
    page.wait_for_timeout(900)
    assert page.evaluate("() => isPanelClosed()")
    now = page.evaluate("() => [map.getCenter(), map.getZoom()]")
    assert now[1] == closed[1]
    assert now[0]["lng"] == pytest.approx(closed[0]["lng"], abs=0.5)


@pytest.mark.parametrize("moved_by", ["drag", "zoom", "search"])
def test_a_map_the_visitor_moved_stays_for_the_panel(landing, moved_by):
    page = landing(TABLET_SIDEWAYS)
    page.locator("#map-panel-toggle").click()  # the map's own move, which is over
    page.wait_for_timeout(900)
    if moved_by == "drag":
        page.mouse.move(600, 500)
        page.mouse.down()
        page.mouse.move(700, 500, steps=5)
        page.mouse.up()
    elif moved_by == "zoom":
        page.get_by_role("button", name="Zoom in").click()
    else:
        page.locator("#city-search-input").fill("lonely")
        page.locator("#city-search-results li").first.click()
        # While it is still on its way.
        page.wait_for_timeout(150)
        before = None
    if moved_by != "search":
        page.wait_for_timeout(1000)
        before = page.evaluate("() => [map.getCenter(), map.getZoom()]")
    page.locator("#map-panel-toggle").click()
    page.wait_for_timeout(1500)
    after = page.evaluate("() => [map.getCenter(), map.getZoom()]")
    if before is None:
        expect(page.locator(".leaflet-popup-content h3")).to_contain_text(LONELY["name"])
        assert after[1] > 5 and not page.evaluate("() => isAtOpeningView()")
    else:
        assert after == before


@pytest.mark.parametrize(
    "move", ["showOpeningView(true)", "togglePanel(true)", "selectCity(mapRectangles[40].city)"]
)
def test_a_city_picked_while_the_map_is_moving_still_opens_in_the_open(landing, move):
    """The popup waits for the journey to the city, not for the end of the one it cut short."""
    page = landing((768, 1024, True))
    page.evaluate(f"() => {{ {move}; }}")
    page.wait_for_timeout(300)
    opened_at = page.evaluate(
        """(name) => new Promise((done) => {
      map.once("popupopen", () => done(map.getZoom()));
      selectCity(mapRectangles.find((r) => r.city.city === name).city);
    })""",
        LONELY["name"].split(",")[0],
    )
    assert opened_at > 7
    _settle(page)
    _assert_popup_in_the_open(page, move)


# Press a city that is alone and in the open at this very moment, mid-move.
_PRESS_A_LONE_CITY_JS = """([wait, touch]) => new Promise((done) => setTimeout(() => {
  // Where the dots are on the screen; during a zoom step the map says otherwise.
  const at = mapRectangles.map((r) => {
    const box = r.getElement().getBoundingClientRect();
    return L.point(box.left + box.width / 2, box.top + box.height / 2);
  });
  const i = at.findIndex((p, k) =>
    document.elementFromPoint(p.x, p.y) === mapRectangles[k].getElement() &&
    (map._animatingZoom || at.filter((q) => q.distanceTo(p) < 24).length === 1));
  if (i < 0) return done(null);
  const where = { clientX: at[i].x, clientY: at[i].y, bubbles: true,
    cancelable: true, view: window };
  const hit = document.elementFromPoint(where.clientX, where.clientY);
  hit.dispatchEvent(new PointerEvent("pointerdown",
    { ...where, pointerType: touch ? "touch" : "mouse", isPrimary: true }));
  for (const type of ["mousedown", "mouseup", "click"]) hit.dispatchEvent(new MouseEvent(type, where));
  done(mapRectangles[i].city.city);
}, wait))"""


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
@pytest.mark.parametrize("wait", [50, 150, 400])
@pytest.mark.parametrize(
    "viewport, move",
    [
        (TABLET, "togglePanel(true)"),
        (PHONE, "map.setView([48, 10], 5, { animate: false }); showOpeningView(MOVES)"),
        (LAPTOP, "map.setView([48, 10], 5, { animate: false }); showOpeningView(MOVES)"),
        # What a tap on a crowd does.
        (PHONE, "map.fitBounds([[36, -100], [44, -88]], { animate: MOVES })"),
        (LAPTOP, "selectCity(mapRectangles[40].city)"),
    ],
    ids=["panel", "reset-phone", "reset-laptop", "crowd", "search"],
)
def test_a_city_pressed_while_the_map_is_moving_opens_in_the_open(
    landing, viewport, move, wait, motion
):
    page = landing(viewport, reduced_motion=motion)
    page.evaluate("() => { window.opened = 0; map.on('popupopen', () => { opened += 1; }); }")
    page.evaluate(f"() => {{ {move.replace('MOVES', str(motion != 'reduce').lower())}; }}")
    pressed = page.evaluate(_PRESS_A_LONE_CITY_JS, [wait, viewport[2]])
    assert pressed, "precondition: a city to press"
    page.wait_for_timeout(1600)  # longer than any journey
    _assert_popup_in_the_open(page, (move, wait))
    assert page.evaluate("() => popupCity.city") == pressed, "the one pressed, not the one sought"
    if motion != "reduce":  # there the one sought was open already
        assert page.evaluate("() => opened") == 1, "and no other on the way"
    assert page.evaluate("() => map.getZoom() >= map.getMinZoom()")


def test_a_crowd_pressed_while_a_city_is_sought_is_zoomed_into(landing):
    """And the city that was sought does not open over it."""
    page = landing(PHONE)
    before = page.evaluate("""() => {
      selectCity(mapRectangles.find((r) => r.city.city === "Made 2").city);
      press = { touch: true, popupWasOpen: false };
      const near = mapRectangles.find((r) => r.city.city === "Made 310");
      const at = boundsNear(near.city.bounds, map.getCenter().lng).getCenter();
      onMapClick({ latlng: at, containerPoint: map.latLngToContainerPoint(at) }, null);
      return map.getMinZoom();
    }""")
    page.wait_for_timeout(1800)
    assert page.evaluate("() => map.getZoom()") > before
    expect(page.locator(".leaflet-popup")).to_have_count(0)


def test_a_panel_leaves_the_map_under_an_open_popup_alone(landing):
    page = landing(TABLET_SIDEWAYS)
    page.evaluate("""() => {
      const rect = mapRectangles.find((r) => r.city.city === "Made 310");
      map.panBy = () => map; // as for a popup that needed no room
      openCityPopup(rect);
    }""")
    assert page.evaluate("() => isAtOpeningView()")
    before = page.evaluate("() => map.getCenter()")
    page.locator("#map-panel-toggle").click()
    page.wait_for_timeout(900)
    assert page.evaluate("() => map.getCenter()") == before


def test_what_scrolls_under_the_head_is_not_mislabelled(landing):
    for viewport in (PHONE, TABLET, PHONE_SIDEWAYS):
        page = landing(viewport)
        _open_sheet(page)
        _middle(page, "#cityScatter")
        head = page.locator("#map-panel-toggle")
        assert head.inner_text().startswith("Google Street View · Median age"), viewport
        assert "Imagery" not in head.inner_text()


# ── The legend ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("viewport", [PHONE_SIDEWAYS, TABLET_SIDEWAYS], ids=_ids)
def test_the_whole_legend_fits_the_panel_at_once(landing, viewport):
    page = landing(viewport)
    if page.locator("#map-panel.collapsed").count():
        page.locator("#map-panel-toggle").click()
        _settle(page)
    # scrollIntoView also moves a box a person cannot scroll.
    scroller = page.locator("#map-panel .panel-scroll")
    assert scroller.evaluate("(e) => getComputedStyle(e).overflowY") == "auto"
    top, bottom, view_top, view_bottom = page.evaluate("""() => {
      const strip = document.getElementById("legend");
      strip.scrollIntoView({ block: "end" });
      const s = strip.getBoundingClientRect();
      const v = strip.closest(".panel-scroll").getBoundingClientRect();
      return [s.top, s.bottom, Math.max(v.top, 0), Math.min(v.bottom, innerHeight)];
    }""")
    assert view_top - 0.5 <= top and bottom <= view_bottom + 0.5


def test_every_bar_has_its_bucket_s_colour_and_stands_on_the_whole_ramp(landing):
    """An empty bucket keeps its colour but has no bar; one city must still show."""
    page = landing(LAPTOP)
    columns = page.evaluate("""() => [...document.querySelectorAll(".legend-column")].map((c) => {
      const [bar, ramp] = [".legend-bar", ".legend-ramp"].map((s) => c.querySelector(s));
      const color = (e) => getComputedStyle(e).backgroundColor;
      const own = METRICS.age.bucketColor(Number(c.dataset.bucket), "gsv");
      return [c.ariaLabel, bar.offsetHeight, ramp.offsetHeight,
              color(bar) === own && color(ramp) === own];
    })""")
    assert len(columns) == 21  # 0 to 20 years
    for name, bar, ramp, own in columns:
        assert own and ramp == 3, name
        assert (bar == 0) == name.endswith("no cities"), (name, bar)
    assert any(name.endswith(": 1 city") for name, *_ in columns)
    # A fuller bucket is never lower, and a few cities look fewer than dozens.
    counts = {int(re.search(r"(\d+) cit", name)[1]): bar for name, bar, *_ in columns if bar}
    heights = [counts[n] for n in sorted(counts)]
    assert heights == sorted(heights) and len(set(heights)) >= 4, counts
    gaps = page.evaluate("""() => {
      const r = [...document.querySelectorAll(".legend-ramp")].map((e) => e.getBoundingClientRect());
      return Math.max(...r.slice(1).map((b, i) => b.left - r[i].right));
    }""")
    assert gaps < 0.1


_LEGEND_JS = """() => {
  const x = (e) => { const b = e.getBoundingClientRect(); return b.left + b.width / 2; };
  const columns = [...document.querySelectorAll(".legend-column")];
  return {
    buckets: columns.map((c) => Number(c.dataset.bucket)),
    at: Object.fromEntries(columns.map((c) => [c.dataset.bucket, x(c)])),
    ticks: [...document.querySelectorAll(".legend-axis span")].map((e) => e.textContent),
    tickAt: [...document.querySelectorAll(".legend-axis span")].map(x),
    ends: [...document.querySelectorAll("#panel-ramp .ramp-end")].map((e) => e.textContent),
    strip: document.querySelector(".ramp-strip").style.background,
  };
}"""
# Where a thumb is drawn: no script can ask for its box.
_THUMB_JS = """(name) => {
  const input = document.getElementById(`legend-slider-${name}`);
  const box = input.getBoundingClientRect();
  const thumb = parseFloat(getComputedStyle(input).getPropertyValue("--thumb"));
  let share = (input.value - input.min) / (input.max - input.min);
  if (getComputedStyle(input).direction === "rtl") share = 1 - share;
  return box.left + thumb / 2 + share * (box.width - thumb);
}"""
_RIGHT_IS_LOW = ("age", "freshness")


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=_ids)
@pytest.mark.parametrize("metric", ["age", "coverage", "coverage_any", "streets", "freshness"])
def test_the_best_value_is_at_the_right_of_every_legend(landing, metric, viewport):
    page = landing(viewport, query=f"?metric={metric}")
    flipped = metric in _RIGHT_IS_LOW
    if viewport is PHONE:
        _open_sheet(page)
    legend = page.evaluate(_LEGEND_JS)
    assert legend["buckets"] == sorted(legend["buckets"], reverse=flipped)
    last = len(legend["buckets"]) - 1
    ends = {"age": ["20 yr", "0"], "freshness": [">18 mo", "<3 mo"]}.get(metric, ["0%", "100%"])
    assert [legend["ticks"][0], legend["ticks"][-1]] == ends == legend["ends"]
    under = {"age": {"5": 5, "10": 10, "15": 15}, "freshness": {"12–18": 3, "3–6": 1}}
    for text, bucket in under.get(metric, {"50%": 4.5}).items():
        at = legend["at"]
        want = (at[str(math.floor(bucket))] + at[str(math.ceil(bucket))]) / 2
        assert legend["tickAt"][legend["ticks"].index(text)] == pytest.approx(want, abs=1)
    best = page.evaluate(
        "([m, b]) => METRICS[m].bucketColor(b, 'gsv')", [metric, 0 if flipped else last]
    )
    rgb = ", ".join(str(int(best[i : i + 2], 16)) for i in (1, 3, 5)) if best[0] == "#" else best
    assert legend["strip"].rstrip(") ").endswith(rgb.rstrip(")")), "the closed panel's ramp too"

    # Each thumb is under the bucket it filters to, and goes where the arrow points.
    for name, bucket, arrow in (
        ("lo", 0, "ArrowLeft" if flipped else "ArrowRight"),
        ("hi", last, "ArrowRight" if flipped else "ArrowLeft"),
    ):
        thumb = page.locator(f"#legend-slider-{name}")
        before = page.evaluate(_THUMB_JS, name)
        assert before == pytest.approx(legend["at"][str(bucket)], abs=1.5)
        thumb.focus()
        page.keyboard.press(arrow)
        bucket += 1 if name == "lo" else -1
        after = page.evaluate(_THUMB_JS, name)
        assert (after < before) == (arrow == "ArrowLeft")
        assert after == pytest.approx(legend["at"][str(bucket)], abs=1.5)
        want = page.evaluate("([m, b]) => METRICS[m].bucketLabel(b)", [metric, bucket])
        expect(thumb).to_have_attribute("aria-valuetext", want)
        word = "Minimum" if name == "lo" else "Maximum"
        expect(thumb).to_have_attribute("aria-label", re.compile(f"^{word}"))
    assert f"filter=1-{last - 1}" in page.url, "values, whatever side they are on"
    fill = page.locator("#legend-slider-fill").bounding_box()
    sides = sorted(legend["at"][str(b)] for b in (1, last - 1))
    assert [fill["x"], fill["x"] + fill["width"]] == pytest.approx(sides, abs=1.5)
    label = page.evaluate("([m, n]) => METRICS[m].rangeLabel(1, n)", [metric, last - 1])
    expect(page.locator("#legend-filter-label")).to_have_text(label)
    dimmed = page.locator(".legend-column.dimmed")
    assert dimmed.evaluate_all("(e) => e.map((c) => Number(c.dataset.bucket)).sort()") == sorted(
        [0, last], key=str
    )

    # By hand: a thumb, then the window between them.
    def drag(x, to):
        box = page.locator(".legend-slider").bounding_box()
        y = box["y"] + box["height"] / 2
        if viewport is PHONE:
            _touch(page, ((x, y), (to, y)))
            return
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(to, y, steps=6)
        page.mouse.up()

    at = legend["at"]
    low = max(1, last - 3)
    drag(at[str(last - 1)], at[str(low)])
    page.wait_for_function("(n) => filterRange?.max === n", arg=low)
    assert page.evaluate("() => filterRange.min") == 1
    if low > 1:
        middle = (at["1"] + at[str(low)]) / 2
        drag(middle, middle + 2 * (at["1"] - at["0"]))
        page.wait_for_function("(n) => filterRange.min === 3 && filterRange.max === n", arg=low + 2)
    page.locator(f'.legend-column[data-bucket="{last}"]').evaluate("(e) => e.click()")
    assert page.evaluate("() => [filterRange.min, filterRange.max]") == [last, last]
    # Both thumbs on the last bucket: the one that can still move is on top.
    top = page.evaluate("""() => ["lo", "hi"].map((n) =>
      Number(document.getElementById(`legend-slider-${n}`).style.zIndex || 0))""")
    assert top[0] > top[1]
    page.locator('.legend-column[data-bucket="0"]').evaluate("(e) => e.click()")
    drag(at["0"], at["1"])
    page.wait_for_function("() => filterRange.min === 0 && filterRange.max === 1")
    # Off the middle now, so the band is seen to be between the thumbs on either side.
    fill = page.locator("#legend-slider-fill").bounding_box()
    sides = sorted(at[b] for b in ("0", "1"))
    assert [fill["x"], fill["x"] + fill["width"]] == pytest.approx(sides, abs=1.5)
    # Tab goes from the left thumb to the right one.
    left, right = ("hi", "lo") if flipped else ("lo", "hi")
    page.locator(f"#legend-slider-{left}").focus()
    page.keyboard.press("Tab")
    expect(page.locator(f"#legend-slider-{right}")).to_be_focused()


@pytest.mark.parametrize("provider", ["gsv", "mapillary", "kartaview", "panoramax"])
def test_the_oldest_end_of_the_age_legend_is_the_provider_s_own(landing, provider):
    page = landing(DESKTOP, query=f"?provider={provider}")
    legend = page.evaluate(_LEGEND_JS)
    oldest = page.evaluate(
        "() => Math.ceil(Math.max(...mapRectangles.map((r) => METRICS.age.valueOf(r.city) ?? 0)))"
    )
    assert legend["buckets"] == list(range(oldest, -1, -1))
    assert legend["ticks"][0] == f"{oldest} yr" and legend["ticks"][-1] == "0"


_SENTENCES = {
    "age": "Age of the city's typical 360° image.",
    "coverage": "Share of the searched area with 360° imagery.",
    "coverage_any": "Like Coverage, but flat photos count too.",
    "streets": "Share of street length with 360° imagery.",
    "freshness": "How recently we last checked the city.",
}


@pytest.mark.parametrize("viewport", [NARROWEST, PHONE, TABLET, DESKTOP], ids=_ids)
def test_the_chosen_metric_is_explained_in_one_sentence(landing, viewport):
    page = landing(viewport)
    if viewport is not DESKTOP:
        page.locator("#map-panel-toggle").click()
        _settle(page)
    line = page.locator("#metric-help")
    boxes = """() => ["#metric-toggle", "#metric-help", "#legend"].map((s) => {
      const b = document.querySelector(s).getBoundingClientRect(); return [b.top, b.bottom];
    })"""
    places = set()
    for metric, sentence in _SENTENCES.items():
        page.locator(f'input[name="metric"][value="{metric}"]').check()
        expect(line).to_have_text(sentence)
        expect(line).to_be_visible()
        buttons, text, legend = page.evaluate(boxes)
        assert buttons[1] <= text[0] and text[1] <= legend[0], "between the two"
        places.add(legend[0] - buttons[0])
    assert len(places) == 1, "the legend stays where it is"
    assert page.locator("#metric-toggle").get_attribute("aria-describedby") == "metric-help"
    assert line.get_attribute("aria-live") is None, "the group says it already"
    assert page.get_by_text(_SENTENCES["freshness"]).count() == 1


def test_the_legend_reads_out_a_bucket_or_the_filter_and_otherwise_nothing(landing):
    page = landing(LAPTOP)
    readout = page.locator(".legend-readout")
    height = "() => document.querySelector('#map-panel').offsetHeight"
    before = page.evaluate(height)
    expect(readout).to_have_text("")
    page.locator('.legend-column[data-bucket="3"]').hover()
    expect(readout).to_have_text("3 years: 35 cities")
    page.mouse.move(700, 400)
    expect(readout).to_have_text("")
    page.locator('.legend-column[data-bucket="4"]').focus()
    expect(readout).to_have_text("4 years: 32 cities")
    page.locator('.legend-column[data-bucket="3"]').click()
    page.mouse.move(700, 400)
    page.locator("#city-search-input").focus()
    expect(readout).to_have_text(re.compile(r"3 years\s+35 cities"))
    assert page.evaluate(height) == before
    expect(page.locator(".panel-summary")).to_be_hidden()
    page.locator("#map-panel-toggle").click()
    expect(page.locator(".panel-count")).to_contain_text("35 of 1,")


# ── The panel ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("viewport", [NARROWEST, PHONE, PHONE_SIDEWAYS], ids=_ids)
def test_a_phone_starts_on_the_map_with_the_legend_in_the_panel_head(landing, viewport):
    page = landing(viewport)
    toggle = page.locator("#map-panel-toggle")
    body = page.locator("#provider-toggle")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(body).to_be_hidden()
    assert page.evaluate(
        "() => !!document.elementFromPoint(innerWidth / 2, innerHeight / 2).closest('#map')"
    )
    expect(toggle.locator(".panel-title")).to_have_text("Google Street View · Median age")
    expect(toggle.locator(".panel-count")).to_have_text("")  # until a filter is set
    expect(toggle.locator(".ramp-end").nth(0)).to_have_text("20 yr")
    expect(toggle.locator(".ramp-end").nth(1)).to_have_text("0")
    for part in (".panel-title", ".ramp-strip"):
        assert toggle.locator(part).evaluate("""(el) => {
          const r = el.getBoundingClientRect();
          const head = el.closest("button").getBoundingClientRect();
          return r.width > 0 && r.right <= head.right && el.scrollWidth <= Math.ceil(r.width);
        }"""), part

    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(body).to_be_visible()
    page.locator('input[name="provider"]:checked').focus()
    page.keyboard.press("Escape")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(toggle).to_be_focused()
    expect(body).to_be_hidden()


@pytest.mark.parametrize("viewport", [NARROWEST, PHONE], ids=_ids)
def test_the_attribution_rides_on_the_sheet(landing, viewport):
    """Every provider's terms, and the basemap's, want it visible."""
    page = landing(viewport)
    for _ in range(2):
        _settle(page)
        assert page.evaluate("""() => {
          const el = document.querySelector(".leaflet-control-attribution");
          const r = el.getBoundingClientRect();
          return [r.top + 4, r.bottom - 4].every((y) =>
            el.contains(document.elementFromPoint(r.right - 12, y)));
        }""")
        page.locator("#map-panel-toggle").click()


@pytest.mark.parametrize("viewport", [*VIEWPORTS, (1280, 520, False)], ids=_ids)
def test_the_credit_is_in_a_free_corner_or_ends_the_panel(landing, viewport):
    """In the map's corner, or in the panel where a small window has no free corner."""
    page = landing(viewport)
    if page.locator("#map-panel.collapsed").count():
        page.locator("#map-panel-toggle").click()
        _settle(page)
    credit = page.locator("#credit")
    for link in credit.locator("a").all():
        link.click(trial=True)  # fails if anything covers it
    assert not credit.evaluate("(e) => e.nextElementSibling"), "something comes after it"
    width, height, _ = viewport
    in_corner = credit.evaluate("(e) => e.matches('body > *')")
    assert in_corner == (width > 700 and height > 500)
    if in_corner:
        # A highlighted city behind it counts as covered.
        assert page.evaluate("""() => {
          const { left, top } = document.querySelector("#credit").getBoundingClientRect();
          return coversAndFree().covers.some((r) => r?.left === left && r.top === top);
        }""")
        mine = credit.bounding_box()
        attribution = page.locator(".leaflet-control-attribution").bounding_box()
        panel = page.locator("#map-panel").bounding_box()
        assert mine["x"] + mine["width"] <= attribution["x"]
        assert panel["y"] + panel["height"] <= mine["y"]


@pytest.mark.parametrize("viewport", [PHONE, LAPTOP], ids=_ids)
def test_what_a_provider_collects_is_one_button_away(landing, viewport):
    """Text, not a hover title: touch and keyboard users need it too."""
    page = landing(viewport)
    if viewport is PHONE:
        page.locator("#map-panel-toggle").click()
        _settle(page)
    info = page.locator("#provider-help")
    button = page.get_by_role("button", name="About this imagery")
    label = page.locator("#provider-label").bounding_box()
    beside = button.bounding_box()
    assert 0 <= beside["x"] + 14 - label["x"] - label["width"] < 16, "by the word it explains"
    assert beside["y"] < label["y"] < beside["y"] + beside["height"]
    expect(info).to_be_hidden()
    button.tap() if viewport is PHONE else button.click()
    expect(button).to_have_attribute("aria-expanded", "true")
    expect(info).to_have_text("Google Street View: the nearest panorama to each grid point.")
    page.locator('input[name="provider"][value="mapillary"]').check()
    expect(info).to_contain_text("Mapillary: every 360° panorama")
    # Escape closes it first, and not the sheet with it.
    page.keyboard.press("Escape")
    expect(info).to_be_hidden()
    expect(button).to_be_focused()
    expect(page.locator("#map-panel-toggle")).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("Enter")
    expect(info).to_be_visible()
    button.click()
    expect(info).to_be_hidden()
    # Escape elsewhere on the page is about something else.
    button.click()
    page.locator("#city-search-input").focus()
    page.keyboard.press("Escape")
    expect(info).to_be_visible()
    assert page.locator("#provider-toggle").get_attribute("aria-describedby") == "provider-help"
    assert page.locator("#map-panel [title]").count() == 0


# ── Popups ────────────────────────────────────────────────────────────────────


def _city_point(page, name):
    """Where a city is in the window, moving the map to it if it is not."""
    return page.evaluate(
        """(name) => {
          const rect = mapRectangles.find((r) => r.city.city === name);
          const at = () => map.latLngToContainerPoint(rect.getBounds().getCenter());
          if (at().x < 30 || at().x > map.getSize().x - 30) {
            map.panTo(rect.getBounds().getCenter(), { animate: false });
          }
          return [at().x, at().y];
        }""",
        name,
    )


def _assert_popup_in_the_open(page, what):
    """The open popup touches no chrome, is on screen, and offers its button."""
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    page.wait_for_timeout(600)  # Leaflet pans the map to make room
    chrome = _assert_laid_out(page, what)
    box = page.evaluate("""() => {
      const r = document.querySelector(".leaflet-popup-content-wrapper").getBoundingClientRect();
      return [r.left, r.top, r.right, r.bottom];
    }""")
    width, height = page.evaluate("() => [innerWidth, innerHeight]")
    assert box[0] >= 0 and box[1] >= 0 and box[2] <= width and box[3] <= height, (what, box)
    for name, other in chrome.items():
        assert not _overlap(box, other), (what, box, name, other)
    assert page.evaluate("""() => {
      const b = document.querySelector(".view-details-btn");
      const r = b.getBoundingClientRect();
      return b.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    }"""), (what, "the details button is covered or scrolled away")


popup_viewports = pytest.mark.parametrize(
    "viewport", [SMALL_PHONE, PHONE_SIDEWAYS, LAPTOP, DESKTOP], ids=_ids
)


@popup_viewports
def test_a_popup_opened_on_the_map_is_in_the_open(landing, viewport):
    page = landing(viewport)
    point = _city_point(page, LONELY["name"])
    if viewport[2]:
        page.touchscreen.tap(*point)
    else:
        page.mouse.click(*point)
    expect(page.locator(".leaflet-popup-content h3")).to_contain_text(LONELY["name"])
    _assert_popup_in_the_open(page, "clicked")


@every_viewport
@pytest.mark.parametrize("lat", [70.4, -40.5], ids=["north", "south"])
def test_a_popup_near_the_edge_of_the_map_is_in_the_open(landing, viewport, lat):
    """The map cannot move past its own edge to make room, so the popup changes side."""
    page = landing(viewport)
    page.evaluate(
        """(lat) => openCityPopup(
          mapRectangles.find((r) => Math.abs(r.city.center.latitude - lat) < 0.01))""",
        lat,
    )
    _assert_popup_in_the_open(page, f"at {lat}")
    _assert_no_band(page, "with the popup open")
    # The tip touches the city.
    gap = page.evaluate("""() => {
      const tip = document.querySelector(".leaflet-popup-tip-container").getBoundingClientRect();
      const box = document.querySelector(".leaflet-popup-content-wrapper").getBoundingClientRect();
      const city = mapRectangles.find((r) => r.city === highlightedCity);
      const at = map.latLngToContainerPoint(city.getCenter());
      const below = box.top > at.y;
      const world = map.getPixelWorldBounds().getSize().x;
      return [Math.abs((below ? tip.top : tip.bottom) - at.y),
              Math.abs(below ? box.top - tip.bottom : tip.top - box.bottom),
              // On whichever copy of the city the popup is.
              Math.abs(Math.sin((at.x - (tip.left + tip.right) / 2) / world * Math.PI) * world / Math.PI)];
    }""")
    assert gap[0] <= 10 and gap[1] <= 2 and gap[2] <= 2, gap


@pytest.mark.parametrize("viewport", [(568, 232, True), (740, 232, True)], ids=_ids)
def test_a_popup_does_not_zoom_where_no_zoom_makes_it_room(landing, viewport):
    page = landing(viewport)
    before = page.evaluate("() => map.getZoom()")
    for name in (LONELY["name"], "Made 12", "Made 201"):
        page.evaluate("(n) => openCityPopup(mapRectangles.find((r) => r.city.city === n))", name)
        _settle(page)
        assert page.evaluate("() => map.getZoom()") == before, name
        x, y = page.evaluate("""() => {
          const p = map.latLngToContainerPoint(popupCity && toLatLngBounds(popupCity.bounds).getCenter());
          return [p.x, p.y];
        }""")
        assert 0 <= x <= viewport[0] and 0 <= y <= viewport[1], (name, x, y)
        _assert_no_band(page, name)


def _assert_popup_has_the_low_window(page, what):
    """Title and button are on screen with nothing over them, and no band shows."""
    expect(page.locator(".leaflet-popup")).to_have_count(1)  # the last one fades
    page.wait_for_timeout(600)
    covered = page.evaluate("""() => [".leaflet-popup h3", ".view-details-btn",
      ".leaflet-popup-close-button"].filter((s) => {
        const e = document.querySelector(s);
        const b = e.getBoundingClientRect();
        return [b.top + 2, b.bottom - 2].some((y) =>
          !e.contains(document.elementFromPoint(Math.min(b.left + 20, (b.left + b.right) / 2), y)));
      })""")
    assert covered == [], what
    expect(page.locator(".leaflet-control-attribution")).to_be_visible()
    _assert_no_band(page, what)


# The last two are a phone on its side less its browser's bars.
@pytest.mark.parametrize(
    "viewport",
    [*LOW_SHEETS[1:], (640, 360, True), (640, 280, True), (740, 300, True)],
    ids=_ids,
)
def test_a_low_window_gives_its_whole_height_to_a_popup(landing, viewport):
    page = landing(viewport)
    controls = page.locator(".city-search, #map-panel, .leaflet-control-zoom")
    names = [LONELY["name"], *(f"Made {n}" for n in (1, 2, 12, 60, 201, 333, 501, 777))]
    for name in names:
        page.evaluate("(n) => openCityPopup(mapRectangles.find((r) => r.city.city === n))", name)
        _assert_popup_has_the_low_window(page, name)
    # One step closer, which gave the map room to move, and no more.
    assert page.evaluate("() => map.getZoom() - map.getMinZoom()") < 1.5
    page.keyboard.press("Escape")
    page.evaluate("() => map.closePopup()")
    expect(page.locator(".leaflet-popup")).to_have_count(0)
    for control in controls.all():
        expect(control).to_be_visible()
    _assert_laid_out(page, "closed again")
    for query in ("lonely", "made 20"):
        search = page.locator("#city-search-input")
        search.fill(query)
        page.locator("#city-search-results li").first.click()
        _assert_popup_has_the_low_window(page, f"searched for {query}")
        page.keyboard.press("Escape")
        expect(search).to_be_focused()
        expect(page.locator(".leaflet-popup")).to_have_count(0)
    page.touchscreen.tap(*_city_point(page, LONELY["name"]))
    _assert_popup_has_the_low_window(page, "tapped")


@pytest.mark.parametrize("viewport", [PHONE, TABLET], ids=_ids)
def test_a_popup_follows_the_window_when_it_turns(landing, viewport):
    page = landing(viewport)
    page.locator("#city-search-input").fill("lonely")
    page.locator("#city-search-results li").first.click()
    _assert_popup_in_the_open(page, "before")
    for width, height in (viewport[1::-1], viewport[:2]):
        page.set_viewport_size({"width": width, "height": height})
        _settle(page)
        _assert_popup_in_the_open(page, f"turned to {width}x{height}")
        expect(page.locator(".leaflet-popup-content h3")).to_contain_text(LONELY["name"])


@pytest.mark.parametrize("viewport", [TABLET, DESKTOP, LARGE, VERY_LARGE], ids=_ids)
def test_a_large_screen_shows_the_whole_popup_and_no_more(landing, viewport):
    page = landing(viewport)
    page.evaluate("() => openCityPopup(mapRectangles.find((r) => r.city.city === 'Made 310'))")
    _assert_popup_in_the_open(page, "opened")
    content, shown, wrapper, rest = page.evaluate("""() => {
      const scroll = document.querySelector(".popup-scroll");
      const box = document.querySelector(".leaflet-popup-content-wrapper").getBoundingClientRect();
      return [scroll.scrollHeight, scroll.clientHeight, box.height,
              document.querySelector(".popup-actions").offsetHeight + 30];
    }""")
    assert content <= shown, "the chart is on screen without scrolling"
    assert wrapper <= content + rest, "and the popup is no taller than what it holds"


@pytest.mark.parametrize("provider", ["gsv", "mapillary"])
def test_a_phone_s_popup_counts_changes_for_a_census_only(landing, provider):
    page = landing(PHONE, query=f"?provider={provider}")
    page.evaluate("""() => {
      const rect = mapRectangles.find((r) => r.city.city === "Made 310");
      rect.city.change = { from: "2026-09-12", panos_added: 46659, panos_removed: 46967,
                           capture_date_changed: 12, coverage_delta_pct: -0.02 };
      openCityPopup(rect);
    }""")
    _assert_popup_in_the_open(page, "opened")
    row = page.locator(".popup-stats dt", has_text="Since 2026-09-12").locator("+ dd")
    want = "12 panos re-datedCoverage -0.02 pct points"
    if provider == "mapillary":
        want = "+46,659 new, −46,967 removed" + want
    expect(row).to_have_text(want)


def test_only_our_own_code_moves_the_map_for_a_popup(landing):
    """Leaflet's autopan knows nothing of what floats, and would move it a second time."""
    page = landing(DESKTOP)
    assert page.evaluate("() => mapRectangles.every((r) => r.getPopup().options.autoPan === false)")


def test_a_popup_s_pan_stops_at_the_edge_of_the_map(landing):
    page = landing(PHONE)
    at = page.evaluate("""() => {
      const pans = [];
      map.panBy = (offset) => { pans.push(offset); return map; };
      const popup = { getBoundingClientRect: () => ({ left: 20, right: 300, top: -900, bottom: -700 }) };
      panPopupIntoView(popup, freeArea(currentChromePadding()));
      return pans;
    }""")
    above = page.evaluate("() => hiddenMap().above")
    assert not at or at[0][1] >= -above - 0.5


def test_searching_during_a_zoom_step_waits_for_it(landing):
    """Its moveend is not the one that says the map has reached the city."""
    page = landing(LAPTOP)
    page.locator("#city-search-input").fill("lonely")
    page.evaluate("""async () => {
      map.zoomIn(1);
      while (!map._animatingZoom) await new Promise(requestAnimationFrame);
      document.querySelector("#city-search-results li")
        .dispatchEvent(new MouseEvent("mousedown", { bubbles: true, cancelable: true }));
    }""")
    _assert_popup_in_the_open(page, "searched while zooming")


@popup_viewports
def test_a_popup_opened_by_search_is_in_the_open_and_takes_focus(landing, viewport):
    page = landing(viewport)
    search = page.locator("#city-search-input")
    search.fill("lonely")
    page.locator("#city-search-results li").first.click()
    _assert_popup_in_the_open(page, "searched")
    popup = page.locator(".leaflet-popup")
    expect(popup).to_be_focused()
    expect(popup).to_have_attribute("role", "dialog")
    page.keyboard.press("Escape")
    expect(popup).to_have_count(0)
    expect(search).to_be_focused()


@pytest.mark.parametrize("opened_by", ["search", "map"])
def test_a_popup_closed_with_its_button_gives_the_focus_back(landing, opened_by):
    page = landing(LAPTOP)
    if opened_by == "search":
        page.locator("#city-search-input").fill("lonely")
        page.keyboard.press("Enter")
    else:
        page.mouse.click(*_city_point(page, LONELY["name"]))
    expect(page.locator(".leaflet-popup h3")).to_contain_text(LONELY["name"])
    page.locator(".leaflet-popup-close-button").focus()
    page.keyboard.press("Enter")
    expect(page.locator(".leaflet-popup")).to_have_count(0)
    back = "#city-search-input" if opened_by == "search" else "#map"
    expect(page.locator(back)).to_be_focused()


def test_a_finger_on_the_close_button_opens_no_keyboard(landing):
    page = landing(PHONE)
    page.locator("#city-search-input").fill("lonely")
    page.locator("#city-search-results li").first.tap()
    _assert_popup_in_the_open(page, "searched")
    page.locator(".leaflet-popup-close-button").tap()
    expect(page.locator(".leaflet-popup")).to_have_count(0)
    expect(page.locator("#map")).to_be_focused()


@pytest.mark.parametrize("control", ["#city-search-input", ".leaflet-control-zoom-in"])
def test_focus_in_a_control_a_popup_hides_goes_to_the_popup(landing, control):
    """A turn of the phone can leave no room for the controls beside the popup."""
    page = landing((375, 667, True))
    page.evaluate(
        "(n) => openCityPopup(mapRectangles.find((r) => r.city.city === n))", LONELY["name"]
    )
    page.wait_for_timeout(500)
    page.locator(control).focus()
    page.set_viewport_size({"width": 667, "height": 375})
    expect(page.locator(control)).to_be_hidden()
    expect(page.locator(".leaflet-popup")).to_be_focused()
    page.keyboard.press("Escape")
    expect(page.locator(control)).to_be_visible()
    expect(page.locator("#map")).to_be_focused()


def test_search_opens_the_popup_without_an_animation_too(landing):
    """Reduced motion: the map's moveend fires during the call that moves it."""
    page = landing(LAPTOP, reduced_motion="reduce")
    page.locator("#city-search-input").fill("lonely")
    page.keyboard.press("Enter")
    expect(page.locator(".leaflet-popup-content h3")).to_contain_text(LONELY["name"], timeout=2000)
    page.keyboard.press("Escape")
    # No journey to wait for: it is open before the call returns.
    assert page.evaluate("""() => {
      selectCity(mapRectangles.find((r) => r.city.city === "Made 12").city);
      return popupIsOpen;
    }""")
    assert (
        page.locator("#map-panel-body").evaluate("(e) => getComputedStyle(e).transitionDuration")
        == "0s"
    )


def test_a_popup_collapses_the_sheet_and_opening_the_sheet_closes_it(landing):
    page = landing(PHONE)
    toggle = page.locator("#map-panel-toggle")
    toggle.click()
    _settle(page)
    page.locator("#city-search-input").fill("lonely")
    page.locator("#city-search-results li").first.click()
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()
    expect(page.locator(".leaflet-popup-content")).to_have_count(0)


# ── City marks ────────────────────────────────────────────────────────────────

_MARKS_JS = """() => {
  const view = map.getBounds();
  return mapRectangles.filter((r) => view.contains(r.getBounds())).map((r) => {
    const style = getComputedStyle(r.getElement());
    const b = r.getElement().getBoundingClientRect();
    // A dot's box spans its copies round the world.
    return [r.isDot, Math.round(r.isDot ? b.height : b.width), Math.round(b.height), style.fillOpacity,
            style.stroke, style.fill === getComputedStyle(r.getElement()).fill && r.cityColor];
  });
}"""


@pytest.mark.parametrize("viewport", [PHONE, LAPTOP], ids=_ids)
def test_every_city_is_the_same_dot_at_the_first_view(landing, viewport):
    page = landing(viewport)
    marks = page.evaluate(_MARKS_JS)
    assert len(marks) > 500
    looks = {tuple(mark[:5]) for mark in marks}
    assert len(looks) == 1, looks
    ((dot, width, height, opacity, stroke),) = looks
    assert dot and width == height and 5 <= width <= 9 and opacity == "1"
    assert stroke == "rgb(15, 15, 15)", "a separator in the map's tone, never the data's"


def test_a_city_turns_into_its_area_only_when_that_is_far_bigger_than_a_dot(landing):
    page = landing(LAPTOP)
    page.evaluate("() => map.setView([40, -100], 4, { animate: false })")
    seen = set()
    for zoom in (4, 6, 8, 10, 11, 12):
        page.evaluate("(z) => map.setView(mapRectangles[200].getCenter(), z)", zoom)
        _settle(page)
        for dot, width, height, opacity, stroke, _ in page.evaluate(_MARKS_JS):
            seen.add(dot)
            if dot:
                assert max(width, height) <= 10 and opacity == "1", zoom
            else:
                assert max(width, height) >= 30 and stroke == "none", zoom
    assert seen == {True, False}


def _plot_dot(page, name):
    """Where the plot draws a city, in the window."""
    return page.evaluate(
        """(name) => {
          const index = scatterChart.data.datasets[0].data.findIndex((d) => d.city.city === name);
          const dot = scatterChart.getDatasetMeta(0).data[index];
          const box = scatterChart.canvas.getBoundingClientRect();
          return [box.left + Math.round(dot.x), box.top + Math.round(dot.y)];
        }""",
        name,
    )


def _crowd_city_in_plot(page):
    """Name a US city in the map's crowd that a mouse on the plot can single out."""
    return page.evaluate("""() => {
      const dots = scatterChart.getDatasetMeta(0).data;
      const at = (c) => map.latLngToContainerPoint(toLatLngBounds(c.bounds).getCenter());
      const points = mapRectangles.map((r) => at(r.city));
      const { data } = scatterChart.data.datasets[0];
      const hit = (d) => scatterChart.getElementsAtEventForMode(
        { native: null, x: Math.round(d.x), y: Math.round(d.y) },
        "nearest", { intersect: true }, true)[0]?.index;
      return data.find(({ city }, i) =>
        points.filter((p) => p.distanceTo(at(city)) < 15).length > 8 && hit(dots[i]) === i)
        ?.city.city;
    }""")


_HIGHLIGHT_JS = """() => {
  const el = document.getElementById("city-highlight");
  if (el.hidden) return null;
  const away = el.classList.contains("away");
  const mark = el.querySelector(away ? ".city-arrow" : ".city-ring").getBoundingClientRect();
  const name = el.querySelector(".city-name").getBoundingClientRect();
  const city = map.latLngToContainerPoint(toLatLngBounds(highlightedCity.bounds).getCenter());
  return { away, name: el.innerText.trim(), city: [city.x, city.y],
           mark: [mark.left, mark.top, mark.right, mark.bottom],
           label: [name.left, name.top, name.right, name.bottom] };
}"""


def _assert_highlight_in_the_open(page, name, away):
    shown = page.evaluate(_HIGHLIGHT_JS)
    assert shown["away"] == away
    assert shown["name"].startswith(name)
    chrome = page.evaluate(_CHROME_JS)
    width, height = page.evaluate("() => [innerWidth, innerHeight]")
    for part in ("mark", "label"):
        box = shown[part]
        assert box[0] >= 0 and box[1] >= 0 and box[2] <= width and box[3] <= height, (part, box)
        for other, rect in chrome.items():
            assert not _overlap(box, rect), (part, box, other, rect)
    assert not _overlap(shown["mark"], shown["label"])
    return shown


@pytest.mark.parametrize("source", ["plot", "map"])
def test_one_city_stands_out_of_the_crowd_wherever_it_is_pointed_at(landing, source):
    page = landing(DESKTOP)
    name = _crowd_city_in_plot(page) if source == "plot" else LONELY["name"]
    point = _plot_dot(page, name) if source == "plot" else _city_point(page, name)
    page.mouse.move(*point)
    page.wait_for_function("(n) => highlightedCity?.city === n", arg=name)
    _settle(page)
    shown = _assert_highlight_in_the_open(page, name, away=False)
    mark = shown["mark"]
    assert mark[2] - mark[0] >= 24, "several times a dot"
    middle = [(mark[0] + mark[2]) / 2, (mark[1] + mark[3]) / 2]
    assert middle == pytest.approx(shown["city"], abs=1.5)
    # Over every city; and they fade together, none of them restyled.
    assert page.evaluate("""() => {
      const z = (name) => Number(getComputedStyle(map.getPane(name)).zIndex);
      return z("highlight") > z("overlayPane") && z("highlight") < z("popupPane");
    }""")
    fade = "() => Number(getComputedStyle(map.getPane('overlayPane')).opacity)"
    assert 0.3 < page.evaluate(fade) < 0.6
    assert len({tuple(m[:5]) for m in page.evaluate(_MARKS_JS)}) == 1
    # The same city is ringed in the plot.
    assert name == page.evaluate(
        "() => scatterChart.getActiveElements()[0].element.$context.raw.city.city"
    )

    page.mouse.move(700, 850)
    page.wait_for_function("() => highlightedCity === null")
    _settle(page)
    assert page.evaluate(_HIGHLIGHT_JS) is None
    assert page.evaluate(fade) == 1
    assert page.evaluate("() => scatterChart.getActiveElements().length") == 0


def test_the_highlight_does_not_go_out_between_two_dots_of_the_plot(landing):
    page = landing(DESKTOP)
    x, y = _plot_dot(page, LONELY["name"])
    page.mouse.move(x, y)
    page.wait_for_function("() => highlightedCity !== null")
    page.evaluate("""async () => {
      window.wentOut = 0;
      new MutationObserver(() => {
        if (document.getElementById("city-highlight").hidden) window.wentOut++;
      }).observe(document.getElementById("city-highlight"), { attributes: true });
      const [dot] = scatterChart.getActiveElements();
      onPlotHover([]);
      await new Promise((resolve) => setTimeout(resolve, 20)); // the mouse crosses the gap
      onPlotHover([dot]);
    }""")
    page.wait_for_timeout(200)
    assert page.evaluate("() => window.wentOut") == 0


@pytest.mark.parametrize("where", ["off screen", "under the panel", "under the plot"])
def test_a_city_that_cannot_be_seen_is_pointed_at_from_the_edge(landing, where):
    page = landing(DESKTOP)
    name = LONELY["name"]
    page.evaluate(
        """([name, where]) => {
          const at = mapRectangles.find((r) => r.city.city === name).getCenter();
          map.setView(at, 5, { animate: false });
          const size = map.getSize();
          const to = { "off screen": [size.x + 300, 300], "under the panel": [100, 300],
                       "under the plot": [size.x - 100, size.y - 150] }[where];
          map.panBy([size.x / 2 - to[0], size.y / 2 - to[1]], { animate: false });
        }""",
        [name, where],
    )
    _settle(page)
    before = page.evaluate("() => map.getCenter()")
    page.mouse.move(*_plot_dot(page, name))
    page.wait_for_function("() => highlightedCity !== null")
    shown = _assert_highlight_in_the_open(page, name, away=True)
    assert page.evaluate("() => map.getCenter()") == before, "pointing never moves the map"
    # The arrow is turned to where the city is.
    angle = page.evaluate(
        "() => parseFloat(document.getElementById('city-highlight').style.getPropertyValue('--angle'))"
    )
    mark = shown["mark"]
    want = math.degrees(
        math.atan2(
            shown["city"][1] - (mark[1] + mark[3]) / 2, shown["city"][0] - (mark[0] + mark[2]) / 2
        )
    )
    assert abs((angle - want + 180) % 360 - 180) < 3


def test_a_closed_panel_leaves_the_arrow_the_left_edge(landing):
    page = landing(TABLET)
    at = """(name) => {
      const city = mapRectangles.find((r) => r.city.city === name).city;
      map.setView(boundsNear(city.bounds).getCenter(), 5, { animate: false });
      map.panBy([map.getSize().x, 0], { animate: false });
      showHighlight(city);
    }"""
    for is_open in (False, True):
        if is_open:
            page.locator("#map-panel-toggle").click()
            _settle(page)
        page.evaluate(at, LONELY["name"])
        shown = page.evaluate(_HIGHLIGHT_JS)
        panel = page.locator("#map-panel").bounding_box()
        beside = panel["x"] + panel["width"] if is_open else 0
        assert shown["away"] and 0 < shown["mark"][0] - beside < 30


def test_a_city_covered_here_is_shown_on_its_other_copy(landing):
    page = landing(LAPTOP)
    page.evaluate("""() => {
      const city = mapRectangles.find((r) => r.city.city === "Made 310").city;
      const at = map.project(boundsNear(city.bounds).getCenter());
      const world = 256 * 2 ** map.getZoom();
      // 260px from the left is under the panel, and the nearest copy to the middle.
      map.setView(map.unproject([at.x + map.getSize().x / 2 - 260, map.project(map.getCenter()).y]),
        map.getZoom(), { animate: false });
      window.copies = [260, 260 + world];
      showHighlight(city);
    }""")
    near, far = page.evaluate("() => copies.map((x) => Math.abs(x - map.getSize().x / 2))")
    assert near < far
    shown = page.evaluate(_HIGHLIGHT_JS)
    want = page.evaluate("() => copies[1]")
    assert not shown["away"]
    assert (shown["mark"][0] + shown["mark"][2]) / 2 == pytest.approx(want, abs=2)


@pytest.mark.parametrize("viewport", [NARROWEST, PHONE], ids=_ids)
def test_a_phone_s_highlight_has_the_window_s_whole_width(landing, viewport):
    """The zoom bar is a row at the top there, not a column to keep clear of."""
    page = landing(viewport)
    at = """(x) => {
      const r = mapRectangles.find((m) => m.city.city === "Made 310");
      map.setView(r.getCenter(), 5, { animate: false });
      map.panBy([map.getSize().x / 2 - x, 0], { animate: false });
      highlightCity(r.city);
      const mark = document.getElementById("city-highlight");
      const name = mark.querySelector(".city-name");
      return { left: mark.classList.contains("named-left"), x: mark.getBoundingClientRect().x,
               cut: name.scrollWidth > name.clientWidth };
    }"""
    named = page.evaluate(at, 105)
    assert not named["left"] and (viewport == NARROWEST or not named["cut"]), (
        "named on the side with the room"
    )
    gone = page.evaluate(at, viewport[0] + 60)
    assert gone["x"] > viewport[0] - 60, "the arrow is at the window's edge"
    # The attribution is over the map too, and nothing shows well behind it.
    assert page.evaluate("""() => {
      const box = document.querySelector(".leaflet-control-attribution").getBoundingClientRect();
      map.panBy([160, map.getSize().y / 2 - box.top - 8], { animate: false });
      const under = map.latLngToContainerPoint(copyInView(highlightedCity));
      const mark = document.getElementById("city-highlight");
      return [under.y > box.top && under.y < box.bottom, mark.classList.contains("away"),
              mark.getBoundingClientRect().bottom <= box.top];
    }""") == [True, True, True]


def test_a_popup_keeps_its_city_highlighted_without_naming_it_twice(landing):
    page = landing(DESKTOP)
    page.mouse.click(*_city_point(page, LONELY["name"]))
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    page.mouse.move(*_plot_dot(page, _crowd_city_in_plot(page)))
    page.wait_for_function("(n) => highlightedCity.city !== n", arg=LONELY["name"])
    page.mouse.move(700, 880)
    page.wait_for_function("(n) => highlightedCity?.city === n", arg=LONELY["name"])
    expect(page.locator("#city-highlight .city-ring")).to_be_visible()
    expect(page.locator("#city-highlight .city-name")).to_be_hidden()
    page.evaluate("() => map.closePopup()")
    assert page.evaluate(_HIGHLIGHT_JS) is None


def test_a_filter_fades_the_others_whole_and_leaves_its_own_as_they_were(landing):
    page = landing(LAPTOP)
    looks = """() => {
      const look = (r) => {
        const s = getComputedStyle(r.getElement());
        return [s.opacity, s.fillOpacity, s.stroke, r.getElement().getBoundingClientRect().height.toFixed()];
      };
      const view = map.getBounds();
      const sets = { in: new Set(), out: new Set() };
      mapRectangles.filter((r) => view.contains(r.getBounds())).forEach((r) =>
        sets[isInFilterRange(r.city) ? "in" : "out"].add(JSON.stringify(look(r))));
      return [[...sets.in], [...sets.out]].map((s) => s.map((x) => JSON.parse(x)));
    }"""
    page.locator('.legend-column[data-bucket="3"]').click()
    shown, faded = page.evaluate(looks)
    assert len(shown) == len(faded) == 1
    assert shown[0][0] == "1" and float(faded[0][0]) < 0.15
    assert shown[0][1:] == faded[0][1:], "fill, separator and size are one mark's"


def test_rare_values_are_drawn_over_common_ones_and_go_back_there(landing):
    page = landing(LAPTOP)
    order = """() => mapRectangles.slice().sort((a, b) =>
      a.getElement().compareDocumentPosition(b.getElement()) & Node.DOCUMENT_POSITION_FOLLOWING
        ? -1 : 1).map((r) => METRICS.age.valueOf(r.city))"""
    before = page.evaluate(order)
    assert before[:NO_AGE] == [None] * NO_AGE
    assert set(before[-5:]) <= {6.5, 8.5, 9.5, 17.5, 19.5}
    page.locator('.legend-column[data-bucket="1"]').click()
    assert page.evaluate(order)[-1] == 1.5
    page.locator('.legend-column[data-bucket="1"]').click()
    assert page.evaluate(order) == before


def test_a_shape_zoomed_out_of_becomes_a_dot(landing):
    """Only the committed fixture has a per-run file to draw a shape from."""
    page = landing(LAPTOP, fixture=True)
    page.evaluate("() => map.setView([44.0015, -121], 14, { animate: false })")
    expect(page.locator(".leaflet-silhouettes-pane canvas")).to_have_count(1)
    page.evaluate("() => map.setView([44.0015, -121], 3, { animate: false })")
    expect(page.locator(".leaflet-silhouettes-pane canvas")).to_have_count(0)
    size, dot = page.evaluate("""() => {
      const r = mapRectangles.find((m) => m.city.city_id.startsWith("alpha"));
      const b = r.getElement().getBoundingClientRect();
      return [b.height, r.isDot];
    }""")
    assert dot and 5 <= size <= 10


def test_a_shape_comes_along_to_the_next_copy_of_the_world(landing):
    page = landing(LAPTOP, fixture=True)
    shape = page.locator(".leaflet-silhouettes-pane canvas")
    for lng in (-121, 239, -121):
        page.evaluate("(x) => map.setView([44.0015, x], 14, { animate: false })", lng)
        expect(shape).to_have_count(1)
        box = shape.bounding_box()
        assert box["x"] < 1280 and box["x"] + box["width"] > 0, lng


# ── Taps ──────────────────────────────────────────────────────────────────────


def test_a_tap_means_the_city_near_it_but_only_when_near(landing):
    page = landing(PHONE)
    popup = page.locator(".leaflet-popup-content")
    x, y = _city_point(page, LONELY["name"])
    page.touchscreen.tap(x + 40, y)
    page.wait_for_timeout(300)
    expect(popup).to_have_count(0)
    page.touchscreen.tap(x + 15, y)
    expect(popup.locator("h3")).to_contain_text(LONELY["name"])
    _settle(page)
    # A tap with a popup open only closes it, even on another city's doorstep.
    x, y = _city_point(page, LONELY["name"])
    page.touchscreen.tap(x, y + 12)
    page.wait_for_timeout(400)
    expect(popup).to_have_count(0)


def _crowded_city_point(page):
    """A city drawn as a dot, its own on top, in a crowd."""
    return page.evaluate("""() => {
      const at = (r) => map.latLngToContainerPoint(r.getBounds().getCenter());
      const all = mapRectangles.map(at);
      for (const r of mapRectangles) {
        const p = at(r);
        const near = all.filter((q) => Math.hypot(q.x - p.x, q.y - p.y) <= 15).length;
        if (r.isDot && near > 8 && document.elementFromPoint(p.x, p.y) === r.getElement()) {
          return [p.x, p.y];
        }
      }
      return null;
    }""")


def test_a_tap_on_a_crowd_zooms_in_instead_of_guessing(landing):
    page = landing(PHONE)
    point = _crowded_city_point(page)
    assert point, "precondition: a dot on top of a crowd"
    before = page.evaluate("() => map.getZoom()")
    page.touchscreen.tap(*point)
    page.wait_for_function("(z) => map.getZoom() > z", arg=before)
    page.wait_for_timeout(400)
    expect(page.locator(".leaflet-popup-content")).to_have_count(0)
    # And it leaves no city highlighted with the rest faded.
    assert page.evaluate("() => highlightedCity") is None


def test_a_mouse_click_gets_no_help_aiming(landing):
    page = landing(LAPTOP)
    popup = page.locator(".leaflet-popup-content")
    x, y = _city_point(page, LONELY["name"])
    page.mouse.click(x + 15, y)
    page.wait_for_timeout(300)
    expect(popup).to_have_count(0)
    before = page.evaluate("() => map.getZoom()")
    page.mouse.click(*_crowded_city_point(page))
    expect(popup).to_have_count(1)
    assert page.evaluate("() => map.getZoom()") == before


# ── Changing size ─────────────────────────────────────────────────────────────

_CHARTS_KEY_JS = "() => localStorage.getItem('streetscape-overview-charts-collapsed')"


def test_a_default_is_never_stored_as_a_choice(landing):
    page = landing((1110, 800, False))
    charts = page.locator("#chart-drawer-body")
    expect(charts).to_be_hidden()
    assert page.evaluate(_CHARTS_KEY_JS) is None
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(charts).to_be_visible()
    page.set_viewport_size({"width": 1440, "height": 650})
    expect(charts).to_be_hidden()  # too low for the plot beside an open map
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(charts).to_be_visible()
    assert page.evaluate(_CHARTS_KEY_JS) is None
    # A choice, once made, holds at every size.
    page.locator("#chart-drawer-toggle").click()
    assert page.evaluate(_CHARTS_KEY_JS) == "true"
    page.set_viewport_size({"width": 1110, "height": 800})
    page.set_viewport_size({"width": 1440, "height": 900})
    _settle(page)
    expect(charts).to_be_hidden()


def test_rotating_rearranges_the_page_and_keeps_the_plot_sized(landing):
    page = landing(PHONE)
    page.locator("#map-panel-toggle").click()
    for width, height, expanded, docked in (
        (844, 390, "false", False),
        (1280, 800, "true", True),
        (844, 390, "false", False),
        (390, 844, "false", False),
    ):
        page.set_viewport_size({"width": width, "height": height})
        _settle(page)
        what = f"{width}x{height}"
        toggle = page.locator("#map-panel-toggle")
        assert toggle.get_attribute("aria-expanded") == expanded, what
        assert page.locator("#map-panel .chart-container").count() == (0 if docked else 1), what
        _assert_laid_out(page, what)
        canvas, box = page.evaluate("""() => {
          const c = document.getElementById("cityScatter");
          return [c.getBoundingClientRect().width, c.parentElement.clientWidth];
        }""")
        assert canvas == pytest.approx(box, abs=1), what
        assert page.evaluate("() => map.getMinZoom()") == pytest.approx(
            math.log2(height / 256), abs=0.02
        ), what
        _assert_no_band(page, what)


def test_escape_leaves_a_docked_panel_alone(landing):
    page = landing(LAPTOP)
    page.locator('#map-panel input[name="metric"]').first.focus()
    page.keyboard.press("Escape")
    expect(page.locator("#map-panel-toggle")).to_have_attribute("aria-expanded", "true")


def test_in_the_panel_the_plot_is_always_open(landing):
    """Only the docked one takes room from the map, so only that one closes."""
    page = landing((1600, 480, False))
    page.evaluate("() => localStorage.setItem('streetscape-overview-charts-collapsed', 'true')")
    page.reload()
    page.locator("#map-panel-toggle").click()
    expect(page.locator("#cityScatter")).to_be_visible()
    expect(page.locator("#chart-drawer-toggle")).to_be_hidden()


@pytest.mark.parametrize("viewport", [PHONE_SIDEWAYS, TABLET_SIDEWAYS], ids=_ids)
def test_a_long_attribution_wraps_beside_the_panel(landing, viewport):
    page = landing(viewport)
    page.evaluate(
        "() => map.attributionControl.addAttribution('Imagery by contributors, '.repeat(6))"
    )
    if page.locator("#map-panel.collapsed").count():
        page.locator("#map-panel-toggle").click()
    _settle(page)
    _assert_laid_out(page, "long attribution")


# ── Keyboard ──────────────────────────────────────────────────────────────────


def test_no_text_is_under_12_px(landing):
    page = landing(DESKTOP)
    page.evaluate("() => openCityPopup(mapRectangles[0])")
    small = page.evaluate("""() => [...document.querySelectorAll("body *")]
      .filter((e) => [...e.childNodes].some((n) => n.nodeType === 3 && n.data.trim()))
      .filter((e) => e.checkVisibility() && parseFloat(getComputedStyle(e).fontSize) < 12)
      .map((e) => e.outerHTML.slice(0, 80))""")
    assert small == []
    size = "(e) => getComputedStyle(e).fontSize"
    assert page.locator(".site-brand").evaluate(size) == "16px"


_FOCUS_JS = """() => {
  let el = document.activeElement;
  if (!el || el === document.body) return null;
  const name = el.id || el.name || el.className || el.textContent.trim();
  if (el.matches(".seg input")) el = el.closest("label");
  // The slider draws its ring on the thumb, which no script can read.
  if (el.matches("input[type=range]")) return { name, width: 2, opacity: 1 };
  const style = getComputedStyle(el);
  let opacity = 1;
  for (let e = el; e; e = e.parentElement) opacity *= getComputedStyle(e).opacity;
  const ring = style.outlineStyle === "none" ? 0 : parseFloat(style.outlineWidth);
  return { name, width: ring, opacity };
}"""


@pytest.mark.parametrize("metric", ["age", "freshness"])
def test_everything_the_keyboard_reaches_shows_a_full_strength_ring(landing, metric):
    """With a filter set, so most legend bars are faded."""
    page = landing(LAPTOP, f"?metric={metric}")
    page.locator("button.legend-column").first.click()
    dimmed = page.locator("button.legend-column.dimmed").first
    assert dimmed.evaluate("(b) => getComputedStyle(b.firstElementChild).opacity") < "0.9"
    page.locator("#city-search-input").focus()
    seen = []
    for _ in range(60):
        page.keyboard.press("Tab")
        focus = page.evaluate(_FOCUS_JS)
        if focus is None or focus["name"] == "city-search-input":
            break
        seen.append(focus)
    names = " ".join(f["name"] for f in seen)
    for part in (
        "map-panel-toggle",
        "provider",
        "info-toggle",
        "metric",
        "dimmed",
        "plot-select",
        "plot-info",
        "chart-drawer-toggle",
        "cityScatter",
    ):
        assert part in names, part
    assert [f for f in seen if f["width"] < 2 or f["opacity"] < 1] == []


# ── Fingers ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("viewport", [NARROWEST, PHONE, PHONE_SIDEWAYS, TABLET], ids=_ids)
def test_targets_are_sized_for_a_finger(landing, viewport):
    page = landing(viewport)
    if page.locator("#map-panel.collapsed").count():
        page.locator("#map-panel-toggle").click()
        _settle(page)
    # Under 16px, iOS zooms the page into the field.
    for field in ("#city-search-input", "#plot-select"):
        size = page.locator(field).evaluate("(e) => getComputedStyle(e).fontSize")
        assert size == "16px", field
    for selector in (
        "#city-search-input",
        "#map-panel-toggle",
        ".leaflet-control-zoom-in",
        ".leaflet-control-zoom-out",
        "#city-search-reset",
        ".info-button",
        "#plot-select",
        ".site-nav a",
        ".seg label",
    ):
        for box in page.locator(selector).all():
            assert box.bounding_box()["height"] >= 44, selector
    small = page.evaluate("""() => [...document.querySelectorAll(
        "a, button, select, summary, label, input[type=search]")]
      .filter((e) => e.checkVisibility({ visibilityProperty: true }))
      .filter((e) => {
        const r = e.getBoundingClientRect();
        return r.width < 24 || r.height < 24;
      })
      // Exempt by name: a bar is as wide as the panel allows, and the
      // slider under it does the same thing. Links in a sentence are exempt in
      // WCAG 2.5.8 itself.
      .filter((e) => !e.matches(".legend-column, .leaflet-control-attribution a, " +
        "#stats a, #credit a"))
      .map((e) => e.outerHTML.slice(0, 80))""")
    assert small == []
    thumb = page.evaluate(
        "() => parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--thumb'))"
    )
    assert thumb >= 24


def _touch(page, *fingers, steps=10, hold=False):
    """Drag fingers over the page, each a ((x, y), (x, y)) from start to end.

    Raw touches, which the browser itself turns into a scroll or a pinch. The
    protocol's ready-made gestures do nothing from Chromium 161 on. ``hold`` rests
    before letting go; without it the end is a flick. Each event carries the time of a
    steady finger, 20ms apart, so a flick stays one on a machine that sends them slowly.
    """
    cdp = page.context.new_cdp_session(page)
    start = time.time()

    def send(kind, points, at):
        event = {"type": kind, "touchPoints": points, "timestamp": start + at}
        cdp.send("Input.dispatchTouchEvent", event)

    for step in range(steps + 1):
        points = [
            {
                "x": x0 + (x1 - x0) * step / steps,
                "y": y0 + (y1 - y0) * step / steps,
                "id": i,
            }
            for i, ((x0, y0), (x1, y1)) in enumerate(fingers)
        ]
        kind = "touchMove" if step else "touchStart"
        send(kind, points, step * 0.02)
        page.wait_for_timeout(20)
    page.wait_for_timeout(150 if hold else 0)
    send("touchEnd", [], (steps + 1) * 0.02 + (0.15 if hold else 0))


def _middle(page, selector):
    page.locator(selector).evaluate("(e) => e.scrollIntoView({ block: 'center' })")
    box = page.locator(selector).bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def test_a_finger_on_the_plot_scrolls_the_sheet_and_two_still_zoom(landing):
    page = landing(PHONE)
    page.locator("#map-panel-toggle").click()
    _settle(page)
    page.locator("#plot-select").select_option("years")
    canvas = "#cityScatter"
    scrolled = "() => document.querySelector('#map-panel .panel-scroll').scrollTop"
    # A line of text first: if a touch does not scroll there, the test is what is broken.
    for start in ("#stats", canvas):
        x, y = _middle(page, start)
        before = page.evaluate(scrolled)
        assert before >= 80, start
        _touch(page, ((x, y), (x, y + 120)))
        page.wait_for_function(f"(from) => from - ({scrolled})() >= 80", arg=before, timeout=3000)
        assert page.evaluate("() => highlightedCity") is None, "scrolling points at nothing"

    x, y = _middle(page, canvas)
    _touch(page, ((x - 20, y), (x - 80, y)), ((x + 20, y), (x + 80, y)))
    page.wait_for_function("() => scatterChart.isZoomedOrPanned()")
    assert page.evaluate("() => visualViewport.scale") == 1


# ── Round the world ───────────────────────────────────────────────────────────

# Where a city is drawn on screen: every copy of it, as [x, y].
_COPIES_JS = """(name) => {
  const path = mapRectangles.find((r) => r.city.city === name).getElement();
  const { a, b, c, d, e, f } = path.getScreenCTM();
  return [...path.getAttribute("d").matchAll(/M(-?[\\d.]+),(-?[\\d.]+)a([\\d.]+)/g)].map((m) => {
    const [x, y] = [Number(m[1]) + Number(m[3]), Number(m[2])];
    return [a * x + c * y + e, b * x + d * y + f];
  }).filter(([x, y]) => x >= 0 && y >= 0 && x <= innerWidth && y <= innerHeight);
}"""


@pytest.mark.parametrize("viewport", [PHONE_SIDEWAYS, LARGE, (2560, 1080, False)], ids=_ids)
def test_a_window_wider_than_the_world_has_cities_to_both_ends(landing, viewport):
    page = landing(viewport)
    world = page.evaluate("() => map.getPixelWorldBounds().getSize().x")
    assert world < viewport[0], "precondition"
    middle = page.evaluate("""() => {
      const at = map.latLngToContainerPoint(boundsNear(
        mapRectangles.find((r) => r.city.city === "Made 301").city.bounds).getCenter());
      return at.x;
    }""")
    xs = [x for x, _ in page.evaluate(_COPIES_JS, "Made 301")]
    want = [middle + k * world for k in range(-4, 5) if 1 < middle + k * world < viewport[0] - 1]
    assert sorted(xs) == pytest.approx(want, abs=2)
    ends = page.evaluate("""() => {
      const on = (x0, x1) => mapRectangles.filter((r) => {
        const at = boundsNear(r.city.bounds, map.containerPointToLatLng([(x0 + x1) / 2, 0]).lng);
        const { x, y } = map.latLngToContainerPoint(at.getCenter());
        return x > x0 && x < x1 && document.elementsFromPoint(x, y).includes(r.getElement());
      }).length;
      return [on(0, 200), on(innerWidth - 200, innerWidth)];
    }""")
    assert min(ends) > 0, ends


def test_swiping_round_the_world_never_runs_out_of_cities(landing):
    """Also while the finger is still down, and every part of the page follows."""
    page = landing(PHONE)
    shown = """() => mapRectangles.filter((r) => {
      const b = r.getElement().getBoundingClientRect();
      return b.width > 0 && b.right > 0 && b.left < innerWidth;
    }).length"""
    counts = []
    page.evaluate(
        "(js) => { window.least = 1e9; map.on('move', () => "
        "{ window.least = Math.min(window.least, eval(js)()); }); }",
        f"({shown})",
    )
    for _ in range(7):
        _touch(page, ((370, 300), (20, 300)))
        _settle(page)
        counts.append(page.evaluate(shown))
    turned = page.evaluate("() => map.getCenter().lng")
    assert turned > 500, "further than once round"
    assert min(counts) > 20 and page.evaluate("() => window.least") > 20, counts
    assert page.evaluate("() => mapRectangles.length") == page.evaluate("() => adaptedCityCount")

    # A tap, its popup and the highlight are on the copy that was tapped.
    page.evaluate("() => map.panBy([0, 0])")
    page.evaluate(
        """([lat, lon]) => {
      map.setView([lat, nearestCopy(lon, map.getCenter().lng)], map.getZoom(), { animate: false });
    }""",
        [LONELY["lat"], LONELY["lon"]],
    )
    _settle(page)
    ((x, y),) = page.evaluate(_COPIES_JS, LONELY["name"])
    page.touchscreen.tap(x, y)
    expect(page.locator(".leaflet-popup-content h3")).to_contain_text(LONELY["name"])
    _assert_popup_in_the_open(page, "round the world")
    ((x, y),) = page.evaluate(_COPIES_JS, LONELY["name"])
    ring = page.locator(".city-ring").bounding_box()
    assert ring["x"] + ring["width"] / 2 == pytest.approx(x, abs=2)
    page.evaluate("() => map.closePopup()")
    expect(page.locator(".leaflet-popup")).to_have_count(0)

    # The search goes the short way; so does going back.
    page.locator("#city-search-input").fill("lonely")
    page.locator("#city-search-results li").first.click()
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    _assert_popup_in_the_open(page, "searched")
    assert abs(page.evaluate("() => map.getCenter().lng") - turned) < 360
    page.evaluate("() => map.closePopup()")
    before = page.evaluate("() => map.getCenter().lng")
    page.locator("#city-search-reset").click()
    page.wait_for_function("() => isAtOpeningView()")
    assert abs(page.evaluate("() => map.getCenter().lng") - before) <= 181


def test_the_copy_pointed_at_is_the_one_that_answers(landing):
    page = landing((2560, 1080, False))
    copies = page.evaluate(_COPIES_JS, LONELY["name"])
    assert len(copies) >= 2
    for x, y in copies:
        if page.evaluate("([x, y]) => !document.elementFromPoint(x, y).matches('.city')", [x, y]):
            continue  # under a panel
        page.mouse.move(x, y)
        page.wait_for_function("(n) => highlightedCity?.city === n", arg=LONELY["name"])
        ring = page.locator(".city-ring").bounding_box()
        assert ring["x"] + ring["width"] / 2 == pytest.approx(x, abs=2)
        page.mouse.move(x + 60, y + 60)
        page.wait_for_function("() => highlightedCity === null")
    page.mouse.click(x, y)
    _assert_popup_in_the_open(page, "the last copy")
    # From the plot: a copy that can be seen, where there is one.
    page.keyboard.press("Escape")
    page.evaluate("() => map.closePopup()")
    page.mouse.move(*_plot_dot(page, LONELY["name"]))
    page.wait_for_function("(n) => highlightedCity?.city === n", arg=LONELY["name"])
    _settle(page)
    shown = page.evaluate(_HIGHLIGHT_JS)
    assert not shown["away"]


# ── The scatter plot ──────────────────────────────────────────────────────────


_PLOTS = ["spread", "years", "size", "roads", "roadAge", "providers"]


def _choose(page, plot):
    page.locator("#plot-select").select_option(plot)


def _shown(page):
    """The plot, the metric's radio, what is in the URL, and the legend's first bar."""
    return page.evaluate("""() => [
      document.getElementById("plot-select").value,
      document.querySelector("input[name=metric]:checked").value,
      new URL(location).searchParams.get("metric"),
      document.querySelector(".legend-column").ariaLabel.split(" ")[0],
    ]""")


def test_the_map_and_the_plot_always_show_the_same_data(landing):
    page = landing(DESKTOP)
    assert _shown(page) == ["spread", "age", None, "Median"]
    _choose(page, "years")
    assert _shown(page) == ["years", "age", None, "Median"]

    page.locator('input[name="metric"][value="freshness"]').check()
    page.locator('.legend-column[data-bucket="1"]').click()
    assert page.evaluate("() => filterRange") is not None
    _choose(page, "providers")
    assert _shown(page) == ["providers", "streets", "streets", "Street"]
    assert page.evaluate("() => filterRange") is None, "as with Color by"
    expect(page.locator("#plot-status")).to_have_text("Map now shows street coverage")
    assert page.evaluate("""() => scatterChart.data.datasets[0].data.every((d) => d.color ===
      METRICS.streets.color(METRICS.streets.valueOf(d.city), currentProvider))""")

    # Said again after "Color by", so the old words must be gone first.
    page.locator('input[name="metric"][value="freshness"]').check()
    expect(page.locator("#plot-status")).to_have_text("")
    _choose(page, "providers")
    expect(page.locator("#plot-status")).to_have_text("Map now shows street coverage")

    # Back to the grid metric the visitor had, not to the default.
    _choose(page, "spread")
    assert _shown(page) == ["spread", "freshness", "freshness", "Freshness"]
    expect(page.locator("#plot-status")).to_have_text("Map now shows freshness")
    # "Color by" brings back each data set's last plot, and a provider keeps it.
    page.locator('input[name="metric"][value="streets"]').check()
    assert _shown(page)[0] == "providers"
    page.locator('input[name="provider"][value="mapillary"]').check()
    assert _shown(page)[0] == "providers"
    page.locator('input[name="metric"][value="coverage"]').check()
    assert _shown(page)[0] == "spread"


def test_a_link_to_street_coverage_opens_on_a_street_plot(landing):
    page = landing(DESKTOP, "?metric=streets")
    assert _shown(page) == ["roads", "streets", "streets", "Street"]
    _choose(page, "years")
    assert _shown(page)[:2] == ["years", "age"]


def test_choosing_within_a_data_set_keeps_the_filter_and_resets_the_zoom(landing):
    page = landing(DESKTOP)
    page.locator('.legend-column[data-bucket="3"]').click()
    page.mouse.move(1290, 750)
    page.mouse.wheel(0, -300)
    reset = page.get_by_role("button", name="Reset zoom")
    expect(reset).to_be_visible()
    _choose(page, "years")
    expect(reset).to_be_hidden()
    assert page.evaluate("""() => {
      const { data, backgroundColor } = scatterChart.data.datasets[0];
      const inside = data.filter((d) => isInFilterRange(d.city)).length;
      return inside > 0 && inside < data.length && data.every((d, i) =>
        backgroundColor[i].endsWith(isInFilterRange(d.city) ? "0.75)" : "0.12)"));
    }""")


_ROADS = ["motorway", "trunk", "primary", "secondary", "tertiary"]


def _plotted(made, plot):
    """{city_id: (x, y)} as the payload has it for Google, worked out here again."""

    def coverage(walk, names):
        rows = [c for n, c in walk["coverage_by_highway"].items() if n in names]
        km = sum(c["length_km"] for c in rows)
        return 100 * sum(c["length_km_covered"] for c in rows) / km if km > 1 else None

    def age(walk, names):
        rows = [c for n, c in walk["coverage_by_highway"].items() if n in names]
        rows = [c for c in rows if c["median_covered_age_years"] is not None]
        km = sum(c["length_km_covered"] for c in rows)
        total = sum(c["median_covered_age_years"] * c["length_km_covered"] for c in rows)
        return total / km if km > 1 else None

    walks = {(w["provider"], w["city_id"]): w for w in made["streetwalks.json.gz"]["walks"]}
    points = {}
    for city in made["cities.json.gz"]["cities"]:
        latest = city["providers"]["gsv"]["latest"]
        stats = latest["google_panos_age_stats"]
        walk = walks.get(("gsv", city["city_id"]))
        other = walks.get(("mapillary", city["city_id"]))
        if plot == "spread":
            at = stats["median_pano_age_years"], stats["age_percentiles_years"]["p90"]
        elif plot == "size":
            at = latest["search_area_km2"], stats["median_pano_age_years"]
        elif plot == "years":
            if stats["median_pano_age_years"] is None:
                continue  # the map's metric has no value
            counts = latest["histogram_of_capture_dates_by_year"]["google_panos"]["counts"]
            years = sum(n == 100 for n in counts.values())
            at = latest["panorama_counts"]["unique_google_panos"], years
        elif walk is None:
            continue
        elif plot == "roads":
            at = coverage(walk, _ROADS), coverage(walk, ["residential", "living_street"])
        elif plot == "roadAge":
            at = age(walk, _ROADS), age(walk, ["residential"])
        else:
            at = walk["coverage_pct_by_length"], other["coverage_pct_by_length"]
        if None not in at:
            points[city["city_id"]] = at
    return points


def _ticks(page):
    """[(value, pixel), ...] of the numbers written on each axis."""
    axes = page.evaluate("""() => ["x", "y"].map((a) => {
      const scale = scatterChart.scales[a];
      return scale.ticks.map((t, i) => [String(t.label), scale.getPixelForTick(i)]);
    })""")

    def number(text):
        return float(text.rstrip("KM")) * {"K": 1e3, "M": 1e6}.get(text[-1], 1)

    return [[(number(text), px) for text, px in axis] for axis in axes]


@pytest.mark.parametrize("plot", _PLOTS)
def test_every_dot_is_where_its_city_s_numbers_say(landing, made, plot):
    """Checked against the numbers on the axes, which is what a visitor reads."""
    page = landing(DESKTOP)
    _choose(page, plot)
    expected = _plotted(made, plot)
    drawn = page.evaluate("""() => {
      const dots = scatterChart.getDatasetMeta(0).data;
      return scatterChart.data.datasets[0].data.map((d, i) =>
        [d.city.city_id, dots[i].x, dots[i].y]);
    }""")
    assert {d[0] for d in drawn} == expected.keys() and len(drawn) >= 900
    if plot == "size":
        heights = [y for _, _, y in drawn]
        assert max(heights) - min(heights) > 120, "the ages do not share the area's top"
    scales = {
        "spread": (math.sqrt, math.sqrt),
        "years": (math.log10, float),
        "size": (math.log10, math.sqrt),
        "roadAge": (math.sqrt, math.sqrt),
    }.get(plot, (float, float))
    for axis, (scale, ticks) in enumerate(zip(scales, _ticks(page), strict=True)):
        assert len(ticks) >= 3
        (low, at_low), (high, at_high) = ticks[0], ticks[-1]
        per = (at_high - at_low) / (scale(high) - scale(low))
        for value, px in ticks:
            assert px == pytest.approx(at_low + (scale(value) - scale(low)) * per, abs=0.6)
        for city, *at in drawn:
            want = at_low + (scale(expected[city][axis]) - scale(low)) * per
            assert at[axis] == pytest.approx(want, abs=0.6), (city, axis, expected[city])


_DASHED_LINE = """() => {
  const { ctx } = scatterChart, line = [];
  let dash = false, after = false;
  const spy = (name, note) => {
    ctx[name] = function (...args) {
      note(args);
      return CanvasRenderingContext2D.prototype[name].apply(this, args);
    };
  };
  spy("setLineDash", ([d]) => { dash = d.length > 0; });
  spy("moveTo", (at) => { if (dash) line.push(at); });
  spy("lineTo", (at) => { if (dash) line.push(at); });
  spy("restore", () => { dash = false; });
  spy("arc", () => { after ||= line.length > 0; });
  scatterChart.draw();
  for (const name of ["setLineDash", "moveTo", "lineTo", "restore", "arc"]) delete ctx[name];
  return [line, after];
}"""


def test_the_line_runs_through_equal_values_under_the_dots(landing):
    page = landing(DESKTOP)
    for plot in _PLOTS:
        _choose(page, plot)
        dashed, dots_after = page.evaluate(_DASHED_LINE)
        if plot in ("years", "size"):
            assert dashed == []
            continue
        (x0, y0), (x1, y1) = dashed
        assert dots_after and x1 - x0 > 150
        ends = page.evaluate("() => ['x', 'y'].map((a) => scatterChart.scales[a].max)")
        assert ends[0] == ends[1], (plot, "both axes end at one value")
        across, up = (dict(axis) for axis in _ticks(page))
        assert len(across.keys() & up.keys()) >= 3
        for value in across.keys() & up.keys():
            on_line = y0 + (across[value] - x0) * (y1 - y0) / (x1 - x0)
            assert up[value] == pytest.approx(on_line, abs=0.6), (plot, value)

    # Zoomed in on one side of it, it ends where the plot does.
    for across, up in ((0.8, 0.5), (0.2, 0.5)):
        _choose(page, "roads")
        _zoom(page, across, up, 3)
        (x0, y0), (x1, y1) = page.evaluate(_DASHED_LINE)[0]
        area = page.evaluate("() => scatterChart.chartArea")
        assert x1 - x0 > 20
        for x, y in ((x0, y0), (x1, y1)):
            assert area["left"] - 1 <= x <= area["right"] + 1
            assert area["top"] - 1 <= y <= area["bottom"] + 1


def _zoom(page, across, up, steps):
    """Turn the wheel over a place in the plot, given as shares of its area."""
    box = page.locator("#cityScatter").bounding_box()
    area = page.evaluate("() => scatterChart.chartArea")
    page.mouse.move(
        box["x"] + area["left"] + across * area["width"],
        box["y"] + area["bottom"] - up * area["height"],
    )
    for _ in range(steps):
        page.mouse.wheel(0, -120)
        page.wait_for_timeout(80)


@pytest.mark.parametrize("steps", [3, 5, 12, 30])
def test_a_zoomed_axis_has_only_round_numbers(landing, steps):
    page = landing(DESKTOP)
    _choose(page, "years")
    _zoom(page, 0.5, 0.5, steps)
    years = [value for value, _ in _ticks(page)[1]]
    assert len(years) >= 3 and all(value % 1 == 0 for value in years), years
    _choose(page, "roads")
    _zoom(page, 0.5, 0.5, steps)
    for axis in _ticks(page):
        values = [value for value, _ in axis]
        assert len(values) >= 3, values
        in_steps = [value / (values[1] - values[0]) for value in values]
        assert in_steps == pytest.approx([round(n) for n in in_steps], abs=1e-3), values


def _room_between_numbers(page):
    """Pixels between neighbours on the bottom axis, from what the chart really draws."""
    return page.evaluate("""() => {
      const { ctx, scales: { x } } = scatterChart;
      const drawn = [];
      const fillText = ctx.fillText;
      ctx.fillText = function (text, at, ...rest) {
        // The axis moves the origin to each number and centers the text on it.
        const middle = (ctx.getTransform().e / devicePixelRatio) + at;
        const top = ctx.getTransform().f / devicePixelRatio + (rest[0] ?? 0);
        if (x.ticks.some((t) => t.label === text) && top > x.top) {
          drawn.push([middle, ctx.measureText(text).width]);
        }
        return fillText.call(this, text, at, ...rest);
      };
      scatterChart.draw();
      delete ctx.fillText;
      if (drawn.length !== x.ticks.length) throw new Error(`${drawn.length} numbers drawn`);
      return drawn.slice(1).map(([at, width], i) =>
        at - drawn[i][0] - (width + drawn[i][1]) / 2);
    }""")


@pytest.mark.parametrize("plot", ["years", "size"])
@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=_ids)
def test_a_zoomed_axis_writes_no_number_over_another(landing, viewport, plot):
    page = landing(viewport)
    if viewport == PHONE:
        page.locator("#map-panel-toggle").click()
        _settle(page)
    finer = 0
    for across in (0.1, 0.5, 0.9):
        _choose(page, "roads")
        _choose(page, plot)
        _middle(page, "#cityScatter")  # in view
        assert min(_room_between_numbers(page)) >= 2
        for notch in range(8):
            _zoom(page, across, 0.5, 1)
            numbers = [value for value, _ in _ticks(page)[0]]
            powers = all(math.log10(value) % 1 == 0 for value in numbers)
            assert len(numbers) >= (2 if powers else 3), numbers
            assert min(_room_between_numbers(page)) >= 2, (across, notch, numbers)
            finer += not powers
    assert finer >= 5, "never zoomed in between two powers of ten"

    # Further in, each number keeps the digits that tell it from the next.
    page.evaluate("() => scatterChart.zoomScale('x', { min: 12100, max: 12900 }, 'none')")
    numbers = [value for value, _ in _ticks(page)[0]]
    assert len(numbers) >= 3 and all(12100 <= value <= 12900 for value in numbers), numbers
    assert len(set(numbers)) == len(numbers), numbers
    assert min(_room_between_numbers(page)) >= 2


def test_a_zoomed_axis_still_has_numbers_on_it(landing):
    page = landing(DESKTOP)
    box = page.locator("#cityScatter").bounding_box()
    across, up = (dict(axis) for axis in _ticks(page))
    page.mouse.move(box["x"] + (across[1] + across[2]) / 2, box["y"] + (up[1] + up[2]) / 2)
    shown = "() => scatterChart.scales.x.max ** 2 - scatterChart.scales.x.min ** 2"
    for _ in range(40):
        if page.evaluate(shown) < 0.8:
            break
        page.mouse.wheel(0, -120)
        page.wait_for_timeout(60)
    assert page.evaluate(shown) < 0.8
    area = page.evaluate("() => scatterChart.chartArea")
    sides = [(area["left"], area["right"]), (area["top"], area["bottom"])]
    for axis, (start, end) in zip(_ticks(page), sides, strict=True):
        values = [value for value, px in axis if start - 1 <= px <= end + 1]
        assert len(values) >= 3 and len(set(values)) == len(values), axis


@pytest.mark.parametrize(
    "plot, lines",
    [
        ("spread", ["Median age: 8.5 years", "Oldest tenth: 8.5 years"]),
        ("size", ["City size: 100000.0 km²", "Median age: 8.5 years"]),
        (
            "roadAge",
            [
                "Main roads, age: 12.3 years",
                "Residential streets, age: 18.0 years",
                "Street coverage: 38.4%",
            ],
        ),
    ],
)
def test_a_dot_says_its_values_and_what_colors_it(landing, plot, lines):
    page = landing(DESKTOP)
    _choose(page, plot)
    page.mouse.move(*_plot_dot(page, LONELY["name"]))
    page.wait_for_function("(n) => highlightedCity?.city === n", arg=LONELY["name"])
    body = page.evaluate("() => scatterChart.tooltip.body[0].lines")
    assert body[0].startswith(LONELY["name"]) and body[1:] == lines
    if plot in ("spread", "size"):
        # No axis shows it once the map is colored by something else.
        page.locator('input[name="metric"][value="coverage"]').check()
        page.mouse.move(700, 850)
        page.mouse.move(*_plot_dot(page, LONELY["name"]))
        page.wait_for_function("() => scatterChart.tooltip.body?.[0].lines.length === 4")
        assert page.evaluate("() => scatterChart.tooltip.body[0].lines[3]").startswith("Coverage: ")
    page.mouse.move(700, 850)
    page.wait_for_function("() => highlightedCity === null")
    page.locator("#cityScatter").focus()
    page.keyboard.press("Home")
    for _ in range(3):
        page.keyboard.press("ArrowRight")
    # What a screen reader hears is what the tooltip shows.
    heard, body = page.evaluate("""() => [document.getElementById("plot-status").textContent,
      scatterChart.tooltip.body[0].lines.join(", ")]""")
    assert heard == body and len(heard) > 30


@pytest.mark.parametrize("provider", ["KartaView", "Mapillary"])
def test_a_third_provider_s_coverage_has_its_name_on_it(landing, provider):
    page = landing(DESKTOP, f"?metric=streets&provider={provider.lower()}")
    _choose(page, "providers")
    page.locator("#cityScatter").focus()
    page.keyboard.press("Home")
    lines = page.evaluate("() => scatterChart.tooltip.body[0].lines.map((l) => l.split(':')[0])")
    extra = ["KartaView street coverage"] if provider == "KartaView" else []
    assert lines[1:] == ["Google 360°", "Mapillary 360°", *extra]


def test_the_plot_says_what_it_is_and_how_many_cities_it_has(landing, made):
    page = landing(DESKTOP)
    page.locator("#plot-info").click()
    total = len(made["cities.json.gz"]["cities"])
    for plot, nouns in (
        ("spread", "oldest tenth against median age"),
        ("size", "median age against city size"),
        ("roadAge", "age on residential streets against age on main roads"),
    ):
        _choose(page, plot)
        n = len(_plotted(made, plot))
        name = page.locator("#cityScatter").get_attribute("aria-label")
        assert name.startswith(f"Scatter plot: {nouns}, {n:,} cities. ")
        expect(page.locator("#plot-help")).to_contain_text(
            f"{n:,} of {total:,} cities have a value."
        )


def test_the_page_s_controls_say_what_it_shows_after_back(landing):
    """A browser puts back what its controls said, and the page starts again."""
    page = landing(DESKTOP)
    page.locator('input[name="provider"][value="mapillary"]').check()
    page.locator('input[name="metric"][value="coverage"]').check()
    _choose(page, "years")
    page.locator('.legend-column[data-bucket="3"]').click()
    page.locator("#city-search-input").fill("made")
    shown = """() => ({
      plot: [document.getElementById("plot-select").value, currentPlot()],
      metric: [document.querySelector("input[name=metric]:checked").value, currentMetric],
      provider: [document.querySelector("input[name=provider]:checked").value, currentProvider],
      axis: [scatterChart.options.scales.x.title.text, PLOTS[currentPlot()].x.title],
      search: document.getElementById("city-search-input").value,
      sliders: ["lo", "hi"].map((end) => document.getElementById(`legend-slider-${end}`).value),
      filter: filterRange,
    })"""
    before = page.evaluate(shown)
    page.evaluate("() => { window.stillHere = true; }")
    page.get_by_role("link", name="Grid").click()
    page.wait_for_url("**/grid.html")
    page.go_back()
    page.wait_for_function("() => typeof scatterChart !== 'undefined' && scatterChart !== null")
    page.wait_for_timeout(300)
    assert not page.evaluate("() => window.stillHere"), "kept whole, and nothing was put back"
    after = page.evaluate(shown)
    for control in ("plot", "metric", "provider", "axis"):
        said, is_so = after[control]
        assert said == is_so, control
    assert after["metric"] == ["coverage"] * 2 and after["provider"] == ["mapillary"] * 2
    assert after["search"] == ""
    assert after["filter"] == before["filter"] and after["sliders"] == before["sliders"]


def test_an_open_city_keeps_its_ring_on_the_next_plot(landing):
    page = landing(DESKTOP)
    page.evaluate(
        "(n) => openCityPopup(mapRectangles.find((r) => r.city.city === n))", LONELY["name"]
    )
    ringed = "() => scatterChart.getActiveElements()[0]?.element.$context.raw.city.city"
    page.wait_for_function(f"(n) => ({ringed})() === n", arg=LONELY["name"])
    _choose(page, "years")
    assert page.evaluate(ringed) == LONELY["name"]


@every_viewport
def test_the_plot_s_head_fits_with_its_text_open_or_closed(landing, viewport):
    page = landing(viewport)
    if page.locator("#map-panel.collapsed").count():
        page.locator("#map-panel-toggle").click()
        _settle(page)
    if page.locator("#chart-drawer-toggle:visible").count() and not (
        page.locator("#cityScatter").is_visible()
    ):
        page.locator("#chart-drawer-toggle").click()
    for is_open in (False, True):
        if is_open:
            page.locator("#plot-info").click()
        for plot in _PLOTS:
            _choose(page, plot)
            _settle(page)
            _assert_laid_out(page, (plot, is_open))
            boxes, outside, room = page.evaluate("""() => {
              const box = (e) => {
                const r = e.getBoundingClientRect();
                return [r.left, r.top, r.right, r.bottom];
              };
              const whole = box(document.querySelector(".chart-container"));
              const parts = [...document.querySelectorAll(
                ".chart-head > *, #plot-help, #cityScatter")].filter((e) => e.checkVisibility());
              const select = document.getElementById("plot-select");
              const style = getComputedStyle(select);
              const ctx = document.createElement("canvas").getContext("2d");
              ctx.font = `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
              return [
                parts.map((e) => [e.id, box(e)]),
                parts.filter((e) => box(e)[0] < whole[0] || box(e)[2] > whole[2]
                  || (e !== select && e.scrollWidth > e.clientWidth + 1)).map((e) => e.id),
                select.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)
                  - ctx.measureText(select.selectedOptions[0].text).width,
              ];
            }""")
            assert outside == [] and room >= 0, (plot, room)
            assert ("plot-help" in dict(boxes)) == is_open
            for (a, box_a), (b, box_b) in itertools.combinations(boxes, 2):
                assert not _overlap(box_a, box_b), (plot, a, b)


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=_ids)
def test_what_a_plot_shows_is_one_button_away(landing, viewport):
    page = landing(viewport)
    if viewport is PHONE:
        page.locator("#map-panel-toggle").click()
        _settle(page)
    button = page.get_by_role("button", name="What the plot shows")
    text = page.locator("#plot-help")
    expect(text).to_be_hidden()
    expect(page.locator("#cityScatter")).to_have_attribute("aria-describedby", "plot-help")
    button.click()
    expect(text).to_contain_text("A tenth of the panoramas")
    expect(button).to_have_attribute("aria-expanded", "true")
    _choose(page, "years")
    expect(text).to_contain_text("available now")
    page.locator('input[name="provider"][value="mapillary"]').check()
    expect(text).to_contain_text("How many years")
    expect(text).not_to_contain_text("available now")
    # Both texts open: Escape closes the one the focus is beside, and only that.
    page.locator("#info-toggle").click()
    button.focus()
    page.keyboard.press("Escape")
    expect(text).to_be_hidden()
    expect(button).to_be_focused()
    expect(button).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#provider-help")).to_be_visible()
    if viewport is DESKTOP:
        # Out of sight with the plot closed, it is not what Escape closes.
        button.click()
        toggle = page.locator("#chart-drawer-toggle")
        toggle.click()
        toggle.focus()
        page.keyboard.press("Escape")
        expect(toggle).to_be_focused()
        toggle.click()
        expect(text).to_be_visible()


def test_a_plot_without_a_city_says_so(landing, made):
    empty = copy.deepcopy(made)
    for walk in empty["streetwalks.json.gz"]["walks"]:
        for road in walk["coverage_by_highway"].values():
            road["median_covered_age_years"] = None
    for city in empty["cities.json.gz"]["cities"]:
        del city["providers"]["panoramax"]
    page = landing(DESKTOP, "?metric=streets", served=empty)
    note, canvas = page.get_by_text("No cities to plot"), page.locator("#cityScatter")
    expect(note).to_be_hidden()
    _choose(page, "roadAge")
    expect(note).to_be_visible()
    expect(canvas).to_be_hidden()
    _choose(page, "roads")
    expect(note).to_be_hidden()
    expect(canvas).to_be_visible()
    page.locator('input[name="provider"][value="panoramax"]').check()
    expect(note).to_be_visible()
    expect(canvas).to_be_hidden()
    page.locator('input[name="provider"][value="gsv"]').check()
    expect(canvas).to_be_visible()


@pytest.mark.parametrize("zero", [30, 20])
def test_a_pile_of_cities_at_zero_is_counted(landing, made, zero):
    piled = copy.deepcopy(made)
    walks = piled["streetwalks.json.gz"]["walks"]
    for i, walk in enumerate(walks):
        at_zero = i // 4 % 10 < zero / 10  # four walks a city, one per provider
        for road in walk["coverage_by_highway"].values():
            road["length_km"] = 10
            road["length_km_covered"] = 0 if at_zero else 5
        walk["coverage_pct_by_length"] = 0 if at_zero else 50
    page = landing(DESKTOP, "?metric=streets", served=piled)
    pile = page.locator("#plot-pile")
    if zero < 25:
        expect(pile).to_be_hidden()
        return
    expect(pile).to_be_visible()
    n, of = (int(part.replace(",", "")) for part in re.findall(r"[\d,]+(?=\s)", pile.inner_text()))
    assert of == len(walks) // 4 and n == pytest.approx(of * zero / 100, abs=10)
    box, plot = page.evaluate("""() => {
      const r = document.getElementById("plot-pile").getBoundingClientRect();
      const c = scatterChart.canvas.getBoundingClientRect(), a = scatterChart.chartArea;
      return [[r.left, r.top, r.right, r.bottom],
              [c.left + a.left, c.top + a.top, c.left + a.right, c.top + a.bottom]];
    }""")
    assert box[0] >= plot[0] and box[1] >= plot[1] and box[2] <= plot[2] and box[3] <= plot[3]
    page.mouse.move(1290, 750)
    page.mouse.wheel(0, -300)
    reset = page.get_by_role("button", name="Reset zoom")
    expect(reset).to_be_visible()
    expect(pile).to_be_hidden()
    reset.click()
    expect(pile).to_be_visible()
    _choose(page, "providers")
    expect(pile).to_be_hidden()


def test_the_page_of_526_closes_its_plot_with_this_stylesheet_too(landing):
    """A browser can have that page and its scripts cached, and fetch this file."""
    page = landing(DESKTOP)
    page.evaluate("""() => {
      document.getElementById("plot-select").outerHTML =
        '<fieldset id="scatter-toggle" class="seg"><label>City size</label></fieldset>';
      document.getElementById("plot-info").remove();
      document.getElementById("plot-help").remove();
    }""")
    assert page.locator("#scatter-toggle").bounding_box()["width"] > 200, "the rest of the row"
    page.locator("#chart-drawer-toggle").click()
    box = page.locator(".chart-container").bounding_box()
    assert box["width"] <= 44 and box["height"] <= 44


def test_the_plot_s_tooltip_names_one_city_however_many_are_there(landing):
    page = landing(DESKTOP)
    x, y, crowd = page.evaluate("""() => {
      const dots = scatterChart.getDatasetMeta(0).data;
      const box = scatterChart.canvas.getBoundingClientRect();
      // Three cities with the same numbers: none is nearer than the others.
      const { data } = scatterChart.data.datasets[0];
      for (const i of [1, 2]) Object.assign(data[i], { x: data[0].x, y: data[0].y });
      scatterChart.update("none");
      const same = dots.filter((d) => d.x === dots[0].x && d.y === dots[0].y).length;
      return [box.left + dots[0].x, box.top + dots[0].y, same];
    }""")
    page.mouse.move(x, y)
    page.wait_for_function("() => highlightedCity !== null")
    assert crowd > 1
    assert page.evaluate("() => scatterChart.tooltip.dataPoints.length") == 1
    assert page.evaluate("() => scatterChart.tooltip.body.length") == 1


def test_closed_the_plot_is_one_named_button(landing):
    page = landing(DESKTOP)
    button = page.get_by_role("button", name="Scatter plot")
    button.click()
    box = page.locator(".chart-container").bounding_box()
    assert box["width"] <= 44 and box["height"] <= 44
    expect(button.locator(".chart-icon")).to_be_visible()
    expect(button).to_have_attribute("aria-expanded", "false")


def test_a_click_on_a_dot_goes_to_its_city(landing):
    page = landing(DESKTOP)
    page.mouse.click(*_plot_dot(page, LONELY["name"]))
    expect(page.locator(".leaflet-popup-content h3")).to_contain_text(LONELY["name"])
    _assert_popup_in_the_open(page, "from the plot")


@pytest.mark.parametrize("plot", ["spread", "roadAge"])
def test_a_tap_on_a_dot_shows_its_city_and_the_next_one_goes_there(landing, plot):
    page = landing(PHONE)
    page.locator("#map-panel-toggle").click()
    _settle(page)
    _choose(page, plot)
    _middle(page, "#cityScatter")
    _settle(page)
    name = LONELY["name"]
    page.evaluate("() => map.setView([-45, 120], 4, { animate: false })")
    page.touchscreen.tap(*_plot_dot(page, name))
    page.wait_for_function("(n) => highlightedCity?.city === n", arg=name)
    page.wait_for_timeout(400)
    _assert_highlight_in_the_open(page, name, away=True)
    expect(page.locator("#map-panel-toggle")).to_have_attribute("aria-expanded", "true")
    page.touchscreen.tap(*_plot_dot(page, name))
    expect(page.locator(".leaflet-popup-content h3")).to_contain_text(name)


def test_a_tapped_city_outlasts_closing_the_sheet(landing):
    page = landing(PHONE)
    page.locator("#map-panel-toggle").tap()
    _settle(page)
    _middle(page, "#cityScatter")
    _settle(page)
    page.touchscreen.tap(*_plot_dot(page, LONELY["name"]))
    page.wait_for_function("() => highlightedCity !== null")
    page.locator("#map-panel-toggle").tap()
    _settle(page)
    _assert_highlight_in_the_open(
        page,
        LONELY["name"],
        away=page.evaluate(
            "() => !map.getBounds().contains(toLatLngBounds(highlightedCity.bounds).getCenter())"
        ),
    )


def test_the_keyboard_steps_through_the_plot(landing):
    page = landing(DESKTOP)
    page.locator('.legend-column[data-bucket="3"]').click()
    canvas = page.locator("#cityScatter")
    canvas.focus()
    page.keyboard.press("ArrowRight")
    city = "() => scatterChart.getActiveElements()[0].element.$context.raw.values"
    first = page.evaluate(city)
    page.keyboard.press("ArrowRight")
    second = page.evaluate(city)
    assert first <= second and int(first[0]) == int(second[0]) == 3, "inside the filter"
    name = page.evaluate("() => getCityLabel(highlightedCity)")
    expect(page.locator("#plot-status")).to_contain_text(name)
    expect(page.locator("#city-highlight .city-name")).to_have_text(name)
    page.keyboard.press("ArrowLeft")
    assert page.evaluate(city) == first
    page.keyboard.press("End")
    assert page.evaluate(city)[0] >= second[0]
    page.keyboard.press("Enter")
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    page.keyboard.press("Escape")
    canvas.focus()
    page.keyboard.press("Home")
    page.keyboard.press("Tab")
    assert page.evaluate("() => highlightedCity") is None


# ── What the panels are made of ───────────────────────────────────────────────

_FLOATING = ["#map-panel", "#city-search-input", ".leaflet-control-zoom", ".chart-container"]


def test_text_controls_and_rings_keep_their_contrast_on_a_translucent_panel(landing):
    """Over black and over white, the darkest and lightest a map can be behind it."""
    page = landing(DESKTOP)
    page.mouse.click(*_city_point(page, LONELY["name"]))
    expect(page.locator(".leaflet-popup-content")).to_be_visible()
    surfaces, tokens = page.evaluate(
        """(parts) => {
          const rgba = (css) => {
            const ctx = document.createElement("canvas").getContext("2d");
            ctx.fillStyle = css;
            const hex = ctx.fillStyle;
            if (!hex.startsWith("#")) return hex.match(/[\\d.]+/g).map(Number);
            return [...hex.slice(1).match(/../g).map((h) => parseInt(h, 16)), 1];
          };
          const token = (name) => rgba(cssToken(name));
          return [
            [...parts, ".leaflet-popup-content-wrapper"].map((p) => {
              const s = getComputedStyle(document.querySelector(p));
              return [p, rgba(s.backgroundColor), s.backdropFilter];
            }),
            { text: ["--ink", "--ink-muted", "--link", "--change-added", "--change-removed",
                     "--change-redated"].map(token),
              marks: ["--line-control", "--focus"].map(token),
              well: token("--well") },
          ];
        }""",
        _FLOATING,
    )

    def over(top, below):
        return [t * top[3] + b * (1 - top[3]) for t, b in zip(top, below, strict=False)]

    def luminance(rgb):
        linear = [
            c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
            for c in (v / 255 for v in rgb[:3])
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    def contrast(a, b):
        low, high = sorted((luminance(a), luminance(b)))
        return (high + 0.05) / (low + 0.05)

    assert len({tuple(s[1]) for s in surfaces}) == 1, "one surface for all of them"
    for part, surface, blur in surfaces:
        assert 0.7 < surface[3] < 0.95 and "blur" in blur, part
        for map_tone in ([0, 0, 0], [255, 255, 255]):
            ground = over(surface, map_tone)
            for color in tokens["text"]:
                assert contrast(color, ground) >= 4.5, (part, color, map_tone)
            for color in tokens["marks"]:
                assert contrast(color, ground) >= 3, (part, color, map_tone)
        # An option's label stands in a darker trough.
        assert contrast(tokens["text"][0], over(tokens["well"], over(surface, [0, 0, 0]))) >= 4.5


def test_less_transparency_is_none(landing):
    page = landing(DESKTOP)
    cdp = page.context.new_cdp_session(page)
    cdp.send(
        "Emulation.setEmulatedMedia",
        {"features": [{"name": "prefers-reduced-transparency", "value": "reduce"}]},
    )
    for part in _FLOATING:
        background, blur = page.locator(part).evaluate(
            "(e) => [getComputedStyle(e).backgroundColor, getComputedStyle(e).backdropFilter]"
        )
        assert background.startswith("rgb(") and blur == "none", part
