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
    for i, age in enumerate([1, *ages]):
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
            latest["panorama_counts"]["unique_panos"] = 10 ** (1 + i % 6)
            latest["search_area_km2"] = 10 ** (i % 4)
            for stats in ("all_panos_age_stats", "google_panos_age_stats"):
                if stats in latest:
                    latest[stats]["median_pano_age_years"] = None if age is None else age + 0.5
        made.append(city)
        # One in ten is not walked yet, which the street metric fades.
        if i % 10:
            made_walks.append({**alpha_walk, "city_id": city["city_id"]})
    cities["cities"] = made
    walks["walks"] = made_walks
    return {"cities.json.gz": cities, "streetwalks.json.gz": walks}


@pytest.fixture(scope="session")
def payloads():
    return {
        name: gzip.compress(json.dumps(body).encode(), 1)
        for name, body in _production_payloads().items()
    }


@pytest.fixture
def landing(browser, base_url, payloads):  # noqa: F811
    """Return ``open(viewport, query="", **context)``: the loaded overview page.

    ``fixture=True`` serves the committed four-city fixture instead, ``setup``
    is called with the browser context before the page opens, and ``drawn=False``
    returns without waiting for the cities. Teardown fails the test on any
    console or page error.
    """
    contexts, errors = [], []

    def open_page(viewport, query="", *, fixture=False, setup=None, drawn=True, **options):
        width, height, touch = viewport
        context = browser.new_context(
            viewport={"width": width, "height": height},
            has_touch=touch,
            is_mobile=touch,
            **options,
        )
        contexts.append(context)

        def serve(route):
            name = route.request.url.split("/data/")[-1].split("?")[0]
            path = os.path.join(FIXTURE_DIR, name)
            body = None if fixture else payloads.get(name)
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
        if not fixture:
            # The guards: what the small fixture cannot show.
            n, buckets, empty = page.evaluate("""() => {
              const c = [...document.querySelectorAll("#legend button.legend-item")];
              return [mapRectangles.length, c.length,
                      c.filter((b) => b.textContent.includes("no cities")).length];
            }""")
            assert n >= 1000
            if "metric=" not in query:
                assert buckets >= 20 and empty >= 1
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
    if viewport in (PHONE_SIDEWAYS, LAPTOP, DESKTOP, LARGE):
        assert shown == total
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


# ── The legend ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("viewport", [PHONE_SIDEWAYS, TABLET_SIDEWAYS], ids=_ids)
def test_the_whole_strip_legend_fits_the_panel_at_once(landing, viewport):
    page = landing(viewport)
    if page.locator("#map-panel.collapsed").count():
        page.locator("#map-panel-toggle").click()
        _settle(page)
    # scrollIntoView also moves a box a person cannot scroll.
    scroller = page.locator("#map-panel .panel-scroll")
    assert scroller.evaluate("(e) => getComputedStyle(e).overflowY") == "auto"
    top, bottom, view_top, view_bottom = page.evaluate("""() => {
      const strip = document.querySelector(".legend-strip"); // columns, axis and slider
      strip.scrollIntoView({ block: "end" });
      const s = strip.getBoundingClientRect();
      const v = strip.closest(".panel-scroll").getBoundingClientRect();
      return [s.top, s.bottom, Math.max(v.top, 0), Math.min(v.bottom, innerHeight)];
    }""")
    assert view_top - 0.5 <= top and bottom <= view_bottom + 0.5


def test_every_bucket_has_a_swatch_and_every_city_a_bar(landing):
    """Empty buckets included, or the ramp has gaps; one city must still show."""
    page = landing(LAPTOP)
    columns = page.evaluate("""() => [...document.querySelectorAll(".legend-column")].map((c) => [
      c.textContent.replace(/\\s+/g, " ").trim(),
      c.querySelector(".legend-swatch").getBoundingClientRect().height,
      c.querySelector(".legend-bar").getBoundingClientRect().height,
    ])""")
    assert len(columns) == 21  # 0 to 20 years
    for text, swatch, bar in columns:
        assert swatch >= 12, text
        assert (bar == 0) == ("no cities" in text), (text, bar)
        assert bar == 0 or bar >= 2, (text, bar)
    assert any("(1 city)" in text for text, _, _ in columns)

    # Pointing at a bucket reads out its own count; leaving restores the total.
    count = page.locator("#legend-filter-count")
    expect(count).to_have_text(f"{sum(AGE_COUNTS.values()) + NO_AGE + 1:,} cities")
    page.locator('.legend-column[data-bucket="3"]').hover()
    expect(count).to_have_text("3 years: 35 cities")
    page.mouse.move(700, 400)
    expect(count).to_contain_text("1,")
    page.locator('.legend-column[data-bucket="4"]').focus()
    expect(count).to_have_text("4 years: 32 cities")
    page.locator('.legend-column[data-bucket="3"]').click()
    expect(page.locator(".panel-count")).to_contain_text("35 of 1,")


