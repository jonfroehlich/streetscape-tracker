// Offline unit tests for the overview map's pure helpers (index.js). Run with
// `npm test` (Node's built-in test runner) — no network, no jsdom.
//
// index.js is a page script, not a module: it builds a Leaflet map and reads
// the URL at load time. So unlike grid.js/streets.js — which only touch the
// DOM behind a `typeof document` guard — the browser globals it uses have to
// be stubbed BEFORE the require below, not inside the tests. Everything
// stubbed here is the minimum that load needs (L.map/L.tileLayer, a window
// with a location, a document that can register a listener); the tests then
// install richer fakes per case.
//
// The shared helpers come from the real streetscape-utils.js rather than
// stubs, because two of these tests are about how index.js and
// adaptCityRecord agree on what the aggregate actually contains — a stubbed
// adapter could not disagree with them.

const test = require("node:test");
const assert = require("node:assert/strict");

// index.js reads these as browser globals; the tests also name two of them
// directly, so keep one binding of each rather than two spellings that could
// drift apart.
const streetscapeUtils = require("../streetscape-utils.js");
Object.assign(global, streetscapeUtils);
const { PROVIDERS, adaptCityRecord } = streetscapeUtils;

/** Minimal Leaflet: index.js builds a map and one tile layer at load. */
const mapStub = {
  setView() { return mapStub; },
  on() {},
  closePopup() {},
  fitBounds() {},
  attributionControl: { addAttribution() {}, removeAttribution() {} },
};
global.L = {
  Map: { extend: () => function FilledMap() { return mapStub; } },
  tileLayer: () => ({ addTo() {} }),
  svg: () => ({}),
  Rectangle: { extend: () => class {} },
};
global.window = { location: new URL("https://example.test/index.html") };
global.history = { replaceState() {} };
global.document = { addEventListener() {} };
global.Chart = class { destroy() {} };

const {
  citiesWithin,
  cityDrawOrder,
  createTooltip,
  initProviderToggle,
  layoutMode,
  legendAxisTicks,
  dotRadius,
  legendBarHeight,
  nearestCopy,
  openingCenter,
  plotSelectHtml,
  pointToward,
  popupPanPadding,
  popupSide,
  providerToggleHtml,
  sheetHeights,
  sheetRest,
  worldFillZoom,
} = require("../index.js");

// ── DOM fakes ───────────────────────────────────────────────────────────────
//
// createTooltip builds its content as an innerHTML string on a container and
// then appends two child elements, so the assertions read that string. The
// element fake carries only what the function touches.

/** @returns {Object} A stand-in for a DOM element. */
function fakeElement(tag) {
  return {
    tag,
    style: {},
    children: [],
    innerHTML: "",
    className: "",
    textContent: "",
    setAttribute() {},
    appendChild(child) {
      this.children.push(child);
    },
  };
}

/** Install a document that can create elements; returns a restore function. */
function withFakeDocument(extra = {}) {
  const previous = global.document;
  global.document = {
    addEventListener() {},
    createElement: (tag) => fakeElement(tag),
    ...extra,
  };
  return () => {
    global.document = previous;
  };
}

/** The markup of a popup's scrolling part, its first child. */
const popupHtml = (city) => createTooltip(city).children[0].innerHTML;

// ── Fixtures ────────────────────────────────────────────────────────────────
//
// Built as aggregate v3 records and run through the REAL adaptCityRecord, so
// the popup is asked exactly what the published file provides. In particular
// `unique_google_panos` is left off the blocks that do not publish it, which
// is how production cities.json.gz stores it: the key is ABSENT, not null.

