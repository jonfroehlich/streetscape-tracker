/**
 * index.js
 * Overview-map logic for Streetscape City Explorer.
 *
 * Depends on globals from streetscape-utils.js (PROVIDERS, METRICS, getColor,
 * fetchGzippedJson, adaptCitiesPayload, STREETSCAPE_DATA_BASE_URL), from
 * silhouette.js (the coverage shapes, issue #139), and the Leaflet / Chart.js
 * libraries.
 *
 * View state, all persisted in the URL:
 *   ?provider= — which imagery provider's data to show (a PROVIDERS key)
 *   ?metric=   — which scalar colors the view (a METRICS key); the map
 *                rectangles, legend buckets, and scatter-plot y-axes all
 *                follow the active metric
 *   ?filter=   — inclusive MIN-MAX bucket range of the active metric
 *                (legend range slider); out-of-range cities are dimmed
 */

// ── Global state ──────────────────────────────────────────────
// The tiles end at 85.05 degrees; stopping a little short hides Leaflet's
// rounding, which could otherwise show a pixel of nothing.
const WORLD_MAX_LAT = 85;
// Half zoom steps, so the first view can fit the cities closely. The bounds stop
// a pan at the top and bottom of the tiles and leave east and west open. No
// worldCopyJump: cities live on one copy of the world.
const map = L.map("map", {
  zoomSnap: 0.5,
  zoomControl: false,
  maxBounds: [[-WORLD_MAX_LAT, -1e5], [WORLD_MAX_LAT, 1e5]],
  maxBoundsViscosity: 1,
  bounceAtZoomLimits: false,
}).setView([0, 0], 2);
const charts = { pano: null, area: null };
const mapRectangles = [];
let allCityBounds = null;
let rawCitiesData = null; // the fetched cities.json.gz payload (all providers)

// The streetwalks.json.gz sidecar (issue #155), or null when absent/unreadable
// — road-walk street coverage is optional and most cities have none, so every
// read of this is null-tolerant. Merged onto the adapted city records each
// render by mergeStreetwalkStats(); `walkedCityCount` is what the stats line
// reports so a near-empty streets view explains itself.
let streetwalkManifest = null;
let walkedCityCount = 0;
let adaptedCityCount = 0; // cities in the active provider's view

// The one live popup histogram. Popups are content-functions (built on
// open), so at most one Chart exists at a time — destroyed on close,
// otherwise each open leaks a Chart instance + ResizeObserver.
let activePopupChart = null;
map.on("popupclose", () => {
  activePopupChart?.destroy();
  activePopupChart = null;
  popupIsOpen = false;
  // A tap or a search leaves its city highlighted; a mouse has mouseout.
  resetHighlights();
});

// Active provider and color-by metric, persisted in the URL
// (?provider=mapillary&metric=coverage)
const overviewUrlParams = new URLSearchParams(window.location.search);
const providerParam = overviewUrlParams.get("provider");
let currentProvider = isKnownProvider(providerParam) ? providerParam : "gsv";
const metricParam = overviewUrlParams.get("metric");
let currentMetric = isKnownMetric(metricParam) ? metricParam : "age";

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
 * Baseline fill opacity for a city rectangle under the active metric: the one
 * place it is decided, so no restyle can bring back another.
 *
 * Normally 0.6. Two exceptions:
 * - Street coverage: cities are road-walked over a collection cycle, so until
 *   one completes, painting the not-yet-walked ones at full opacity buries the
 *   walked ones. They fade back instead.
 * - A city drawn at the size floor (applyCityBounds) is a few pixels across, so
 *   it is nearly opaque: at 0.6 the dark ends of the ramps fall under 2:1.
 *
 * @param {L.Rectangle} rect - One of mapRectangles.
 * @returns {number} fillOpacity in [0, 1].
 */
function baseFillOpacity(rect) {
  const value = METRICS[currentMetric].valueOf(rect.city);
  if (value == null && currentMetric === "streets") return 0.2;
  return rect.floored ? 0.9 : 0.6;
}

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

/** From here the scatter plots fit beside an open popup, so they start open. */
const CHARTS_OPEN_QUERY = "(width >= 1440px) and (height > 500px)";

/** Gap kept between a popup (or the first view) and anything floating. */
const CHROME_GAP_PX = 12;

/** What Leaflet adds around a popup's content: its side margins, and its top
 *  and bottom margins plus the tip. */
const POPUP_SIDES_PX = 44;
const POPUP_ENDS_PX = 70;

/** A popup's content never gets less height than this. */
const POPUP_MIN_PX = 160;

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
 *   `search`, `panel`, `zoom`, `charts` and `attribution`. `charts` is null
 *   while they live in the panel. In the sheet mode `panel` is the collapsed
 *   sheet and `attribution` sits on top of it, because opening a popup
 *   collapses the sheet.
 * @returns {{topLeft: number[], bottomRight: number[], maxWidth: number,
 *   maxHeight: number}} Padding as [x, y], and the popup content's size.
 *
 * @example
 *   popupPanPadding({ mode: "wide", size: { width: 1280, height: 800 }, chrome });
 *   // { topLeft: [344, 56], bottomRight: [56, 80], maxWidth: 340, maxHeight: 440 }
 */
function popupPanPadding({ mode, size, chrome }) {
  const gap = CHROME_GAP_PX;
  const sheet = mode === "sheet";
  const bottomChrome = [chrome.attribution, sheet ? chrome.panel : chrome.charts];
  const top = sheet
    ? Math.max(chrome.search.bottom, chrome.zoom.bottom)
    : chrome.search.top - gap; // the column beside it is clear up to the header
  const padding = {
    topLeft: [sheet ? gap : Math.max(chrome.search.right, chrome.panel.right) + gap, top + gap],
    bottomRight: [
      sheet ? gap : size.width - chrome.zoom.left + gap,
      size.height - Math.min(...bottomChrome.filter(Boolean).map((box) => box.top)) + gap,
    ],
  };
  const width = size.width - padding.topLeft[0] - padding.bottomRight[0];
  const height = size.height - padding.topLeft[1] - padding.bottomRight[1];
  return {
    ...padding,
    maxWidth: Math.min(340, width - POPUP_SIDES_PX),
    maxHeight: Math.min(440, Math.max(POPUP_MIN_PX, height - POPUP_ENDS_PX)),
  };
}

/** popupPanPadding for what is on screen now; the opening view keeps clear of the same parts. */
function currentChromePadding() {
  const box = (selector) => document.querySelector(selector).getBoundingClientRect();
  const mode = layoutMode();
  const size = { width: map.getSize().x, height: map.getSize().y };
  const chrome = {
    search: box("#city-search-input"),
    panel: box("#map-panel"),
    zoom: box(".leaflet-control-zoom"),
    charts: mode === "wide" ? box(".chart-container") : null,
    attribution: box(".leaflet-control-attribution"),
  };
  if (mode === "sheet") {
    // The sheet may still be open, or on its way down: measure where it ends.
    const top = size.height - chrome.panel.height + box("#map-panel-body").height;
    chrome.panel = { top };
    chrome.attribution = { top: top - chrome.attribution.height };
  }
  return popupPanPadding({ mode, size, chrome });
}

/** The same padding, as the options Leaflet's fitBounds and flyToBounds take. */
function chromeFitOptions() {
  const { topLeft, bottomRight } = currentChromePadding();
  return { paddingTopLeft: topLeft, paddingBottomRight: bottomRight };
}

// ── The opening view ──────────────────────────────────────────
//
// The map fills the window top to bottom at every size. The world is a square
// of 256 * 2^zoom px, so the window's height sets the smallest zoom; on a
// narrow window the world is then wider than the screen, and the view goes
// where the most cities are.