def test_freshness_is_five_labelled_rows(landing):
    page = landing(LAPTOP, "?metric=freshness")
    rows = page.locator("button.legend-row")
    expect(rows).to_have_count(5)
    for i, label in enumerate(
        ["Last 3 months", "3–6 months", "6–12 months", "1–1.5 years", "Over 1.5 years"]
    ):
        expect(rows.nth(i)).to_contain_text(label)
        assert rows.nth(i).evaluate("(r) => r.getBoundingClientRect().width") > 200
    expect(page.locator(".legend-column")).to_have_count(0)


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
    expect(toggle.locator(".panel-count")).to_contain_text("cities")
    expect(toggle.locator(".ramp-end").nth(0)).to_have_text("0")
    expect(toggle.locator(".ramp-end").nth(1)).to_have_text("20 yr")
    for part in (".panel-title", ".panel-count", ".ramp-strip"):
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


@pytest.mark.parametrize("viewport", [PHONE, LAPTOP], ids=_ids)
def test_touch_and_keyboard_users_can_read_what_each_option_means(landing, viewport):
    """The chosen option's description is text, and names follow the choice."""
    page = landing(viewport)
    if viewport is PHONE:
        page.locator("#map-panel-toggle").click()
    expect(page.locator("#provider-help")).to_contain_text("Google Street View metadata")
    page.locator('input[name="provider"][value="mapillary"]').check()
    expect(page.locator("#provider-help")).to_contain_text("Mapillary")
    page.locator('input[name="metric"][value="freshness"]').check()
    expect(page.locator("#metric-help")).to_contain_text("How recently")
    for group in ("provider", "metric"):
        field = page.locator(f"#{group}-toggle")
        assert field.get_attribute("aria-describedby") == f"{group}-help"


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