/** @returns {Object} A v3 aggregate record with one provider block. */
function v3Record(provider, latest) {
  return {
    city_id: "bend--or",
    city: {
      name: "Bend",
      state: { name: "Oregon" },
      country: { name: "United States" },
      center: { lat: 44, lon: -121 },
      bounds: { min_lat: 43.9, max_lat: 44.1, min_lon: -121.4, max_lon: -121.2 },
    },
    providers: {
      [provider]: {
        latest: {
          run_date: "2026-07-05",
          search_area_km2: 25,
          coverage_rate_percent: 60,
          all_panos_age_stats: { median_pano_age_years: 4 },
          histogram_of_capture_dates_by_year: { all_panos: { counts: { 2024: 3 } } },
          data_file: { filename: "bend--or_width_5000_height_5000_step_20_2026-07-05.csv.gz" },
          json_file: { filename: "bend--or.json.gz" },
          ...latest,
        },
        runs: [],
        change: null,
      },
    },
  };
}

const GSV_CITY = () =>
  adaptCityRecord(
    v3Record("gsv", {
      panorama_counts: { unique_panos: 100, unique_google_panos: 80 },
      google_panos_age_stats: { median_pano_age_years: 3 },
      histogram_of_capture_dates_by_year: {
        google_panos: { counts: { 2024: 3 } },
        all_panos: { counts: { 2024: 4 } },
      },
    }),
    "gsv"
  );

// The #93 archival imports: a GSV run that recorded no copyright at all, so
// there is no Google subset to publish and no unique_google_panos key.
const ARCHIVAL_GSV_CITY = () =>
  adaptCityRecord(
    v3Record("gsv", {
      panorama_counts: { unique_panos: 100 },
      copyright_info_available: false,
    }),
    "gsv"
  );

const MAPILLARY_CITY = () =>
  adaptCityRecord(
    v3Record("mapillary", {
      panorama_counts: { unique_panos: 250 },
      any_imagery_coverage_rate_percent: 74.5,
    }),
    "mapillary"
  );

// A second flat-imagery provider, so the hasFlatImagery branches below are
// exercised by more than the one fixture that has always driven them. #296's
// lesson: a capability sweep that reaches a flag through a single provider's
// record tests one branch per provider, not the branch.
const PANORAMAX_CITY = () =>
  adaptCityRecord(
    v3Record("panoramax", {
      panorama_counts: { unique_panos: 135389 },
      any_imagery_coverage_rate_percent: 74.5,
    }),
    "panoramax"
  );

// --- createTooltip: the Google-panos line is a DATA test -------------------

test("createTooltip: a provider that publishes a Google subset gets the Google line", () => {
  const restore = withFakeDocument();
  try {
    const html = popupHtml(GSV_CITY());
    assert.match(html, /<dt>Panoramas<\/dt><dd>100/);
    assert.match(html, /80\.0% by Google/);
  } finally {
    restore();
  }
});

test("createTooltip: a census provider publishes no Google subset, so no Google line", () => {
  const restore = withFakeDocument();
  try {
    const html = popupHtml(MAPILLARY_CITY());
    assert.match(html, /<dt>Panoramas<\/dt><dd>250<\/dd>/);
    assert.doesNotMatch(html, /by Google/);
  } finally {
    restore();
  }
});

test("createTooltip: an archival GSV run has no Google subset either — and must not throw", () => {
  // The regression guard for "finish the job by reading hasCopyrightFilter
  // here". Copyright availability varies per RUN within GSV: nine production
  // cities (the #93 archival imports) carry copyright_info_available: false
  // and no unique_google_panos, so a flag-driven branch would reach
  // .toLocaleString() on undefined and take the whole popup down. The
  // provider IS copyright-filtered; this record is not.
  const city = ARCHIVAL_GSV_CITY();
  assert.equal(PROVIDERS[city.provider].hasCopyrightFilter, true);
  assert.equal(city.copyright_info_available, false);
  assert.equal(city.panorama_counts.unique_google_panos, undefined);

  const restore = withFakeDocument();
  try {
    const html = popupHtml(city);
    assert.match(html, /<dt>Panoramas<\/dt><dd>100/);
    assert.doesNotMatch(html, /by Google/);
  } finally {
    restore();
  }
});

// --- createTooltip: what changed since the last run -------------------------