/** World size in CSS px at a zoom. */
const worldSizePx = (zoom) => 256 * 2 ** zoom;

/** Share of that height within WORLD_MAX_LAT. */
const WORLD_USED = 0.9967;

/**
 * The smallest zoom at which the world is as tall as the map. Not a half step:
 * the next one up would cost a phone a sixth of the world's width.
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
 * @param {number} view.world - Size of the world, in the same px.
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
  if (shown.length === 0) return { x: world / 2, y: world / 2 };
  const ys = shown.map((p) => p.y);
  const middle = {
    x: (shown[0].x + shown[shown.length - 1].x) / 2,
    y: (Math.min(...ys) + Math.max(...ys)) / 2,
  };
  const half = size.height / 2;
  const y = middle.y + half - (free.top + free.bottom) / 2;
  return {
    x: middle.x + size.width / 2 - (free.left + free.right) / 2,
    y: Math.max(half, Math.min(world - half, y)),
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
  map.options.minZoom = zoom; // or setZoom would round it away
  // At once: setMinZoom would animate, and Leaflet ignores a view set meanwhile.
  if (map.getZoom() < zoom) map.setZoom(zoom, { animate: false });
  map.setMinZoom(zoom);
}

// The opening view as last shown, to tell whether the visitor has left it.
let openingView = null;

/**
 * Show the opening view: the closest zoom that has every city in the open, or
 * if the world is not tall enough there, the smallest that fills the window.
 *
 * @param {boolean} animate
 */
function showOpeningView(animate) {
  if (!allCityBounds) return;
  const padding = currentChromePadding();
  const zoom = map.getBoundsZoom(allCityBounds, false,
    L.point(padding.topLeft).add(L.point(padding.bottomRight)));
  const { x, y } = openingCenter({
    points: mapRectangles.map((r) => map.project(toLatLngBounds(r.city.bounds).getCenter(), zoom)),
    size: { width: map.getSize().x, height: map.getSize().y },
    free: freeArea(padding),
    world: worldSizePx(zoom),
  });
  openingView = { center: map.unproject([x, y], zoom), zoom };
  map.flyTo(openingView.center, zoom, { duration: 1.2, animate });
}

/** Whether the map is still where showOpeningView put it. */
function isAtOpeningView() {
  return openingView !== null && map.getZoom() === openingView.zoom &&
    map.project(map.getCenter()).distanceTo(map.project(openingView.center)) < 3;
}

/**
 * Follow a new window size. A visitor who has not moved the map gets the
 * opening view for the new size; anyone else keeps their place.
 */
function onMapResize() {
  const untouched = isAtOpeningView();
  updateMinZoom();
  if (untouched) showOpeningView(false);
}

// ── City footprints ───────────────────────────────────────────
//
// At world zoom a city is under a pixel wide. Each is drawn at least a few
// pixels across, so it can be seen and its colour read.

/**
 * On-screen size a city is drawn at, given its true size.
 *
 * @param {{width: number, height: number}} size - True size in CSS px.
 * @param {number} zoom - Map zoom; the floor grows with it, from 4 to 8 px of
 *   colour, plus the outline, whose inner half covers half a pixel each side.
 * @returns {{width: number, height: number, floored: boolean}} `floored` when
 *   the whole drawing is the floor's, not when only its short side is.
 *
 * @example
 *   flooredBoundsPx({ width: 0.5, height: 2 }, 2); // { width: 5, height: 5, floored: true }
 *   flooredBoundsPx({ width: 0.5, height: 9 }, 2); // { width: 5, height: 9, floored: false }
 */
function flooredBoundsPx({ width, height }, zoom) {
  const floor = Math.min(8, Math.max(4, zoom + 2)) + 1;
  return {
    width: Math.max(width, floor),
    height: Math.max(height, floor),
    floored: width < floor && height < floor,
  };
}

/**
 * The ONE place a city rectangle's bounds are set: its coverage shape's while
 * one is shown, else its own, enlarged about the centre to the size floor.
 * `rect.city.bounds` stays true; only the drawing grows.
 *
 * @param {L.Rectangle} rect - One of mapRectangles.
 */
function applyCityBounds(rect) {
  const wasFloored = rect.floored;
  let bounds = toLatLngBounds(rect.silhouette ? rect.silhouetteBounds : rect.city.bounds);
  rect.floored = false;
  if (!rect.silhouette) {
    const size = sizeOnScreen(bounds);
    const drawn = flooredBoundsPx(size, map.getZoom());
    if (drawn.width > size.width || drawn.height > size.height) {
      const nw = map.project(bounds.getNorthWest());
      const center = nw.add(map.project(bounds.getSouthEast())).divideBy(2);
      const half = L.point(drawn.width, drawn.height).divideBy(2);
      bounds = L.latLngBounds(
        map.unproject(center.subtract(half)), map.unproject(center.add(half)));
    }
    rect.floored = drawn.floored;
  }
  rect.setBounds(bounds);
  // The floor decides the baseline opacity, so the two change together.
  if (rect.floored !== wasFloored) styleCityRectangle(rect, rectangleStyle(rect));
}

