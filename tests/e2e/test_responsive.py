"""The overview page at every window size, with production's shape of data (issue #526).

``test_smoke.py`` checks that features work at one size. This file checks that the
page is *laid out*: nothing covers anything else, everything is on screen, a
finger can use it, and the map opens on the data, from a 320px phone to a desktop.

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
import os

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

    ``fixture=True`` serves the committed four-city fixture instead. Teardown
    fails the test on any console or page error.
    """
    contexts, errors = [], []

    def open_page(viewport, query="", *, fixture=False, **options):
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


@every_viewport
def test_the_map_opens_on_the_data(landing, viewport):
    """At least 95% of cities are on screen and under nothing."""
    page = landing(viewport)
    chrome = page.evaluate(_CHROME_JS)
    centers = page.evaluate("""() => mapRectangles.map((r) => {
      const p = map.latLngToContainerPoint(r.getBounds().getCenter());
      return [p.x, p.y];
    })""")
    width, height = viewport[:2]
    free = [
        (x, y)
        for x, y in centers
        if 0 <= x <= width
        and 0 <= y <= height
        and not any(_overlap((x - 1, y - 1, x + 1, y + 1), box) for box in chrome.values())
    ]
    assert len(free) >= 0.95 * len(centers), f"{len(free)} of {len(centers)}"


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
    return page.evaluate(
        """(name) => {
          const rect = mapRectangles.find((r) => r.city.city === name);
          const p = map.latLngToContainerPoint(rect.getBounds().getCenter());
          return [p.x, p.y];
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
    smallest = page.evaluate("""() => Math.min(...mapRectangles.map((r) => {
      const b = r.getElement().getBoundingClientRect();
      return Math.min(b.width, b.height);
    }))""")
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
        assert page.evaluate("() => map.getMinZoom() <= 2"), what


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
