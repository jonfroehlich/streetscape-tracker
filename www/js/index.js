/**
 * index.js
 * Overview-map logic for Streetscape City Explorer.
 *
 * Depends on globals from streetscape-utils.js (PROVIDERS, METRICS, PLOTS, getColor,
 * fetchGzippedJson, adaptCitiesPayload, STREETSCAPE_DATA_BASE_URL), from
 * silhouette.js (the coverage shapes, issue #139), and the Leaflet / Chart.js
 * libraries.
 *
 * View state, all persisted in the URL:
 *   ?provider= — which imagery provider's data to show (a PROVIDERS key)
 *   ?metric=   — which scalar colors the view (a METRICS key); the map
 *                marks, the legend and the plot's dots all follow it,
 *                and the plot is one of the same data (PLOTS)
 *   ?filter=   — inclusive MIN-MAX bucket range of the active metric
 *                (legend range slider); out-of-range cities are dimmed
 */

// Asked for by a page of another build: replace it (docs/frontend.md).
if (globalThis.document?.currentScript?.src.endsWith("?v=530") === false) {
  document.head.append(Object.assign(document.createElement("script"),
    { src: "js/refresh-page.js?v=530" }));
}

// ── Global state ──────────────────────────────────────────────
// The tiles end at 85.05 degrees; stopping a little short hides Leaflet's
// rounding, which could otherwise show a pixel of nothing.
const WORLD_MAX_LAT = 85;
// Half zoom steps, so the first view can fit the cities closely. The bounds stop
// a pan at the top and bottom of the tiles and leave east and west open. No
// worldCopyJump, which shows when it jumps: the cities repeat with the map instead
// (CityMark), so it has no end to reach.
// The methods with an underscore are Leaflet internals; index.html pins it.
const FilledMap = L.Map.extend({
  /** Leaflet rounds to a half step, then clamps. The smallest zoom is rarely one,
   *  so let it count as a step: asked for, it is what you get. */
  _limitZoom(zoom) {
    const least = this.getMinZoom();
    const step = L.Map.prototype._limitZoom.call(this, zoom);
    return Math.abs(zoom - least) < Math.abs(zoom - step) ? least : step;
  },

  /** A pinch limits its zoom but not its centre, so do that: on every frame... */
  _move(center, zoom, data, quiet) {
    const at = data?.pinch ? this._limitCenter(center, zoom, this.options.maxBounds) : center;
    return L.Map.prototype._move.call(this, at, zoom, data, quiet);
  },

  /** ...and for the step to a whole zoom when the fingers lift. */
  _animateZoom(center, zoom, ...rest) {
    const at = this._limitCenter(center, zoom, this.options.maxBounds);
    L.Map.prototype._animateZoom.call(this, at, zoom, ...rest);
  },
});
const map = new FilledMap("map", {
  zoomSnap: 0.5,
  zoomControl: false,
  maxBounds: [[-WORLD_MAX_LAT, -1e5], [WORLD_MAX_LAT, 1e5]],
  maxBoundsViscosity: 1,
  bounceAtZoomLimits: false,
}).setView([0, 0], 2);
let scatterChart = null;

/** The plot each data set shows, a PLOTS key: "Color by" decides which of the two. */
const plotChoice = { grid: "spread", walk: "roads" };
const mapRectangles = [];
let allCityBounds = null;
let rawCitiesData = null; // the fetched cities.json.gz payload (all providers)

// The streetwalks.json.gz sidecar (issue #155), or null when absent/unreadable
// — road-walk street coverage is optional and most cities have none, so every
// read of this is null-tolerant. Merged onto the adapted city records each
// render by mergeStreetwalkStats().
let streetwalkManifest = null;
let walksByKey = new Map(); // its drive walks, see walkIndex
let adaptedCityCount = 0; // cities in the active provider's view

// The one live popup histogram. Popups are content-functions (built on
// open), so at most one Chart exists at a time — destroyed on close,
// otherwise each open leaks a Chart instance + ResizeObserver.
let activePopupChart = null;
map.on("popupclose", () => {
  activePopupChart?.destroy();
  activePopupChart = null;
  popupIsOpen = false;
  popupCity = null;
  setPopupAlone(false);
  resetHighlights();
});

// Active provider and color-by metric, persisted in the URL
// (?provider=mapillary&metric=coverage)
const overviewUrlParams = new URLSearchParams(window.location.search);
const providerParam = overviewUrlParams.get("provider");
let currentProvider = isKnownProvider(providerParam) ? providerParam : "gsv";
const metricParam = overviewUrlParams.get("metric");
let currentMetric = isKnownMetric(metricParam) ? metricParam : "age";
// What a grid plot brings back after a street plot has changed the metric.
let lastGridMetric = METRICS[currentMetric].dataset === "grid" ? currentMetric : "age";

// Active metric filter: an inclusive bucket-id range {min, max} set by the
// legend's range slider or a legend-row click, or null (no filter). Reset
// whenever the legend is rebuilt (provider/metric switch) because the
// bucket space changes with it. A URL-supplied ?filter= seeds the FIRST
// legend build only, then is consumed.
let filterRange = null;
let filterBucketSpan = { min: 0, max: 0 }; // slider bounds of the active legend
let bucketCounts = new Map(); // bucket id → cities, for the active legend
let pendingFilterParam = overviewUrlParams.get("filter");
let legendFilterEls = null; // slider DOM refs, rebuilt with each legend

// Fill color for cities with no value for the active metric (e.g. 0 dated
// panos → null median age). Previously they fell through getColor(null) →
// 0 years → newest-yellow, indistinguishable from genuinely fresh coverage.
const NO_DATA_COLOR = "#666666";

// The dark basemap's tone, as --map-surface in streetscape-shared.css.
const MAP_SURFACE_COLOR = "#0f0f0f";

/**
 * Radius of every city's dot at a zoom, in CSS px: smaller where the world is,
 * or a whole country is one clump.
 */
function dotRadius(zoom) {
  return Math.max(2.5, Math.min(4, 1.5 + zoom / 2));
}

/** Fill of a city drawn as its area or its coverage shape: the map shows through. */
const AREA_OPACITY = 0.7;

addBasemapLayer(map);

// ── Layout (issue #526) ───────────────────────────────────────
//
// One panel holds every control, and the window decides where it sits. The
// queries are the ones index.css uses, tried in the same order: short beats
// wide, because a phone on its side has no height to spare.

/** Layout modes and the media query that selects each; "wide" is the rest. */
const LAYOUT_QUERIES = [
  ["sheet", "(width <= 700px)"],
  ["short", "(height <= 500px)"],
  ["side", "(width < 1100px)"],
];

/** From here the scatter plot starts open: of 1,335 cities it covers 3 at most. */
const CHARTS_OPEN_QUERY = "(width >= 1280px) and (height >= 700px)";

/** Gap kept between a popup (or the first view) and anything floating. */
const CHROME_GAP_PX = 12;

/** What Leaflet adds around a popup's content: its side margins, and its top
 *  and bottom margins plus the tip. */
const POPUP_SIDES_PX = 44;
const POPUP_ENDS_PX = 70;

/** A popup's content is at most this wide. */
const POPUP_MAX_PX = 340;

/** The most height it may take; what it holds needs about 430. */
const POPUP_TALL_PX = 520;

/** A popup's content never gets less height than this. */
const POPUP_MIN_PX = 160;
/** Unless the window is lower than that: its title, date and button. */
const POPUP_LEAST_PX = 110;

/**
 * Name the current layout.
 *
 * @param {function(string): boolean} [matches] - Media query test; injected by
 *   the unit tests.
 * @returns {"sheet"|"short"|"side"|"wide"}
 */
function layoutMode(matches = (query) => window.matchMedia(query).matches) {
  return LAYOUT_QUERIES.find(([, query]) => matches(query))?.[0] ?? "wide";
}