/** Re-size every city for the current zoom. */
function updateCityFootprints() {
  mapRectangles.forEach(applyCityBounds);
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
 * by bucket from the fullest. At world zoom most city squares overlap another,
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
// A finger covers about 44 px and a city may be drawn 4 px wide, so a tap asks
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
  return { above: Math.max(0, min.y), below: Math.max(0, worldSizePx(map.getZoom()) - max.y) };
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
 * Open a city's popup, placed clear of everything floating over the map.
 *
 * @param {L.Rectangle} rect - One of mapRectangles.
 * @param {L.LatLng} [latlng] - Where to anchor it; the city's centre if absent.
 */
function openCityPopup(rect, latlng) {
  if (layoutMode() === "sheet") setPanelOpen(false);
  const padding = currentChromePadding();
  const free = freeArea(padding);
  const placed = () => popupSide({
    anchor: map.latLngToContainerPoint(latlng ?? rect.getCenter()).y,
    free,
    ...hiddenMap(),
    wanted: padding.maxHeight + POPUP_ENDS_PX,
  });
  let side = placed();
  for (let i = 0; i < 3 && side.room < POPUP_MIN_PX + POPUP_ENDS_PX; i++) {
    // A low window, zoomed out: a step closer and the map has room to move.
    map.setView(latlng ?? rect.getCenter(), map.getZoom() + 1, { animate: false });
    side = placed();
  }
  const container = map.getContainer();
  container.style.setProperty("--popup-w", `${padding.maxWidth}px`);
  container.style.setProperty("--popup-max-h",
    `${Math.min(padding.maxHeight, Math.max(POPUP_MIN_PX, side.room - POPUP_ENDS_PX))}px`);
  rect.openPopup(latlng);
  const popup = rect.getPopup().getElement();
  popup.classList.toggle("popup-below", side.below);
  panPopupIntoView(popup, free);
  highlightCity(rect.city);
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
  // A city drawn at its true size is big enough to mean itself.
  if (rect && !rect.floored) {
    openCityPopup(rect, e.latlng);
    return;
  }
  const centers = mapRectangles.map((r) =>
    map.latLngToContainerPoint(toLatLngBounds(r.city.bounds).getCenter()));
  const near = citiesWithin(centers, e.containerPoint, TAP_RADIUS_PX)
    .map((i) => mapRectangles[i]);
  if (near.length > TAP_MAX_CITIES) {
    const bounds = L.latLngBounds(near.map((r) => toLatLngBounds(r.city.bounds)));
    const before = map.getZoom();
    resetHighlights(); // the tap's emulated hover highlighted one of them
    map.fitBounds(bounds, { ...chromeFitOptions(), animate: !prefersReducedMotion() });
    if (map.getBoundsZoom(bounds) > before) return;
    // Cities on top of each other at the closest zoom: no zoom separates them.
  }
  if (near.length > 0) openCityPopup(near[0]);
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
// A city big enough on screen swaps its flat fill for the shape of its
// coverage: a small raster in its latest run's JSON, painted on a canvas under
// the rectangle, which keeps its outline, hover, popup and click. The rules are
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

/**
 * The ONE place a city rectangle is restyled.
 *
 * A swapped city's fill is its shape: the opacity goes to the canvas and the
 * rectangle's own fill goes to zero (still hoverable, since SVG hit-tests a
 * painted fill whatever its opacity). A caller that set the fill directly would
 * paint a flat rectangle back over the shape on the first hover.
 *
 * @param {L.Rectangle} rect - One of mapRectangles.
 * @param {Object} style - Leaflet path options; `fillOpacity` is what the city
 *   should have whether or not it is swapped.
 */
function styleCityRectangle(rect, style) {
  if (style.fillOpacity != null) rect.cityFillOpacity = style.fillOpacity;
  if (!rect.silhouette) {
    rect.setStyle({ ...style, fillOpacity: rect.cityFillOpacity });
    return;
  }
  rect.silhouette.setOpacity(rect.cityFillOpacity);
  rect.setStyle({ ...style, fillOpacity: 0 });
}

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
  // outline moves to the same bounds as the image.
  const bounds = toLatLngBounds(raster.bounds);
  // svgOverlay is Leaflet's overlay for an element you already have; nothing in
  // it is specific to SVG, and it saves encoding the canvas to a data URL.
  rect.silhouette = L.svgOverlay(canvas, bounds, { pane: "silhouettes" }).addTo(map);
  rect.silhouetteBounds = raster.bounds;
  applyCityBounds(rect);
  styleCityRectangle(rect, {});
}

/** Return one rectangle to its flat fill. No-op when it is not swapped. */
function hideSilhouette(rect) {
  if (!rect.silhouette) return;
  rect.silhouette.remove();
  rect.silhouette = null;
  applyCityBounds(rect);
  styleCityRectangle(rect, {});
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
    const inView = available && view.intersects(toLatLngBounds(city.bounds));
    if (!inView) {
      hideSilhouette(rect);
      continue;
    }
    const raster = silhouetteCache.get(city.json_file)?.raster;
    const size = sizeOnScreen(toLatLngBounds(city.bounds));
    const pixels = raster && sizeOnScreen(toLatLngBounds(raster.bounds));
    const plan = planSilhouette({
      available,
      inView,
      sizePx: Math.max(size.width, size.height),
      isShape: Boolean(rect.silhouette),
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
    line.textContent = noAnswerText(entry.noAnswerPct);
    line.hidden = false;
    // One line taller: it may now reach under the search box.
    const popup = line.closest(".leaflet-popup");
    if (popup) panPopupIntoView(popup, freeArea(currentChromePadding()));
  });
  updateSilhouettes();
}

/** The popup's words for a run's unanswered share, which is over zero. */
function noAnswerText(pct) {
  return `No answer: ${pct < 0.1 ? "under 0.1" : pct.toFixed(1)}% of search points (requests failed)`;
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
        borderColor: "rgba(0,0,0,0.2)",
        borderWidth: 1,
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        title: { display: true,
                 text: `${PROVIDERS[currentProvider].panoNoun} by Capture Year` },
      },
      scales: {
        y: { beginAtZero: true, title: { display: true, text: "Panoramas" } },
        x: { title: { display: true, text: "Capture Year" } },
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
  let panoLinesHtml = `<li>Total Panoramas: ${panoStats.unique_panos.toLocaleString()}</li>`;
  if (panoStats.unique_google_panos != null) {
    // googleSharePercent guards the 0-pano divide-by-zero "Infinity%" (#69).
    const googlePct = googleSharePercent(
      panoStats.unique_google_panos, panoStats.unique_panos);
    panoLinesHtml += `<li>Google Panoramas: ${panoStats.unique_google_panos.toLocaleString()} (${googlePct}%)</li>`;
  }

  // Any-imagery coverage line (issue #116): shown when flat imagery actually
  // widens the footprint beyond the 360° panos — otherwise it would just
  // repeat the Grid Coverage number. The widening IS the condition, so no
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
    anyImageryHtml = `<li>Any Imagery: ${anyRate.toFixed(1)}% (incl. flat)</li>`;
  }

  // Road-walk street coverage (issue #99/#155), when this city has been
  // walked. Shown in EVERY metric mode, not just the streets view — the
  // popup is where most people will discover the modality exists at all.
  // A different denominator from Grid Coverage above (street-km driven vs.
  // grid points with imagery), so it's labeled to keep the two apart.
  let streetCoverageHtml = "";
  const walk = city.street_walk;
  if (walk && walk.coverage_pct_by_length != null) {
    const spacing = walk.spacing_m != null ? `${walk.spacing_m}&nbsp;m spacing, ` : "";
    streetCoverageHtml = `
      <li>Street Coverage: ${walk.coverage_pct_by_length.toFixed(1)}% of street-km
        <span class="popup-note">(road-walk, ${spacing}${escapeHtml(walk.run_date ?? "")})</span></li>`;
  }

  // Unanswered requests (issue #139), known only once the run's own JSON is
  // here; until then a hidden line that fetchSilhouette fills in. Opening the
  // popup asks for the file, so the line never depends on zoom or metric.
  let noAnswerHtml = "";
  if (city.has_silhouette) {
    const pct = silhouetteCache.get(city.json_file)?.noAnswerPct;
    noAnswerHtml = `<li data-no-answer-for="${escapeHtml(city.json_file)}"${pct == null ? " hidden" : ""}>${pct == null ? "" : noAnswerText(pct)}</li>`;
  }

  // Snapshot history line (schema v2): "3 snapshots since 2025-01-17"
  let snapshotsHtml = "";
  if (city.runs && city.runs.length > 0) {
    const n = city.runs.length;
    snapshotsHtml = `<li>Snapshots: ${n} (since ${escapeHtml(city.runs[0].run_date)})</li>`;
  }

  // Change-since-last-run line (schema v2), colored by direction
  let changeHtml = "";
  const change = formatChangeSummary(city.change);
  if (change) {
    changeHtml = `
      <div class="popup-section"><strong>Since ${escapeHtml(change.from)}:</strong></div>
      <ul class="popup-stats-list">
        <li><span class="change-added">${change.added}</span> /
            <span class="change-removed">${change.removed}</span> panoramas</li>
        ${change.redated ? `<li>${change.redated}</li>` : ""}
        ${change.coverage ? `<li>Coverage: ${change.coverage}</li>` : ""}
      </ul>`;
  }

  // City/state/country names come from OSM/Nominatim (publicly editable
  // third-party data) — escape everything data-derived entering innerHTML.
  container.innerHTML = `
    <h3>${escapeHtml(getCityLabel(city))}</h3>
    <p class="popup-collected">Collected
      <strong>${escapeHtml(city.latest_run_date) || (city.collection_info?.end_time ? new Date(city.collection_info.end_time).toLocaleDateString() : "Unknown")}</strong></p>
    <strong>Coverage Statistics:</strong>
    <ul class="popup-stats-list">
      ${snapshotsHtml}
      <li>Area: ${city.search_area_km2.toFixed(1)} km²</li>
      <li>Grid Coverage: ${city.coverage_rate_percent != null
        ? `${city.coverage_rate_percent.toFixed(1)}% of search points${PROVIDERS[city.provider]?.hasFlatImagery ? " (360°)" : ""}`
        : "No data"}</li>
      ${anyImageryHtml}
      ${noAnswerHtml}
      ${streetCoverageHtml}
      ${panoLinesHtml}
    </ul>
    <div class="popup-section"><strong>Age Statistics:</strong></div>
    <ul class="popup-stats-list">
      <li>Median Age: ${ageStats.median_pano_age_years != null ? ageStats.median_pano_age_years.toFixed(1) + " years" : "No data"}</li>
      <li>Average Age: ${ageStats.avg_pano_age_years != null ? ageStats.avg_pano_age_years.toFixed(1) + " years" : "No data"}
        ${ageStats.stdev_pano_age_years != null ? ` (SD=${ageStats.stdev_pano_age_years.toFixed(1)})` : ""}</li>
      <li>Newest: ${panoDateOrNull(ageStats.newest_pano_date)?.toLocaleDateString() ?? "No data"}</li>
      <li>Oldest: ${panoDateOrNull(ageStats.oldest_pano_date)?.toLocaleDateString() ?? "No data"}</li>
    </ul>
    ${changeHtml}
  `;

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
  container.appendChild(chartContainer);

  // "View Detailed Analysis" button
  const btnWrap = document.createElement("div");
  btnWrap.className = "popup-actions";

  const link = document.createElement("a");
  link.href = `city.html?file=${encodeURIComponent(city.data_file.filename)}`;
  link.target = "_blank";
  link.rel = "noopener";
  link.className = "btn btn--primary view-details-btn";
  link.textContent = "View Detailed Analysis";
  btnWrap.appendChild(link);
  container.appendChild(btnWrap);

  return container;
}