const CHANGE = { from: "2026-07-01", panos_added: 46659, panos_removed: 46967 };
const changedPopup = (city, change) => {
  const restore = withFakeDocument();
  try {
    return popupHtml({ ...city, change });
  } finally {
    restore();
  }
};

test("createTooltip: a sampling provider shows the coverage change and no counts", () => {
  // It keeps the nearest pano per grid point, so the counts are mostly the same
  // streets sampled from another pano.
  const html = changedPopup(GSV_CITY(), { ...CHANGE, coverage_delta_pct: -0.02 });
  assert.match(html, /<dt>Since 2026-07-01<\/dt><dd>Coverage -0\.02 pct points<\/dd>/);
  assert.doesNotMatch(html, / new| removed/);
});

test("createTooltip: a sampling provider without a coverage change has no such row", () => {
  assert.doesNotMatch(changedPopup(GSV_CITY(), { ...CHANGE, capture_date_changed: 3 }), /Since/);
});

test("createTooltip: a census counts what came and went", () => {
  for (const city of [MAPILLARY_CITY(), PANORAMAX_CITY()]) {
    const html = changedPopup(city, { ...CHANGE, coverage_delta_pct: 1.5 });
    assert.match(html, /\+46,659 new/);
    assert.match(html, /−46,967 removed/);
    assert.match(html, /Coverage \+1\.50 pct points/);
    assert.match(changedPopup(city, CHANGE), /Since 2026-07-01/);
  }
});

// --- createTooltip: any-imagery and the "(360°)" suffix --------------------

test("createTooltip: the any-imagery line follows the widening, not the provider name", () => {
  const restore = withFakeDocument();
  try {
    // Mapillary: flat imagery widens the footprint, so the line appears.
    assert.match(popupHtml(MAPILLARY_CITY()), /<dt>Any imagery<\/dt><dd>74\.5%<\/dd>/);
    assert.match(popupHtml(PANORAMAX_CITY()), /<dt>Any imagery<\/dt><dd>74\.5%<\/dd>/);
    // GSV: adaptCityRecord falls the any-imagery rate back to the 360° rate,
    // so the difference is exactly zero and the line would only repeat Grid
    // Coverage.
    assert.doesNotMatch(popupHtml(GSV_CITY()), /Any imagery/);
  } finally {
    restore();
  }
});

test("createTooltip: the (360°) coverage suffix is driven by hasFlatImagery", () => {
  const restore = withFakeDocument();
  try {
    // The one label with no value to test: it says what the number EXCLUDES,
    // which is a property of the provider rather than of this record.
    assert.match(popupHtml(MAPILLARY_CITY()), /60\.0% <span class="popup-note">360°</);
    assert.match(popupHtml(PANORAMAX_CITY()), /60\.0% <span class="popup-note">360°</);
    assert.match(popupHtml(GSV_CITY()), /<dt>Coverage<\/dt><dd>60\.0%<\/dd>/);
    assert.doesNotMatch(popupHtml(GSV_CITY()), /360°/);
  } finally {
    restore();
  }
});

// --- providerToggleHtml: the radio group is the registry -------------------

test("providerToggleHtml: one radio per registered provider, exactly one checked", () => {
  const html = providerToggleHtml(PROVIDERS, "gsv");
  for (const [key, p] of Object.entries(PROVIDERS)) {
    assert.match(html, new RegExp(`value="${key}"`), key);
    assert.match(html, new RegExp(escapeRegExp(p.label)), key);
  }
  assert.equal((html.match(/<input /g) || []).length, Object.keys(PROVIDERS).length);
  assert.equal((html.match(/ checked/g) || []).length, 1);
  assert.match(html, /value="gsv" checked/);
});