/** True when the visitor asked their system for less motion. */
function prefersReducedMotion() {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/**
 * How much of the map each side's chrome covers, and the largest popup that
 * fits in what is left. Pure, so each mode can be tested without a browser.
 *
 * @param {Object} layout
 * @param {string} layout.mode - From layoutMode.
 * @param {{width: number, height: number}} layout.size - Of the map.
 * @param {Object} layout.chrome - Rectangles ({left, top, right, bottom}) of
 *   `header`, `search`, `panel`, `zoom`, `charts` and `attribution`. `charts` is null
 *   while they live in the panel. `panel.closed` is true while only its head
 *   shows, and then a tablet's map is free all the way across, below it.
 *   In the sheet mode `panel` is the collapsed
 *   sheet and `attribution` sits on top of it, because opening a popup
 *   collapses the sheet.
 * @param {boolean} [layout.besideCharts=true] - Keep left of the docked plot,
 *   where there is a popup's width, and use the full height; else stay above it.
 * @returns {{topLeft: number[], bottomRight: number[], maxWidth: number,
 *   maxHeight: number}} Padding as [x, y], and the popup content's size.
 *
 * @example
 *   popupPanPadding({ mode: "wide", size: { width: 1280, height: 800 }, chrome });
 *   // { topLeft: [344, 56], bottomRight: [56, 80], maxWidth: 340, maxHeight: 520 }
 */
function popupPanPadding({ mode, size, chrome, besideCharts = true }) {
  const gap = CHROME_GAP_PX;
  const sheet = mode === "sheet";
  const across = sheet || (mode === "side" && chrome.panel.closed);
  const left = across ? gap : Math.max(chrome.search.right, chrome.panel.right) + gap;
  const beside = besideCharts && chrome.charts &&
    chrome.charts.left - gap - left >= POPUP_MAX_PX + POPUP_SIDES_PX;
  const bottomChrome = [chrome.attribution, sheet ? chrome.panel : !beside && chrome.charts];
  const top = across
    ? Math.max(chrome.header.bottom, chrome.search.bottom, chrome.zoom.bottom,
      sheet ? 0 : chrome.panel.bottom)
    : chrome.search.top - gap; // the column beside it is clear up to the header
  const padding = {
    topLeft: [left, top + gap],
    bottomRight: [
      across ? gap : size.width - (beside ? chrome.charts : chrome.zoom).left + gap,
      size.height - Math.min(...bottomChrome.filter(Boolean).map((box) => box.top)) + gap,
    ],
  };
  const width = size.width - padding.topLeft[0] - padding.bottomRight[0];
  const height = size.height - padding.topLeft[1] - padding.bottomRight[1];
  return {
    ...padding,
    maxWidth: Math.min(POPUP_MAX_PX, width - POPUP_SIDES_PX),
    maxHeight: Math.min(POPUP_TALL_PX, Math.max(POPUP_MIN_PX, height - POPUP_ENDS_PX)),
  };
}

/** True while only the panel's head shows. */
function isPanelClosed() {
  return document.getElementById("map-panel").classList.contains("collapsed");
}

/** popupPanPadding for what is on screen now; the opening view keeps clear of the same parts. */
function currentChromePadding(besideCharts = true) {
  const box = (selector) => document.querySelector(selector).getBoundingClientRect();
  const mode = layoutMode();
  const size = { width: map.getSize().x, height: map.getSize().y };
  const chrome = {
    header: box(".site-header"),
    search: box("#city-search-input"),
    panel: box("#map-panel"),
    zoom: box(".leaflet-control-zoom"),
    charts: mode === "wide" ? box(".chart-container") : null,
    attribution: box(".leaflet-control-attribution"),
  };
  if (isPanelClosed()) {
    // Measured by its head: the body may still be on its way.
    const { top, right } = chrome.panel;
    const head = document.querySelector(".panel-head").offsetHeight;
    chrome.panel = { closed: true, top, right, height: chrome.panel.height, bottom: top + head };
  }
  if (mode === "sheet") {
    // The sheet may still be open, or on its way down: measure where it ends.
    const top = size.height - chrome.panel.height + box("#map-panel-body").height;
    chrome.panel = { top };
    chrome.attribution = { top: top - chrome.attribution.height };
  }
  return popupPanPadding({ mode, size, chrome, besideCharts });
}

/** The same padding, as the options Leaflet's fitBounds and flyToBounds take. */
function chromeFitOptions() {
  const { topLeft, bottomRight } = currentChromePadding();
  if (topLeft[1] + bottomRight[1] >= map.getSize().y) return {}; // as in showOpeningView
  return { paddingTopLeft: topLeft, paddingBottomRight: bottomRight };
}

// ── The opening view ──────────────────────────────────────────
//
// The map fills the window top to bottom at every size. The world is a square
// of 256 * 2^zoom px, so the window's height sets the smallest zoom; on a
// narrow window the world is then wider than the screen, and the view goes
// where the most cities are.

/** The y of the top and bottom of the map at a zoom, in world px. */
function worldEdges(zoom) {
  const y = (lat) => map.project([lat, 0], zoom).y;
  return { top: y(WORLD_MAX_LAT), bottom: y(-WORLD_MAX_LAT) };
}

/** Share of that height within WORLD_MAX_LAT. */
const WORLD_USED = 0.9967;

/**
 * The smallest zoom at which the world is as tall as the map. Not a half step:
 * the next one up could cost 29% of the world's width.
 *
 * @param {number} height - Of the map, in CSS px.
 * @returns {number} Rounded up to a hundredth.
 *
 * @example
 *   worldFillZoom(844); // 1.73
 */
function worldFillZoom(height) {
  return Math.max(0, Math.ceil(Math.log2(height / WORLD_USED / 256) * 100) / 100);
}

/**
 * Where to centre the map so that the most cities are in the open.
 *
 * @param {Object} view
 * @param {{x: number, y: number}[]} view.points - City centres, in world px.
 * @param {{width: number, height: number}} view.size - Of the map.
 * @param {{left: number, top: number, right: number, bottom: number}} view.free -
 *   The part of the map under no panel.
 * @param {{top: number, bottom: number}} view.world - From worldEdges.
 * @returns {{x: number, y: number}} The map's centre, in world px. The cities
 *   it found room for sit in the middle of the free part, as far as the top and
 *   bottom of the world allow.
 */
function openingCenter({ points, size, free, world }) {
  const sorted = points.slice().sort((a, b) => a.x - b.x);
  const width = free.right - free.left;
  let best = { from: 0, to: 0 };
  for (let from = 0, to = 0; from < sorted.length; from++) {
    while (to < sorted.length && sorted[to].x - sorted[from].x <= width) to++;
    if (to - from > best.to - best.from) best = { from, to };
  }
  const shown = sorted.slice(best.from, best.to);
  const equator = (world.top + world.bottom) / 2; // and the prime meridian: a square
  if (shown.length === 0) return { x: equator, y: equator };
  const ys = shown.map((p) => p.y);
  const middle = {
    x: (shown[0].x + shown[shown.length - 1].x) / 2,
    y: (Math.min(...ys) + Math.max(...ys)) / 2,
  };
  const half = size.height / 2;
  const y = middle.y + half - (free.top + free.bottom) / 2;
  return {
    x: middle.x + size.width / 2 - (free.left + free.right) / 2,
    y: Math.max(world.top + half, Math.min(world.bottom - half, y)),
  };
}

/** The part of the map under nothing that floats, in container px. */
function freeArea({ topLeft, bottomRight }) {
  const size = map.getSize();
  return {
    left: topLeft[0],
    top: topLeft[1],
    right: size.x - bottomRight[0],
    bottom: size.y - bottomRight[1],
  };
}

/** Keep the map from zooming out past the window's height. */
function updateMinZoom() {
  const zoom = worldFillZoom(map.getSize().y);
  if (zoom === map.getMinZoom()) return;
  // Not setMinZoom: it would animate, and Leaflet ignores a view set meanwhile.
  map.options.minZoom = zoom;
  if (map.getZoom() < zoom) map.setZoom(zoom, { animate: false });
  map.fire("zoomlevelschange"); // the zoom-out button listens for it
}

// The opening view as last shown, to tell whether the visitor has left it.
let openingView = null;
let openingMove = false; // while the map is on its way there

/**
 * Show the opening view: the closest zoom that has every city in the open, or
 * if the world is not tall enough there, the smallest that fills the window.
 *
 * @param {boolean} animate
 * @param {number} [duration] - Of the move, in seconds.
 */
function showOpeningView(animate, duration = 1.2) {
  if (!allCityBounds) return;
  const padding = currentChromePadding(false);
  const covered = L.point(padding.topLeft).add(L.point(padding.bottomRight));
  // A very low window may be all controls, and nothing fits in less than nothing.
  const zoom = covered.y < map.getSize().y
    ? map.getBoundsZoom(allCityBounds, false, covered) : map.getMinZoom();
  const { x, y } = openingCenter({
    points: mapRectangles.map((r) => map.project(toLatLngBounds(r.city.bounds).getCenter(), zoom)),
    size: { width: map.getSize().x, height: map.getSize().y },
    free: freeArea(padding),
    world: worldEdges(zoom),
  });
  const center = map.unproject([x, y], zoom);
  openingView = { center: [center.lat, nearestCopy(center.lng, map.getCenter().lng)], zoom };
  map.flyTo(openingView.center, zoom, { duration, animate });
  openingMove = animate; // after the call, whose own movestart clears it
}

// Any other move starts, or this one ends.
map.on("movestart moveend", () => { openingMove = false; });

/** Whether the map is still where showOpeningView put it. */
function isAtOpeningView() {
  return openingView !== null && map.getZoom() === openingView.zoom &&
    map.project(map.getCenter()).distanceTo(map.project(openingView.center)) < 3;
}

/**
 * Open or close the panel for the visitor. On a tablet it takes a third of the
 * map, most cities with it, so a map nobody has moved makes room.
 *
 * @param {boolean} open
 */
function togglePanel(open) {
  const untouched = (openingMove || isAtOpeningView()) && !popupIsOpen;
  setPanelOpen(open);
  if (untouched && layoutMode() === "side") showOpeningView(!prefersReducedMotion(), 0.5);
}

/**
 * Follow a new window size. A visitor who has not moved the map gets the
 * opening view for the new size; anyone else keeps their place.
 */
function onMapResize() {
  const untouched = openingMove || isAtOpeningView();
  updateMinZoom();
  fitSheet();
  liftAttribution(); // it is one of the things the view keeps clear of
  if (untouched) showOpeningView(false);
  if (popupIsOpen) openCityPopup(mapRectangles.find((r) => r.city === popupCity), popupAt);
}

// ── City marks ────────────────────────────────────────────────
//
// One mark per city (docs/design-guide.md): a dot of one size until its area is
// several times larger than the dot, then the area itself, or its coverage
// shape. Colour is all that either encodes.

/** Draws the cities, half a window beyond each edge, so a drag finds them there. */
const cityRenderer = L.svg({ padding: 0.5 });

/**
 * The map repeats sideways for ever, and its cities with it: the copy of a
 * longitude nearest another one.
 *
 * @param {number} lng
 * @param {number} near
 * @returns {number}
 *
 * @example
 *   nearestCopy(-122, 200); // 238, the same place one world to the east
 */
function nearestCopy(lng, near) {
  return lng + 360 * Math.round((near - lng) / 360);
}

/** Some bounds, on the copy of the world nearest a longitude. */
function boundsNear(record, near = map.getCenter().lng) {
  const bounds = toLatLngBounds(record);
  const { lng } = bounds.getCenter();
  const shift = nearestCopy(lng, near) - lng;
  return L.latLngBounds([record.min_lat, record.min_lon + shift],
    [record.max_lat, record.max_lon + shift]);
}

/**
 * A city's mark: a dot at its centre while `isDot`, else its rectangle. It is
 * one SVG path holding every copy of the city in view, so the handlers, the
 * style and the draw order need no copies, and their number stays the same.
 */
const CityMark = L.Rectangle.extend({
  isDot: true,
  options: { renderer: cityRenderer },

  _project() {}, // _update works the place out itself

  _update() {
    if (!this._map) return;
    const at = (latlng) => this._map.latLngToLayerPoint(latlng);
    const bounds = this.getBounds();
    const [nw, se] = [at(bounds.getNorthWest()), at(bounds.getSouthEast())];
    let [left, top, right, bottom] = [nw.x, nw.y, se.x, se.y];
    let shape = `h${right - left}v${bottom - top}h${left - right}z`;
    if (this.isDot) {
      const r = dotRadius(this._map.getZoom());
      const center = at(bounds.getCenter());
      [left, top, right, bottom] = [center.x - r, center.y, center.x + r, center.y];
      shape = `a${r},${r} 0 1,0 ${2 * r},0a${r},${r} 0 1,0 ${-2 * r},0`;
    }
    const drawn = this._renderer._bounds;
    const world = this._map.getPixelWorldBounds().getSize().x;
    let path = "";
    if (bottom >= drawn.min.y && top <= drawn.max.y) {
      const last = Math.floor((drawn.max.x - left) / world);
      for (let i = Math.ceil((drawn.min.x - right) / world); i <= last; i++) {
        path += `M${left + i * world},${top}${shape}`;
      }
    }
    this._renderer._setPath(this, path || "M0 0");
  },
});

/** Draw the cities a long drag is about to reach, before it ends. */
function drawCitiesAhead() {
  const drawn = cityRenderer._bounds;
  if (!drawn || cityRenderer._zoom !== map.getZoom()) return; // a zoom redraws at its end
  const corner = map.containerPointToLayerPoint([0, 0]);
  if (!drawn.contains(L.bounds(corner, corner.add(map.getSize())))) cityRenderer._update();
}

/** Give a mark the style of the form it has now: the ONE place that is done. */
function styleMark(rect) {
  const plain = { fillColor: rect.cityColor, color: MAP_SURFACE_COLOR, weight: 1 };
  // A dot's separator keeps a crowd countable; an area needs none. A shape is on
  // the canvas below, and its rectangle stays as the thing to hover and click:
  // SVG hit-tests a fill whatever its opacity.
  if (rect.isDot) rect.setStyle({ ...plain, stroke: true, fillOpacity: 1 });
  else rect.setStyle({ ...plain, stroke: false, fillOpacity: rect.silhouette ? 0 : AREA_OPACITY });
}

/** Choose each city's form for the current zoom. */
function updateCityMarks() {
  if (typeof drawsArea === "undefined") return; // the old page of updateSilhouettes
  mapRectangles.forEach((rect) => {
    const { width, height } = sizeOnScreen(toLatLngBounds(rect.city.bounds));
    const isDot = !drawsArea(Math.max(width, height), !rect.isDot);
    if (isDot === rect.isDot) return;
    rect.isDot = isDot;
    styleMark(rect);
    rect.redraw();
  });
}

/**
 * Cities near a point, nearest first.
 *
 * @param {{x: number, y: number}[]} centers - City centres, in the same pixels.
 * @param {{x: number, y: number}} point
 * @param {number} radius
 * @returns {number[]} Indexes into `centers`.
 */
function citiesWithin(centers, point, radius) {
  return centers
    .map((c, i) => ({ i, distance: Math.hypot(c.x - point.x, c.y - point.y) }))
    .filter((c) => c.distance <= radius)
    .sort((a, b) => a.distance - b.distance)
    .map((c) => c.i);
}

/**
 * The order to draw cities in, bottom first: those with no value, then bucket
 * by bucket from the fullest. At world zoom most dots overlap another,
 * so this decides what is seen, and the rare values are the interesting ones.
 *
 * @param {Object[]} cities - Adapted city records.
 * @param {Object} metric - A METRICS entry.
 * @returns {Object[]} A new array; ties keep their order.
 */
function cityDrawOrder(cities, metric) {
  const bucketOf = (city) => {
    const value = metric.valueOf(city);
    return value == null ? null : metric.bucketOf(value);
  };
  const counts = new Map();
  cities.forEach((city) => counts.set(bucketOf(city), (counts.get(bucketOf(city)) ?? 0) + 1));
  counts.set(null, Infinity);
  return cities
    .map((city) => ({ city, count: counts.get(bucketOf(city)) }))
    .sort((a, b) => (a.count === b.count ? 0 : b.count - a.count))
    .map(({ city }) => city);
}

// ── Taps ──────────────────────────────────────────────────────
//
// A finger covers about 44 px and a dot is 9 px wide, so a tap asks
// what is near it. A mouse is precise and keeps plain clicks.

/** Half a finger: how far from a city's centre a tap still means it. */
const TAP_RADIUS_PX = 22;

/** More cities than this under one tap is a crowd: zoom in rather than guess. */
const TAP_MAX_CITIES = 3;

// The press behind the click being handled: what pointed, and whether a popup
// was open then. Leaflet closes it before the click handlers run.
let press = { touch: false, popupWasOpen: false };
let popupIsOpen = false;

/**
 * Choose the side of a city its popup goes on, and how much height it has there.
 * The map can move to make room, but only until its top or bottom edge reaches
 * the window's, so a northern city often has more room below it.
 *
 * @param {Object} spot
 * @param {number} spot.anchor - The city's y in the map.
 * @param {{top: number, bottom: number}} spot.free - Clear of what floats.
 * @param {number} spot.above - Map hidden above the window, in px.
 * @param {number} spot.below - Map hidden below it.
 * @param {number} spot.wanted - Height of the largest popup.
 * @returns {{below: boolean, room: number}} No room, 0, on a side where the city
 *   itself would stay under something that floats.
 */
function popupSide({ anchor, free, above, below, wanted }) {
  const highest = anchor - below;
  const lowest = anchor + above;
  const over = highest > free.bottom ? 0 : Math.min(lowest, free.bottom) - free.top;
  const under = lowest < free.top ? 0 : free.bottom - Math.max(highest, free.top);
  return over >= wanted || over >= under
    ? { below: false, room: over }
    : { below: true, room: under };
}

/** Map hidden above and below the window, in px. */
function hiddenMap() {
  const { min, max } = map.getPixelBounds();
  const { top, bottom } = worldEdges(map.getZoom());
  return { above: Math.max(0, min.y - top), below: Math.max(0, bottom - max.y) };
}

/**
 * Move the map until the open popup is clear of everything that floats. Ours
 * rather than Leaflet's autoPan, which knows neither popups below their anchor
 * nor the map's own edges.
 *
 * @param {HTMLElement} popup
 * @param {{left: number, top: number, right: number, bottom: number}} free
 */
function panPopupIntoView(popup, free) {
  const box = popup.getBoundingClientRect();
  const shift = (from, to, min, max) =>
    from < min ? from - min : Math.max(0, to - max);
  const { above, below } = hiddenMap();
  const dx = shift(box.left, box.right, free.left, free.right);
  const dy = shift(box.top, box.bottom, free.top, free.bottom);
  const offset = [Math.round(dx), Math.round(Math.max(-above, Math.min(below, dy)))];
  if (offset[0] || offset[1]) map.panBy(offset, { animate: !prefersReducedMotion() });
}

/**
 * Give a popup the whole map: on a phone on its side the search, the zoom bar
 * and the sheet leave no room for one, so they go until it closes.
 *
 * @param {boolean} alone
 */
function setPopupAlone(alone) {
  document.body.classList.toggle("popup-alone", alone);
  liftAttribution();
}

/**
 * Open a city's popup, placed clear of everything floating over the map.
 *
 * @param {L.Rectangle} rect - One of mapRectangles.
 * @param {L.LatLng} [latlng] - What was clicked. An area's popup goes there; any
 *   other goes on the centre of the city's copy nearest to it.
 */
function openCityPopup(rect, latlng) {
  if (map._animatingZoom) { // nothing stops a zoom step
    afterMove(() => openCityPopup(rect, latlng));
    return;
  }
  afterMove(null); // this city instead of one on its way
  // A popup is placed for where the map is, so a flight ends here.
  if (mapIsMoving) map.setView(map.getCenter(), map.getZoom(), { animate: false });
  if (layoutMode() === "sheet") setPanelOpen(false);
  const roomIn = ({ topLeft, bottomRight }) =>
    map.getSize().y - topLeft[1] - bottomRight[1] - POPUP_ENDS_PX;
  setPopupAlone(false);
  const alone = layoutMode() === "sheet" && roomIn(currentChromePadding()) < POPUP_MIN_PX;
  setPopupAlone(alone);
  const near = latlng?.lng ?? copyInView(rect.city).lng;
  const at = latlng && !rect.isDot ? latlng : boundsNear(rect.city.bounds, near).getCenter();
  const padding = currentChromePadding();
  const free = freeArea(padding);
  const placed = () => popupSide({
    anchor: map.latLngToContainerPoint(at).y,
    free,
    ...hiddenMap(),
    wanted: padding.maxHeight + POPUP_ENDS_PX,
  });
  let side = placed();
  const least = Math.max(POPUP_LEAST_PX, Math.min(POPUP_MIN_PX, roomIn(padding)));
  const needed = least + POPUP_ENDS_PX;
  for (let i = 0; roomIn(padding) >= least && i < 3 && side.room < needed; i++) {
    // A low window, zoomed out: a step closer and the map has room to move.
    map.setView(at, map.getZoom() + 1, { animate: false });
    side = placed();
  }
  const container = map.getContainer();
  container.style.setProperty("--popup-w", `${padding.maxWidth}px`);
  container.style.setProperty("--popup-max-h",
    `${Math.min(padding.maxHeight, Math.max(least, side.room - POPUP_ENDS_PX))}px`);
  rect.openPopup(at);
  setPopupAlone(alone); // closing another city's popup has ended it
  const popup = rect.getPopup().getElement();
  const focused = document.activeElement;
  if (focused !== document.body && focused.getClientRects().length === 0) {
    popup.focus({ preventScroll: true }); // it was in a control that is hidden now
  }
  popup.classList.toggle("popup-below", side.below);
  panPopupIntoView(popup, free);
  popupCity = rect.city;
  popupNear = near;
  popupAt = latlng;
  highlightCity(rect.city, near);
}

/**
 * Answer a click or tap on the map.
 *
 * @param {L.LeafletMouseEvent} e
 * @param {?L.Rectangle} rect - The city rectangle it landed on, if any.
 */
function onMapClick(e, rect) {
  if (!press.touch) {
    if (rect) openCityPopup(rect, e.latlng);
    return;
  }
  if (press.popupWasOpen) return; // this tap only closed it
  // A city drawn as its area is big enough to mean itself. During a zoom step so
  // is a dot: the map reports where it will be, which is no help in aiming.
  const stepping = map._animatingZoom;
  if (rect && (!rect.isDot || stepping)) {
    openCityPopup(rect, e.latlng);
    return;
  }
  if (stepping) return;
  const centers = mapRectangles.map((r) =>
    map.latLngToContainerPoint(boundsNear(r.city.bounds, e.latlng.lng).getCenter()));
  const near = citiesWithin(centers, e.containerPoint, TAP_RADIUS_PX)
    .map((i) => mapRectangles[i]);
  if (near.length > TAP_MAX_CITIES) {
    afterMove(null);
    const bounds = L.latLngBounds([]);
    near.forEach((r) => bounds.extend(boundsNear(r.city.bounds, e.latlng.lng)));
    const before = map.getZoom();
    resetHighlights(); // the tap's emulated hover highlighted one of them
    map.fitBounds(bounds, { ...chromeFitOptions(), animate: !prefersReducedMotion() });
    if (map.getBoundsZoom(bounds) > before) return;
    // Cities on top of each other at the closest zoom: no zoom separates them.
  }
  if (near.length > 0) openCityPopup(near[0], e.latlng);
  else resetHighlights();
}

/** Note each press before Leaflet turns it into a click. */
function initTaps() {
  map.getContainer().addEventListener("pointerdown", (e) => {
    press = { touch: e.pointerType !== "mouse", popupWasOpen: popupIsOpen };
  }, { capture: true });
  map.on("popupopen", () => { popupIsOpen = true; });
  map.on("click", (e) => onMapClick(e, null));
}

// ── Coverage shapes (issue #139) ──────────────────────────────
//
// A city drawn as its area swaps its flat fill for the shape of its coverage: a
// small raster in its latest run's JSON, painted on a canvas under the
// rectangle, which keeps its hover, popup and click. The rules are
// in silhouette.js; this section fetches, caches and places.

/** How far beyond the view shapes are prepared, as a share of its size. */
const SILHOUETTE_VIEW_PAD = 0.25;

/**
 * Per-run JSONs already asked for, by filename: {raster, noAnswerPct}, with a
 * null raster for a file that failed or could not be read (not retried this
 * session). A filename names one run of one provider, so a response that lands
 * after a provider switch is kept here and drawn only if that provider returns.
 */
const silhouetteCache = new Map();
const silhouettesInFlight = new Set();
// Watches the panel's scroller and the shape section; made by initSilhouettes.
let silhouetteLegendFit;

/** @returns {L.LatLngBounds} for a {min_lat, max_lat, min_lon, max_lon} record. */
function toLatLngBounds(b) {
  return L.latLngBounds([b.min_lat, b.min_lon], [b.max_lat, b.max_lon]);
}

/** On-screen width and height of some bounds at the current zoom, in CSS px. */
function sizeOnScreen(bounds) {
  const nw = map.project(bounds.getNorthWest());
  const se = map.project(bounds.getSouthEast());
  return { width: se.x - nw.x, height: se.y - nw.y };
}

/** Swap one rectangle's fill for its shape. No-op when already swapped. */
function showSilhouette(rect, raster) {
  if (rect.silhouette) return;
  const canvas = document.createElement("canvas");
  canvas.width = raster.width * SILHOUETTE_PAINT_PX;
  canvas.height = raster.height * SILHOUETTE_PAINT_PX;
  canvas.setAttribute("aria-hidden", "true");
  paintSilhouette(canvas.getContext("2d"), raster, currentMetric, rect.cityColor);
  // The raster's pixels cover a little more than the sampled points, so the
  // rectangle moves to the same bounds as the image.
  const bounds = boundsNear(raster.bounds);
  // svgOverlay is Leaflet's overlay for an element you already have; nothing in
  // it is specific to SVG, and it saves encoding the canvas to a data URL.
  rect.silhouette = L.svgOverlay(canvas, bounds, { pane: "silhouettes" }).addTo(map);
  rect.silhouette.setOpacity(AREA_OPACITY);
  rect.silhouette.getElement().classList.toggle("out", isFilteredOut(rect.city));
  rect.setBounds(bounds);
  styleMark(rect);
}

/** Return one rectangle to its flat fill. No-op when it is not swapped. */
function hideSilhouette(rect) {
  if (!rect.silhouette) return;
  rect.silhouette.remove();
  rect.silhouette = null;
  rect.setBounds(toLatLngBounds(rect.city.bounds));
  styleMark(rect);
}

/**
 * Re-decide every city for the current view, metric and provider, and fetch
 * what is missing. Runs on every move, render and arriving file.
 *
 * There is no queue to maintain: what to fetch is recomputed each time, so a
 * city that left the view is simply not asked for, and nothing is aborted.
 */
function updateSilhouettes() {
  // A browser can hold an old cached index.html, which loads no silhouette.js,
  // beside this file: every city then keeps its rectangle.
  if (typeof planSilhouette === "undefined") return;
  const view = map.getBounds().pad(SILHOUETTE_VIEW_PAD);
  const wanted = [];
  for (const rect of mapRectangles) {
    const { city } = rect;
    const available = city.has_silhouette && Boolean(city.json_file);
    const inView = available && view.intersects(boundsNear(city.bounds));
    // Gone round the world in one jump: the shape is still on the other copy.
    if (rect.silhouette && !view.intersects(rect.silhouette.getBounds())) hideSilhouette(rect);
    if (!inView) {
      hideSilhouette(rect);
      continue;
    }
    const raster = silhouetteCache.get(city.json_file)?.raster;
    const pixels = raster && sizeOnScreen(toLatLngBounds(raster.bounds));
    const plan = planSilhouette({
      available,
      inView,
      isArea: !rect.isDot,
      metric: currentMetric,
      value: METRICS[currentMetric].valueOf(city),
      raster,
      cellPx: raster
        ? Math.max(pixels.width / raster.width, pixels.height / raster.height)
        : undefined,
    });
    if (plan === "shape") showSilhouette(rect, raster);
    else hideSilhouette(rect);
    if (plan === "fetch") wanted.push(city.json_file);
  }
  for (const file of wanted) {
    if (silhouettesInFlight.size >= SILHOUETTE_MAX_IN_FLIGHT) break;
    if (!silhouettesInFlight.has(file)) fetchSilhouette(file);
  }
  updateSilhouetteLegend();
}

/**
 * Fetch one per-run JSON, cache what the map needs of it, and re-plan. Never
 * rejects: a city whose file fails keeps the rectangle it already has.
 *
 * @param {string} file - `latest.json_file` of some city.
 */
async function fetchSilhouette(file) {
  silhouettesInFlight.add(file);
  const entry = { raster: null, noAnswerPct: null };
  try {
    const run = await fetchGzippedJson(STREETSCAPE_DATA_BASE_URL + encodeURIComponent(file));
    entry.raster = decodeSilhouette(run.silhouette);
    const failed = run.coverage?.num_points_with_errors;
    const total = run.search_grid?.total_search_points;
    if (failed > 0 && total > 0) entry.noAnswerPct = (100 * failed) / total;
  } catch (e) {
    console.info(`No coverage shape for ${file}:`, e.message);
  }
  silhouettesInFlight.delete(file);
  silhouetteCache.set(file, entry);
  // A popup opened by the search box is on screen before its file arrives.
  document.querySelectorAll("[data-no-answer-for]").forEach((line) => {
    if (line.dataset.noAnswerFor !== file || entry.noAnswerPct == null) return;
    line.querySelector("dd").textContent = noAnswerText(entry.noAnswerPct);
    line.hidden = false;
    // One line taller: it may now reach under the search box.
    const popup = line.closest(".leaflet-popup");
    if (popup) panPopupIntoView(popup, freeArea(currentChromePadding()));
  });
  updateSilhouettes();
}

/** The popup's words for a run's unanswered share, which is over zero. */
function noAnswerText(pct) {
  return `${pct < 0.1 ? "under 0.1" : pct.toFixed(1)}% of grid points (requests failed)`;
}

/** Show the legend's shape section while a shape is drawn, and only then. */
function updateSilhouetteLegend() {
  const legend = document.getElementById("legend");
  const drawn = mapRectangles.filter((rect) => rect.silhouette);
  let section = document.getElementById("silhouette-legend");
  if (drawn.length === 0) {
    section?.remove();
    return;
  }
  const rasterOf = (rect) => silhouetteCache.get(rect.city.json_file).raster;
  const html = silhouetteLegendHtml({
    color: drawn[0].cityColor,
    queryRadiusM: rasterOf(drawn[0]).queryRadiusM,
    metric: currentMetric,
    hatched: drawn.some((rect) =>
      silhouetteCells(rasterOf(rect), currentMetric).includes(SILHOUETTE_CELL.NO_ANSWER)),
  });
  if (!section) {
    section = document.createElement("div");
    section.id = "silhouette-legend";
    legend.appendChild(section);
    silhouetteLegendFit.disconnect();
    silhouetteLegendFit.observe(legend.closest(".panel-scroll"));
    silhouetteLegendFit.observe(section);
  }
  section.innerHTML = html;
}

/**
 * Stick the shape section to the bottom of the panel only where that leaves the
 * rest at least as much room as it takes; in a shorter panel it would cover
 * what is above it, so there it simply ends the legend. Runs whenever the panel
 * or the section changes size (window, text size) or the section goes.
 */
function fitSilhouetteLegend() {
  const scroller = document.querySelector("#map-panel .panel-scroll");
  const section = document.getElementById("silhouette-legend");
  const height = section?.offsetHeight ?? 0;
  const pinned = height > 0 && scroller.clientHeight >= 2 * height;
  section?.classList.toggle("pinned", pinned);
  // Without this the browser scrolls a row that takes keyboard focus to a spot
  // underneath the stuck section.
  scroller.style.scrollPaddingBottom = pinned ? `${height}px` : "";
}

/** Create the pane the shapes live in (over the tiles, under the rectangles). */
function initSilhouettes() {
  map.createPane("silhouettes").style.zIndex = 350;
  map.on("moveend", updateSilhouettes);
  silhouetteLegendFit = new ResizeObserver(fitSilhouetteLegend);
}

// ── Popup histogram ───────────────────────────────────────────

/**
 * Create a bar-chart canvas showing panorama counts by capture year.
 *
 * @param {Object<number, number>} histogramData - Year → count mapping.
 * @param {number} currentYear - Current calendar year (for age coloring).
 * @returns {HTMLCanvasElement}
 */
function createPopupHistogram(histogramData, currentYear) {
  const canvas = document.createElement("canvas");
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label",
    `Bar chart of ${PROVIDERS[currentProvider].panoNoun} by capture year`);
  const years = Object.keys(histogramData).map(Number).sort((a, b) => a - b);
  const counts = years.map((y) => histogramData[y]);
  const ages = years.map((y) => currentYear - y);

  activePopupChart = new Chart(canvas, {
    type: "bar",
    data: {
      labels: years,
      datasets: [{
        data: counts,
        backgroundColor: ages.map((a) => getColor(a, currentProvider)),
      }],
    },
    plugins: [plotSurfacePlugin], // or the ramp's pale end cannot be seen
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        title: { display: true, padding: { top: 2, bottom: 4 },
                 text: `${PROVIDERS[currentProvider].panoNoun.replace(" Panoramas", " panoramas")} by year` },
      },
      scales: {
        x: { grid: { display: false }, ticks: { maxRotation: 0, autoSkipPadding: 8 } },
        y: { beginAtZero: true, grid: PLOT_GRID, ticks: { maxTicksLimit: 4, format: { notation: "compact" } } },
      },
    },
  });

  return canvas;
}