// ── Legend ─────────────────────────────────────────────────────

/**
 * Which columns of a strip legend carry an axis label: the first, every fifth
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
  for (let i = 5; i < n - 2; i += 5) ticks.push(i);
  if (n > 1) ticks.push(n - 1);
  return ticks;
}

/** "1,335 cities", "1 city". */
function citiesText(n) {
  return `${n.toLocaleString()} ${n === 1 ? "city" : "cities"}`;
}

/** Tallest bar of a strip legend, and the least a bucket with a city gets. */
const LEGEND_BAR_PX = 40;
const LEGEND_BAR_MIN_PX = 2;

/**
 * One bucket of the legend, as a real <button>: native Enter and Space, native
 * focus, with aria-pressed carrying the filter state.
 *
 * @param {Object} metric - Active METRICS entry.
 * @param {number} bucket - Bucket id.
 * @param {number} maxCount - Cities in the fullest bucket, for the bar height.
 * @returns {string} HTML: a column of a strip, or a labelled row.
 */
function legendBucketHtml(metric, bucket, maxCount) {
  const n = bucketCounts.get(bucket) ?? 0;
  const color = metric.bucketColor(bucket, currentProvider);
  const text = metric.bucketLabel(bucket);
  const count = n > 0 ? citiesText(n) : "no cities";
  const attrs = `type="button" data-bucket="${bucket}" aria-pressed="false"
              aria-label="Filter to cities with ${metric.label.toLowerCase()} ${text} (${count})"`;
  if (metric.legendForm === "rows") {
    return `
      <button ${attrs} class="legend-item legend-row">
        <span class="legend-color" style="background:${color}" aria-hidden="true"></span>
        <span>${text}</span> <span class="legend-count">${count}</span>
      </button>`;
  }
  const bar = n > 0 ? Math.max(LEGEND_BAR_MIN_PX, Math.round((LEGEND_BAR_PX * n) / maxCount)) : 0;
  return `
      <button ${attrs} class="legend-item legend-column">
        <span class="legend-bar" style="height:${bar}px"></span>
        <span class="legend-swatch" style="background:${color}"></span>
        <span class="visually-hidden">${text} (${count})</span>
      </button>`;
}

/**
 * Fill the legend: what the colours mean, how many cities have each, and the
 * filter over them. An ordered range is a strip of columns, a few named buckets
 * are rows (`legendForm`); both are buttons that filter to their bucket, beside
 * a min-max slider. Ends with a "No data" row when any city lacks a value.
 *
 * @param {Object[]} cities - Array of city records.
 */