test("providerToggleHtml: an unregistered provider is checkable — the defect a hardcoded pair had", () => {
  // With two hardcoded radios, ?provider=thirdparty (isKnownProvider says yes,
  // so currentProvider becomes it) left the group with NOTHING checked: a
  // keyboard user tabbing in lands on the first option and their first
  // arrow-press silently switches provider.
  const registry = {
    ...PROVIDERS,
    thirdparty: { label: "Third Party", description: "A further census provider" },
  };
  const html = providerToggleHtml(registry, "thirdparty");
  // Counted off the registry, not a literal: this test is about the LAST
  // provider being checkable, so pinning the number would just have to be
  // bumped by hand every time a real one is registered (as it was when
  // kartaview landed and the "third provider" here became the fourth).
  assert.equal((html.match(/<input /g) || []).length, Object.keys(registry).length);
  assert.equal((html.match(/ checked/g) || []).length, 1);
  assert.match(html, /value="thirdparty" checked/);
});

test("providerToggleHtml: labels are escaped, and nothing is left to a hover title", () => {
  const html = providerToggleHtml(
    { evil: { label: '<script>alert(1)</script>', description: "one" } }, "evil");
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /title=/);
});

test("every registered provider says what its data is, for the (i) text", () => {
  for (const [key, p] of Object.entries(PROVIDERS)) {
    assert.equal(typeof p.description, "string", key);
    assert.ok(p.description.length > 0, key);
  }
});

// --- initProviderToggle: renders into the fieldset, keeps the legend -------

test("initProviderToggle: appends the options after the legend and wires change events", () => {
  const inserted = [];
  const radios = [
    { value: "gsv", checked: false, addEventListener(ev, fn) { this[ev] = fn; } },
    { value: "mapillary", checked: false, addEventListener(ev, fn) { this[ev] = fn; } },
  ];
  const restore = withFakeDocument({
    getElementById: (id) =>
      id === "provider-toggle"
        ? { insertAdjacentHTML: (pos, html) => inserted.push([pos, html]) }
        : null,
    querySelectorAll: () => radios,
  });
  try {
    initProviderToggle();
    // "beforeend" so the visually-hidden <legend> — the group's accessible
    // name — is not replaced by the render.
    assert.equal(inserted.length, 1);
    assert.equal(inserted[0][0], "beforeend");
    assert.match(inserted[0][1], /name="provider"/);
    // The default provider (no ?provider=) is reflected on the live radios.
    assert.equal(radios[0].checked, true);
    assert.equal(radios[1].checked, false);
    // And each radio can drive a provider switch.
    assert.equal(typeof radios[0].change, "function");
    assert.equal(typeof radios[1].change, "function");
  } finally {
    restore();
  }
});

test("initProviderToggle: a page with no fieldset still wires whatever radios exist", () => {
  // The renderer is additive, not load-bearing: getElementById returning null
  // must not throw before the listeners are attached.
  const radios = [{ value: "gsv", checked: false, addEventListener() {} }];
  const restore = withFakeDocument({
    getElementById: () => null,
    querySelectorAll: () => radios,
  });
  try {
    initProviderToggle();
    assert.equal(radios[0].checked, true);
  } finally {
    restore();
  }
});

/** Escape a literal string for use inside a RegExp. */
function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

// ── Layout and map geometry (issue #526) ───────────────────────────────────

/** A media-query test for a window of this size, reading index.js's own syntax. */
const windowOf = (width, height) => (query) => {
  const [, side, op, px] = query.match(/^\((width|height) (<=|<) (\d+)px\)$/);
  const value = { width, height }[side];
  return op === "<" ? value < Number(px) : value <= Number(px);
};

test("layoutMode: the narrowest rule wins, and short beats wide", () => {
  for (const [width, height, mode] of [
    [320, 568, "sheet"], [700, 1000, "sheet"], [600, 400, "sheet"],
    [701, 1000, "side"], [1024, 768, "side"], [1099, 501, "side"],
    [844, 390, "short"], [1100, 500, "short"], [1920, 400, "short"],
    [1100, 501, "wide"], [1920, 1080, "wide"],
  ]) {
    assert.equal(layoutMode(windowOf(width, height)), mode, `${width}x${height}`);
  }
});

const box = (left, top, right, bottom) => ({ left, top, right, bottom });

const header = box(0, 0, 1280, 44);