// ── Popup tooltip ─────────────────────────────────────────────

/**
 * Build a DOM element used as a Leaflet popup for a city rectangle.
 *
 * @param {Object} city - City record from cities.json.
 * @returns {HTMLElement}
 */
function createTooltip(city) {
  const container = document.createElement("div");
  container.className = "popup";

  const panoStats = city.panorama_counts;
  const ageStats = city.pano_age_stats;

  // Break out the official-Google share of all found panoramas wherever there
  // IS one. The DATA decides that, not the provider name: a `latest` block
  // whose provider publishes no copyright field simply has no
  // `unique_google_panos` key — measured on the production cities.json.gz
  // (1,144 cities), the key is ABSENT rather than null — so `!= null` already
  // answers the capability question the old `city.provider === "gsv"` was
  // asking by identity.
  //
  // Do NOT "finish the job" by swapping that data test for
  // PROVIDERS[...].hasCopyrightFilter. Copyright availability varies per RUN
  // *within* GSV, not per provider: nine GSV cities (the #93 archival imports
  // — berkeley, denison, point-roberts, …) carry copyright_info_available:
  // false and no unique_google_panos at all, so a flag-driven branch would
  // reach .toLocaleString() on undefined and throw out of createTooltip,
  // taking the whole popup with it. The flag is the right question for a
  // LABEL (see the "(360°)" suffix below, which has no value to test); a
  // value that may or may not be present is still a data test.
  let panosHtml = panoStats.unique_panos.toLocaleString();
  if (panoStats.unique_google_panos != null) {
    // googleSharePercent guards the 0-pano divide-by-zero "Infinity%" (#69).
    const googlePct = googleSharePercent(
      panoStats.unique_google_panos, panoStats.unique_panos);
    panosHtml += ` <span class="popup-note">${googlePct}% by Google</span>`;
  }

  const row = (name, value, attributes = "") =>
    `<div${attributes}><dt>${name}</dt><dd>${value}</dd></div>`;
  const percent = (value) => `${value.toFixed(1)}%`;

  // Any-imagery coverage line (issue #116): shown when flat imagery actually
  // widens the footprint beyond the 360° panos — otherwise it would just
  // repeat the Coverage number. The widening IS the condition, so no
  // provider test is needed: adaptCityRecord falls the any-imagery rate back
  // to the 360° rate for providers that emit no flat imagery, which makes the
  // difference exactly zero for them.
  let anyImageryHtml = "";
  const anyRate = city.any_imagery_coverage_rate_percent;
  if (
    anyRate != null &&
    city.coverage_rate_percent != null &&
    anyRate - city.coverage_rate_percent > 0.05
  ) {
    anyImageryHtml = row("Any imagery", percent(anyRate));
  }

  // Road-walk street coverage (issue #99/#155), when this city has been
  // walked. Shown in EVERY metric mode, not just the streets view — the
  // popup is where most people will discover the modality exists at all. Its
  // date is its own: a walk and a grid run can be months apart.
  let streetCoverageHtml = "";
  const walk = city.street_walk;
  if (walk && walk.coverage_pct_by_length != null) {
    const date = walk.run_date && walk.run_date !== city.latest_run_date
      ? ` <span class="popup-note">on ${escapeHtml(walk.run_date)}</span>` : "";
    streetCoverageHtml = row("Street coverage", percent(walk.coverage_pct_by_length) + date);
  }

  // Unanswered requests (issue #139), known only once the run's own JSON is
  // here; until then a hidden line that fetchSilhouette fills in. Opening the
  // popup asks for the file, so the line never depends on zoom or metric.
  let noAnswerHtml = "";
  if (city.has_silhouette) {
    const pct = silhouetteCache.get(city.json_file)?.noAnswerPct;
    noAnswerHtml = row("No answer", pct == null ? "" : noAnswerText(pct),
      ` data-no-answer-for="${escapeHtml(city.json_file)}"${pct == null ? " hidden" : ""}`);
  }

  // Change since the last run (schema v2), colored by direction. A sample keeps
  // the nearest pano to each grid point, so what it gains and loses is mostly the
  // same street seen from another pano; only its coverage compares between runs.
  let changeHtml = "";
  const change = formatChangeSummary(city.change);
  const sampled = PROVIDERS[city.provider]?.panoCountingModel === "sample";
  if (change && (change.coverage || !sampled)) {
    const lines = [
      !sampled && `<span class="change-added">${change.added}</span>, ` +
        `<span class="change-removed">${change.removed}</span>`,
      change.redated,
      change.coverage && `Coverage ${change.coverage}`,
    ];
    changeHtml = row(`Since ${escapeHtml(change.from)}`, lines.filter(Boolean).join("<br>"));
  }

  const collected = escapeHtml(city.latest_run_date) || (city.collection_info?.end_time
    ? new Date(city.collection_info.end_time).toLocaleDateString() : "on an unknown date");
  const snapshots = city.runs?.length > 1
    ? ` · ${city.runs.length} snapshots since <span class="nowrap">${escapeHtml(city.runs[0].run_date)}</span>` : "";

  const years = (value) => (value != null ? `${value.toFixed(1)} years` : "No data");
  const day = (value) => panoDateOrNull(value)?.toLocaleDateString();
  const [oldest, newest] = [day(ageStats.oldest_pano_date), day(ageStats.newest_pano_date)];
  const spread = ageStats.avg_pano_age_years != null && ageStats.stdev_pano_age_years != null
    ? ` <span class="popup-note">SD ${ageStats.stdev_pano_age_years.toFixed(1)}</span>` : "";

  // City/state/country names come from OSM/Nominatim (publicly editable
  // third-party data) — escape everything data-derived entering innerHTML.
  const body = document.createElement("div");
  body.className = "popup-scroll";
  body.innerHTML = `
    <h3>${escapeHtml(getCityLabel(city))}</h3>
    <p class="popup-collected">Collected ${collected}${snapshots}</p>
    <dl class="popup-stats">
      ${row("Coverage", city.coverage_rate_percent != null
        ? percent(city.coverage_rate_percent) +
          (PROVIDERS[city.provider]?.hasFlatImagery ? ' <span class="popup-note">360°</span>' : "")
        : "No data")}
      ${anyImageryHtml}
      ${noAnswerHtml}
      ${streetCoverageHtml}
      ${row("Median age", years(ageStats.median_pano_age_years))}
      ${row("Average age", years(ageStats.avg_pano_age_years) + spread)}
      ${oldest && newest ? row("Captured", `${oldest} – ${newest}`) : ""}
      ${row("Panoramas", panosHtml)}
      ${row("Area", `${city.search_area_km2.toFixed(1)} km²`)}
      ${changeHtml}
    </dl>
  `;
  container.appendChild(body);

  // Histogram chart
  const chartContainer = document.createElement("div");
  chartContainer.className = "popup-chart-container";

  const currentYear = new Date().getFullYear();
  // capture_year_histogram may be a {counts: {...}} wrapper, a bare year→count
  // map, or missing entirely for an empty run — buildFilledHistogram tolerates
  // all three (and the Math.min([]) === Infinity empty-run case, #69).
  const rawHistogram =
    city.capture_year_histogram?.counts || city.capture_year_histogram;
  const filledHistogram = buildFilledHistogram(rawHistogram, currentYear);

  chartContainer.appendChild(createPopupHistogram(filledHistogram, currentYear));
  body.appendChild(chartContainer);

  // Outside the part that scrolls, so it is always on screen.
  const btnWrap = document.createElement("div");
  btnWrap.className = "popup-actions";

  const link = document.createElement("a");
  link.href = `city.html?file=${encodeURIComponent(city.data_file.filename)}`;
  link.target = "_blank";
  link.rel = "noopener";
  link.className = "btn btn--primary view-details-btn";
  link.textContent = "View details";
  btnWrap.appendChild(link);
  container.appendChild(btnWrap);

  return container;
}