function createLegend(cities) {
  const metric = METRICS[currentMetric];
  const legend = document.getElementById("legend");
  legend.setAttribute("aria-label", `${metric.legendTitle} legend`);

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

  // Ascending, because the slider under the strip runs low to high.
  const buckets = metric.legendBuckets(values).slice().sort((a, b) => a - b);
  filterBucketSpan = { min: buckets[0], max: buckets[buckets.length - 1] };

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
  const bucketsHtml = buckets.map((b) => legendBucketHtml(metric, b, maxCount)).join("");

  // Range-filter slider: two native range inputs (keyboard accessible for free)
  // over a filled track marking the selected span. Skipped for one bucket.
  const hasSlider = filterBucketSpan.max > filterBucketSpan.min;
  const sliderHtml = hasSlider ? `
      <div class="legend-slider dual-range">
        <div class="dual-range-track" aria-hidden="true">
          <div class="dual-range-fill" id="legend-slider-fill"></div>
        </div>
        <input type="range" id="legend-slider-lo"
               min="${filterBucketSpan.min}" max="${filterBucketSpan.max}" step="1"
               aria-label="Minimum ${metric.sliderLabel}">
        <input type="range" id="legend-slider-hi"
               min="${filterBucketSpan.min}" max="${filterBucketSpan.max}" step="1"
               aria-label="Maximum ${metric.sliderLabel}">
      </div>` : "";

  let html = `
    <h4>${metric.legendTitle}</h4>
    <div class="legend-filter-readout">
      <span>Filter: <span id="legend-filter-label" aria-live="polite"></span></span>
      <span id="legend-filter-count"></span>
    </div>`;
  if (metric.legendForm === "rows") {
    html += `${sliderHtml}<div class="legend-rows">${bucketsHtml}</div>`;
  } else {
    const ticks = legendAxisTicks(buckets.length).map((i) =>
      `<span style="--i:${i}">${metric.axisLabel(buckets[i])}</span>`).join("");
    html += `
    <div class="legend-strip" style="--n:${buckets.length}">
      <div class="legend-columns">${bucketsHtml}</div>
      <div class="legend-axis" aria-hidden="true">${ticks}</div>
      ${sliderHtml}
    </div>
    <p class="control-hint">Bars show cities per bucket. Pick one, or drag the handles, to filter.</p>`;
  }
  if (noDataCount > 0) {
    html += `
      <div class="legend-item legend-row">
        <span class="legend-color" style="background:${NO_DATA_COLOR}" aria-hidden="true"></span>
        No data (${noDataCount})
      </div>`;
  }
  legend.innerHTML = html;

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
    let windowDrag = null; // {startX, startMin, width, pxPerBucket}

    sliderEl.addEventListener("pointerdown", (e) => {
      if (!filterRange || e.target.tagName === "INPUT") return;
      const rect = sliderEl.getBoundingClientRect();
      const bucketAt = filterBucketSpan.min +
        ((e.clientX - rect.left) / rect.width) * span;
      // Only grabs inside the window (±half a bucket of slack) start a drag
      if (bucketAt < filterRange.min - 0.5 || bucketAt > filterRange.max + 0.5) return;
      windowDrag = {
        startX: e.clientX,
        startMin: filterRange.min,
        width: filterRange.max - filterRange.min,
        pxPerBucket: rect.width / span,
      };
      sliderEl.setPointerCapture(e.pointerId);
      sliderEl.classList.add("dragging");
      e.preventDefault();
    });
    sliderEl.addEventListener("pointermove", (e) => {
      if (!windowDrag || !filterRange) return;
      const delta = Math.round((e.clientX - windowDrag.startX) / windowDrag.pxPerBucket);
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

  // Row clicks snap the filter to that single bucket, or clear it when the
  // row is already the sole selection. (The "No data" row is a plain div
  // and stays non-interactive; buttons handle keyboard activation natively.)
  legend.querySelectorAll("button.legend-item").forEach((item) => {
    item.addEventListener("click", () => {
      const bucket = parseInt(item.dataset.bucket, 10);
      const isSoleSelection = filterRange != null &&
        filterRange.min === bucket && filterRange.max === bucket;
      setFilterRange(isSoleSelection ? null : { min: bucket, max: bucket });
    });
    // Pointing at a bucket, or tabbing to it, reads out its own count.
    const bucket = parseInt(item.dataset.bucket, 10);
    ["pointerenter", "focus"].forEach((type) =>
      item.addEventListener(type, () => updateLegendCount(bucket)));
    ["pointerleave", "blur"].forEach((type) =>
      item.addEventListener(type, () => updateLegendCount()));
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
 * Write the legend's city count: one bucket's while it is pointed at, else that
 * of the current filter.
 *
 * @param {number} [bucket] - The bucket pointed at or focused.
 */
function updateLegendCount(bucket) {
  const el = document.getElementById("legend-filter-count");
  if (!el) return;
  el.textContent = bucket == null
    ? citiesText(filterRange ? countInRange(filterRange) : adaptedCityCount)
    : `${METRICS[currentMetric].bucketLabel(bucket)}: ${citiesText(bucketCounts.get(bucket) ?? 0)}`;
}

/**
 * Sync the legend's filter UI — slider thumbs, filled track, readout, and
 * row selected/dimmed states — to the current filterRange.
 */
function updateLegendFilterUI() {
  const metric = METRICS[currentMetric];
  const legend = document.getElementById("legend");
  const range = filterRange ?? filterBucketSpan;

  document.getElementById("legend-filter-label").textContent = filterRange
    ? metric.rangeLabel(range.min, range.max)
    : "all cities";
  updateLegendCount();
  updatePanelHead();

  if (legendFilterEls) {
    const { lo, hi, fill } = legendFilterEls;
    lo.value = String(range.min);
    hi.value = String(range.max);
    lo.setAttribute("aria-valuetext", metric.bucketLabel(range.min));
    hi.setAttribute("aria-valuetext", metric.bucketLabel(range.max));

    // hi paints on top (later in the DOM). If both thumbs sit together at
    // the span's top, only lo can still move — raise it so it's grabbable.
    lo.style.zIndex =
      range.min === range.max && range.max === filterBucketSpan.max ? "1" : "";
    // The window is only draggable while a filter is active (a full-span
    // fill has nowhere to slide) — the class carries the grab cursor
    fill.classList.toggle("draggable", filterRange != null);

    const span = filterBucketSpan.max - filterBucketSpan.min;
    const loPct = ((range.min - filterBucketSpan.min) / span) * 100;
    const hiPct = ((range.max - filterBucketSpan.min) / span) * 100;
    fill.style.left = `${loPct}%`;
    fill.style.width = `${hiPct - loPct}%`;
  }

  legend.querySelectorAll("button.legend-item").forEach((item) => {
    const bucket = parseInt(item.dataset.bucket, 10);
    const inRange = filterRange != null &&
      bucket >= filterRange.min && bucket <= filterRange.max;
    item.classList.toggle("selected", inRange);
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
 * dependent surface: URL, legend UI, map rectangles, and scatter plots.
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
  if (filterRange) {
    lastHighlightedCity = FILTER_HIGHLIGHT;
    applyFilterStyles();
  } else {
    lastHighlightedCity = null;
    applyDefaultStyles();
  }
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

/**
 * Restyle both scatter plots.
 *
 * @param {?function(Object): boolean} isEmphasized - Cities to ring, with the
 *   rest faded; null for the plain state.
 */
function styleCharts(isEmphasized) {
  // Charts are null while a provider with no cities is shown
  [charts.pano, charts.area].forEach((chart) => {
    if (!chart) return;
    const ds = chart.data.datasets[0];
    const pick = (on, off, plain) => ds.data.map((pt) =>
      (isEmphasized ? (isEmphasized(pt.city) ? on(pt) : off(pt)) : plain(pt)));
    ds.pointBackgroundColor = pick(
      (pt) => withAlpha(pt.backgroundColor, 1),
      (pt) => withAlpha(pt.backgroundColor, 0.3),
      (pt) => pt.backgroundColor);
    ds.pointRadius = pick(() => 6, () => 3, () => 3);
    ds.borderWidth = pick(() => 1.5, () => 0, () => 0);
    ds.borderColor = pick(() => "#ffffff", () => "transparent", () => "transparent");
    chart.update();
  });
}

/**
 * The style a city rectangle has in a highlight state. Nothing emphasized is
 * ever fainter than its own baseline, or a hover would dim a small city.
 *
 * @param {L.Rectangle} rect - One of mapRectangles.
 * @param {null|Object|symbol} [state] - As lastHighlightedCity.
 * @returns {Object} Leaflet path options.
 */
function rectangleStyle(rect, state = lastHighlightedCity) {
  const baseline = baseFillOpacity(rect);
  const color = rect.cityColor;
  const emphasized = { color, fillOpacity: Math.max(0.8, baseline), weight: 2, opacity: 1 };
  if (state === null) {
    // Squares at the size floor overlap in crowds. Outlined in the map's own
    // tone they stay countable, where their own colour would run together.
    return { color: rect.floored ? MAP_SURFACE_COLOR : color, fillOpacity: baseline, weight: 1, opacity: 1 };
  }
  if (state === FILTER_HIGHLIGHT) {
    return isInFilterRange(rect.city)
      ? emphasized
      : { color, fillOpacity: 0.1, weight: 0.1, opacity: 0.2 };
  }
  return rect.city === state ? emphasized : { color, fillOpacity: 0.2, weight: 1, opacity: 1 };
}

// True once a filter has brought its cities to the front of the draw order.
let drawOrderChanged = false;

/**
 * Restyle the map and both scatter plots for the active filterRange: cities
 * inside the range go opaque with a ring, everything else fades. Callers
 * own lastHighlightedCity bookkeeping.
 */
function applyFilterStyles() {
  styleCharts(isInFilterRange);
  mapRectangles.forEach((rect) => {
    styleCityRectangle(rect, rectangleStyle(rect, FILTER_HIGHLIGHT));
    if (isInFilterRange(rect.city)) rect.bringToFront();
  });
  drawOrderChanged = true;
}

// The current highlight state: null (defaults), a city record (hover), or
// FILTER_HIGHLIGHT (range filter baseline). Hover events fire per mousemove;
// restyling ~1,100 rectangles and updating two charts on every one froze
// the map, so highlightCity/resetHighlights no-op when nothing changed.
const FILTER_HIGHLIGHT = Symbol("metric-filter");
let lastHighlightedCity = null;

/**
 * Highlight a single city across both scatter charts and the map.
 *
 * @param {Object} city - The city record to highlight.
 */
function highlightCity(city) {
  if (city === lastHighlightedCity) return;
  lastHighlightedCity = city;

  styleCharts((other) => other === city);
  mapRectangles.forEach((rect) => styleCityRectangle(rect, rectangleStyle(rect, city)));
}

/** Restyle the map and both scatter plots to their unfiltered defaults. */
function applyDefaultStyles() {
  styleCharts(null);
  mapRectangles.forEach((rect) => styleCityRectangle(rect, rectangleStyle(rect, null)));
  // mapRectangles is in draw order (cityDrawOrder); put the map back in it.
  if (drawOrderChanged) mapRectangles.forEach((rect) => rect.bringToFront());
  drawOrderChanged = false;
}

/**
 * Return chart and map highlights to the baseline view: the filtered state
 * while a range filter is active (so a hover can't silently wipe the
 * filter dimming), otherwise the defaults.
 */
function resetHighlights() {
  if (filterRange) {
    if (lastHighlightedCity === FILTER_HIGHLIGHT) return;
    lastHighlightedCity = FILTER_HIGHLIGHT;
    applyFilterStyles();
  } else {
    if (lastHighlightedCity === null) return;
    lastHighlightedCity = null;
    applyDefaultStyles();
  }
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

// The moveend handler waiting to open a searched-for city's popup, if any.
let pendingSelection = null;

/**
 * Select a city: highlight it on map & charts, zoom to it, and open
 * its popup, which takes the keyboard focus.
 * @param {Object} city
 */
function selectCity(city) {
  const rect = mapRectangles.find((r) => r.city === city);
  if (!rect) return;
  if (layoutMode() === "sheet") setPanelOpen(false);
  highlightCity(city);

  // Settle any move in progress first: its moveend would open the popup early.
  if (pendingSelection) map.off("moveend", pendingSelection);
  map.stop();
  if (map._animatingZoom) {
    // stop() does not stop a zoom step, whose moveend is still to come.
    pendingSelection = () => selectCity(city);
    map.once("moveend", pendingSelection);
    return;
  }
  pendingSelection = () => {
    pendingSelection = null;
    openCityPopup(rect);
    rect.getPopup().getElement().focus({ preventScroll: true });
    popupReturnsFocus = true;
  };
  // Registered before the move: without an animation, moveend fires inside it.
  map.once("moveend", pendingSelection);

  // Zoom to the city rectangle with some padding
  const b = city.bounds;
  const pad = Math.max(b.max_lat - b.min_lat, b.max_lon - b.min_lon) * 3;
  map.flyToBounds([
    [b.min_lat - pad, b.min_lon - pad],
    [b.max_lat + pad, b.max_lon + pad],
  ], { ...chromeFitOptions(), duration: 1.2, animate: !prefersReducedMotion() });
}

// True while the open popup was reached from the search box, so that Escape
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
      const toSearch = popupReturnsFocus;
      map.closePopup();
      if (toSearch) document.getElementById("city-search-input").focus();
      else map.getContainer().focus({ preventScroll: true });
    };
  });
  map.on("popupclose", () => { popupReturnsFocus = false; });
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
    resetHighlights();
    map.closePopup();
    showOpeningView(!prefersReducedMotion());
  });
}

// ── Scatter plots ─────────────────────────────────────────────

/** A design token's value, for the canvases CSS cannot reach. */
function cssToken(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

/** A log axis's tick text: 1K, 10K, 1M at the powers of ten, nothing between. */
function logTickText(value) {
  // A rounded exponent, because log10(1000) is 2.9999999999999996.
  const exponent = Math.log10(value);
  if (Math.abs(exponent - Math.round(exponent)) > 1e-9) return null;
  return new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 3 })
    .format(value);
}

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

/** Show a plot's "Reset zoom" button exactly while it is zoomed or panned. */
function updateChartZoomReset(key) {
  const button = document.querySelector(`.chart-zoom-reset[data-chart="${key}"]`);
  button.hidden = !charts[key]?.isZoomedOrPanned();
}

/**
 * Create the two scatter plots: pano count vs. the active
 * metric and city area vs. the active metric (y-axis and point colors
 * both follow the "color by" toggle).
 *
 * @param {Object[]} cities - Array of city records.
 */
function createScatterPlots(cities) {
  const metric = METRICS[currentMetric];

  // Cities without a metric value have no y value to plot — they stay on
  // the map (greyed) but are omitted from the scatters.
  const valuedCities = cities.filter((c) => metric.valueOf(c) != null);

  // 75%-opaque points: with ~1,300 overlapping dots, slight translucency
  // shows density instead of a solid mass (hover/legend selection bumps the
  // highlighted points back to full opacity).
  const panoData = valuedCities.map((city) => ({
    x: city.pano_count,
    y: metric.valueOf(city),
    city,
    backgroundColor: withAlpha(metric.color(metric.valueOf(city), currentProvider), 0.75),
  }));

  const areaData = valuedCities.map((city) => ({
    x: city.search_area_km2,
    y: metric.valueOf(city),
    city,
    backgroundColor: withAlpha(metric.color(metric.valueOf(city), currentProvider), 0.75),
  }));

  // Canvas aria-labels track the active metric (the static HTML defaults
  // describe the default age view)
  document.getElementById("panoScatter").setAttribute("aria-label",
    `Scatter plot of total panorama count versus ${metric.label.toLowerCase()} for each city`);
  document.getElementById("areaScatter").setAttribute("aria-label",
    `Scatter plot of city area versus ${metric.label.toLowerCase()} for each city`);

  Chart.defaults.font.family = cssToken("--font-ui");
  Chart.defaults.color = cssToken("--ink-muted");
  const grid = { color: "rgb(255 255 255 / 0.1)", drawTicks: false };
  const title = (text) => ({
    display: true, text, color: cssToken("--ink"), font: { size: 13, weight: 700 },
    padding: { top: 2, bottom: 8 },
  });
  const logAxis = (text) => ({
    // Auto-ranged: a fixed minimum hid every city with fewer than 100 panos,
    // and sub-km² villages.
    type: "logarithmic",
    grid,
    ticks: { callback: logTickText, maxRotation: 0, autoSkip: false, padding: 6 },
    title: { display: true, text },
  });

  const sharedOptions = (key) => ({
    responsive: true,
    maintainAspectRatio: false,
    plugins: {
      tooltip: {
        callbacks: {
          label: (ctx) => [
            getCityLabel(ctx.raw.city),
            `${metric.label}: ${metric.formatValue(ctx.raw.y)}`,
          ],
        },
      },
      // Wheel/pinch zoom + drag pan (chartjs-plugin-zoom; the button or a
      // double-click resets — wired in initChartZoomReset). ~1,300 overlapping
      // dots need zoom to disambiguate. `limits: original` stops
      // panning/zooming out beyond the data extent. No drag pan for a finger:
      // it takes the gesture that scrolls the panel the plots are in.
      zoom: {
        zoom: {
          wheel: { enabled: true }, pinch: { enabled: true }, mode: "xy",
          onZoomComplete: () => updateChartZoomReset(key),
        },
        pan: {
          enabled: window.matchMedia("(pointer: fine)").matches, mode: "xy",
          onPanComplete: () => updateChartZoomReset(key),
        },
        limits: {
          x: { min: "original", max: "original" },
          y: { min: "original", max: "original" },
        },
      },
    },
    scales: {
      y: {
        beginAtZero: true,
        // Coverage is a percentage — pin the top at 100 so a 40%-max
        // provider view doesn't stretch to look like full coverage
        max: metric.yMax ?? undefined,
        grid,
        ticks: { padding: 6, maxTicksLimit: 6 },
        title: { display: true, text: metric.axisTitle },
      },
    },
    onHover: (_event, elements) => {
      if (elements.length > 0) {
        highlightCity(elements[0].element.$context.raw.city);
      } else {
        resetHighlights();
      }
    },
    onClick: (_event, elements) => {
      if (elements.length === 0) return;
      const c = elements[0].element.$context.raw.city;
      const bounds = [
        [c.bounds.min_lat, c.bounds.min_lon],
        [c.bounds.max_lat, c.bounds.max_lon],
      ];
      const latSpan = c.bounds.max_lat - c.bounds.min_lat;
      const lonSpan = c.bounds.max_lon - c.bounds.min_lon;
      const padding = Math.max(latSpan, lonSpan) * 5.5;
      // On a phone the plots are in the sheet, over the map they point at.
      if (layoutMode() === "sheet") setPanelOpen(false);
      map.fitBounds([
        [bounds[0][0] - padding, bounds[0][1] - padding],
        [bounds[1][0] + padding, bounds[1][1] + padding],
      ], { ...chromeFitOptions(), animate: !prefersReducedMotion() });
    },
  });

  const scatter = (key, canvasId, data, titleText, xTitle) => {
    const options = sharedOptions(key);
    return new Chart(document.getElementById(canvasId), {
      type: "scatter",
      plugins: [plotSurfacePlugin],
      data: {
        datasets: [{
          data,
          backgroundColor: data.map((d) => d.backgroundColor),
          pointRadius: 3,
          pointHoverRadius: 6,
          borderWidth: 0, // the ring appears only on hover/bucket highlight
          // Let marks at the scale extremes (100% coverage, rightmost pano
          // counts) draw their full circle instead of being cut by the plot
          // edge; 8px covers pointHoverRadius + highlight border.
          clip: 8,
        }],
      },
      options: {
        ...options,
        plugins: { ...options.plugins, legend: { display: false }, title: title(titleText) },
        scales: { ...options.scales, x: logAxis(xTitle) },
      },
    });
  };
  charts.pano = scatter("pano", "panoScatter", panoData,
    `Pano Count vs ${metric.titleNoun}`, "Total Panos (log scale)");
  charts.area = scatter("area", "areaScatter", areaData,
    `City Size (km²) vs ${metric.titleNoun}`, "Area (km², log scale)");
  Object.keys(charts).forEach(updateChartZoomReset);
}

// ── Provider toggle & rendering ───────────────────────────────

/**
 * Render everything (banner, legend, rectangles, scatter plots, search)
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
  walkedCityCount = mergeStreetwalkStats(cities, streetwalkManifest);
  adaptedCityCount = cities.length;

  // Clear previous provider's view
  map.closePopup();
  mapRectangles.forEach((rect) => {
    rect.silhouette?.remove();
    rect.remove();
  });
  mapRectangles.length = 0;
  [charts.pano, charts.area].forEach((chart) => chart?.destroy());
  charts.pano = charts.area = null;

  // Provider attribution (Mapillary's terms require visible attribution)
  Object.values(PROVIDERS).forEach((p) =>
    map.attributionControl.removeAttribution(p.attribution));
  map.attributionControl.addAttribution(providerInfo.attribution);

  // Stats line. In streets mode much of the map is "no data": the street
  // channels are scheduled like the grid ones, so cities fill in over a
  // collection cycle rather than all at once. Say so outright rather than let
  // a sparse render read as a broken one.
  const streetsNote = currentMetric === "streets"
    ? `<span class="stats-note">Road-walk street coverage: ${walkedCityCount.toLocaleString()}
       of ${cities.length.toLocaleString()} ${providerInfo.label} cities walked
       (<a href="streets.html">see all</a>)</span>`
    : "";
  // This map is one provider's view, so a city collected only by ANOTHER
  // provider has no rectangle, is unfindable in search, and is outside the
  // count — which was fine while every collected city had a GSV run, and is
  // not since #301 made a Mapillary-only city expressible. The view stays
  // per-provider (that is the whole point of the switcher); what changes is
  // that the gap is stated instead of being silently indistinguishable from
  // "we collect nothing there".
  const totalCollected = Array.isArray(rawCitiesData?.cities) ? rawCitiesData.cities.length : 0;
  const elsewhereCount = Math.max(0, totalCollected - cities.length);
  // Phrased as a scope note, not an anomaly, and suppressed once it would
  // dwarf the view it annotates: on the Mapillary view "950 further cities are
  // collected only by other providers" is literally true and reads as an
  // outage. Below the view's own count it is the #301-shaped case this exists
  // for (a handful of cities missing from an otherwise complete GSV map).
  const elsewhereNote =
    elsewhereCount && elsewhereCount < cities.length
      ? `<span class="stats-note">${elsewhereCount}
         ${elsewhereCount === 1 ? "city is" : "cities are"} not in this provider's series
         — switch provider above, or see <a href="grid.html">all cities</a></span>`
      : "";
  document.getElementById("stats").innerHTML = `
    ${citiesText(cities.length)} analyzed. Updated
    ${new Date(meta.generatedAt).toLocaleDateString([], { dateStyle: "medium" })}.
    ${streetsNote}${elsewhereNote}
  `;
  document.getElementById("provider-help").textContent = providerInfo.description ?? "";
  document.getElementById("metric-help").textContent = metric.description;

  if (cities.length === 0) {
    // No legend → no filter (clear any range left over from the previous
    // provider, and its URL param)
    filterRange = null;
    legendFilterEls = null;
    lastHighlightedCity = null;
    bucketCounts = new Map();
    updateFilterUrl();
    updatePanelHead();
    document.getElementById("legend").innerHTML =
      `<h4>No ${providerInfo.label} data yet</h4>`;
    return;
  }

  // Legend
  createLegend(cities);

  // Map rectangles, rarest values on top
  drawOrderChanged = false;
  lastHighlightedCity = null; // the styles below are the plain ones
  cityDrawOrder(cities, metric).forEach((city) => {
    const bounds = [
      [city.bounds.min_lat, city.bounds.min_lon],
      [city.bounds.max_lat, city.bounds.max_lon],
    ];

    const value = metric.valueOf(city);
    const color = value != null ? metric.color(value, currentProvider) : NO_DATA_COLOR;
    const rect = L.rectangle(bounds, { color, fillColor: color }).addTo(map);

    rect.city = city;
    rect.cityColor = color;
    rect.silhouette = null;
    styleCityRectangle(rect, rectangleStyle(rect));
    // Content function: the popup DOM (including its Chart.js histogram)
    // is built on OPEN, not eagerly for all ~1,100 cities at render time —
    // and rebuilt each open, so a provider toggle can't leak stale charts.
    //
    // The popup lives inside the map pane's stacking context (the pane's
    // translate3d transform creates one), so NO z-index can lift it above the
    // fixed chrome. Instead openCityPopup measures the chrome and pans the map
    // until the popup sits clear of it. bindPopup's own click handler would
    // open it without that, and without the tap rules.
    rect.bindPopup(() => createTooltip(city), { minWidth: 0, maxWidth: 340, autoPan: false });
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
    rect.on("mouseover", () => highlightCity(city));
    rect.on("mouseout", () => resetHighlights());
  });

  createScatterPlots(cities);

  // A filter seeded from the URL (first render only — createLegend clears
  // it otherwise) dims the freshly built rectangles and charts
  if (filterRange) {
    lastHighlightedCity = FILTER_HIGHLIGHT;
    applyFilterStyles();
  } else {
    lastHighlightedCity = null;
  }

  initCitySearch(cities);

  allCityBounds = cities.map((c) => [
    [c.bounds.min_lat, c.bounds.min_lon],
    [c.bounds.max_lat, c.bounds.max_lon],
  ]);
  // At once: the first view is where the page starts, not a move from somewhere.
  if (fitMap) showOpeningView(false);
  updateCityFootprints();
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
    // Registry values are code rather than fetched data, but they land in an
    // attribute, so they go through escapeHtml like every other interpolation
    // on this page. An entry with no description gets no tooltip at all rather
    // than an empty one, which some screen readers announce.
    const title = p.description ? ` title="${escapeHtml(p.description)}"` : "";
    return `
    <label>
      <input type="radio" name="provider" value="${escapeHtml(key)}"${key === current ? " checked" : ""}>
      <span${title}>${escapeHtml(p.label)}</span>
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
    // What the option means, before it is picked; the chosen one's is on screen.
    radio.closest("label").title = METRICS[radio.value].description;
    radio.addEventListener("change", () => {
      if (radio.checked) setMetric(radio.value);
    });
  });
}

// ── The panel, the charts and the layout mode ─────────────────

/**
 * Write the panel's always-visible head: what is shown, its colour ramp with
 * the values at each end, and how many cities. On a phone this is all of the
 * legend that shows until the sheet is opened, so it names an active filter too.
 */
function updatePanelHead() {
  const metric = METRICS[currentMetric];
  const head = document.getElementById("map-panel-toggle");
  head.querySelector(".panel-title").textContent =
    `${PROVIDERS[currentProvider].label} · ${metric.label}`;
  const shown = adaptedCityCount;
  head.querySelector(".panel-count").textContent = filterRange
    ? `${countInRange(filterRange).toLocaleString()} of ${citiesText(shown)}`
    : citiesText(shown);

  const ramp = document.getElementById("panel-ramp");
  ramp.hidden = shown === 0;
  if (ramp.hidden) return;
  const buckets = [];
  for (let b = filterBucketSpan.min; b <= filterBucketSpan.max; b++) buckets.push(b);
  const colors = buckets.map((b) => metric.bucketColor(b, currentProvider));
  ramp.querySelector(".ramp-strip").style.background =
    `linear-gradient(to right, ${[...colors, colors[colors.length - 1]].join(", ")})`;
  const ends = metric.rampEnds(buckets);
  ramp.querySelectorAll(".ramp-end").forEach((el, i) => { el.textContent = ends[i]; });
}

/** Open or collapse the panel. */
function setPanelOpen(open) {
  const panel = document.getElementById("map-panel");
  if (open && layoutMode() === "sheet") map.closePopup(); // the sheet would cover it
  panel.classList.toggle("collapsed", !open);
  document.getElementById("map-panel-toggle").setAttribute("aria-expanded", String(open));
}

/** Wire the panel's head, and keep the attribution above the phone's sheet. */
function initMapPanel() {
  const panel = document.getElementById("map-panel");
  const toggle = document.getElementById("map-panel-toggle");
  toggle.addEventListener("click", () => setPanelOpen(panel.classList.contains("collapsed")));
  panel.addEventListener("keydown", (e) => {
    // Only where the panel opened over the map: docked, it is part of the page,
    // and Escape after moving a slider is not a wish to lose it.
    if (e.key !== "Escape" || !["sheet", "short"].includes(layoutMode())) return;
    if (panel.classList.contains("collapsed")) return;
    setPanelOpen(false);
    toggle.focus();
  });
  new ResizeObserver(() => {
    map.getContainer().style.setProperty("--map-bottom-inset",
      layoutMode() === "sheet" ? `${panel.offsetHeight}px` : "0px");
  }).observe(panel);
}

const CHARTS_COLLAPSED_KEY = "streetscape-overview-charts-collapsed";

/** Show or collapse the scatter plots. */
function setChartsCollapsed(collapsed) {
  document.querySelector(".chart-container").classList.toggle("collapsed", collapsed);
  document.getElementById("chart-drawer-toggle").setAttribute("aria-expanded", String(!collapsed));
}

/**
 * Put the plots in the state the visitor last chose, or without a choice in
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

/** Wire the plots' head; a click is the only thing that stores the choice. */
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
  chartBox.classList.toggle("panel", mode === "wide");
  setPanelOpen(mode === "side" || mode === "wide");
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

/**
 * Reset a plot's zoom from its button, or by double-clicking it. Wired once on
 * the (static) elements; routed through the live `charts.*` handles because the
 * Chart instances are destroyed and rebuilt on every provider/metric switch.
 */
function initChartZoomReset() {
  document.querySelectorAll(".chart-zoom-reset").forEach((button) => {
    const key = button.dataset.chart;
    const reset = () => {
      charts[key]?.resetZoom("none");
      updateChartZoomReset(key);
    };
    button.addEventListener("click", reset);
    button.parentElement.querySelector("canvas").addEventListener("dblclick", reset);
  });
}

// ── Data loading ──────────────────────────────────────────────

const STALE_PAGE_KEY = "streetscape-stale-page-reloaded";

/**
 * Whether the browser paired this script with a cached page from before the
 * one-panel layout, which has none of the elements it needs. A reload asks the
 * server for the page again, so do that once; if it did not help, say so.
 */
function isStalePage() {
  let reloaded = true; // storage blocked: never risk a reload loop
  try {
    reloaded = sessionStorage.getItem(STALE_PAGE_KEY) !== null;
    if (document.getElementById("map-panel")) {
      sessionStorage.removeItem(STALE_PAGE_KEY);
      return false;
    }
    sessionStorage.setItem(STALE_PAGE_KEY, "1");
  } catch {
    if (document.getElementById("map-panel")) return false;
  }
  if (!reloaded) window.location.reload();
  else {
    document.getElementById("loading").textContent =
      "This page has been updated. Please reload it.";
  }
  return true;
}

/** Fetch cities.json.gz + the streetwalk manifest, then render the view. */
async function loadData() {
  if (isStalePage()) return;
  // Wire the toggles BEFORE the fetch so a click during loading is
  // recorded (setProvider/setMetric defer the render until data arrives).
  initProviderToggle();
  initMetricToggle();
  initMapPanel();
  initChartDrawer();
  initLayout();
  initChartZoomReset();
  initSilhouettes();
  initTaps();
  initPopupKeyboard();
  map.on("zoomend", updateCityFootprints);
  try {
    // The manifest is small (a few hundred bytes) and optional — fetch it
    // alongside the aggregate rather than serially, and let its own error
    // handling resolve it to null so a missing one never blocks the map.
    const [cities, manifest] = await Promise.all([
      fetchGzippedJson(STREETSCAPE_DATA_BASE_URL + "cities.json.gz"),
      fetchStreetwalkManifest(),
      // Canvas text does not repaint when a late font arrives, so the plots
      // wait for it, up to a second.
      Promise.race([
        document.fonts.load("14px Mulish").catch(() => {}),
        new Promise((resolve) => setTimeout(resolve, 1000)),
      ]),
    ]);
    rawCitiesData = cities;
    streetwalkManifest = manifest;
    document.getElementById("loading").style.display = "none";
    renderProvider(true);
  } catch (error) {
    console.error("Error loading data:", error);
    document.getElementById("loading").textContent =
      "Error loading city data. Please check the console for details.";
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
    flooredBoundsPx,
    initProviderToggle,
    layoutMode,
    legendAxisTicks,
    logTickText,
    openingCenter,
    popupPanPadding,
    popupSide,
    providerToggleHtml,
    worldFillZoom,
  };
}