test("popupPanPadding: on a phone, between the top controls and the sheet", () => {
  const padding = popupPanPadding({
    mode: "sheet",
    size: { width: 360, height: 740 },
    chrome: {
      header, search: box(12, 52, 348, 96),
      zoom: box(200, 104, 348, 148),
      panel: box(0, 670, 360, 740),
      attribution: box(0, 650, 360, 670),
      charts: null,
    },
  });
  assert.deepEqual(padding.topLeft, [12, 160]);
  assert.deepEqual(padding.bottomRight, [12, 102]);
  // Leaflet adds 44px beside the content and 70px above and below it.
  assert.equal(padding.maxWidth, 360 - 24 - 44);
  assert.equal(padding.maxHeight, 740 - 160 - 102 - 70);
});

test("popupPanPadding: on a desktop, between the panel, the zoom bar and the charts", () => {
  const chrome = {
    header, search: box(12, 56, 332, 92),
    zoom: box(1236, 56, 1268, 150),
    panel: box(12, 100, 332, 700),
    attribution: box(900, 780, 1280, 800),
    charts: box(940, 740, 1268, 776),
  };
  const padding = popupPanPadding({ mode: "wide", size: { width: 1280, height: 800 }, chrome });
  assert.deepEqual(padding.topLeft, [344, 56]);
  // Left of the plot there is a popup's width, so it may use the full height.
  assert.deepEqual(padding.bottomRight, [352, 32]);
  const above = (over, charts = chrome.charts) => popupPanPadding(
    { mode: "wide", size: { width: 1280, height: 800 }, chrome: { ...chrome, charts }, ...over });
  assert.deepEqual(above({ besideCharts: false }).bottomRight, [56, 72]);
  assert.deepEqual(above({}, box(739, 740, 1268, 776)).bottomRight, [56, 72]);
  assert.equal(padding.maxWidth, 340);
  assert.equal(padding.maxHeight, 520);
  // Sideways on a phone the height is what runs out, and never below 160px.
  const short = popupPanPadding({
    mode: "short", size: { width: 844, height: 280 }, chrome: { ...chrome, charts: null,
      zoom: box(800, 56, 832, 150), attribution: box(500, 260, 844, 280) },
  });
  assert.equal(short.maxHeight, 160);
});

test("popupPanPadding: a tablet's closed panel leaves the whole width below it", () => {
  const chrome = {
    header, search: box(12, 56, 332, 100), zoom: box(712, 56, 756, 188), charts: null,
    panel: { ...box(12, 108, 332, 152), closed: true }, attribution: box(300, 990, 768, 1024),
  };
  const size = { width: 768, height: 1024 };
  const closed = popupPanPadding({ mode: "side", size, chrome });
  assert.deepEqual(closed.topLeft, [12, 200]);
  assert.deepEqual(closed.bottomRight, [12, 46]);
  const open = { ...chrome, panel: box(12, 108, 332, 900) };
  assert.deepEqual(popupPanPadding({ mode: "side", size, chrome: open }).topLeft, [344, 56]);
});

test("sheetHeights: half shows the choices, and only where it is a place of its own", () => {
  const sheet = { content: 800, stops: [75, 119, 205, 249, 300], head: 64, window: 844 };
  assert.deepEqual(sheetHeights(sheet), { half: 300, full: 544 });
  // A phone whose browser takes some of the height still gets every choice...
  assert.equal(sheetHeights({ ...sheet, window: 634 }).half, 300);
  // ...and one too low for that gets whole rows, with a strip of map left.
  assert.equal(sheetHeights({ ...sheet, window: 633 }).half, 249);
  assert.equal(sheetHeights({ ...sheet, window: 568 }).half, 205);
  // A small phone on its side has two places, and one short sheet has too.
  assert.deepEqual(sheetHeights({ ...sheet, window: 375 }), { half: null, full: 119 });
  assert.deepEqual(sheetHeights({ ...sheet, content: 340 }), { half: null, full: 340 });
});