// ── Legend ─────────────────────────────────────────────────────

/**
 * Which columns of the legend carry an axis label: the first, every fifth
 * and the last, leaving out a fifth that would touch the last.
 *
 * @param {number} n - Number of columns.
 * @returns {number[]} Column indexes, ascending.
 *
 * @example
 *   legendAxisTicks(20); // [0, 5, 10, 15, 19]
 */
function legendAxisTicks(n) {
  const ticks = [0];
  for (let i = 5; i < n - 3; i += 5) ticks.push(i);
  if (n > 1) ticks.push(n - 1);
  return ticks;
}

/** "1,335 cities", "1 city". */
function citiesText(n) {
  return `${n.toLocaleString()} ${n === 1 ? "city" : "cities"}`;
}

/**
 * A low-to-high list as the legend shows it: the metric's best value at the right.
 *
 * @param {Object} metric - METRICS entry.
 * @param {Array} list - Anything in the order of its values, low first.
 * @returns {Array} The list, or a reversed copy.
 */
function bestLast(metric, list) {
  return metric.best === "low" ? list.slice().reverse() : list;
}

/** Height of the legend's tallest bar, and the least a bucket with a city gets. */
const LEGEND_BAR_PX = 44;
const LEGEND_BAR_MIN_PX = 2;

/**
 * Height of a bucket's bar. It grows with the square root of the count: one or two
 * buckets hold most cities, and next to 400 a straight scale draws 1 and 35 alike.
 *
 * @param {number} n - Cities in the bucket.
 * @param {number} maxCount - Cities in the fullest bucket.
 * @returns {number} Pixels; 0 for an empty bucket only.
 * @example legendBarHeight(35, 405) // 13
 */
function legendBarHeight(n, maxCount) {
  if (n === 0) return 0;
  return Math.max(LEGEND_BAR_MIN_PX, Math.round(LEGEND_BAR_PX * Math.sqrt(n / maxCount)));
}

/**
 * One bucket of the legend: a bar in the bucket's colour, as tall as the bucket
 * has cities, on its piece of the ramp. A real <button>: native Enter and Space,
 * native focus, with aria-pressed carrying the filter state.
 *
 * @param {Object} metric - Active METRICS entry.
 * @param {number} bucket - Bucket id.
 * @param {number} maxCount - Cities in the fullest bucket, for the bar height.
 * @returns {string} HTML.
 */
function legendBucketHtml(metric, bucket, maxCount) {
  const n = bucketCounts.get(bucket) ?? 0;
  const color = metric.bucketColor(bucket, currentProvider);
  const bar = legendBarHeight(n, maxCount);
  return `
      <button type="button" class="legend-column" data-bucket="${bucket}" aria-pressed="false"
              aria-label="${metric.label} ${metric.bucketLabel(bucket)}: ${n > 0 ? citiesText(n) : "no cities"}">
        <span class="legend-bar" style="height:${bar}px;background:${color}"></span>
        <span class="legend-ramp" style="background:${color}"></span>
      </button>`;
}

/**
 * Fill the legend: a histogram whose bars are the map's colours, which is also
 * the filter. Each bar is a button that filters to its bucket, over a min-max
 * slider; the line below has the cities without a value and the filter's count.
 *
 * @param {Object[]} cities - Array of city records.
 */
function createLegend(cities) {
  const metric = METRICS[currentMetric];
  const legend = document.getElementById("legend");
  legend.setAttribute("aria-label", `${metric.label} legend`);

  const values = [];
  let noDataCount = 0;
  bucketCounts = new Map();
  cities.forEach((city) => {
    const value = metric.valueOf(city);
    if (value == null) {
      noDataCount++;
      return;
    }
    values.push(value);
    const bucket = metric.bucketOf(value);
    bucketCounts.set(bucket, (bucketCounts.get(bucket) || 0) + 1);
  });

  const buckets = metric.legendBuckets(values);
  filterBucketSpan = { min: Math.min(...buckets), max: Math.max(...buckets) };

  // A new legend means a new bucket space — drop any previous filter. The
  // URL-supplied ?filter= (validated against the real span) seeds the very
  // first build only; anything invalid is dropped from the URL rather than
  // half-applied.
  filterRange = null;
  if (pendingFilterParam != null) {
    filterRange = parseFilterParam(
      pendingFilterParam, filterBucketSpan.min, filterBucketSpan.max);
    pendingFilterParam = null;
  }
  updateFilterUrl();

  const maxCount = Math.max(1, ...bucketCounts.values());
  const bucketsHtml = bestLast(metric, buckets).map((b) => legendBucketHtml(metric, b, maxCount)).join("");

  // Range-filter slider: two native range inputs (keyboard accessible for free)
  // over a filled track marking the selected span. Skipped for one bucket.
  const hasSlider = filterBucketSpan.max > filterBucketSpan.min;
  // Right to left where low is best: the browser then draws the thumbs, and moves
  // them with the arrow keys, that way round, and the values stay what they are.
  const thumbHtml = (end, name) => `
        <input type="range" id="legend-slider-${end}"
               min="${filterBucketSpan.min}" max="${filterBucketSpan.max}" step="1"
               aria-label="${name} ${metric.sliderLabel}">`;
  const thumbs = bestLast(metric, [thumbHtml("lo", "Minimum"), thumbHtml("hi", "Maximum")]);
  const sliderHtml = hasSlider ? `
      <div class="legend-slider dual-range" dir="${metric.best === "low" ? "rtl" : "ltr"}">
        <div class="dual-range-track" aria-hidden="true">
          <div class="dual-range-fill" id="legend-slider-fill"></div>
        </div>
        ${thumbs.join("")}
      </div>` : "";

  const n = buckets.length;
  const ticks = metric.axisTicks ?? legendAxisTicks(n).map((i) =>
    [i, i === n - 1 ? metric.rampEnds(buckets)[1] : String(buckets[i])]);
  legend.innerHTML = `
    <div class="legend-columns">${bucketsHtml}</div>
    <div class="legend-axis${n < 8 ? " few" : ""}" aria-hidden="true">
      ${bestLast(metric, ticks).map(([at, text]) =>
        `<span style="--i:${metric.best === "low" ? n - 1 - at : at}">${text}</span>`).join("")}
    </div>
    ${sliderHtml}
    <div class="legend-foot">
      ${noDataCount > 0 ? `
      <span class="legend-nodata"><span class="legend-color" style="background:${NO_DATA_COLOR}"></span>
        ${metric.noDataLabel ?? "No data"} ${noDataCount.toLocaleString()}</span>` : ""}
      <span class="legend-readout">
        <span id="legend-filter-label" aria-live="polite"></span>
        <span id="legend-filter-count"></span>
      </span>
    </div>`;
  legend.style.setProperty("--n", n);

  legendFilterEls = hasSlider ? {
    lo: legend.querySelector("#legend-slider-lo"),
    hi: legend.querySelector("#legend-slider-hi"),
    fill: legend.querySelector("#legend-slider-fill"),
  } : null;

  if (legendFilterEls) {
    const { lo, hi } = legendFilterEls;
    // Each thumb clamps against the other, so lo ≤ hi always holds
    lo.addEventListener("input", () => {
      const hiV = parseInt(hi.value, 10);
      setFilterRange({ min: Math.min(parseInt(lo.value, 10), hiV), max: hiV });
    });
    hi.addEventListener("input", () => {
      const loV = parseInt(lo.value, 10);
      setFilterRange({ min: loV, max: Math.max(parseInt(hi.value, 10), loV) });
    });

    // Dragging the selected window itself (the band between the thumbs)
    // slides min and max together, width preserved. The thumbs' native
    // pointer handling is untouched — their pointerdowns target the range
    // INPUTs and are excluded here.
    const sliderEl = legend.querySelector(".legend-slider");
    const span = filterBucketSpan.max - filterBucketSpan.min;
    // Buckets per pixel to the right: fewer, where low is at the right.
    const toBuckets = (px, width) => (metric.best === "low" ? -px : px) * span / width;
    let windowDrag = null; // {startX, startMin, width, sliderWidth}

    sliderEl.addEventListener("pointerdown", (e) => {
      if (!filterRange || e.target.tagName === "INPUT") return;
      const rect = sliderEl.getBoundingClientRect();
      const bucketAt = (filterBucketSpan.min + filterBucketSpan.max) / 2 +
        toBuckets(e.clientX - rect.left - rect.width / 2, rect.width);
      // Only grabs inside the window (±half a bucket of slack) start a drag
      if (bucketAt < filterRange.min - 0.5 || bucketAt > filterRange.max + 0.5) return;
      windowDrag = {
        startX: e.clientX,
        startMin: filterRange.min,
        width: filterRange.max - filterRange.min,
        sliderWidth: rect.width,
      };
      sliderEl.setPointerCapture(e.pointerId);
      sliderEl.classList.add("dragging");
      e.preventDefault();
    });
    sliderEl.addEventListener("pointermove", (e) => {
      if (!windowDrag || !filterRange) return;
      const delta = Math.round(toBuckets(e.clientX - windowDrag.startX, windowDrag.sliderWidth));
      const min = Math.max(filterBucketSpan.min,
        Math.min(windowDrag.startMin + delta,
          filterBucketSpan.max - windowDrag.width));
      if (min !== filterRange.min) {
        setFilterRange({ min, max: min + windowDrag.width });
      }
    });
    const endWindowDrag = () => {
      windowDrag = null;
      sliderEl.classList.remove("dragging");
    };
    sliderEl.addEventListener("pointerup", endWindowDrag);
    sliderEl.addEventListener("pointercancel", endWindowDrag);
  }

  // A click filters to that one bucket, or clears the filter when it is already
  // the sole selection. (Buttons handle keyboard activation natively.)
  legend.querySelectorAll(".legend-column").forEach((item) => {
    const bucket = parseInt(item.dataset.bucket, 10);
    item.addEventListener("click", () => {
      const isSoleSelection = filterRange != null &&
        filterRange.min === bucket && filterRange.max === bucket;
      setFilterRange(isSoleSelection ? null : { min: bucket, max: bucket });
    });
    // Pointing at a bucket, or tabbing to it, reads out its own count.
    ["pointerenter", "focus"].forEach((type) =>
      item.addEventListener(type, () => updateLegendReadout(bucket)));
    ["pointerleave", "blur"].forEach((type) =>
      item.addEventListener(type, () => updateLegendReadout()));
  });

  updateLegendFilterUI();
}

/** Cities in an inclusive bucket range of the active legend. */
function countInRange({ min, max }) {
  let n = 0;
  bucketCounts.forEach((count, bucket) => {
    if (bucket >= min && bucket <= max) n += count;
  });
  return n;
}

/**
 * Write the line under the legend: one bucket's count while it is pointed at,
 * else the filter and its count, else nothing.
 *
 * @param {number} [bucket] - The bucket pointed at or focused.
 */