@pytest.mark.parametrize(
    "viewport", [NARROWEST, *[v for v in VIEWPORTS if v != NARROWEST]], ids=_ids
)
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
      const city = lastHighlightedCity && mapRectangles.find((r) => r.city === lastHighlightedCity);
      const at = map.latLngToContainerPoint(city.getCenter());
      const below = box.top > at.y;
      return [Math.abs((below ? tip.top : tip.bottom) - at.y),
              Math.abs(below ? box.top - tip.bottom : tip.top - box.bottom),
              Math.abs((tip.left + tip.right) / 2 - at.x)];
    }""")
    assert gap[0] <= 10 and gap[1] <= 2 and gap[2] <= 2, gap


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


# ── City footprints ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("viewport", [PHONE, LAPTOP], ids=_ids)
def test_every_city_is_big_enough_to_see_at_the_first_view(landing, viewport):
    page = landing(viewport)
    smallest, drawn = page.evaluate("""() => {
      // A city out of the view is not drawn until the map moves to it.
      const view = map.getBounds();
      const boxes = mapRectangles.filter((r) => view.contains(r.getBounds()))
        .map((r) => r.getElement().getBoundingClientRect());
      return [Math.min(...boxes.map((b) => Math.min(b.width, b.height))), boxes.length];
    }""")
    assert drawn > 500
    # The inner half of the 1px outline takes 1px of the 4px of colour's room.
    assert smallest >= 4.9


_FILL_JS = """(name) => mapRectangles.find((r) => r.city.city === name).options.fillOpacity"""


def test_a_small_city_is_never_fainter_than_its_baseline(landing):
    page = landing(LAPTOP)
    name = LONELY["name"]
    assert page.evaluate(_FILL_JS, name) == 0.9
    page.mouse.move(*_city_point(page, name))
    page.wait_for_function("() => lastHighlightedCity !== null")
    assert page.evaluate(_FILL_JS, name) >= 0.9
    assert page.evaluate(_FILL_JS, "Made 7") == 0.2
    page.mouse.move(640, 760)
    page.wait_for_function("() => lastHighlightedCity === null")
    assert page.evaluate(_FILL_JS, name) == 0.9
    assert page.evaluate(_FILL_JS, "Made 7") == 0.9

    # A city nobody has walked stays in the background of the street metric.
    page.locator('input[name="metric"][value="streets"]').check()
    assert page.evaluate(_FILL_JS, "Made 10") == 0.2
    assert page.evaluate(_FILL_JS, "Made 11") == 0.9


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


def test_a_shape_zoomed_out_of_becomes_a_visible_square(landing):
    """Only the committed fixture has a per-run file to draw a shape from."""
    page = landing(LAPTOP, fixture=True)
    page.evaluate("() => map.setView([44.0015, -121], 14, { animate: false })")
    expect(page.locator(".leaflet-silhouettes-pane canvas")).to_have_count(1)
    page.evaluate("() => map.setView([44.0015, -121], 3, { animate: false })")
    expect(page.locator(".leaflet-silhouettes-pane canvas")).to_have_count(0)
    size, fill = page.evaluate("""() => {
      const r = mapRectangles.find((m) => m.city.city_id.startsWith("alpha"));
      const b = r.getElement().getBoundingClientRect();
      return [Math.min(b.width, b.height), r.options.fillOpacity];
    }""")
    assert size >= 5
    assert fill == 0.9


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
    """A city drawn at the size floor, its own rectangle on top, in a crowd."""
    return page.evaluate("""() => {
      const at = (r) => map.latLngToContainerPoint(r.getBounds().getCenter());
      const all = mapRectangles.map(at);
      for (const r of mapRectangles) {
        const p = at(r);
        const near = all.filter((q) => Math.hypot(q.x - p.x, q.y - p.y) <= 15).length;
        if (r.floored && near > 8 && document.elementFromPoint(p.x, p.y) === r.getElement()) {
          return [p.x, p.y];
        }
      }
      return null;
    }""")


def test_a_tap_on_a_crowd_zooms_in_instead_of_guessing(landing):
    page = landing(PHONE)
    point = _crowded_city_point(page)
    assert point, "precondition: a floored city on top of a crowd"
    before = page.evaluate("() => map.getZoom()")
    page.touchscreen.tap(*point)
    page.wait_for_function("(z) => map.getZoom() > z", arg=before)
    page.wait_for_timeout(400)
    expect(page.locator(".leaflet-popup-content")).to_have_count(0)
    # And it leaves no city highlighted with the rest faded.
    assert page.evaluate("() => lastHighlightedCity") is None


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
    page = landing(LAPTOP)
    charts = page.locator("#chart-drawer-body")
    expect(charts).to_be_hidden()
    assert page.evaluate(_CHARTS_KEY_JS) is None
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(charts).to_be_visible()
    assert page.evaluate(_CHARTS_KEY_JS) is None
    # A choice, once made, holds at every size.
    page.locator("#chart-drawer-toggle").click()
    assert page.evaluate(_CHARTS_KEY_JS) == "true"
    page.set_viewport_size({"width": 1280, "height": 800})
    page.set_viewport_size({"width": 1440, "height": 900})
    _settle(page)
    expect(charts).to_be_hidden()


def test_rotating_rearranges_the_page_and_keeps_the_plots_sized(landing):
    page = landing(PHONE)
    page.locator("#map-panel-toggle").click()
    page.locator("#chart-drawer-toggle").click()  # open, and so stored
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
          const c = document.getElementById("panoScatter");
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


def test_the_plots_start_closed_in_a_wide_but_low_window(landing):
    page = landing((1600, 480, False))
    page.locator("#map-panel-toggle").click()
    expect(page.locator("#chart-drawer-toggle")).to_be_visible()
    expect(page.locator("#chart-drawer-body")).to_be_hidden()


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


# ── A page older than its scripts ─────────────────────────────────────────────


def _serve_page_without_the_panel(times):
    """Stand in for a cached index.html from before the one-panel layout."""
    served = []

    def setup(context):
        def page(route):
            served.append(route.request.url)
            response = route.fetch()
            body = response.text()
            if len(served) <= times:
                body = body.replace('id="map-panel"', 'id="old-panel"')
            route.fulfill(response=response, body=body)

        context.route("**/index.html*", page)

    return served, setup


def test_an_old_cached_page_reloads_itself_once(landing):
    served, setup = _serve_page_without_the_panel(times=1)
    page = landing(PHONE, "?metric=age", setup=setup)
    assert len(served) == 2
    expect(page.locator("#loading")).to_be_hidden()
    assert page.evaluate("() => sessionStorage.length") == 0  # ready for the next time


def test_an_old_page_that_stays_old_says_so(landing):
    served, setup = _serve_page_without_the_panel(times=99)
    page = landing(PHONE, setup=setup, drawn=False)
    expect(page.locator("#loading")).to_contain_text("Please reload it")
    page.wait_for_timeout(500)
    assert len(served) == 2


# ── Keyboard ──────────────────────────────────────────────────────────────────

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
    """With a filter set, so most legend steps are faded."""
    page = landing(LAPTOP, f"?metric={metric}")
    page.locator("button.legend-item").first.click()
    dimmed = page.locator("button.legend-item.dimmed").first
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
    for part in ("map-panel-toggle", "provider", "metric", "dimmed", "chart-drawer-toggle"):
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
    size = page.locator("#city-search-input").evaluate("(e) => getComputedStyle(e).fontSize")
    assert size == "16px"
    for selector in (
        "#city-search-input",
        "#map-panel-toggle",
        ".leaflet-control-zoom-in",
        ".leaflet-control-zoom-out",
        "#city-search-reset",
        "#chart-drawer-toggle",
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
      // Exempt by name: a bucket column is as wide as the strip allows, and the
      // slider under it does the same thing. Links in a sentence are exempt in
      // WCAG 2.5.8 itself.
      .filter((e) => !e.matches(".legend-column, .leaflet-control-attribution a, #stats a"))
      .map((e) => e.outerHTML.slice(0, 80))""")
    assert small == []
    thumb = page.evaluate(
        "() => parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--thumb'))"
    )
    assert thumb >= 24