test("sheetRest: the nearest place, or the next one a flick points at", () => {
  const places = [0, 300, 540];
  assert.equal(sheetRest(places, 130, 0), 0);
  assert.equal(sheetRest(places, 170, 0.1), 1);
  assert.equal(sheetRest(places, 30, 0.8), 1);
  assert.equal(sheetRest(places, 310, 0.8), 2);
  assert.equal(sheetRest(places, 540, 0.8), 2);
  assert.equal(sheetRest(places, 520, -0.8), 1);
  assert.equal(sheetRest(places, 290, -0.8), 0);
  assert.equal(sheetRest(places, 0, -0.8), 0);
});

test("pointToward: the city itself in view, else the edge of the open map, turned to it", () => {
  const size = { width: 800, height: 600 };
  const free = { left: 300, top: 50, right: 790, bottom: 590 };
  const panel = { left: 10, top: 50, right: 290, bottom: 500 };
  const at = (x, y, covers = [panel, null]) => pointToward({ x, y }, free, covers, size);
  assert.deepEqual(at(400, 300), { x: 400, y: 300, angle: null });
  // Outside the open part, but under nothing: below the panel.
  assert.deepEqual(at(100, 550), { x: 100, y: 550, angle: null });
  assert.deepEqual(at(100, 300), { x: 300, y: 300, angle: 180 });
  assert.deepEqual(at(2000, 300), { x: 790, y: 300, angle: 0 });
  assert.deepEqual(at(400, 900), { x: 400, y: 590, angle: 90 });
  assert.deepEqual(at(840, 0), { x: 790, y: 50, angle: -45 });
});

test("citiesWithin: nearest first, the radius included, by index", () => {
  const centers = [{ x: 30, y: 0 }, { x: 5, y: 0 }, { x: 0, y: 22 }, { x: 0, y: 22.1 }];
  assert.deepEqual(citiesWithin(centers, { x: 0, y: 0 }, 22), [1, 2]);
  assert.deepEqual(citiesWithin(centers, { x: 200, y: 0 }, 22), []);
});

test("cityDrawOrder: no value first, then common buckets, rare ones last", () => {
  const metric = { valueOf: (c) => c.v, bucketOf: Math.floor };
  const cities = [9, 1.1, null, 1.2, 4.1, 1.3, 4.2].map((v) => ({ v }));
  assert.deepEqual(
    cityDrawOrder(cities, metric).map((c) => c.v), [null, 1.1, 1.2, 1.3, 4.1, 4.2, 9]);
  assert.equal(cities[0].v, 9, "the caller's list is left alone");
});

test("legendAxisTicks: both ends, every fifth between, none crowding the last", () => {
  assert.deepEqual(legendAxisTicks(1), [0]);
  assert.deepEqual(legendAxisTicks(2), [0, 1]);
  assert.deepEqual(legendAxisTicks(7), [0, 6]);
  assert.deepEqual(legendAxisTicks(8), [0, 7]);
  assert.deepEqual(legendAxisTicks(18), [0, 5, 10, 17]);
  assert.deepEqual(legendAxisTicks(21), [0, 5, 10, 15, 20]);
});