function updateLegendReadout(bucket) {
  const label = document.getElementById("legend-filter-label");
  if (!label) return;
  const metric = METRICS[currentMetric];
  // Hidden, not emptied: it is a live region, and only a new filter is news.
  label.hidden = bucket != null;
  let count = filterRange ? citiesText(countInRange(filterRange)) : "";
  if (bucket != null) {
    count = `${metric.bucketLabel(bucket)}: ${citiesText(bucketCounts.get(bucket) ?? 0)}`;
  }
  document.getElementById("legend-filter-count").textContent = count;
}

/**
 * Sync the legend's filter UI — slider thumbs, filled track, readout, and
 * which bars are faded — to the current filterRange.
 */
function updateLegendFilterUI() {
  const metric = METRICS[currentMetric];
  const legend = document.getElementById("legend");
  const range = filterRange ?? filterBucketSpan;

  document.getElementById("legend-filter-label").textContent = filterRange
    ? metric.rangeLabel(range.min, range.max)
    : "";
  updateLegendReadout();
  updatePanelHead();

  if (legendFilterEls) {
    const { lo, hi, fill } = legendFilterEls;
    lo.value = String(range.min);
    hi.value = String(range.max);
    lo.setAttribute("aria-valuetext", metric.bucketLabel(range.min));
    hi.setAttribute("aria-valuetext", metric.bucketLabel(range.max));

    // Together at one end, only one of the thumbs can still move: raise it.
    const together = range.min === range.max;
    lo.style.zIndex = together && range.max === filterBucketSpan.max ? "1" : "";
    hi.style.zIndex = together && range.min === filterBucketSpan.min ? "1" : "";
    // The window is only draggable while a filter is active (a full-span
    // fill has nowhere to slide) — the class carries the grab cursor
    fill.classList.toggle("draggable", filterRange != null);

    const span = filterBucketSpan.max - filterBucketSpan.min;
    const loPct = ((range.min - filterBucketSpan.min) / span) * 100;
    const hiPct = ((range.max - filterBucketSpan.min) / span) * 100;
    fill.style.insetInlineStart = `${loPct}%`;
    fill.style.width = `${hiPct - loPct}%`;
  }

  legend.querySelectorAll(".legend-column").forEach((item) => {
    const bucket = parseInt(item.dataset.bucket, 10);
    const inRange = filterRange != null &&
      bucket >= filterRange.min && bucket <= filterRange.max;
    item.classList.toggle("dimmed", filterRange != null && !inRange);
    item.setAttribute("aria-pressed", String(inRange));
  });
}

/** Reflect filterRange in the URL (?filter=MIN-MAX), mirroring setProvider. */
function updateFilterUrl() {
  const url = new URL(window.location);
  if (filterRange) {
    url.searchParams.set("filter", `${filterRange.min}-${filterRange.max}`);
  } else {
    url.searchParams.delete("filter");
  }
  history.replaceState(null, "", url);
}

/**
 * Set (or clear, with null) the active metric filter and update every
 * dependent surface: URL, legend UI, map, and scatter plot.
 *
 * @param {?{min: number, max: number}} range - Inclusive bucket range.
 */
function setFilterRange(range) {
  // Selecting the full span means "no filter"
  if (range != null &&
      range.min <= filterBucketSpan.min && range.max >= filterBucketSpan.max) {
    range = null;
  }
  filterRange = range;
  updateFilterUrl();
  updateLegendFilterUI();
  applyFilter();
}

// ── Highlighting helpers ──────────────────────────────────────

/** True when a city's value falls in the active filterRange. */
function isInFilterRange(city) {
  const metric = METRICS[currentMetric];
  const value = metric.valueOf(city);
  if (value == null) return false; // no data is never inside a range
  const bucket = metric.bucketOf(value);
  return bucket >= filterRange.min && bucket <= filterRange.max;
}

/** Whether the active filter leaves a city out. */
function isFilteredOut(city) {
  return filterRange !== null && !isInFilterRange(city);
}

// True once a filter has brought its cities to the front of the draw order.
let drawOrderChanged = false;

/**
 * Show the active filter on the map and the plot: cities outside it fade as a
 * whole, the ones inside keep their look and come to the front.
 */
function applyFilter() {
  mapRectangles.forEach((rect) => {
    const out = isFilteredOut(rect.city);
    rect.getElement().classList.toggle("out", out);
    rect.silhouette?.getElement().classList.toggle("out", out);
    // mapRectangles is in draw order (cityDrawOrder), so this also restores it.
    if (!out && (filterRange || drawOrderChanged)) rect.bringToFront();
  });
  drawOrderChanged = filterRange !== null;
  if (!scatterChart) return;
  const [dots] = scatterChart.data.datasets;
  dots.backgroundColor = plotDotColors(dots.data);
  scatterChart.update("none");
}

// ── The highlighted city ──────────────────────────────────────
//
// One look wherever it comes from (a dot on the map or the plot, the search, an
// open popup): a large ringed mark over everything, with the city's name. It is
// an element of its own, and the other cities fade as one layer, so pointing at
// a city restyles none of the 1,300 marks.

/** Diameter of the highlighted dot, ring included. */
const HIGHLIGHT_PX = 24;

let highlightedCity = null;
let highlightNear = null; // the longitude pointed at; null from the plot or search
let popupCity = null; // the open popup's, which a passing hover gives way to
let popupNear; // and its longitude
let popupAt; // and where it was asked for

/**
 * Where the highlight goes for a city at a point: there while it can be seen,
 * else at the edge of the open map, turned toward it. Pure.
 *
 * @param {{x: number, y: number}} at - The city, in container px.
 * @param {{left: number, top: number, right: number, bottom: number}} free -
 *   Part of the map that nothing covers.
 * @param {Object[]} covers - Rectangles of everything over the map, with null
 *   for a part that is not there.
 * @param {{width: number, height: number}} size - Of the map.
 * @returns {{x: number, y: number, angle: ?number}} `angle` in degrees from
 *   pointing right, clockwise; null when the city itself is in view.
 *
 * @example
 *   pointToward({ x: -50, y: 300 }, { left: 10, top: 10, right: 790, bottom: 590 }, [],
 *     { width: 800, height: 600 }); // { x: 10, y: 300, angle: 180 }
 */
function pointToward(at, free, covers, size) {
  const inside = (box) =>
    at.x >= box.left && at.x <= box.right && at.y >= box.top && at.y <= box.bottom;
  const onMap = inside({ left: 0, top: 0, right: size.width, bottom: size.height });
  if (onMap && !covers.filter(Boolean).some(inside)) return { x: at.x, y: at.y, angle: null };
  const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
  const x = clamp(at.x, free.left, free.right);
  const y = clamp(at.y, free.top, free.bottom);
  return { x, y, angle: (Math.atan2(at.y - y, at.x - x) * 180) / Math.PI };
}

/** What floats over the map, and the part of it under none of that. */
function coversAndFree() {
  const size = { width: map.getSize().x, height: map.getSize().y };
  const box = (selector) => document.querySelector(selector)?.getBoundingClientRect() ?? null;
  const [header, search, panel, zoom, charts, attribution, credit] = [".site-header",
    "#city-search-input", "#map-panel", ".leaflet-control-zoom", "#map ~ .chart-container",
    ".leaflet-control-attribution", "body > #credit"].map(box);
  const sheet = layoutMode() === "sheet";
  const across = sheet || (layoutMode() === "side" && isPanelClosed());
  // The arrow is round its point, so it stays half its size from the edge.
  const gap = CHROME_GAP_PX + HIGHLIGHT_PX / 2;
  const free = {
    left: (across ? 0 : Math.max(search.right, panel.right)) + gap,
    top: (sheet ? Math.max(header.bottom, zoom.bottom) : across ? panel.bottom : header.bottom) + gap,
    right: (sheet ? size.width : zoom.left) - gap, // a row on a phone, a column elsewhere
    bottom: Math.min(attribution.top, sheet && panel.height ? panel.top : size.height, charts?.top ?? size.height) - gap,
  };
  return { size, free, covers: [header, search, panel, zoom, charts, attribution, credit] };
}

/**
 * The copy of a city to point at: the nearest one that nothing covers, or if
 * there is none, the nearest.
 *
 * @param {Object} city
 * @param {number} [near] - A longitude; the middle of the map by default.
 * @returns {L.LatLng}
 */
function copyInView(city, near = map.getCenter().lng) {
  const { size, free, covers } = coversAndFree();
  const nearest = boundsNear(city.bounds, near).getCenter();
  return [0, -360, 360]
    .map((shift) => L.latLng(nearest.lat, nearest.lng + shift))
    .sort((a, b) => Math.abs(a.lng - near) - Math.abs(b.lng - near))
    .find((at) => pointToward(map.latLngToContainerPoint(at), free, covers, size).angle === null)
    ?? nearest;
}

/** Draw, move or remove the highlight for `highlightedCity`. */
function placeHighlight() {
  const el = document.getElementById("city-highlight");
  el.hidden = highlightedCity === null;
  map.getContainer().classList.toggle("has-highlight", !el.hidden);
  if (el.hidden) return;
  const rect = mapRectangles.find((r) => r.city === highlightedCity);
  const { size, free, covers } = coversAndFree();
  const at = map.latLngToContainerPoint(
    copyInView(highlightedCity, highlightNear ?? map.getCenter().lng));
  const area = rect.isDot ? null : sizeOnScreen(rect.getBounds());
  let spot = pointToward(at, free, covers, size);
  if (area && Math.abs(at.x - spot.x) < area.width / 2 && Math.abs(at.y - spot.y) < area.height / 2) {
    spot = { x: at.x, y: at.y, angle: null }; // the middle is covered, the rest is not
  }
  const away = spot.angle !== null;
  const ring = away || !area ? { width: HIGHLIGHT_PX, height: HIGHLIGHT_PX } : area;
  el.classList.toggle("away", away);
  el.classList.toggle("area", !away && area !== null);
  el.classList.toggle("named-left", spot.x > (free.left + free.right) / 2);
  el.classList.toggle("unnamed", popupCity === highlightedCity); // the popup says it
  el.style.setProperty("--w", `${ring.width}px`);
  el.style.setProperty("--h", `${ring.height}px`);
  el.style.setProperty("--city-color", rect.cityColor);
  el.style.setProperty("--angle", `${spot.angle ?? 0}deg`);
  el.style.setProperty("--name-max",
    `${Math.max(spot.x - free.left, free.right - spot.x) - HIGHLIGHT_PX / 2}px`);
  el.querySelector(".city-name").textContent = getCityLabel(highlightedCity);
  L.DomUtil.setPosition(el, map.containerPointToLayerPoint([spot.x, spot.y]));
}

/** Highlight a city on the map only. */
function showHighlight(city, near = null) {
  clearTimeout(plotLeaveTimer);
  if (city === highlightedCity && near === highlightNear) return;
  highlightedCity = city;
  highlightNear = near;
  placeHighlight();
}

/**
 * Highlight a city on the map and in the plot.
 *
 * @param {?Object} city - The city record; null for none.
 * @param {number} [near] - Longitude that was pointed at, to tell copies apart.
 */
function highlightCity(city, near) {
  if (city === null && highlightedCity === null) return;
  showHighlight(city, near);
  highlightPlotDot(city);
}

/** Back to the open popup's city, or to none. */
function resetHighlights() {
  highlightCity(popupCity, popupNear);
}

/** Make the highlight's layer: over the cities, under the popups. */
function initHighlight() {
  const pane = map.createPane("highlight");
  pane.style.zIndex = 620;
  pane.append(document.getElementById("city-highlight"));
  map.on("move zoomend resize", () => {
    if (highlightedCity) placeHighlight();
  });
}

// ── City search ──────────────────────────────────────────────

/**
 * Build the display label for a city record.
 *
 * A thin alias for the shared builder in streetscape-utils.js. This was a
 * hand-copied duplicate of those four lines — which is precisely why this page
 * went on spelling out "Seattle, Washington, United States" while the tables
 * were free to change how a city is named. Renders "Seattle, WA, US"; use
 * `cityFullLabel` wherever the spelled-out form is what is wanted.
 *
 * @param {Object} city
 * @returns {string}
 */
function getCityLabel(city) {
  return cityDisplayLabel(city);
}

let mapIsMoving = false;
map.on("movestart", () => { mapIsMoving = true; });
map.on("moveend", () => { mapIsMoving = false; });

let pendingMove = null; // what waits for the map to arrive, if anything

/**
 * Do something once the map arrives, instead of whatever waited for that.
 *
 * @param {?Function} then - null to only forget what waited.
 */
function afterMove(then) {
  if (pendingMove) map.off("moveend", pendingMove);
  pendingMove = then && (() => {
    pendingMove = null;
    then();
  });
  if (pendingMove) map.once("moveend", pendingMove);
}

/**
 * Select a city: highlight it on the map and the plot, zoom to it, and open
 * its popup, which takes the keyboard focus.
 * @param {Object} city
 */
function selectCity(city) {
  const rect = mapRectangles.find((r) => r.city === city);
  if (!rect) return;
  if (layoutMode() === "sheet") setPanelOpen(false);
  highlightCity(city);

  // Settle any move in progress first: its moveend would open the popup early.
  afterMove(null);
  // Not stop(), which also rounds the zoom, in a step of its own with a moveend.
  map._stop();
  if (map._animatingZoom) {
    // Nothing stops a zoom step, whose moveend is still to come.
    afterMove(() => selectCity(city));
    return;
  }
  // Registered before the move: without an animation, moveend fires inside it.
  afterMove(() => {
    openCityPopup(rect);
    rect.getPopup().getElement().focus({ preventScroll: true });
    popupReturnsFocus = true;
  });

  // Zoom to the city rectangle with some padding, the short way round
  const b = boundsNear(city.bounds);
  const pad = Math.max(b.getNorth() - b.getSouth(), b.getEast() - b.getWest()) * 3;
  map.flyToBounds([
    [b.getSouth() - pad, b.getWest() - pad],
    [b.getNorth() + pad, b.getEast() + pad],
  ], { ...chromeFitOptions(), duration: 1.2, animate: !prefersReducedMotion() });
}

// True while the open popup was reached from the search box, so that closing it
// goes back there.
let popupReturnsFocus = false;

/** Make every popup a named dialog that Escape closes from inside. */
function initPopupKeyboard() {
  map.on("popupopen", ({ popup }) => {
    const el = popup.getElement();
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-label", popup.getElement().querySelector("h3")?.textContent ?? "City");
    el.setAttribute("tabindex", "-1");
    el.onkeydown = (e) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      map.closePopup();
    };
  });
  map.on("popupclose", ({ popup }) => {
    const focused = document.activeElement;
    if (popup.getElement().contains(focused)) {
      // To the search only for a keyboard: on a phone it would bring one up.
      const toSearch = popupReturnsFocus && focused.matches(":focus-visible");
      const back = toSearch ? document.getElementById("city-search-input") : map.getContainer();
      back.focus({ preventScroll: true });
    }
    popupReturnsFocus = false;
  });
}

// Search state shared across provider re-renders: the entry list is
// swapped per provider, but DOM listeners are attached exactly once.
let searchEntries = [];
let searchInitialized = false;

/**
 * Initialise (or, on provider switch, re-populate) the city search
 * autocomplete. Safe to call repeatedly.
 * @param {Object[]} cities - Array of city records.
 */