def _touch(page, *fingers, steps=10):
    """Drag fingers over the page, each a ((x, y), (x, y)) from start to end.

    Raw touches, which the browser itself turns into a scroll or a pinch. The
    protocol's ready-made gestures do nothing from Chromium 161 on.
    """
    cdp = page.context.new_cdp_session(page)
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
        cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
        page.wait_for_timeout(20)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def _middle(page, selector):
    page.locator(selector).evaluate("(e) => e.scrollIntoView({ block: 'center' })")
    box = page.locator(selector).bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


@pytest.mark.parametrize("canvas", ["#panoScatter", "#areaScatter"])
def test_a_finger_on_a_plot_scrolls_the_sheet_and_two_still_zoom(landing, canvas):
    page = landing(PHONE)
    page.locator("#map-panel-toggle").click()
    page.locator("#chart-drawer-toggle").click()
    _settle(page)
    scrolled = "() => document.querySelector('#map-panel .panel-scroll').scrollTop"
    # A line of text first: if a touch does not scroll there, the test is what is broken.
    for start in ("#stats", canvas):
        x, y = _middle(page, start)
        before = page.evaluate(scrolled)
        _touch(page, ((x, y), (x, y + 120)))
        page.wait_for_function(f"(from) => from - ({scrolled})() >= 80", arg=before, timeout=3000)

    x, y = _middle(page, canvas)
    key = "pano" if canvas == "#panoScatter" else "area"
    _touch(page, ((x - 20, y), (x - 80, y)), ((x + 20, y), (x + 80, y)))
    page.wait_for_function("(key) => charts[key].isZoomedOrPanned()", arg=key)
    assert page.evaluate("() => visualViewport.scale") == 1


def test_freshness_rows_are_sized_for_a_finger(landing):
    page = landing(PHONE, "?metric=freshness")
    page.locator("#map-panel-toggle").click()
    for row in page.locator("button.legend-row").all():
        assert row.bounding_box()["height"] >= 44