test("plotSelectHtml: every plot once, in its group, with one selected", () => {
  const { PLOTS, PLOT_GROUPS } = streetscapeUtils;
  for (const current of Object.keys(PLOTS)) {
    const html = plotSelectHtml(PLOTS, PLOT_GROUPS, current);
    const groups = html.split("<optgroup ").slice(1);
    assert.deepEqual(groups.map((g) => g.match(/label="([^"]+)"/)[1]), ["City grid", "Streets"]);
    assert.deepEqual(groups.map((g) => [...g.matchAll(/value="(\w+)"/g)].map((m) => m[1])),
      [["spread", "years", "size"], ["roads", "roadAge", "providers"]]);
    assert.deepEqual([...html.matchAll(/value="(\w+)" selected/g)].map((m) => m[1]), [current]);
  }
  assert.match(plotSelectHtml({ a: { dataset: "g", name: "<b>" } }, { g: "&" }, "a"),
    /label="&amp;".*>&lt;b&gt;</s);
});

test("worldFillZoom: the world is at least as tall as the map, and only just", () => {
  for (const height of [390, 568, 740, 844, 1024, 1440]) {
    const world = 256 * 2 ** worldFillZoom(height);
    assert.ok(world >= height && world < height * 1.012, `${height}: ${world}`);
  }
  assert.equal(worldFillZoom(200), 0);
});

/** An 844px-tall phone: the world is twice as wide as what is free. */
const PHONE_VIEW = {
  size: { width: 400, height: 800 },
  free: { left: 20, top: 100, right: 380, bottom: 700 },
  world: { top: 0, bottom: 800 },
};
const at = (...xs) => xs.map((x) => ({ x, y: 300 }));

test("legendBarHeight: small counts differ, one city shows, none has no bar", () => {
  const heights = [0, 1, 4, 10, 35, 405].map((n) => legendBarHeight(n, 405));
  assert.deepEqual(heights, [0, 2, 4, 7, 13, 44]);
  assert.equal(legendBarHeight(1, 1335), 2);
  assert.equal(legendBarHeight(1, 1), 44);
});

test("dotRadius: small in a crowd of world size, and never larger than 4", () => {
  assert.deepEqual([0, 2, 2.5, 4, 5, 18].map(dotRadius), [2.5, 2.5, 2.75, 3.5, 4, 4]);
});

test("nearestCopy: the same place, on the world nearest to a longitude", () => {
  assert.equal(nearestCopy(-122, -90), -122);
  assert.equal(nearestCopy(-122, 200), 238);
  assert.equal(nearestCopy(151, -300), -209);
  assert.equal(nearestCopy(10, 365 * 2), 730);
});

test("openingCenter: the fullest stretch that fits, in the middle of the free part", () => {
  const points = at(10, 200, 210, 500, 560, 790);
  // 200 to 560 is exactly the 360px that are free.
  assert.deepEqual(openingCenter({ ...PHONE_VIEW, points }), { x: 380, y: 400 });
  const free = { ...PHONE_VIEW.free, left: 120 }; // a panel at the left
  // 260px now, so the three on the left are the most, centred on 110.
  assert.deepEqual(openingCenter({ ...PHONE_VIEW, free, points }), { x: 110 - 50, y: 400 });
});

test("openingCenter: up and down only as far as the world goes", () => {
  const points = at(300, 400);
  assert.equal(openingCenter({ ...PHONE_VIEW, points }).y, 400, "no room to move");
  // Twice as tall: the cities, at 300, can come no lower than the top edge allows.
  const world = { top: 5, bottom: 1595 };
  assert.equal(openingCenter({ ...PHONE_VIEW, world, points }).y, 405);
  const south = points.map((p) => ({ ...p, y: 900 }));
  assert.equal(openingCenter({ ...PHONE_VIEW, world, points: south }).y, 900);
  assert.deepEqual(openingCenter({ ...PHONE_VIEW, points: [] }), { x: 400, y: 400 });
});

test("popupSide: above when it fits, else the roomier side, never under the controls", () => {
  const spot = { anchor: 400, free: { top: 50, bottom: 750 }, above: 0, below: 0, wanted: 300 };
  assert.deepEqual(popupSide(spot), { below: false, room: 350 });
  assert.deepEqual(popupSide({ ...spot, anchor: 200 }), { below: true, room: 550 });
  // Map to spare above the window can come down and make the room.
  assert.deepEqual(popupSide({ ...spot, anchor: 200, above: 160 }), { below: false, room: 310 });
  assert.deepEqual(popupSide({ ...spot, anchor: 600, below: 200, wanted: 600 }),
    { below: false, room: 550 });
  // A city behind the header, or behind the sheet, with no map to move.
  assert.equal(popupSide({ ...spot, anchor: 20 }).room, 0);
  assert.equal(popupSide({ ...spot, anchor: 790 }).room, 0);
});