function initCitySearch(cities) {
  // Pre-compute labels and sort alphabetically
  searchEntries = cities
    // `search` carries the SPELLED-OUT label beside the abbreviated display
    // one: the visible text is now "Dublin, IN, US", and matching only that
    // would mean typing "Indiana" or "United States" found nothing.
    .map((city) => ({ city, label: getCityLabel(city), search: cityFullLabel(city) }))
    .sort((a, b) => a.label.localeCompare(b.label));

  const input = document.getElementById("city-search-input");
  input.placeholder = `Search ${citiesText(cities.length)}`;
  if (searchInitialized) return;
  searchInitialized = true;

  const list = document.getElementById("city-search-results");
  let activeIdx = -1;
  let matches = [];

  /** Show or hide the dropdown. */
  function showDropdown(show) {
    list.classList.toggle("visible", show);
    input.setAttribute("aria-expanded", String(show));
  }

  /** Render the current matches into the dropdown list. */
  function renderMatches() {
    list.innerHTML = "";
    activeIdx = -1;

    if (matches.length === 0) {
      showDropdown(false);
      return;
    }

    matches.forEach((entry, i) => {
      const li = document.createElement("li");
      li.setAttribute("role", "option");
      li.setAttribute("tabindex", "-1");
      li.id = `city-option-${i}`;
      li.textContent = entry.label;
      li.addEventListener("mousedown", (e) => {
        e.preventDefault(); // keep focus on input
        pickMatch(i);
      });
      li.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          pickMatch(i);
        } else if (e.key === "ArrowDown") {
          e.preventDefault();
          const next = Math.min(i + 1, matches.length - 1);
          setActive(next);
          list.children[next].focus();
        } else if (e.key === "ArrowUp") {
          e.preventDefault();
          if (i === 0) {
            input.focus();
          } else {
            setActive(i - 1);
            list.children[i - 1].focus();
          }
        } else if (e.key === "Escape") {
          showDropdown(false);
          input.focus();
        }
      });
      list.appendChild(li);
    });

    showDropdown(true);
  }

  /** Commit a selection by index. */
  function pickMatch(idx) {
    if (idx < 0 || idx >= matches.length) return;
    const entry = matches[idx];
    input.value = entry.label;
    showDropdown(false);
    selectCity(entry.city);
  }

  /** Set the visual active state for keyboard navigation. */
  function setActive(idx) {
    const items = list.querySelectorAll("li");
    items.forEach((li) => li.classList.remove("active"));
    activeIdx = idx;
    if (idx >= 0 && idx < items.length) {
      items[idx].classList.add("active");
      items[idx].scrollIntoView({ block: "nearest" });
      input.setAttribute("aria-activedescendant", items[idx].id);
    } else {
      input.removeAttribute("aria-activedescendant");
    }
  }

  input.addEventListener("input", () => {
    const query = input.value.trim().toLowerCase();
    if (query.length === 0) {
      matches = [];
      renderMatches();
      resetHighlights();
      return;
    }

    // Filter: prefer starts-with, then contains
    const startsWith = [];
    const contains = [];
    for (const entry of searchEntries) {
      const lower = entry.label.toLowerCase();
      const full = entry.search.toLowerCase();
      if (lower.startsWith(query) || full.startsWith(query)) startsWith.push(entry);
      else if (lower.includes(query) || full.includes(query)) contains.push(entry);
    }
    matches = startsWith.concat(contains).slice(0, 15);
    renderMatches();
  });

  input.addEventListener("keydown", (e) => {
    if (!list.classList.contains("visible")) return;

    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActive(Math.min(activeIdx + 1, matches.length - 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive(Math.max(activeIdx - 1, 0));
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (activeIdx >= 0) {
        pickMatch(activeIdx);
      } else if (matches.length > 0) {
        pickMatch(0);
      }
    } else if (e.key === "Escape") {
      showDropdown(false);
    } else if (e.key === "Tab" && list.classList.contains("visible")) {
      e.preventDefault();
      const target = activeIdx >= 0 ? activeIdx : 0;
      setActive(target);
      list.children[target].focus();
    }
  });

  // Close dropdown when clicking elsewhere
  document.addEventListener("click", (e) => {
    if (!e.target.closest("#city-search")) {
      showDropdown(false);
    }
  });

  // Reset button: clear search AND the metric filter, reset highlights,
  // back to the opening view
  document.getElementById("city-search-reset").addEventListener("click", () => {
    input.value = "";
    matches = [];
    showDropdown(false);
    setFilterRange(null);
    map.closePopup();
    resetHighlights();
    showOpeningView(!prefersReducedMotion());
  });
}

// ── Scatter plot ─────────────────────────────────────────────

/** A design token's value, for the canvases CSS cannot reach. */
function cssToken(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

const PLOT_GRID = { color: "rgb(255 255 255 / 0.1)", drawTicks: false };

/**
 * Paint the plot area in the basemap's tone. The ramps are built for that
 * background: on white the newest ages, pale yellow, are nearly invisible.
 */
const plotSurfacePlugin = {
  id: "plotSurface",
  beforeDraw(chart) {
    const { left, top, width, height } = chart.chartArea;
    chart.ctx.save();
    chart.ctx.fillStyle = MAP_SURFACE_COLOR;
    chart.ctx.fillRect(left, top, width, height);
    chart.ctx.restore();
  },
};

/** Draw y = x under the dots: on it, a city has the same on both axes. */
const plotLinePlugin = {
  id: "plotLine",
  beforeDatasetsDraw({ ctx, scales: { x, y } }, _args, { color }) {
    const from = Math.max(x.min, y.min);
    const to = Math.min(x.max, y.max);
    if (from >= to) return; // zoomed in on one side of it
    ctx.save();
    ctx.strokeStyle = color;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(x.getPixelForValue(from), y.getPixelForValue(from));
    ctx.lineTo(x.getPixelForValue(to), y.getPixelForValue(to));
    ctx.stroke();
    ctx.restore();
  },
};

/**
 * Show what depends on the zoom: the button that resets it exactly while the
 * plot is zoomed or panned, and the count of the pile at zero otherwise, as that
 * is under the button.
 */
function updateChartZoomReset() {
  const zoomed = scatterChart?.isZoomedOrPanned() ?? false;
  document.querySelector(".chart-zoom-reset").hidden = !zoomed;
  const pile = document.getElementById("plot-pile");
  pile.hidden = zoomed || !pile.textContent;
}

/** The PLOTS key of the plot shown now. */
function currentPlot() {
  return plotChoice[METRICS[currentMetric].dataset];
}

/**
 * Options of the plot menu, every plot in its group.
 *
 * @param {Object} plots - PLOTS.
 * @param {Object<string, string>} groups - PLOT_GROUPS.
 * @param {string} current - Key of the plot shown.
 * @returns {string} HTML for the inside of #plot-select.
 */
function plotSelectHtml(plots, groups, current) {
  return Object.entries(groups).map(([dataset, label]) => `
    <optgroup label="${escapeHtml(label)}">${Object.entries(plots)
      .filter(([, plot]) => plot.dataset === dataset)
      .map(([key, plot]) =>
        `<option value="${key}"${key === current ? " selected" : ""}>${escapeHtml(plot.name)}</option>`)
      .join("")}</optgroup>`).join("");
}

/**
 * Show a plot. The map shows the same data as the plot, so one of the other data
 * set takes "Color by" along, which clears the filter as any change of it does.
 *
 * @param {string} key - PLOTS key.
 */
function setPlot(key) {
  plotChoice[PLOTS[key].dataset] = key;
  const metric = metricForPlot(key, currentMetric, lastGridMetric);
  if (metric !== currentMetric) {
    setMetric(metric);
    // On a phone the map may be out of sight, and to a screen reader it always is.
    document.getElementById("plot-status").textContent =
      `Map now shows ${METRICS[metric].label.toLowerCase()}`;
  } else if (rawCitiesData) {
    createScatterPlot(mapRectangles.map((rect) => rect.city));
  }
}

/**
 * A dot in words: its value on both axes, and of what colors it if that is
 * neither of them.
 *
 * @param {Object} dot - An item of the plot's data.
 * @returns {string[]}
 */
function plotDotLines({ city, values }) {
  const plot = PLOTS[currentPlot()];
  const axes = [plot.x, plot.y];
  const lines = axes.map((axis, i) =>
    `${axis.title.replace(/ \([^)]*\)$/, "")}: ${axis.format(values[i])}`);
  if (!axes.some((axis) => axis.metricOf?.(currentProvider) === currentMetric)) {
    const metric = METRICS[currentMetric];
    // Beside two providers' numbers, a third one's needs its name.
    const label = currentPlot() === "providers"
      ? `${PROVIDERS[currentProvider].shortLabel} ${metric.label.toLowerCase()}` : metric.label;
    lines.push(`${label}: ${metric.formatValue(metric.valueOf(city))}`);
  }
  return lines;
}

/** How long the plot keeps its last city once the pointer is between two dots. */
const PLOT_LEAVE_MS = 80;
let plotLeaveTimer = null;

/** Show the city of the dot pointed at, or after a moment without one, none. */
function onPlotHover(elements) {
  clearTimeout(plotLeaveTimer);
  if (elements.length > 0) showHighlight(elements[0].element.$context.raw.city);
  // A finger leaves at once, and its city has to outlast closing the sheet.
  else if (!plotPress.touch) plotLeaveTimer = setTimeout(resetHighlights, PLOT_LEAVE_MS);
}

/** Chart.js's own onHover is silent once the pointer leaves the axes. */
const plotHoverPlugin = {
  id: "plotHover",
  afterEvent(chart, { event }) {
    if (event.type !== "click") onPlotHover(chart.getActiveElements());
  },
};

// The city already shown when a finger went down on the plot; null for a mouse.
let plotPress = { touch: false, city: null };

/**
 * Go to the city of a clicked dot. A finger cannot point first, so its first
 * tap shows the city, as pointing does, and the next one goes there.
 */
function onPlotClick(_event, elements) {
  if (elements.length === 0) {
    resetHighlights();
    return;
  }
  const { city } = elements[0].element.$context.raw;
  if (plotPress.touch && plotPress.city !== city) highlightCity(city);
  else selectCity(city);
}

/**
 * numbersWithRoom for a horizontal log axis that Chart.js is still building, so
 * it cannot be asked for pixels yet, only for its width.
 */
function logNumbersWithRoom({ ctx, min, max, width, options }, values, text) {
  ctx.save();
  ctx.font = Chart.helpers.toFont(options.ticks.font).string;
  const kept = numbersWithRoom(values, (v) => width * Math.log(v / min) / Math.log(max / min),
    (v) => ctx.measureText(text.format(v)).width);
  ctx.restore();
  return kept;
}

/**
 * Chart.js options for one axis of a plot.
 *
 * @param {Object} axis - Of a PLOTS entry.
 * @param {number} top - Its highest value, or of both axes where they are alike.
 * @returns {Object}
 */
function plotAxisOptions(axis, top) {
  const { to, from, ticks } = plotAxisScale(axis.scale);
  const options = {
    grid: PLOT_GRID,
    ticks: { maxRotation: 0, padding: 6 },
    title: { display: true, text: axis.title },
  };
  if (axis.scale === "count") {
    Object.assign(options, { beginAtZero: true });
    Object.assign(options.ticks, { precision: 0, includeBounds: false });
  } else if (axis.scale === "percent") {
    Object.assign(options, { min: 0, max: 100 });
  } else if (axis.scale === "sqrt") {
    Object.assign(options, { min: 0, max: to(Math.max(1, Math.ceil(top))) });
  } else {
    options.type = "logarithmic";
  }
  if (ticks) {
    const text = new Intl.NumberFormat("en", {
      notation: axis.scale === "log" ? "compact" : "standard", maximumSignificantDigits: 6,
    });
    options.ticks.autoSkip = false;
    options.ticks.callback = (place) => text.format(from(place));
    // From the range in view, so an axis zoomed into has numbers too.
    options.afterBuildTicks = (scale) => {
      const fit = axis.scale === "log" ? (values) => logNumbersWithRoom(scale, values, text) : undefined;
      scale.ticks = ticks(from(scale.min), from(scale.max), fit).map((v) => ({ value: to(v) }));
    };
  }
  return options;
}

/**
 * Create the current plot, one dot per city in the map's colors. Replaces the
 * one before it.
 *
 * @param {Object[]} cities - Array of city records, in the map's drawing order.
 */
function createScatterPlot(cities) {
  const metric = METRICS[currentMetric];
  const plot = PLOTS[currentPlot()];
  const points = plotPoints(cities, plot, metric, {
    provider: currentProvider,
    walkOf: (provider, cityId) => walksByKey.get(`${provider}|${cityId}`) ?? null,
  });
  const [x, y] = [plot.x, plot.y].map((axis) => plotAxisScale(axis.scale).to);
  const data = points.map((point) => ({
    x: x(point.x),
    y: y(point.y),
    values: [point.x, point.y],
    city: point.city,
    color: metric.color(metric.valueOf(point.city), currentProvider),
  }));

  scatterChart?.destroy();
  scatterChart = null;
  const canvas = document.getElementById("cityScatter");
  canvas.hidden = data.length === 0;
  document.getElementById("plot-empty").hidden = data.length > 0;
  document.getElementById("plot-pile").textContent = plotPileText(plot, points) ?? "";
  document.getElementById("plot-help").textContent =
    `${plot.help(PROVIDERS[currentProvider])} ` +
    plotCountText(data.length, cities.length);
  updateChartZoomReset();
  if (data.length === 0) return;

  canvas.setAttribute("aria-label",
    `Scatter plot: ${plot.y.noun} against ${plot.x.noun}, ${citiesText(data.length)}. ` +
    "Arrow keys move between cities, Enter goes to one.");

  Chart.defaults.font.family = cssToken("--font-ui");
  Chart.defaults.color = cssToken("--ink-muted");
  const topOf = (key) => points.reduce((most, p) => Math.max(most, p[key]), 0);
  const tops = { x: topOf("x"), y: topOf("y") };
  if (plot.line) tops.x = tops.y = Math.max(tops.x, tops.y);
  const options = {
    responsive: true,
    maintainAspectRatio: false,
    animation: false,
    layout: { padding: { top: 8, right: 8 } }, // half a ringed dot, at 100%
    // No touch events: a finger that starts here is usually scrolling. A tap
    // still arrives, as a mouse move and a click.
    events: ["mousemove", "mouseout", "click"],
    // One city at a time, however many dots lie under the pointer.
    interaction: { mode: "nearest", intersect: true },
    plugins: {
      legend: { display: false },
      plotLine: { color: cssToken("--line-control") },
      tooltip: {
        displayColors: false,
        caretPadding: 10,
        filter: (_item, i) => i === 0,
        callbacks: {
          label: (ctx) => [
            getCityLabel(ctx.raw.city),
            ...plotDotLines(ctx.raw),
          ],
        },
      },
      // Wheel/pinch zoom + drag pan (chartjs-plugin-zoom; the button or a
      // double-click resets — wired in initChartZoomReset). ~1,300 overlapping
      // dots need zoom to disambiguate. `limits: original` stops
      // panning/zooming out beyond the data extent. No drag pan for a finger:
      // it takes the gesture that scrolls the panel the plot is in.
      zoom: {
        zoom: {
          wheel: { enabled: true }, pinch: { enabled: true }, mode: "xy",
          onZoomComplete: updateChartZoomReset,
        },
        pan: {
          enabled: window.matchMedia("(pointer: fine)").matches, mode: "xy",
          onPanComplete: updateChartZoomReset,
        },
        limits: {
          x: { min: "original", max: "original" },
          // Room for three whole numbers, or an axis of counts runs out of them.
          y: {
            min: "original", max: "original",
            minRange: plot.y.scale === "count" ? 3 : undefined,
          },
        },
      },
    },
    scales: { x: plotAxisOptions(plot.x, tops.x), y: plotAxisOptions(plot.y, tops.y) },
    onClick: onPlotClick,
  };

  scatterChart = new Chart(canvas, {
    type: "scatter",
    plugins: [plotSurfacePlugin, plotHoverPlugin, ...(plot.line ? [plotLinePlugin] : [])],
    data: {
      datasets: [{
        data,
        backgroundColor: plotDotColors(data),
        borderWidth: 0,
        pointRadius: 3,
        pointHitRadius: window.matchMedia("(pointer: coarse)").matches ? 14 : 4,
        // The highlighted city, drawn over the others: the map's ring, smaller.
        pointHoverRadius: 7,
        pointHoverBorderWidth: 2,
        hoverBorderColor: "#ffffff",
        hoverBackgroundColor: data.map((d) => d.color),
        // 75%-opaque: with ~1,300 overlapping dots, slight translucency shows
        // density instead of a solid mass (plotDotColors).
        // Let marks at the scale extremes (100% coverage, rightmost pano
        // counts) draw their full circle instead of being cut by the plot
        // edge; 8px covers pointHoverRadius + border.
        clip: 8,
      }],
    },
    options,
  });
  if (highlightedCity) highlightPlotDot(highlightedCity); // an open popup's
}

/** Each dot's fill: a filter fades the ones outside it. */
function plotDotColors(data) {
  return data.map(({ city, color }) =>
    withAlpha(color, filterRange && !isInFilterRange(city) ? 0.12 : 0.75));
}

/** Ring one city's dot, or none. Cheap: no other dot is restyled. */
function highlightPlotDot(city, withTooltip = false) {
  if (!scatterChart) return;
  const index = scatterChart.data.datasets[0].data.findIndex((d) => d.city === city);
  const active = index < 0 ? [] : [{ datasetIndex: 0, index }];
  scatterChart.setActiveElements(active);
  scatterChart.tooltip.setActiveElements(withTooltip ? active : [], { x: 0, y: 0 });
  scatterChart.draw();
}

/**
 * Step through the plot's cities from the keyboard, left to right, staying
 * inside the filter when there is one.
 *
 * @param {number} step - 1 or -1; Infinity and -Infinity are the two ends.
 */
function stepPlotCity(step) {
  const dots = scatterChart.data.datasets[0].data;
  const cities = dots
    .filter((d) => !filterRange || isInFilterRange(d.city))
    .sort((a, b) => a.x - b.x || a.y - b.y)
    .map((d) => d.city);
  if (cities.length === 0) return;
  const at = cities.indexOf(highlightedCity);
  const next = at < 0 && Math.abs(step) === 1
    ? (step > 0 ? 0 : cities.length - 1)
    : Math.max(0, Math.min(cities.length - 1, at + step));
  const city = cities[next];
  showHighlight(city);
  highlightPlotDot(city, true);
  document.getElementById("plot-status").textContent =
    [getCityLabel(city), ...plotDotLines(dots.find((d) => d.city === city))].join(", ");
}

const PLOT_KEYS = {
  ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1, End: Infinity, Home: -Infinity,
};

/** Fill and wire the plot menu, and wire the plot's presses and keys. */
function initScatterPlot() {
  const select = document.getElementById("plot-select");
  select.innerHTML = plotSelectHtml(PLOTS, PLOT_GROUPS, currentPlot());
  select.addEventListener("change", () => setPlot(select.value));
  const canvas = document.getElementById("cityScatter");
  canvas.addEventListener("pointerdown", (e) => {
    plotPress = { touch: e.pointerType !== "mouse", city: highlightedCity };
  });
  canvas.addEventListener("keydown", (e) => {
    if (!scatterChart) return;
    plotPress = { touch: false, city: null };
    if (e.key in PLOT_KEYS) stepPlotCity(PLOT_KEYS[e.key]);
    else if (e.key === "Enter" && highlightedCity) selectCity(highlightedCity);
    else return;
    e.preventDefault();
  });
  canvas.addEventListener("blur", () => {
    if (!plotPress.touch) resetHighlights();
  });
}

// ── Provider toggle & rendering ───────────────────────────────

/**
 * Render everything (legend, marks, scatter plot, search)
 * for the current provider and color-by metric from the already-fetched
 * payload.
 *
 * @param {boolean} [fitMap=false] - Fit the viewport to all cities
 *   (first render only; provider/metric switches keep the current view).
 */
function renderProvider(fitMap = false) {
  const providerInfo = PROVIDERS[currentProvider];
  const metric = METRICS[currentMetric];
  const { meta, cities } = adaptCitiesPayload(rawCitiesData, currentProvider);

  // Attach road-walk coverage from the sidecar manifest (issue #155). It is
  // NOT in the aggregate — folding it in is #102 — so METRICS.streets reads
  // what this merge writes onto each record.
  mergeStreetwalkStats(cities, streetwalkManifest);
  adaptedCityCount = cities.length;

  // Clear previous provider's view
  map.closePopup();
  resetHighlights();
  mapRectangles.forEach((rect) => {
    rect.silhouette?.remove();
    rect.remove();
  });
  mapRectangles.length = 0;
  scatterChart?.destroy();
  scatterChart = null;

  // Provider attribution (Mapillary's terms require visible attribution)
  Object.values(PROVIDERS).forEach((p) =>
    map.attributionControl.removeAttribution(p.attribution));
  map.attributionControl.addAttribution(providerInfo.attribution);

  // This map is one provider's view, so a city collected only by ANOTHER
  // provider has no rectangle, is unfindable in search, and is outside the
  // count — which was fine while every collected city had a GSV run, and is
  // not since #301 made a Mapillary-only city expressible. The view stays
  // per-provider (that is the whole point of the switcher); what changes is
  // that the gap is stated instead of being silently indistinguishable from
  // "we collect nothing there".
  const totalCollected = Array.isArray(rawCitiesData?.cities) ? rawCitiesData.cities.length : 0;
  const elsewhereCount = Math.max(0, totalCollected - cities.length);
  // Suppressed once it would dwarf the view it annotates: on the Mapillary view
  // "950 more cities" is literally true and reads as an outage. Below the view's
  // own count it is the #301-shaped case this exists for (a handful of cities
  // missing from an otherwise complete GSV map).
  const elsewhereNote =
    elsewhereCount && elsewhereCount < cities.length
      ? ` · <a href="grid.html">${elsewhereCount} more without ${providerInfo.label}</a>`
      : "";
  document.getElementById("stats").innerHTML = `Updated ${
    new Date(meta.generatedAt).toLocaleDateString([], { dateStyle: "medium" })}${elsewhereNote}`;
  document.getElementById("provider-help").textContent =
    `${providerInfo.label}: ${providerInfo.description}.`;
  document.getElementById("metric-help").textContent = metric.description;

  if (cities.length === 0) {
    // No legend → no filter (clear any range left over from the previous
    // provider, and its URL param)
    filterRange = null;
    legendFilterEls = null;
    bucketCounts = new Map();
    updateFilterUrl();
    updatePanelHead();
    document.getElementById("legend").innerHTML =
      `<p>No ${providerInfo.label} data yet</p>`;
    createScatterPlot([]);
    return;
  }

  // Legend
  createLegend(cities);

  // The marks, rarest values on top
  cityDrawOrder(cities, metric).forEach((city) => {
    const bounds = [
      [city.bounds.min_lat, city.bounds.min_lon],
      [city.bounds.max_lat, city.bounds.max_lon],
    ];

    const value = metric.valueOf(city);
    const color = value != null ? metric.color(value, currentProvider) : NO_DATA_COLOR;
    const rect = new CityMark(bounds, { className: "city" });
    rect.city = city;
    rect.cityColor = color;
    rect.silhouette = null;
    rect.addTo(map);
    styleMark(rect);
    // Content function: the popup DOM (including its Chart.js histogram)
    // is built on OPEN, not eagerly for all ~1,100 cities at render time —
    // and rebuilt each open, so a provider toggle can't leak stale charts.
    //
    // The popup lives inside the map pane's stacking context (the pane's
    // translate3d transform creates one), so NO z-index can lift it above the
    // fixed chrome. Instead openCityPopup measures the chrome and pans the map
    // until the popup sits clear of it. bindPopup's own click handler would
    // open it without that, and without the tap rules.
    rect.bindPopup(() => createTooltip(city), { minWidth: 0, maxWidth: POPUP_MAX_PX, autoPan: false });
    rect.off("click");
    rect.on("click", (e) => {
      L.DomEvent.stopPropagation(e);
      onMapClick(e, rect);
    });
    mapRectangles.push(rect);

    rect.on("popupopen", () => {
      // The same old-page check as updateSilhouettes.
      if (typeof decodeSilhouette === "undefined") return;
      const file = city.has_silhouette && city.json_file;
      if (file && !silhouetteCache.has(file) && !silhouettesInFlight.has(file)) {
        fetchSilhouette(file);
      }
    });
    rect.on("mouseover", (e) => highlightCity(city, e.latlng.lng));
    rect.on("mouseout", () => resetHighlights());
  });

  createScatterPlot(mapRectangles.map((rect) => rect.city));
  // A filter seeded from the URL (first render only: createLegend clears it
  // otherwise) fades the marks just made.
  if (filterRange) applyFilter();

  initCitySearch(cities);

  allCityBounds = cities.map((c) => [
    [c.bounds.min_lat, c.bounds.min_lon],
    [c.bounds.max_lat, c.bounds.max_lon],
  ]);
  // At once: the first view is where the page starts, not a move from somewhere.
  if (fitMap) showOpeningView(false);
  updateCityMarks();
  updateSilhouettes();
}

/**
 * Switch the active imagery provider, re-render from the cached payload,
 * and persist the choice in the URL.
 *
 * @param {string} provider - Provider key (see PROVIDERS).
 */
function setProvider(provider) {
  if (!isKnownProvider(provider) || provider === currentProvider) return;
  currentProvider = provider;

  const url = new URL(window.location);
  if (provider === "gsv") url.searchParams.delete("provider");
  else url.searchParams.set("provider", provider);
  history.replaceState(null, "", url);

  // Before the payload arrives, just record the choice — the initial
  // renderProvider(true) in loadData() picks it up. (Previously a click
  // during the fetch was silently reverted.)
  if (rawCitiesData) renderProvider();
}

/**
 * Markup for the provider radio group's options — one <label> per registered
 * provider, exactly one of them checked.
 *
 * Generated rather than hardcoded in index.html (issue #225). `?provider=` is
 * validated against the registry (isKnownProvider), so the day a third
 * provider is registered a two-radio group would leave `currentProvider` with
 * no radio at all and NOTHING checked — a keyboard user tabbing in lands on
 * the first option and their first arrow-press silently switches provider,
 * which is the a11y failure a radio group's checked state exists to prevent.
 * The fieldset stays in the markup, named by its label above it; only the
 * options are rendered.
 *
 * @param {Object} providers - Provider registry (PROVIDERS; a subset in tests).
 * @param {string} current - Active provider key — the one radio marked checked.
 * @returns {string} HTML for the inside of the #provider-toggle fieldset.
 */
function providerToggleHtml(providers, current) {
  return Object.entries(providers).map(([key, p]) => {
    // Registry values are code rather than fetched data, but they go through
    // escapeHtml like every other interpolation on this page.
    return `
    <label>
      <input type="radio" name="provider" value="${escapeHtml(key)}"${key === current ? " checked" : ""}>
      <span>${escapeHtml(p.label)}</span>
    </label>`;
  }).join("");
}

/** Render the provider radio group from the registry and wire up its events. */
function initProviderToggle() {
  const fieldset = document.getElementById("provider-toggle");
  if (fieldset) {
    fieldset.insertAdjacentHTML("beforeend", providerToggleHtml(PROVIDERS, currentProvider));
  }
  document.querySelectorAll('input[name="provider"]').forEach((radio) => {
    radio.checked = radio.value === currentProvider;
    radio.addEventListener("change", () => {
      if (radio.checked) setProvider(radio.value);
    });
  });
}

/**
 * Switch the active color-by metric, re-render from the cached payload,
 * and persist the choice in the URL. Mirrors setProvider.
 *
 * @param {string} metric - Metric key (see METRICS).
 */
function setMetric(metric) {
  if (!isKnownMetric(metric) || metric === currentMetric) return;
  currentMetric = metric;
  if (METRICS[metric].dataset === "grid") lastGridMetric = metric;
  document.getElementById("plot-status").textContent = ""; // or the same words again go unread
  // The radio, when a plot chose the metric, or the plot, when the radio did.
  document.querySelector(`input[name="metric"][value="${metric}"]`).checked = true;
  document.getElementById("plot-select").value = currentPlot();

  const url = new URL(window.location);
  if (metric === "age") url.searchParams.delete("metric");
  else url.searchParams.set("metric", metric);
  history.replaceState(null, "", url);

  // Before the payload arrives, just record the choice — the initial
  // renderProvider(true) in loadData() picks it up.
  if (rawCitiesData) renderProvider();
}

/** Wire up the color-by radio group and reflect the initial state. */
function initMetricToggle() {
  document.querySelectorAll('input[name="metric"]').forEach((radio) => {
    radio.checked = radio.value === currentMetric;
    radio.addEventListener("change", () => {
      if (radio.checked) setMetric(radio.value);
    });
  });
}

// ── The panel, the plot and the layout mode ─────────────────

/**
 * Write the closed panel's head: what is shown, its colour ramp with the values
 * at each end, and an active filter's count. On a phone this is all of the
 * legend that shows until the sheet is opened.
 */
function updatePanelHead() {
  const metric = METRICS[currentMetric];
  const head = document.getElementById("map-panel-toggle");
  const title = `${PROVIDERS[currentProvider].label} · ${metric.label}`;
  head.querySelector(".panel-title").textContent = title;
  head.setAttribute("aria-label", `Imagery and colors: ${title}`);
  const shown = adaptedCityCount;
  head.querySelector(".panel-count").textContent = filterRange
    ? `${countInRange(filterRange).toLocaleString()} of ${citiesText(shown)}`
    : "";

  const ramp = document.getElementById("panel-ramp");
  ramp.hidden = shown === 0;
  if (ramp.hidden) return;
  const buckets = [];
  for (let b = filterBucketSpan.min; b <= filterBucketSpan.max; b++) buckets.push(b);
  const colors = bestLast(metric, buckets).map((b) => metric.bucketColor(b, currentProvider));
  ramp.querySelector(".ramp-strip").style.background =
    `linear-gradient(to right, ${[...colors, colors[colors.length - 1]].join(", ")})`;
  const ends = bestLast(metric, metric.rampEnds(buckets));
  ramp.querySelectorAll(".ramp-end").forEach((el, i) => { el.textContent = ends[i]; });
}

// ── The phone's sheet ─────────────────────────────────────────
//
// Three heights: closed (its head), half (the imagery and color choices, with
// the map above them answering) and full. Everywhere else the panel is open or
// closed.

/** Less than this between half and full is no place of its own. */
const SHEET_MIN_STEP_PX = 64;

/** The header, the search and the zoom bar on a phone, which the sheet keeps clear of. */
const SHEET_TOP_PX = 190;

/** The least map the half sheet leaves between those and itself, the attribution's lines included. */
const SHEET_MAP_PX = 80;

/**
 * The heights of the open sheet's body. Pure.
 *
 * @param {Object} sheet
 * @param {number} sheet.content - Height of all it holds.
 * @param {number[]} sheet.stops - Heights it may end at, lowest first: under each
 *   row of choices, and last under the sentence that explains the chosen one.
 * @param {number} sheet.head - Height of its head.
 * @param {number} sheet.window - Height of the window.
 * @returns {{half: ?number, full: number}} `half` is null where there is no room
 *   for a third place, as on a small phone on its side.
 *
 * @example
 *   sheetHeights({ content: 800, stops: [80, 124, 300], head: 64, window: 844 });
 *   // { half: 300, full: 544 }
 */
function sheetHeights({ content, stops, head, window }) {
  // A window too low for every choice ends between two rows, never through one.
  const whole = (room) => stops.findLast((stop) => stop <= room) ?? room;
  const room = Math.max(80, Math.min(content, 0.72 * window - head, window - SHEET_TOP_PX - head));
  const full = room < stops.at(-1) ? whole(room) : room;
  const half = whole(Math.max(window / 2, window - SHEET_TOP_PX - SHEET_MAP_PX) - head);
  return { half: full - half >= SHEET_MIN_STEP_PX ? Math.round(half) : null, full: Math.round(full) };
}

/** sheetHeights for the page as it is. */
function currentSheetHeights() {
  const scroller = document.querySelector("#map-panel .panel-scroll");
  const top = scroller.getBoundingClientRect().top - scroller.scrollTop;
  const end = (el) => Math.ceil(el.getBoundingClientRect().bottom - top);
  const rows = [...scroller.querySelectorAll("#provider-toggle label, #metric-toggle label")].map(end);
  return sheetHeights({
    content: [...scroller.children].reduce((sum, el) => sum + el.offsetHeight, 0),
    stops: [...new Set(rows)].concat(end(document.getElementById("metric-help")) + CHROME_GAP_PX),
    head: document.querySelector(".panel-head").offsetHeight,
    window: window.innerHeight,
  });
}

/** Give the sheet's body the height of its place, which depends on its contents. */
function fitSheet() {
  const panel = document.getElementById("map-panel");
  if (layoutMode() !== "sheet" || panel.classList.contains("dragging")) return;
  const { half, full } = currentSheetHeights();
  const atHalf = panel.classList.contains("half") && half !== null;
  const size = document.getElementById("map-panel-size");
  size.hidden = half === null || panel.classList.contains("collapsed");
  size.setAttribute("aria-pressed", String(!atHalf));
  panel.style.setProperty("--sheet-body",
    `${panel.classList.contains("collapsed") ? 0 : atHalf ? half : full}px`);
}

/**
 * Open or collapse the panel.
 *
 * @param {boolean} open
 * @param {boolean} [half=true] - A phone's sheet stops half way, if it can.
 */
function setPanelOpen(open, half = true) {
  const panel = document.getElementById("map-panel");
  if (open && layoutMode() === "sheet") map.closePopup(); // the sheet would cover it
  panel.classList.toggle("collapsed", !open);
  panel.classList.toggle("half", half);
  document.getElementById("map-panel-toggle").setAttribute("aria-expanded", String(open));
  fitSheet();
}

/**
 * Where a dragged sheet comes to rest. Pure.
 *
 * @param {number[]} places - Heights it can have, lowest first.
 * @param {number} height - Where it was let go.
 * @param {number} speed - Upward, in px per ms.
 * @returns {number} Index into `places`: the next one a flick points at, else
 *   the nearest.
 */
function sheetRest(places, height, speed) {
  if (speed > 0.4) {
    const above = places.findIndex((p) => p > height);
    return above === -1 ? places.length - 1 : above;
  }
  if (speed < -0.4) return Math.max(0, places.findLastIndex((p) => p < height));
  const far = places.map((p) => Math.abs(p - height));
  return far.indexOf(Math.min(...far));
}

/**
 * Let the sheet follow a finger on its head. Only the head: what is under it
 * scrolls, and holds a plot and a slider with gestures of their own.
 */
function initSheetDrag() {
  const panel = document.getElementById("map-panel");
  const head = panel.querySelector(".panel-head");
  let drag = null;
  let dragged = false; // the click that ends a drag is not one

  head.addEventListener("pointerdown", (e) => {
    dragged = false;
    if (layoutMode() !== "sheet" || !e.isPrimary || e.button !== 0) return;
    const height = document.getElementById("map-panel-body").offsetHeight;
    drag = { id: e.pointerId, y: e.clientY, from: height, height, trail: [] };
  });
  // With text selected on the page, the browser would drag that and cancel this.
  window.addEventListener("dragstart", (e) => { if (drag) e.preventDefault(); });
  // On the window: a fast mouse is off the head before it has moved far enough.
  window.addEventListener("pointermove", (e) => {
    if (e.pointerId !== drag?.id || (!dragged && Math.abs(e.clientY - drag.y) < 6)) return;
    if (!dragged) {
      dragged = true;
      head.setPointerCapture(e.pointerId);
      map.closePopup();
      const { half, full } = currentSheetHeights();
      drag.places = [0, half, full].filter((p) => p !== null);
      panel.classList.add("dragging");
    }
    drag.height = Math.max(0, Math.min(drag.places.at(-1), drag.from + drag.y - e.clientY));
    drag.trail = [...drag.trail, { y: e.clientY, t: e.timeStamp }].slice(-4);
    panel.style.setProperty("--sheet-body", `${drag.height}px`);
  });
  const end = (e) => {
    if (e.pointerId !== drag?.id) return;
    if (dragged) {
      const [first, last] = [drag.trail[0], drag.trail.at(-1)];
      // A finger that rested before it lifted did not flick.
      const flick = e.timeStamp - last.t < 80 && last.t > first.t;
      const rest = sheetRest(drag.places, drag.height,
        flick ? (first.y - last.y) / (last.t - first.t) : 0);
      panel.classList.remove("dragging");
      setPanelOpen(rest > 0, rest < drag.places.length - 1);
    }
    drag = null;
  };
  window.addEventListener("pointerup", end);
  window.addEventListener("pointercancel", end);
  head.addEventListener("click", (e) => {
    // Chromium sends it to the head, which ignores it; others may not.
    if (dragged && e.detail > 0) e.stopPropagation(); // not one from the keyboard
  }, true);
}

/** The (i) buttons with their text and the part of the page they are in, inner first. */
const INFOS = [["plot-info", "plot-help", ".chart-container"],
  ["info-toggle", "provider-help", "#map-panel"]];

/** Wire the (i) buttons. Escape closes a text before it closes anything else. */
function initInfo() {
  const infos = INFOS.map(([button, text, part]) => ({
    button: document.getElementById(button),
    text: document.getElementById(text),
    part: document.querySelector(part),
  }));
  const show = ({ button, text }, open) => {
    text.hidden = !open;
    button.setAttribute("aria-expanded", String(open));
  };
  infos.forEach((info) =>
    info.button.addEventListener("click", () => show(info, info.text.hidden)));
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    // Safari does not focus a clicked button, so the key may come from <body>.
    const from = document.activeElement;
    const info = infos.find(({ text, part }) =>
      text.getClientRects().length > 0 && getComputedStyle(text).visibility === "visible" &&
      (from === document.body || part.contains(from)));
    if (!info) return;
    e.stopPropagation();
    show(info, false);
    info.button.focus();
  }, true);
}

/** Wire the panel's head, and keep the attribution above the phone's sheet. */
function initMapPanel() {
  const panel = document.getElementById("map-panel");
  const toggle = document.getElementById("map-panel-toggle");
  toggle.addEventListener("click", () => togglePanel(panel.classList.contains("collapsed")));
  document.getElementById("map-panel-size").addEventListener("click", () =>
    setPanelOpen(true, !panel.classList.contains("half")));
  initSheetDrag();
  panel.addEventListener("keydown", (e) => {
    // Only where the panel opened over the map: docked, it is part of the page,
    // and Escape after moving a slider is not a wish to lose it.
    if (e.key !== "Escape" || layoutMode() === "wide") return;
    if (panel.classList.contains("collapsed")) return;
    togglePanel(false);
    toggle.focus();
  });
  new ResizeObserver(() => {
    liftAttribution();
    placeHighlight();
  }).observe(panel);
  // Its contents change height: the (i) text, a legend, larger type.
  const contents = new ResizeObserver(fitSheet);
  panel.querySelectorAll(".panel-section").forEach((section) => contents.observe(section));
}

/** Keep the attribution on top of the phone's sheet. */
function liftAttribution() {
  map.getContainer().style.setProperty("--map-bottom-inset", layoutMode() === "sheet"
    ? `${document.getElementById("map-panel").offsetHeight}px` : "0px");
}

const CHARTS_COLLAPSED_KEY = "streetscape-overview-charts-collapsed";

/** Show or collapse the docked scatter plot; in the panel it is always shown. */
function setChartsCollapsed(collapsed) {
  document.querySelector(".chart-container").classList.toggle("collapsed", collapsed);
  document.getElementById("chart-drawer-toggle").setAttribute("aria-expanded", String(!collapsed));
}

/**
 * Put the plot in the state the visitor last chose, or without a choice in
 * what this window has room for. Never stores anything: a default written down
 * would read as a choice on the next, wider window.
 */
function applyChartDefault() {
  let stored = null;
  try {
    stored = localStorage.getItem(CHARTS_COLLAPSED_KEY);
  } catch { /* storage blocked: every visit gets the default */ }
  setChartsCollapsed(stored === null
    ? !window.matchMedia(CHARTS_OPEN_QUERY).matches
    : stored === "true");
}

/** Wire the plot's toggle; a click is the only thing that stores the choice. */
function initChartDrawer() {
  const container = document.querySelector(".chart-container");
  document.getElementById("chart-drawer-toggle").addEventListener("click", () => {
    const collapsed = !container.classList.contains("collapsed");
    setChartsCollapsed(collapsed);
    try {
      localStorage.setItem(CHARTS_COLLAPSED_KEY, String(collapsed));
    } catch { /* storage blocked: it still works, just not remembered */ }
  });
  window.matchMedia(CHARTS_OPEN_QUERY).addEventListener("change", applyChartDefault);
  applyChartDefault();
}

let appliedLayout = null;

/**
 * Arrange the page for the current layout mode. Runs on load and when the
 * window crosses into another mode; within a mode the visitor's own choices
 * stand.
 */
function applyLayout() {
  const mode = layoutMode();
  if (mode === appliedLayout) return; // one resize can trip several queries
  appliedLayout = mode;
  const chartBox = document.querySelector(".chart-container");
  if (mode === "wide") document.getElementById("map-panel").after(chartBox);
  else document.querySelector("#map-panel .panel-scroll").append(chartBox);
  // The map's bottom left corner is free in these two; otherwise the panel ends with it.
  const credit = document.getElementById("credit"); // none on a cached page from before it
  const home = mode === "wide" || mode === "side"
    ? document.body : document.querySelector("#map-panel .panel-scroll");
  // Only when it must move: moving it drops the keyboard focus.
  if (credit && home.lastElementChild !== credit) home.append(credit);
  chartBox.classList.toggle("panel", mode === "wide");
  setPanelOpen(mode === "wide");
}

/** Put zoom and reset in one bar at the top right, and follow the layout. */
function initLayout() {
  const zoom = L.control.zoom({ position: "topright" }).addTo(map);
  zoom.getContainer().append(document.getElementById("city-search-reset"));
  LAYOUT_QUERIES.forEach(([, query]) =>
    window.matchMedia(query).addEventListener("change", applyLayout));
  applyLayout();
  updateMinZoom();
  // Leaflet reports a resize a frame later, when the layout above has followed.
  map.on("resize", onMapResize);
}

/** Reset the plot's zoom from its button, or by double-clicking it. */
function initChartZoomReset() {
  const reset = () => {
    scatterChart?.resetZoom("none");
    updateChartZoomReset();
  };
  document.querySelector(".chart-zoom-reset").addEventListener("click", reset);
  document.getElementById("cityScatter").addEventListener("dblclick", reset);
}

// ── Data loading ──────────────────────────────────────────────

/** Fetch cities.json.gz + the streetwalk manifest, then render the view. */
async function loadData() {
  // A cached page from before the one panel (#526); refresh-page.js replaces it.
  if (!document.getElementById("map-panel")) return;
  // Wire the toggles BEFORE the fetch so a click during loading is
  // recorded (setProvider/setMetric defer the render until data arrives).
  initProviderToggle();
  initMetricToggle();
  initInfo();
  initMapPanel();
  initChartDrawer();
  initScatterPlot();
  initLayout();
  initChartZoomReset();
  initSilhouettes();
  initHighlight();
  initTaps();
  initPopupKeyboard();
  map.on("zoomend", updateCityMarks);
  map.on("move", drawCitiesAhead);
  try {
    // The manifest is small (a few hundred bytes) and optional — fetch it
    // alongside the aggregate rather than serially, and let its own error
    // handling resolve it to null so a missing one never blocks the map.
    const [cities, manifest] = await Promise.all([
      fetchGzippedJson(STREETSCAPE_DATA_BASE_URL + "cities.json.gz"),
      fetchStreetwalkManifest(),
      // Canvas text does not repaint when a late font arrives, so the plot
      // waits for it, up to a second.
      Promise.race([
        document.fonts.load("14px Mulish").catch(() => {}),
        new Promise((resolve) => setTimeout(resolve, 1000)),
      ]),
    ]);
    rawCitiesData = cities;
    streetwalkManifest = manifest;
    walksByKey = walkIndex(manifest);
    document.getElementById("loading").style.display = "none";
    renderProvider(true);
  } catch (error) {
    console.error("Error loading data:", error);
    document.getElementById("loading").textContent =
      "Could not load the cities. Please reload.";
  }
}

// Guarded so `require`ing this file under Node's test runner (which stubs the
// browser globals it touches at load) exercises the pure helpers without
// trying to load anything — the same shape as streets.js/grid.js.
if (typeof document !== "undefined") {
  document.addEventListener("DOMContentLoaded", loadData);
}

// Node/CommonJS export shim for the unit tests. No-op in the browser, where
// these are plain globals loaded via <script>.
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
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
    sheetHeights,
    sheetRest,
    providerToggleHtml,
    worldFillZoom,
  };
}
