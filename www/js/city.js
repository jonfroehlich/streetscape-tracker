/* exported switchRun, toggleYear, stepToYear, setGsvMode, toggleFlatOnly, setRenderAll, toggleDiffOverlay, setStreetMode, toggleStreetGaps, streetModeKeydown */
// (switchRun/toggleYear/stepToYear/setGsvMode/toggleFlatOnly/setRenderAll/toggleDiffOverlay
// and the street section's setStreetMode/toggleStreetGaps/streetModeKeydown
// are invoked from onchange/onclick/onkeydown attributes in the panel's HTML,
// so ESLint can't see those string references.)
/**
 * city.js
 * Per-city detail-view logic for Streetscape City Explorer.
 *
 * Depends on globals from streetscape-utils.js: PROVIDERS, getColor,
 * getProviderFromFilename, fetchGzippedJson, adaptCitiesPayload,
 * STREETSCAPE_DATA_BASE_URL. The imagery provider (GSV vs Mapillary) is derived
 * from the data filename's provider token.
 *
 * Also depends on the page's other scripts: map-panel.js (the panel and the
 * layout modes), year-strip.js (the capture-year strip), pano-overview.js (the pano
 * index, the wide view's squares and the planner, issue #77), street-coverage.js
 * (renderStreetCoverage), diff-overlay.js (renderDiffOverlay) and
 * capture-history.js (captureHistoryLegendHtml, rebuildCaptureHistoryChart --
 * the harvested capture-history section, issue #109).
 *
 * Third-party libraries (loaded via CDN in city.html):
 *   Leaflet, Chart.js, moment, chartjs-adapter-moment, PapaParse, pako
 *
 * Streaming architecture:
 *   The CSV data files for large cities can exceed 200 MB uncompressed.
 *   We use the native browser DecompressionStream + TextDecoderStream to
 *   inflate on the fly, then manually drive a read loop that feeds string
 *   chunks to PapaParse. This avoids both the pako RangeError (single
 *   giant string) and PapaParse's unsupported WHATWG ReadableStream input.
 *
 * @module city
 */

// Asked for by a page of another build: replace it (docs/frontend.md).
if (globalThis.document?.currentScript?.src.endsWith("?v=535") === false) {
  document.head.append(Object.assign(document.createElement("script"),
    { src: "js/refresh-page.js?v=535" }));
}

// ── Map setup ──────────────────────────────────────────────────
// preferCanvas: pano markers render on a shared <canvas> instead of one
// SVG DOM node each — the difference between usable and frozen for large
// cities (10⁵+ markers).
/** A dot is 3px across its middle; a finger needs more. Nothing for a mouse, which
 *  would open a popup beside the pointer. */
const DOT_TAP_PX = window.matchMedia("(pointer: coarse)").matches ? 8 : 0;

const dotRenderer = L.canvas({ tolerance: DOT_TAP_PX });
const map = L.map("map", {
  zoomControl: false,
  preferCanvas: true,
  renderer: dotRenderer,
}).setView([0, 0], 13);
L.control.zoom({ position: "topright" }).addTo(map);

addBasemapLayer(map);

// ── Module-level state ─────────────────────────────────────────
const PAGE_YEAR = new Date().getFullYear(); // a dot's age is counted from this year
let activeYears = new Set();
let selectedDate = null;
let totalPanosGlobal = 0;
let collectionDateGlobal = "";
let statsGlobal = null;
let panoStatsGlobal = null; // provider pano block: google_panos (gsv) or all_panos
let copyrightAvailableGlobal = true; // false for archival GSV runs with no copyright data
let providerGlobal = "gsv"; // derived from the data filename
let oldestDateGlobal = null;
let newestDateGlobal = null;
let cityIdGlobal = null; // canonical city_id from the aggregate record (for the streetwalk lookup)

// GSV imagery display mode. Every run streams BOTH official-Google and
// contributor (UGC) panos into the page's stores; `showAllGsv` is a pure display
// switch: false (default) hides the contributor dots, true reveals them.
// Never set for a provider that publishes no copyright field (its rows are all
// provider imagery) or for archival GSV runs that recorded no copyright at all
// (Google vs UGC unknown).
let showAllGsv = false;

/**
 * Does the active provider publish a copyright field — i.e. does its imagery
 * split into an official-fleet subset and contributor uploads?
 *
 * The four places that consult this used to spell it `providerGlobal === "gsv"`,
 * which is an identity question standing in for a capability one (issue #225):
 * the copyright split is a property of what a provider publishes, so a third
 * provider that publishes one would have had its contributor imagery silently
 * treated as fleet imagery, and one that publishes none would have been asked
 * for a `© Google` match it can never make. Reading the registry keeps the
 * answer in one place, beside the flag itself.
 *
 * Note this is per PROVIDER. Whether a particular RUN recorded the field is a
 * separate fact (`copyrightAvailableGlobal`, false for the #93 archival GSV
 * imports), and both are required wherever the split is used.
 *
 * @returns {boolean} True iff the active provider declares hasCopyrightFilter.
 */
function providerHasCopyrightFilter() {
  return PROVIDERS[providerGlobal]?.hasCopyrightFilter === true;
}

// Flat-only imagery layer (issue #116) — for any provider whose rows can carry
// a FLAT_ONLY status, not Mapillary alone: the markers are built from the data,
// and the legend toggle that reveals them is shown whenever there are any. A
// FLAT_ONLY CSV row marks a grid point covered by flat/perspective imagery but
// no 360° pano; these render as distinct muted markers, hidden by default
// (showFlatOnly), so the map can reveal phone-camera coverage that the pano
// layer omits.
let flatOnlyMarkers = [];
let showFlatOnly = false;
const FLAT_ONLY_COLOR = "#9aa0a6"; // muted gray — visibly not a dated pano

// ── Render-cap / visibility model (issues #77, #58) ─────────────
// A pano's marker exists only while it is on the map: `reconcile` builds it from
// the columns when a plan first wants it and forgets it when a plan drops it.
// Which panos are wanted is decided by the pure planner `planMapView`
// (pano-overview.js): a city at or under RENDER_CAP is drawn whole, as before
// #77; a larger one draws EVERY pano in the drawn area when they fit the budget,
// and squares coloured by median year (squaresLayer) when they do not. Reported
// stats/counts/plot always use the full set.
const drawn = new Map();        // pano id -> its marker: exactly the pano dots on the map
let desiredShown = new Set();   // ids of the panos that SHOULD be drawn right now
let renderAllOverride = false;  // user opted out of the cap ("Render all")
let panoDotsHidden = false;     // the Panoramas layer is off, as it is at first where there are streets
let panoLayer = null;           // that layer's stand-in (panoVisibilityLayer), once there are streets

// The view-dependent map's state (issue #77). A dated pano's id is its push
// order, for both GSV modes: its index in the columns and in `panoDetails`, and
// its marker's `options.panoIdx`. Flat-only markers are NOT here: they are not
// pano dots, never enter `drawn` (restyleMarkers reads a capture day, which a
// flat point does not have) and keep their own switch (setFlatShown).
const panoColumnsBuilder = createPanoColumns(4096);
let panoCols = null;            // finished columns, set at finalize
let panoDetails = null;         // what a popup says beyond the columns; filled while streaming
let panoIndex = null;           // built on first need: only above RENDER_CAP
const cellCountsCache = {};     // per-cell counts: one filter with a year, one without
let mapTier = null;             // "complete" | "overview"; null before the first plan
let lastPlan = null;            // the plan the map currently shows
let pinnedMarker = null;        // a pano marker whose popup is open
let popupAutoPanning = false;   // set by Leaflet's autopanstart, read by the next moveend
let mapReady = false;           // the stream is done and the map fitted
let cityLng = null;             // the fitted view's centre; null until the fit
let flatOnMap = false;          // flat-only markers are currently added
let squaresLayer = null;        // the wide view's PanoSquaresLayer, built on first need
let squaresShown = null;        // the filter its tiles show ({officialOnly, year, day}), or null: off

// Fraction the drawn area extends past the visible map on each side. Leaflet's
// canvas renderer clips to the same padding (its default `padding: 0.1`), so
// a pan of up to that much never reveals an undrawn edge, and the tier is
// counted over exactly this area rather than the smaller visible one.
const DRAWN_AREA_PAD = 0.1;
let streetUi = null;            // StreetUiState (street-coverage.js), or null: no street artifact
let streetController = null;    // what renderStreetCoverage resolved to, or null

// Counts for both imagery modes, kept as the run streams: by capture year (the
// legend) and by raw capture_date string (the chart). "In mode" is Google-only
// (default) or all GSV; for non-GSV and archival runs every pano is official.
const yearTally = createModeTally();
const dateTally = createModeTally();
let totalInMode = 0;            // 0 until the run has streamed, then yearTally's

// Temporal-plot handles, kept at module scope so setGsvMode() can rebuild the
// plot in place (updating the existing chart/handlers rather than re-creating
// them and duplicating the keyboard listeners / live region).
let temporalChartGlobal = null;
let temporalDataGlobal = [];
let temporalKeyboardIdx = -1;

// panoDateOrNull(), isGoogleCopyright(), isPlausibleCaptureDate() and
// isAdmissiblePanoRow() are shared helpers from streetscape-utils.js (loaded
// first), reused here for the info-panel dates, the © Google filter, the #213
// impossible-date guard and the #367 query-radius guard.
let runsGlobal = [];        // this city's run history from the aggregate
let currentFileGlobal = ""; // csv.gz filename of the run being displayed
let changeGlobal = null;    // change_from_previous_run block of this run

// "Changes since previous run" overlay (diff-overlay.js renders it; the diff
// detail CSV is fetched lazily on first toggle and the layer cached after).
let diffOverlay = {
  shown: false, loading: false, layer: null, renderer: null, counts: null, drawn: null, error: false,
};

// Run-history mini-chart handle: updateLegend repaints via innerHTML (which
// destroys the canvas), so the chart is destroyed/recreated alongside it.
let runHistoryChart = null;

// Harvested capture history (issue #109): the summary JSON the aggregate names
// for this (city, provider), or null when it names none -- the section then
// renders nothing. Its chart is rebuilt on every legend repaint, like the one
// above.
let captureHistoryGlobal = null;
let captureHistoryChart = null;

// ── Map interaction ────────────────────────────────────────────

// A coast that ended on another copy under a press that never moved: no drag
// began, so no moveend follows. A click changes no filter: the year is cleared
// in the legend and the date in the chart.
map.on("click", returnToCityCopy);

/**
 * Bring the view back when it has ended on another copy of the world (#478).
 *
 * Leaflet repeats the basemap across world copies but draws an overlay on one
 * copy only, so a reader who panned or zoomed onto another saw an empty map.
 * A view centred more than half a world from the city moves by whole worlds to
 * the same place on the city's copy: the basemap is identical there, so only
 * the overlays change. (Leaflet's own `worldCopyJump` measures from longitude 0
 * instead, and so wraps views that still show the city away from it:
 * docs/experiments/city-map-world-copy-jump.md.)
 *
 * Never while a drag has hold of the map: grabbing a coasting map ends the
 * coast after Leaflet has recorded where the drag started, and moving the view
 * there makes it jump. The drag's own moveend brings it back, or the click does
 * if the press never moved.
 *
 * @returns {boolean} Whether the view was on another copy, where there is
 *   nothing to plan: the move back, or the drag's end, fires moveend again.
 */
function returnToCityCopy() {
  if (cityLng == null) return false;
  const { lat, lng } = map.getCenter();
  // Half a world and a degree: at exactly half, pixel rounding could send the
  // view back and forth forever, since setView fires moveend within the call.
  if (Math.abs(lng - cityLng) < 181) return false;
  const worlds = Math.round((lng - cityLng) / 360);
  if (L.Draggable._dragging) {
    popupAutoPanning = false; // the auto-pan, if this was one, was cut short
  } else {
    map.setView([lat, lng - 360 * worlds], map.getZoom(), { animate: false });
  }
  return true;
}

// The view-dependent map (issue #77): a pan or zoom re-plans only for a
// population over the cap. A city at or under it never counts a view, never
// builds the index, and so keeps its pre-#77 behaviour exactly.
map.on("moveend", () => {
  // First, so the popup's freeze flag is left for the move this makes.
  if (returnToCityCopy()) return;
  // Consumed by EVERY moveend, before any early return: the flag belongs to
  // the one move a popup's auto-pan causes. Read after the `mapReady` check,
  // an auto-pan while the run streamed left it set, and the first real move
  // after load was then frozen in the previous tier (review 2 of the PR).
  const freeze = popupAutoPanning; // this move was a popup making room for itself
  popupAutoPanning = false;
  if (!mapReady) return;
  if (panoDotsHidden) return;
  if (!isViewDependent({
    populationSize: totalInMode, budget: RENDER_CAP, renderAll: renderAllOverride,
  })) return;
  applyDesired({ fromMove: true, freeze });
});
// Fired by a popup just before it pans the map to fit; the moveend that pan
// causes must not re-tier, or a dot near the edge could close its own popup.
map.on("autopanstart", () => { popupAutoPanning = true; });
// An open popup's pano stays drawn on every re-plan (a move, a date, a toggle)
// while it stays in the population; see planMapView. So its marker is never
// rebuilt under the popup. Only DATED pano markers are pinned: a flat-only or
// diff-overlay marker has no pano id to plan by.
map.on("popupopen", (e) => {
  const source = e.popup?._source;
  pinnedMarker = source?.options?.panoIdx != null ? source : null;
});
map.on("popupclose", (e) => {
  const source = e.popup?._source;
  if (source !== pinnedMarker) return;
  pinnedMarker = null;
  // Among squares the pin was the only dot, so take it off now rather than at
  // the next move. Not when a plan is what removed it: `desiredShown` is then
  // already without it, and this would re-plan from inside that plan.
  if (lastPlan?.mode === "squares" && desiredShown.has(source.options.panoIdx)) applyDesired();
});

// ── Reconcile model (issues #77, #58) ──────────────────────────
//
// One path decides what is drawn: planMapView computes the desired set (mode ∧
// year, then the whole population, every pano in the drawn area, or none because
// squares stand in, plus the honesty union for a selected date), then only the
// delta against what is already on the map is built and added, or removed and
// forgotten. Every interaction, and every pan or zoom of a city over the cap,
// routes through applyDesired(), so no marker exists for
// a pano that is not drawn.

/** The active year filter, or null (the legend allows at most one year). */
function activeYearOrNull() {
  return activeYears.size ? [...activeYears][0] : null;
}

/**
 * How many panos the map draws from right now: in the current imagery mode
 * and, under a year filter, of that year. For the legend's words; the tier is
 * decided on `totalInMode`, whatever the year (isViewDependent).
 * Flat-only points are not counted: they are not pano dots.
 *
 * @returns {number}
 */
function currentPopulationSize() {
  const year = activeYearOrNull();
  return year == null ? totalInMode : yearTally.count(year, !showAllGsv);
}

/**
 * Build the spatial index the first time a view has to be counted. Timed as
 * the `pano-index` performance measure, which the #77 measurement reads.
 *
 * @returns {Object} The PanoIndex (pano-overview.js).
 */
function ensurePanoIndex() {
  if (!panoIndex) {
    performance.mark("pano-index-start");
    panoIndex = buildPanoIndex(panoCols);
    performance.measure("pano-index", "pano-index-start");
  }
  return panoIndex;
}

/**
 * Per-cell counts for one population filter, recomputed only when the mode or
 * year changes. One Uint32 per non-empty index cell. Two filters' worth are
 * held: the tier is counted over every year, the legend's figure over the one
 * selected, and both are asked for on every move.
 *
 * @param {{officialOnly: boolean, year: ?number}} filter
 * @param {function(number): boolean} accept - populationFilter(panoCols, filter).
 * @returns {Uint32Array}
 */
function cellCountsFor(filter, accept) {
  const key = `${filter.officialOnly}|${filter.year}`;
  const slot = filter.year == null ? "anyYear" : "oneYear";
  if (cellCountsCache[slot]?.key !== key) {
    cellCountsCache[slot] = { key, counts: countPerCell(ensurePanoIndex(), accept) };
  }
  return cellCountsCache[slot].counts;
}

/**
 * How many panos of one filter lie in a map area, exactly.
 *
 * @param {{officialOnly: boolean, year: ?number}} filter
 * @param {L.LatLngBounds} area
 * @returns {number}
 */
function countPanosIn(filter, area) {
  const accept = populationFilter(panoCols, filter);
  return countInBounds(ensurePanoIndex(), panoCols, cellCountsFor(filter, accept), boxOf(area), accept);
}

/**
 * A Leaflet LatLngBounds as the plain box pano-overview.js takes.
 *
 * @param {L.LatLngBounds} b
 * @returns {{south: number, west: number, north: number, east: number}}
 */
function boxOf(b) {
  return { south: b.getSouth(), west: b.getWest(), north: b.getNorth(), east: b.getEast() };
}

/**
 * Build a dated pano's marker and put it on the map. The popup's text is built
 * when it opens (panoPopupHtml).
 *
 * @param {number} id
 * @returns {L.CircleMarker}
 */
function drawPano(id) {
  const marker = L.circleMarker([panoCols.lat[id], panoCols.lon[id]], {
    radius: 3,
    fillColor: getColor(PAGE_YEAR - panoCols.year[id], providerGlobal),
    color: "#000",
    weight: 0,
    opacity: 1,
    fillOpacity: 0.8,
    panoIdx: id,
  });
  bindRoomyPopup(marker, panoPopupHtml).addTo(map);
  drawn.set(id, marker);
  return marker;
}

/**
 * Reconcile the map to `desiredShown` by adding/removing only the delta.
 * Builds and forgets only the symmetric difference, never O(N).
 *
 * @returns {L.CircleMarker[]} The markers it added.
 */
function reconcile() {
  const { toAdd, toRemove } = computeVisibilityDelta(new Set(drawn.keys()), desiredShown);
  for (const id of toRemove) { drawn.get(id).remove(); drawn.delete(id); }
  return toAdd.map(drawPano);
}

/**
 * Style pano markers for the current date filter (default when no date is
 * selected). `markerDateStyle` only compares its two dates for equality, so it
 * is given day numbers, both from `dayNumber`.
 *
 * @param {Iterable<L.CircleMarker>} markers - Dated pano markers only.
 */
function restyleMarkers(markers) {
  const selected = selectedDate ? dayNumber(selectedDate) : null;
  for (const m of markers) {
    const s = markerDateStyle(panoCols.day[m.options.panoIdx], selected);
    m.setStyle({ fillOpacity: s.fillOpacity });
    m.setRadius(s.radius);
  }
}

/**
 * Show or hide the flat-only layer (issue #116) as a whole, on its own path:
 * never through `drawn`, and independent of the Panoramas layer.
 *
 * @param {boolean} show
 */
function setFlatShown(show) {
  if (show === flatOnMap) return;
  flatOnlyMarkers.forEach((m) => (show ? m.addTo(map) : m.remove()));
  flatOnMap = show;
}

/**
 * The wide view of a city over the cap: every admitted pano counted in a small
 * square, coloured by the square's median capture year (pano-overview.js bins
 * and colours; this only hands Leaflet the canvas). A tile is painted before it
 * is returned, so none can arrive late for a filter that has since changed.
 */
const PanoSquaresLayer = L.GridLayer.extend({
  createTile(coords) {
    const level = squareLevel(coords.z, this.options.cityLat, providerGlobal);
    const accept = squaresFilter(panoCols, squaresShown);
    const bins = binSquares(panoIndex, panoCols, coords, level, accept, squaresShown.day);
    const thisYear = new Date().getFullYear();
    const pixels = squarePixels(
      bins, (year) => getColor(thisYear - year, providerGlobal), squaresShown.day != null);
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = bins.side;
    // The legend's words, the stats table and the capture-date chart are the
    // text alternative; a grid of unnamed canvases would only be noise.
    canvas.setAttribute("aria-hidden", "true");
    canvas.getContext("2d").putImageData(new ImageData(pixels, bins.side, bins.side), 0, 0);
    return canvas;
  },
});

/**
 * Show the squares for a filter, or take them off. A call for the filter
 * already shown does nothing, so a pan only adds the tiles it uncovers.
 *
 * @param {?{officialOnly: boolean, year: ?number, day: ?number}} filter - null = off.
 */
function setSquares(filter) {
  if (filter && squaresShown && squaresKey(filter) === squaresKey(squaresShown)) return;
  const wasShown = squaresShown != null;
  squaresShown = filter;
  if (!filter) {
    if (wasShown) squaresLayer.remove();
  } else if (wasShown) {
    squaresLayer.redraw();
  } else {
    squaresLayer ??= createSquaresLayer();
    squaresLayer.addTo(map);
  }
  streetController?.setSquaresDrawn(filter != null);
}

/**
 * The squares' layer and its pane: over the basemap (200), under the streets with
 * no imagery (255), the best-area outline (260) and the dots (400), never in the
 * pointer's way. The covered streets go under it (230) while it is drawn, unless
 * the reader is asking about the streets (250; renderStreetCoverage).
 *
 * @returns {L.GridLayer}
 */
function createSquaresLayer() {
  const pane = map.createPane("panoSquares");
  pane.style.zIndex = 240;
  pane.style.pointerEvents = "none"; // as Leaflet's CSS has it for tiles; said here too
  const box = indexBounds(ensurePanoIndex()); // both imagery modes' panos
  return new PanoSquaresLayer({
    pane: "panoSquares",
    className: "pano-squares",
    // These two only spare Leaflet asking for tiles that would be empty.
    bounds: [[box.south, box.west], [box.north, box.east]],
    noWrap: true,
    updateWhenZooming: false,
    cityLat: (box.south + box.north) / 2,
  });
}

/**
 * The single entry point every interaction uses: plan the drawn set
 * (planMapView), reconcile the map to it, restyle, and say what changed.
 *
 * A pan or zoom (`fromMove`) restyles only the markers it added; every other
 * caller restyles everything drawn, since it may have changed the selected
 * date. Every caller keeps an open popup's pano drawn while it stays in the
 * population (planMapView's `pinnedItem`). Does nothing until the run has
 * finished streaming (`mapReady`).
 *
 * @param {{fromMove?: boolean, freeze?: boolean}} [opts] - `freeze` keeps the
 *   previous tier (the move was a popup's own auto-pan).
 */
function applyDesired({ fromMove = false, freeze = false } = {}) {
  // Nothing is planned while the run streams: the population is still growing
  // and the map is not yet fitted, so a plan now would record a tier (and give
  // the first real plan a "previous" one to announce a change against).
  // Finalize makes the first plan.
  if (!mapReady) return;
  const year = activeYearOrNull();
  const filter = { officialOnly: !showAllGsv, year };
  const accept = populationFilter(panoCols, filter);
  const anyYear = { ...filter, year: null };
  const drawnArea = () => map.getBounds().pad(DRAWN_AREA_PAD);
  const plan = planMapView({
    budget: RENDER_CAP,
    populationSize: totalInMode,
    renderAll: renderAllOverride,
    panosHidden: panoDotsHidden,
    prevTier: mapTier,
    zoom: map.getZoom(),
    freezeTier: freeze,
    flatOn: showFlatOnly,
    populationItems: () => populationIds(panoCols, filter),
    countInView: () => countPanosIn(anyYear, drawnArea()),
    viewItems: () => idsInBounds(ensurePanoIndex(), panoCols, boxOf(drawnArea()), accept),
    dateItems: selectedDate ? () => idsOnDay(panoCols, filter, dayNumber(selectedDate)) : null,
    pinnedItem: pinnedMarker ? pinnedMarker.options.panoIdx : null,
    inPopulation: accept,
    prevPlan: lastPlan,
    yearFiltered: activeYears.size > 0,
  });
  // The legend's "in view" figure counts the VISIBLE map, not the padded area.
  plan.visible = plan.mode === "view" ? countPanosIn(filter, map.getBounds()) : null;

  lastPlan = plan;
  mapTier = plan.tier;
  desiredShown = plan.desired;
  const added = reconcile();
  restyleMarkers(fromMove ? added : drawn.values());
  setSquares(plan.mode === "squares"
    ? { ...filter, day: selectedDate ? dayNumber(selectedDate) : null }
    : null);
  setFlatShown(plan.flatShown);
  if (plan.announce) {
    const status = document.getElementById("map-tier-status");
    if (status) status.textContent = plan.announce;
  }
  // The legend's line about what the map shows, in place.
  const notice = document.getElementById("map-drawn-notice");
  if (notice) notice.textContent = drawnNotice();
  if (tipDot && !tipDot._map) tipOver(null);
}

/**
 * The legend's line about what the map shows, for the current plan.
 *
 * @returns {string}
 */
function drawnNotice() {
  if (!lastPlan) return "";
  return drawnNoticeText({
    mode: lastPlan.mode,
    population: currentPopulationSize(),
    visible: lastPlan.visible,
    year: activeYearOrNull(),
    renderAll: renderAllOverride,
    dateSelected: selectedDate != null,
  });
}

/**
 * The Panoramas layer's switch (the street overlay's layer control drives it
 * through panoVisibilityLayer). Hides or re-shows every pano dot through the
 * planner; flat-only points are not pano dots and keep their own switch.
 *
 * @param {boolean} visible
 */
function setPanoLayerVisible(visible) {
  if (panoDotsHidden === !visible) return;
  panoDotsHidden = !visible;
  applyDesired();
  updateLegend(); // the head's scale and the drawn notice are about what is on
}

/**
 * Plan the map for a filter just set, which only the dots answer: turn them on if
 * they are off. Clearing a filter calls applyDesired, and leaves the layer as it is.
 */
function applyToDots() {
  if (panoDotsHidden) panoLayer?.addTo(map); // checks its box and plans the map
  else applyDesired();
}

/**
 * Toggle the render cap off ("Render all") or back on ("Limit to view").
 * Shown only for cities above the cap; see updateLegend's cap notice.
 *
 * @param {boolean} on - true = draw all in-mode panos; false = re-apply the cap.
 */
function setRenderAll(on) {
  if (on === renderAllOverride) return;
  renderAllOverride = on;
  applyDesired();
  updateLegend();
}

// ── Layout (issue #535) ────────────────────────────────────────
//
// One panel holds everything about the city (map-panel.js) and the two charts are
// docked at the bottom right, or in the panel where the window has no room for
// them. What is left of the map is where a popup and the first view go.

/** The header and the zoom bar on a phone, which the sheet keeps clear of. */
const SHEET_TOP_PX = 112;

/** Less than one row of the street chart with its axis: then it starts closed. */
const STREET_CHART_MIN_BODY_PX = 84;

/** A popup's content is at most this wide, and has this much around it. */
const POPUP_MAX_PX = 300;
const POPUP_SIDES_PX = 36;
const POPUP_ENDS_PX = 46;

let cityBounds = null;     // of the panos drawn first; null until the run is read
let fittedView = null;     // where fitCity left the map, to know whether it was moved
let fitting = false;       // while the map is on its way there
let fitAgain = false;      // the room changed on the way
let roomyPopup = null;     // the open popup
let startDateChart = null; // what setupCollapsiblePanel returned for each chart
let startStreetChart = null;

/** Dock the charts, or put each under its section of the panel. */
function placeCharts(mode) {
  const docked = mode === "wide";
  const date = document.getElementById("temporal-plot-container");
  const streets = document.getElementById("street-chart-container");
  if (docked) document.getElementById("bottom-right-panels").append(streets, date);
  else {
    document.getElementById("city-panos").after(date);
    document.getElementById("city-streets").after(streets);
  }
  for (const box of [date, streets]) box.classList.toggle("panel", docked);
  temporalChartGlobal?.resize();
  streetController?.chart?.resize();
  startCharts(mode);
}

/** Open or close the docked charts as last chosen, and as they fit. */
function startCharts(mode = layoutMode()) {
  if (mode !== "wide") return;
  startDateChart?.(() => true); // it always fits: the other one gives way
  startStreetChart?.(() =>
    document.getElementById("street-chart-body").clientHeight >= STREET_CHART_MIN_BODY_PX);
}

/**
 * The part of the map that nothing covers and that has the most room for a box.
 *
 * @param {{width: number, height: number}} box
 * @returns {{left: number, top: number, right: number, bottom: number, scale: number}}
 *   In px of the map, a gap from what is beside it. `scale` is how many times larger
 *   the box could be there; under 1 it does not fit.
 */
function freeArea(box) {
  const rect = (selector) => document.querySelector(selector).getBoundingClientRect();
  const { x: width, y: height } = map.getSize();
  const mode = layoutMode();
  const header = rect(".site-header").bottom;
  const attribution = rect("#map .leaflet-control-attribution");
  const whole = { left: 0, top: header, right: width, bottom: attribution.top };
  const areas = [];
  if (document.body.classList.contains("popup-alone")) {
    areas.push({ ...whole, bottom: height - attribution.height });
  } else {
    const panel = rect("#map-panel");
    const zoom = rect("#map .leaflet-control-zoom");
    const head = rect("#map-panel .panel-head").height; // the body may be on its way
    if (mode === "sheet") {
      // Where it comes to rest. A popup closes it first, and a full one leaves no
      // map to arrange, so those count as closed.
      const half = halfSheetHeight();
      const body = rect("#map-panel-body").height;
      const top = panel.height ? height - panel.height + body - (half ?? 0) : height;
      const above = { ...whole, bottom: top - attribution.height };
      areas.push({ ...above, top: zoom.bottom });
      if (half !== null) areas.push({ ...above, right: zoom.left });
    } else {
      const between = { ...whole, left: panel.right, right: zoom.left };
      const dock = rect("#bottom-right-panels");
      if (mode !== "wide") areas.push(between);
      else if (document.querySelector("#bottom-right-panels > :not([hidden], .collapsed)")) {
        areas.push({ ...between, right: dock.left });
      } else areas.push({ ...between, bottom: Math.min(whole.bottom, dock.top || height) });
      if (mode !== "wide" && isPanelClosed()) {
        areas.push({ ...whole, top: Math.max(panel.top + head, zoom.bottom) });
      }
    }
  }
  return areas.map((area) => {
    const [left, top] = [area.left + CHROME_GAP_PX, area.top + CHROME_GAP_PX];
    const [right, bottom] = [area.right - CHROME_GAP_PX, area.bottom - CHROME_GAP_PX];
    const scale = Math.min((right - left) / box.width, (bottom - top) / box.height);
    return { left, top, right, bottom, scale };
  }).reduce((a, b) => (b.scale > a.scale ? b : a));
}

/** A free area as the padding Leaflet's fitBounds and its popups take. */
function paddingFor({ left, top, right, bottom }) {
  const size = map.getSize();
  return [L.point(left, top), L.point(size.x - right, size.y - bottom)];
}

/** Show the whole city in the free part of the map, if there is any. */
function fitCity(animate = false) {
  // Leaflet ignores a new view while it zooms.
  if (fitting) {
    fitAgain = true;
    return;
  }
  const corner = (latlng) => map.project(latlng, 20);
  const size = corner(cityBounds.getSouthEast()).subtract(corner(cityBounds.getNorthWest()));
  const area = freeArea({ width: size.x + 1, height: size.y + 1 });
  if (area.scale <= 0) return;
  const [topLeft, bottomRight] = paddingFor(area);
  fitting = true;
  map.once("moveend", () => {
    fitting = false;
    fittedView = { center: map.getCenter(), zoom: map.getZoom() };
    if (fitAgain) {
      fitAgain = false;
      fitCity(animate);
    }
  });
  map.fitBounds(cityBounds, {
    animate, paddingTopLeft: topLeft, paddingBottomRight: bottomRight,
  });
}

/** Whether the map is where fitCity left it, with no popup open. */
function isUntouched() {
  if (!cityBounds || roomyPopup) return false;
  if (fitting) return true;
  return map.getZoom() === fittedView.zoom &&
    map.project(map.getCenter()).distanceTo(map.project(fittedView.center)) < 3;
}

/**
 * Open or close the panel. An untouched map makes room for it on a tablet, and on a
 * phone for the half sheet; under a full one nobody would see it move.
 */
function togglePanel(open, half) {
  const untouched = isUntouched();
  setPanelOpen(open, half);
  const mode = layoutMode();
  const makesRoom = mode === "side" || (mode === "sheet" && (!open || halfSheetHeight() !== null));
  if (untouched && makesRoom) fitCity(!prefersReducedMotion());
}

/**
 * Give a marker a popup that opens clear of the panel, the zoom bar and the charts.
 *
 * @param {L.CircleMarker} marker
 * @param {function(L.CircleMarker): string} html - Called each time it opens.
 * @returns {L.CircleMarker} The marker.
 */
function bindRoomyPopup(marker, html) {
  return marker.bindPopup(() => {
    const content = html(marker);
    makeRoomForPopup(marker.getPopup(), content);
    return content;
  });
}

/**
 * Set where a popup may be panned to. Runs as its content is made, which Leaflet
 * does before it measures and pans. Where no part of the map is large enough,
 * the panel and the zoom bar go until it closes.
 */
function makeRoomForPopup(popup, content) {
  if (layoutMode() === "sheet" && !isPanelClosed()) setPanelOpen(false);
  popup.options.maxWidth = Math.min(POPUP_MAX_PX, map.getSize().x - 68);
  const probe = L.DomUtil.create("div", "leaflet-popup-content popup-measure", map.getContainer());
  probe.style.maxWidth = `${popup.options.maxWidth}px`;
  probe.innerHTML = content;
  const box = {
    width: probe.offsetWidth + POPUP_SIDES_PX,
    height: probe.offsetHeight + POPUP_ENDS_PX,
  };
  probe.remove();
  setPopupAlone(false);
  let area = freeArea(box);
  if (area.scale < 1) {
    setPopupAlone(true);
    area = freeArea(box);
  }
  [popup.options.autoPanPaddingTopLeft, popup.options.autoPanPaddingBottomRight] =
    paddingFor(area);
}

/** Hide the panel and the zoom bar for a popup that needs their room, or show them. */
function setPopupAlone(alone) {
  document.body.classList.toggle("popup-alone", alone);
  liftAttribution();
}

map.on("popupopen", (e) => { roomyPopup = e.popup; });
map.on("popupclose", () => {
  roomyPopup = null;
  setPopupAlone(false);
});

// ── Pointing at a dot ──────────────────────────────────────────
//
// One tooltip for every dot: a marker of its own each would cost memory for what one
// pointer can ask. Leaflet has hit-tested the canvas under the pointer by the time the
// event is here, and every dot has a popup while nothing else on those canvases has.

const dotTip = L.tooltip({ direction: "top", offset: [0, -4] });
let tipDot = null;        // the dot it names
let byTouch = false;      // the last press or move was a finger's, which has no hover

/** The dot under the pointer, whose click would open its popup, or null. */
function dotUnder(event) {
  const renderer = [dotRenderer, diffOverlay.renderer].find((r) => r?._container === event.target);
  const dot = renderer?._hoveredLayer;
  return dot?._map && dot.getPopup() ? dot : null;
}

/** Name a dot and say with the cursor that it can be pressed, or stop (null). */
function tipOver(dot) {
  if (dot?.isPopupOpen()) dot = null; // it says more
  if (dot === tipDot) return;
  tipDot = dot;
  map.getContainer().classList.toggle("over-dot", dot !== null);
  if (!dot) dotTip.remove();
  else dotTip.setLatLng(dot.getLatLng()).setContent(dot.options.tip ?? panoTipText(dot)).addTo(map);
}

{
  const container = map.getContainer();
  for (const type of ["pointerdown", "pointermove"]) {
    container.addEventListener(type, (e) => { byTouch = e.pointerType === "touch"; }, true);
  }
  container.addEventListener("mousemove", (e) => tipOver(byTouch ? null : dotUnder(e)));
  container.addEventListener("mouseleave", () => tipOver(null));
  map.on("popupopen", () => tipOver(null));
}

initMapPanel({
  map,
  // Under the figures, or under the year strip's readout.
  stops: (end) => ["#city-key", "#city-panos .year-readout-row"]
    .map((selector) => document.querySelector(selector)).filter(Boolean).map(end),
  topInset: SHEET_TOP_PX,
  onToggle: togglePanel,
  onLayout: placeCharts,
});
// Leaflet reports a resize a frame later, when the layout above has followed.
map.on("resize", () => {
  const untouched = isUntouched();
  fitSheet();
  liftAttribution();
  startCharts();
  if (untouched) fitCity();
  roomyPopup?.update();
});

/** The charts' text, in the page's font: Chart.js draws it on a canvas. */
Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;

/** Name the city in the page's title and the panel's head, and show the panel. */
function showCityName(name) {
  document.title = `${name} · Streetscape Tracker`;
  document.getElementById("city-title").textContent = name;
  const panel = document.getElementById("map-panel");
  panel.querySelector(".panel-title").textContent = name;
  panel.querySelector(".panel-source").textContent =
    [PROVIDERS[providerGlobal].label, collectionDateGlobal].filter(Boolean).join(" · ");
  panel.hidden = false;
}

// ── The panel's sections ───────────────────────────────────────

/** The years of the current imagery mode, as year-strip.js takes them. */
function yearStrip() {
  return stripYears(
    [...yearTally.keys()],
    (year) => yearTally.count(year, !showAllGsv),
    (year) => getColor(PAGE_YEAR - year, providerGlobal)
  );
}

/** Three figures: how old, how much of the streets, how many. */
function keyFiguresHtml() {
  const median = panoStatsGlobal?.age_stats.median_pano_age_years;
  const figure = (value, name) => `<td><strong>${value}</strong><span>${name}</span></td>`;
  // Archival imports carry no copyright column, so the Google-vs-contributor split
  // is unavailable and every count includes every pano. Said only here.
  const caveat = copyrightAvailableGlobal ? "" : `
    <p class="control-hint">Copyright not recorded (archival import); counts include all panoramas</p>`;
  return `
    <table class="legend-stats" aria-label="Key figures"><tbody><tr>
      ${figure(median != null ? `${median.toFixed(1)} yrs` : "—", "Median age")}
      ${streetUi ? figure(`${streetUi.coveredPct}%`, "Streets with imagery") : ""}
      ${figure(totalPanosGlobal.toLocaleString(), "Panoramas")}
    </tr></tbody></table>${caveat}`;
}

/** The capture-year strip, and what of the panoramas is drawn. */
function panoramasHtml(strip) {
  const capped = totalInMode > RENDER_CAP && !panoDotsHidden;
  const byCopyright = providerHasCopyrightFilter() && copyrightAvailableGlobal;
  const info = infoParts("panos-help", "About these panoramas", [
    strip.length && "<strong>Bars:</strong> panoramas per capture year, on a square-root scale.",
    byCopyright && "<strong>Google only:</strong> official panoramas (© Google). "
      + "<strong>All GSV:</strong> also those that contributors uploaded.",
    flatOnlyMarkers.length && "<strong>Flat-only points:</strong> "
      + "flat photos but no 360° panorama. They have no date.",
    capped && "<strong>Squares:</strong> stand in for the dots where there are too many, "
      + "each in the color of its median capture year. They cover the streets' colors.",
    capped && "<strong>Render all:</strong> every dot at once, which can be slow.",
  ]);
  let html = `
    <div class="panel-label-row">
      <span class="panel-label legend-year-header">Capture year</span>${info.button}
    </div>${info.text}`;
  html += strip.length
    ? yearStripHtml(strip, activeYearOrNull()) + yearReadoutHtml(strip, activeYearOrNull())
    : `<p class="control-hint">No dated panoramas</p>`;

  // Only for a provider that publishes a copyright field, on a run that recorded
  // it. The wording is GSV's own, until a second such provider exists.
  if (byCopyright) {
    const option = (id, label, all) => `
      <button type="button" id="${id}" class="gsv-mode-btn${showAllGsv === all ? " active" : ""}"
              role="radio" aria-checked="${showAllGsv === all}" onclick="setGsvMode(${all})">
        ${label} <span class="year-count">(${yearTally.total(!all).toLocaleString()})</span>
      </button>`;
    html += `
      <div class="gsv-mode-toggle" role="radiogroup" aria-label="Google Street View imagery filter">
        ${option("gsv-google", "Google only", false)}${option("gsv-all", "All GSV", true)}
      </div>`;
  }

  // Points with flat imagery but no 360° pano (issue #116). Whether the run has any
  // is the whole condition: a provider test beside it once hid another provider's.
  if (flatOnlyMarkers.length > 0) {
    html += `
      <label class="check-row">
        <input type="checkbox" id="flat-only-toggle"${showFlatOnly ? " checked" : ""}
               onchange="toggleFlatOnly()">
        <i class="flat-chip" style="background:${FLAT_ONLY_COLOR}" aria-hidden="true"></i>
        Flat-only points <span class="year-count">(${flatOnlyMarkers.length.toLocaleString()})</span>
      </label>`;
  }

  // What is drawn (issues #77/#58), only over the render cap and with the layer on.
  // A pan or zoom patches the text in place (applyDesired) rather than redrawing all this.
  if (capped) {
    html += `
      <div class="legend-cap-notice">
        <p class="control-hint" id="map-drawn-notice">${escapeHtml(drawnNotice())}</p>
        <button type="button" class="btn" id="render-all-btn"
                onclick="setRenderAll(${!renderAllOverride})">
          ${renderAllOverride ? "Limit to view" : "Render all"}
        </button>
      </div>`;
  }
  return html;
}

/** The snapshot menu with its chart, and what changed since the one before. */
function runsHtml() {
  let html = "";
  if (runsGlobal.length > 1) {
    const options = runsGlobal
      .slice()
      .reverse() // newest first
      .map((r) => {
        const selected = r.data_file === currentFileGlobal ? " selected" : "";
        return `<option value="${escapeHtml(r.data_file)}"${selected}>${escapeHtml(runOptionLabel(r))}</option>`;
      })
      .join("");
    html += `
      <div class="panel-label-row">
        <label class="panel-label legend-year-header" for="run-select">Snapshot</label>
        <select id="run-select" class="select" onchange="switchRun(this.value)">${options}</select>
      </div>
      <div id="run-history-wrap">
        <canvas id="run-history-chart" role="img"
                aria-label="Panorama count across ${runsGlobal.length} snapshots; click a point to open that snapshot"></canvas>
      </div>`;
  }
  // The counts come from the run's own JSON; the button fetches the diff detail.
  const change = formatChangeSummary(changeGlobal);
  const diffFile = currentDiffFilename();
  if (!change && !diffFile) return html;
  const parts = !change ? [] : [
    `<span class="change-added">${change.added}</span> / <span class="change-removed">${change.removed}</span>`,
    change.redated,
    change.coverage && `Coverage ${change.coverage}`,
  ].filter(Boolean);
  const from = change?.from || previousRunDate() || "";
  html += `
      <div class="run-change">
        <p class="control-hint">Since ${escapeHtml(from)}</p>`;
  if (diffFile) {
    // aria-disabled, not disabled: the focus stays on it while the file loads.
    const label = diffOverlay.loading
      ? "Loading…"
      : diffOverlay.shown ? "Hide changes" : "Show changes";
    html += `
        <button type="button" class="btn" id="diff-overlay-btn" aria-pressed="${diffOverlay.shown}"
                aria-disabled="${diffOverlay.loading}" onclick="toggleDiffOverlay()">${label}</button>`;
  }
  const status = diffFile ? diffStatusHtml() : "";
  return `${html}
      </div>${parts.length ? `
      <p class="control-hint">${parts.join("<br>")}</p>` : ""}${status ? `
      <p class="control-hint" id="diff-overlay-status">${status}</p>` : ""}`;
}

/** The rest of the run's facts, and the counts behind the strip's bars. */
function detailsHtml(strip) {
  const fixed = (v) => (v != null ? v.toFixed(1) : "—");
  const date = (d) => d?.toLocaleDateString() ?? "—";
  const { search_grid: grid } = statsGlobal;
  const age = panoStatsGlobal.age_stats;
  const rows = [
    ["Collected", collectionDateGlobal || "Unknown"],
    ["Oldest panorama", date(oldestDateGlobal)],
    ["Newest panorama", date(newestDateGlobal)],
    ["Average age", `${fixed(age.avg_pano_age_years)} yrs (±${fixed(age.stdev_pano_age_years)})`],
    ["Grid area", `${grid.area_km2.toFixed(1)} km²`],
    ["Search points", grid.total_search_points.toLocaleString()],
    ["Step size", `${grid.step_length_meters} m`],
  ];
  if (streetUi) {
    const n = (v) => Number(v).toLocaleString();
    rows.push(["Street segments with imagery", `${n(streetUi.covered)} of ${n(streetUi.segments)}`]);
  }
  const facts = rows.map(([name, value]) => `<tr><td>${name}</td><td>${value}</td></tr>`).join("");
  const counts = strip.filter((s) => s.count > 0).reverse()
    .map((s) => `<tr><td>${s.year}</td><td>${s.count.toLocaleString()}</td></tr>`).join("");
  return `
    <table class="city-facts" aria-label="Dataset statistics"><tbody>${facts}</tbody></table>${
    counts ? `
    <details id="year-counts" class="capture-history-table">
      <summary>Counts by year</summary>
      <table class="city-facts" aria-label="Panoramas by capture year"><tbody>${counts}</tbody></table>
    </details>` : ""}`;
}

/**
 * The scale of what is drawn, for the panel's head: the capture years of the dots,
 * which lie over the streets, or the streets' own.
 *
 * @param {Object[]} strip - From yearStrip.
 * @returns {?{background: string, from: string, to: string}} null with nothing to key.
 */
function drawnScale(strip) {
  if (!panoDotsHidden) {
    if (strip.length === 0) return null;
    const [first, last] = [strip[0], strip[strip.length - 1]];
    const colors = [...strip, last].map((s) => s.color); // a gradient needs two
    return {
      background: `linear-gradient(to right, ${colors.join(", ")})`,
      from: first.year,
      to: last === first ? "" : last.year,
    };
  }
  const scale = streetUi?.shown ? streetScale(streetUi) : null;
  return scale && { ...scale, from: `Streets: ${scale.from}` };
}

/**
 * Redraw the panel's sections from the current state. Everything they count is
 * right while the run streams, when the flat-only switch can redraw them.
 */
function updateLegend() {
  const panel = document.getElementById("map-panel");
  const scroller = panel.querySelector(".panel-scroll");
  const strip = yearStrip();
  const scale = drawnScale(strip);
  const ramp = document.getElementById("panel-ramp");
  ramp.hidden = scale === null;
  ramp.querySelectorAll(".ramp-end").forEach((el, i) => {
    el.textContent = (i ? scale?.to : scale?.from) ?? "";
  });
  ramp.querySelector(".visually-hidden").hidden = !scale?.to;
  ramp.querySelector(".ramp-strip").style.background = scale?.background ?? "";

  // What a redraw would lose: the focus, the place, and the texts and lists that
  // are open.
  const focusSelector = legendFocusSelectorFor(
    scroller.contains(document.activeElement) ? document.activeElement : null
  );
  const { scrollTop } = scroller;
  const openTexts = [...scroller.querySelectorAll(".info-button[aria-expanded='true']")]
    .map((button) => button.getAttribute("aria-controls"));
  const openLists = [...scroller.querySelectorAll("details[id][open]")].map((el) => el.id);

  const sections = {
    "city-key": statsGlobal ? keyFiguresHtml() : "",
    "city-panos": panoramasHtml(strip),
    "city-streets": streetUi ? streetLegendSectionHtml(streetUi) : "",
    "city-runs": runsHtml(),
    // What an out-of-band harvest found in Google's archive (issue #109), as its
    // own dataset: never beside the run's sampled counts.
    "city-history": captureHistoryLegendHtml(captureHistoryGlobal, providerGlobal),
  };
  for (const [id, html] of Object.entries(sections)) {
    const section = document.getElementById(id);
    section.innerHTML = html;
    section.hidden = !html;
  }
  document.getElementById("city-details").hidden = !statsGlobal;
  document.getElementById("city-details-body").innerHTML = statsGlobal ? detailsHtml(strip) : "";

  for (const id of openLists) document.getElementById(id)?.setAttribute("open", "");
  for (const id of openTexts) {
    const text = document.getElementById(id);
    if (!text) continue;
    text.hidden = false;
    scroller.querySelector(`[aria-controls="${id}"]`).setAttribute("aria-expanded", "true");
  }
  // The clear button goes with the filter it clears.
  if (focusSelector) {
    (scroller.querySelector(focusSelector) ?? document.getElementById("year-later"))
      ?.focus({ preventScroll: true });
  }
  scroller.scrollTop = scrollTop;

  // The redraw destroyed the sections' chart canvases.
  rebuildRunHistoryChart();
  captureHistoryChart = rebuildCaptureHistoryChart(
    captureHistoryGlobal, providerGlobal, captureHistoryChart);
}

// A bar's count, without filtering to it: the readout says it while the bar is
// pointed at or has the keyboard's focus. Not for a tap, which filters.
{
  const section = document.getElementById("city-panos");
  const say = (el) => {
    const readout = document.getElementById("year-readout");
    if (!readout) return;
    const year = Number(el?.dataset.year ?? el?.dataset.emptyYear) || activeYearOrNull();
    const shown = yearStrip().find((s) => s.year === year);
    readout.textContent = shown ? yearText(shown) : "All years";
  };
  const column = (e) => e.target.closest?.(".year-column");
  section.addEventListener("pointerover", (e) => { if (e.pointerType === "mouse") say(column(e)); });
  section.addEventListener("pointerleave", () => say(null));
  section.addEventListener("focusin", (e) => say(e.target.matches(":focus-visible") ? column(e) : null));
  section.addEventListener("focusout", () => say(null));
}

/**
 * A selector that finds a legend control's replacement after an innerHTML
 * rebuild: by id when it has one (e.g. #street-gaps-toggle), else the same
 * year button, else the same street colour-mode radio, else the same (i).
 *
 * @param {?HTMLElement} el - The focused element inside the legend, or null.
 * @returns {?string} A CSS selector, or null when there is nothing to restore.
 */
function legendFocusSelectorFor(el) {
  if (!el) return null;
  if (el.id) return `[id="${el.id}"]`;
  if (el.dataset?.year != null) return `.year-item[data-year="${el.dataset.year}"]`;
  if (el.dataset?.mode) return `.street-mode-btn[data-mode="${el.dataset.mode}"]`;
  const text = el.getAttribute("aria-controls");
  return text && `.info-button[aria-controls="${text}"]`;
}

/**
 * Legend radiogroup → street colour mode (street-coverage.js owns the
 * restyle, and reports back through onChange, which rebuilds the legend).
 * @param {string} mode - "age" | "coverage" | "type".
 */
function setStreetMode(mode) {
  streetController?.setMode(mode);
}

/**
 * Arrow keys inside the legend's Color-by radiogroup: check the next/previous
 * mode and move focus to it (nextStreetMode owns the order and the wrap). The
 * legend rebuild inside setStreetMode restores focus to the radio that was
 * focused, so focus is moved AFTER it, onto the rebuilt target. Other keys
 * fall through untouched, so Enter, Space and Tab behave as before.
 *
 * @param {KeyboardEvent} event - From the radiogroup's onkeydown attribute.
 */
function streetModeKeydown(event) {
  const next = nextStreetMode(event.target?.dataset?.mode, event.key);
  if (!next) return;
  event.preventDefault();
  setStreetMode(next);
  document.querySelector(`#city-streets .street-mode-btn[data-mode="${next}"]`)?.focus();
}

/**
 * Legend checkbox → "Highlight gaps".
 * @param {boolean} on - The checkbox's new state.
 */
function toggleStreetGaps(on) {
  streetController?.setGaps(on);
}

/**
 * Show or hide the flat-only imagery layer (issue #116), for any provider
 * whose rows carry FLAT_ONLY. These points carry no capture date, so they sit
 * outside the year/pano machinery: the plan only passes the switch through to
 * setFlatShown, which adds or removes the whole set, never via `drawn`.
 */
function toggleFlatOnly() {
  showFlatOnly = !showFlatOnly;
  // Directly, not only through the plan: applyDesired plans nothing while the
  // run streams, and the toggle must still act on the points streamed so far
  // (PR #470 review 3). The stream adds each new point by `flatOnMap`.
  setFlatShown(showFlatOnly);
  applyDesired();
  updateLegend();
}

/**
 * Navigate to another snapshot of the same city (full reload keeps the
 * streaming pipeline simple — each run is its own csv.gz/json.gz pair).
 *
 * Carries ?network= forward: it selects which road walk the street panel draws,
 * and that choice belongs to the city, not to the snapshot being viewed. So does
 * having the panoramas on over the streets (?panoramas=1).
 *
 * @param {string} dataFile - csv.gz filename of the selected run.
 */
function switchRun(dataFile) {
  if (dataFile && dataFile !== currentFileGlobal) {
    const network =
      streetNetworkType === DEFAULT_STREET_NETWORK_TYPE
        ? ""
        : `&network=${encodeURIComponent(streetNetworkType)}`;
    const panoramas = streetUi && !panoDotsHidden ? "&panoramas=1" : "";
    window.location.href = `city.html?file=${encodeURIComponent(dataFile)}${network}${panoramas}`;
  }
}

// ── Change-since-previous-run overlay (diff-overlay.js renders it) ──

/** Index of the displayed run in runsGlobal, or -1. */
function currentRunIndex() {
  return runsGlobal.findIndex((r) => r.data_file === currentFileGlobal);
}

/** The previous run's date ("YYYY-MM-DD"), or null on a first/unknown run. */
function previousRunDate() {
  const i = currentRunIndex();
  return i > 0 ? runsGlobal[i - 1].run_date : null;
}

/**
 * The diff detail filename for the CURRENT run, validated, or null.
 *
 * The run's own stats JSON is authoritative when present: its
 * change_from_previous_run.diff_file is null exactly when no detail was
 * published (no changes, or grids didn't align). Only when the whole change
 * block is absent — a first run, or a run whose diff was never recorded — is
 * the name constructed from the run history, in which case the fetch itself
 * discovers whether the pair predates diff publishing. A rebuilt JSON
 * (json_summarizer.regenerate_run_json) replays its block from the run_diffs
 * row precisely so it does NOT land in that fallback.
 *
 * NEVER read from the URL; both sources still pass isValidDiffFilename before
 * any fetch (see the security note on that validator).
 *
 * @returns {?string}
 */
function currentDiffFilename() {
  if (changeGlobal) {
    return isValidDiffFilename(changeGlobal.diff_file) ? changeGlobal.diff_file : null;
  }
  const i = currentRunIndex();
  if (i < 1 || !cityIdGlobal) return null;
  const name = diffFilenameFor(
    cityIdGlobal, providerGlobal, runsGlobal[i - 1].run_date, runsGlobal[i].run_date);
  return isValidDiffFilename(name) ? name : null;
}

/** Status line under the diff button: error text or colored counts. */
function diffStatusHtml() {
  if (diffOverlay.error) return "Change detail not published for this run.";
  if (!diffOverlay.counts) return "";
  const c = diffOverlay.counts;
  const d = diffOverlay.drawn ?? c;
  const total = c.added + c.removed + c.redated;
  const totalDrawn = d.added + d.removed + d.redated;
  const capNote = totalDrawn < total
    ? `<br>Drawing ${totalDrawn.toLocaleString()} of ${total.toLocaleString()} changes`
    : "";
  return `<span class="change-added">●&nbsp;${c.added.toLocaleString()} added</span> ·
          <span class="change-removed">●&nbsp;${c.removed.toLocaleString()} removed</span> ·
          <span class="change-redated">●&nbsp;${c.redated.toLocaleString()} re-dated</span>${capNote}`;
}

/**
 * Show/hide the "changes since previous run" overlay. The diff detail CSV is
 * fetched once (on first show) and the built layer cached; later toggles just
 * add/remove it. A missing file — older pairs predate diff publishing — turns
 * into a status message, never a page error.
 */
async function toggleDiffOverlay() {
  if (diffOverlay.loading) return;

  if (diffOverlay.layer) {
    diffOverlay.shown = !diffOverlay.shown;
    if (diffOverlay.shown) diffOverlay.layer.addTo(map);
    else map.removeLayer(diffOverlay.layer);
    updateLegend();
    return;
  }

  const diffFile = currentDiffFilename();
  if (!diffFile) return;
  diffOverlay.loading = true;
  updateLegend();
  try {
    const { layer, renderer, counts, drawn } = await renderDiffOverlay(
      map, diffFile, providerGlobal, { tolerance: DOT_TAP_PX, bindPopup: bindRoomyPopup });
    Object.assign(diffOverlay, { layer, renderer, counts, drawn, shown: true });
  } catch (e) {
    console.info("Change detail unavailable for this run:", e.message);
    diffOverlay.error = true;
  }
  diffOverlay.loading = false;
  updateLegend();
}

/** Text and lines of the charts, which all stand on the map's tone. */
const CHART_TEXT = "#c3c7cc";
const CHART_LINE = "#8a9199";

// ── Run-history mini-chart ─────────────────────────────────────

/**
 * (Re)build the pano-count-per-snapshot line chart under the snapshot
 * selector. Destroys the previous instance first — updateLegend repaints the
 * legend via innerHTML, which orphans the old canvas. Cheap: one point per
 * run, and cities have at most a few dozen runs. Clicking a point navigates
 * to that snapshot; coverage/median-age ride along in the tooltip (one axis —
 * two scales on one plot is a chart-crime).
 */
function rebuildRunHistoryChart() {
  runHistoryChart?.destroy();
  runHistoryChart = null;
  const canvas = document.getElementById("run-history-chart");
  if (!canvas) return;
  const idx = currentRunIndex();
  runHistoryChart = new Chart(canvas, {
    type: "line",
    data: {
      labels: runsGlobal.map((r) => r.run_date),
      datasets: [{
        data: runsGlobal.map((r) => r.unique_panos ?? null),
        borderColor: CHART_LINE,
        borderWidth: 2,
        pointRadius: runsGlobal.map((_, i) => (i === idx ? 5 : 3)),
        pointBorderWidth: 0,
        pointBackgroundColor: runsGlobal.map((_, i) => (i === idx ? "#ffffff" : CHART_LINE)),
        spanGaps: true, // old runs can carry null counts — bridge, don't break
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      onClick: (evt, elements) => {
        if (elements.length) switchRun(runsGlobal[elements[0].index]?.data_file);
      },
      onHover: (evt, elements) => {
        evt.native.target.style.cursor = elements.length ? "pointer" : "default";
      },
      scales: {
        x: { ticks: { color: CHART_TEXT, maxRotation: 0, autoSkip: true }, grid: { display: false } },
        y: {
          beginAtZero: true,
          ticks: { color: CHART_TEXT, maxTicksLimit: 4 },
          grid: { color: withAlpha("rgb(255, 255, 255)", 0.1) },
        },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            label: (ctx) => {
              const r = runsGlobal[ctx.dataIndex];
              const lines = [`${(r.unique_panos ?? 0).toLocaleString()} panos`];
              if (r.coverage_rate_percent != null) {
                lines.push(`Coverage: ${r.coverage_rate_percent.toFixed(1)}%`);
              }
              if (r.median_pano_age_years != null) {
                lines.push(`Median age: ${r.median_pano_age_years.toFixed(1)} yrs`);
              }
              lines.push("Click to open this snapshot");
              return lines;
            },
          },
        },
      },
    },
  });
}

/**
 * Show the dots of a single year. Re-clicking the active year restores all
 * years.
 *
 * @param {number} year
 */
function toggleYear(year) {
  const wasActive = activeYears.has(year);
  activeYears.clear();
  if (wasActive) applyDesired();
  else {
    activeYears.add(year);
    applyToDots();
  }
  updateLegend();
  document.getElementById("year-status").textContent =
    wasActive ? "All years" : yearText(yearStrip().find((s) => s.year === year));
}

/**
 * Filter to the next or the previous year that has panoramas.
 *
 * @param {number} step - 1 for later, -1 for earlier.
 */
function stepToYear(step) {
  const year = stepYear(yearStrip(), activeYearOrNull(), step);
  if (year != null) toggleYear(year);
}

/**
 * Switch the GSV imagery display mode between official-Google-only (default)
 * and all GSV (Google + contributor/UGC panos).
 *
 * A pure display switch: every contributor pano is already streamed into
 * memory, so this only shows/hides them and recomputes the derived views
 * (overview stats, dated-pano count, year filter, temporal plot) from the
 * matching JSON block and the streamed counts — no network request. Any
 * active year/date filter is cleared, since its set of panos is mode-specific.
 * No-op for a provider that publishes no copyright field, and for archival GSV
 * runs that recorded none (no toggle is shown in either case).
 *
 * @param {boolean} showAll - true = All GSV, false = Google only.
 */
function setGsvMode(showAll) {
  if (!providerHasCopyrightFilter() || !copyrightAvailableGlobal) return;
  if (showAll === showAllGsv) return;
  showAllGsv = showAll;

  // Swap the stats block that drives the legend overview (age stats,
  // oldest/newest). Both blocks are present in the run JSON for GSV.
  panoStatsGlobal = showAllGsv
    ? statsGlobal.all_panos
    : (statsGlobal.google_panos ?? statsGlobal.all_panos);
  oldestDateGlobal = panoDateOrNull(panoStatsGlobal.age_stats.oldest_pano_date);
  newestDateGlobal = panoDateOrNull(panoStatsGlobal.age_stats.newest_pano_date);

  // Clear the year/date filters, reset the "Render all" override (a new mode is
  // a fresh honesty budget), and reconcile the map. applyDesired restyles the
  // drawn set (undoing any date dimming); refreshTemporalPlot rebuilds the plot
  // with fresh colors.
  activeYears.clear();
  selectedDate = null;
  renderAllOverride = false;
  totalInMode = yearTally.total(!showAllGsv);
  totalPanosGlobal = totalInMode;
  applyToDots();
  refreshTemporalPlot();
  updateLegend();
}

// ── URL parameters ─────────────────────────────────────────────
const urlParams = new URLSearchParams(window.location.search);
// ?file= is untrusted input concatenated onto the data base URL, so it is
// validated against the filename contract (isValidRunFilename): anything
// else — path traversal, non-run artifacts, a provider token this build does
// not know (issue #338) — is treated as absent, and says so below rather than
// falling through to the generic "no city specified".
const rawCsvFileParam = urlParams.get("file");
const csvFile = isValidRunFilename(rawCsvFileParam) ? rawCsvFileParam : null;
if (rawCsvFileParam && !csvFile) {
  console.warn("Ignoring invalid ?file= parameter:", rawCsvFileParam);
}
// ?network= selects WHICH road walk to draw, since a city can have one per OSM
// network type and their coverage numbers divide by different street-km
// denominators. Untrusted like ?file=, so an unknown value falls back to the
// default series ('drive') rather than silently rendering nothing. streets.html
// sets it so each listed walk links to itself.
const rawNetworkParam = urlParams.get("network");
const streetNetworkType = isKnownStreetNetworkType(rawNetworkParam)
  ? rawNetworkParam
  : DEFAULT_STREET_NETWORK_TYPE;
if (rawNetworkParam && rawNetworkParam !== streetNetworkType) {
  console.warn("Ignoring unknown ?network= parameter:", rawNetworkParam);
}
const cityQuery = urlParams.get("city");

// ?panoramas=1 opens with the Panoramas layer on over the streets; switchRun sends it.
const panoramasAsked = urlParams.get("panoramas") === "1";
const decodedCityQuery = cityQuery
  ? decodeURIComponent(cityQuery).replace(/^"(.*)"$/, "$1")
  : null;

// ── Fuzzy-matching helpers ─────────────────────────────────────

/**
 * Compute the Levenshtein edit distance between two strings.
 *
 * @param {string} a
 * @param {string} b
 * @returns {number}
 */
function levenshteinDistance(a, b) {
  if (a.length === 0) return b.length;
  if (b.length === 0) return a.length;

  const matrix = [];
  for (let i = 0; i <= b.length; i++) matrix[i] = [i];
  for (let j = 0; j <= a.length; j++) matrix[0][j] = j;

  for (let i = 1; i <= b.length; i++) {
    for (let j = 1; j <= a.length; j++) {
      matrix[i][j] = b[i - 1] === a[j - 1]
        ? matrix[i - 1][j - 1]
        : Math.min(matrix[i - 1][j - 1], matrix[i][j - 1], matrix[i - 1][j]) + 1;
    }
  }
  return matrix[b.length][a.length];
}

/**
 * Parse a user-supplied location query string into structured components.
 *
 * @param {string} query - e.g. "Seattle, WA" or "Paris, France".
 * @param {Object} citiesData - Full cities.json payload (used to
 *   disambiguate whether the second token is a state or country).
 * @returns {{city: string, state: ?string, country: ?string}|null}
 */
function parseLocationQuery(query, citiesData) {
  if (!query || typeof query !== "string") return null;

  const parts = query.trim().split(",").map((p) => p.trim());

  if (parts.length === 3) {
    return { city: parts[0], state: parts[1], country: parts[2] };
  }

  if (parts.length === 2) {
    const cityPart = parts[0];
    const id = parts[1].toLowerCase();

    const stateIds = new Set();
    const countryIds = new Set();
    citiesData.cities.forEach((c) => {
      if (c.state?.code) stateIds.add(c.state.code.toLowerCase());
      if (c.state?.name) stateIds.add(c.state.name.toLowerCase());
      if (c.country?.code) countryIds.add(c.country.code.toLowerCase());
      if (c.country?.name) countryIds.add(c.country.name.toLowerCase());
    });

    const isState = stateIds.has(id);
    const isCountry = countryIds.has(id);

    if (isCountry && !isState) return { city: cityPart, state: null, country: id };
    return { city: cityPart, state: id, country: null };
  }

  if (parts.length === 1) {
    return { city: parts[0], state: null, country: null };
  }

  return null;
}

/**
 * Find the best fuzzy-matching city record for a parsed location query,
 * using weighted Levenshtein distances.
 *
 * @param {Object} parsedQuery - From {@link parseLocationQuery}.
 * @param {Object} citiesData - Full cities.json payload.
 * @param {number} [maxDistance=3] - Maximum acceptable weighted distance.
 * @returns {{match: Object, distance: number}|{match: null, error: string, suggestions: Object[]}}
 */
function findBestMatchingCity(parsedQuery, citiesData, maxDistance = 3) {
  if (!parsedQuery?.city) {
    return {
      match: null,
      error: "Invalid query format. Please use 'City, State', 'City, Country', or 'City, State, Country' format.",
    };
  }

  let bestMatch = null;
  let bestDistance = Infinity;
  const scored = [];

  citiesData.cities.forEach((cityData) => {
    const cityDist = levenshteinDistance(
      parsedQuery.city.toLowerCase(),
      (cityData.city || "").toLowerCase()
    );
    let total = cityDist * 2;

    if (parsedQuery.state) {
      const codeDist = levenshteinDistance(parsedQuery.state.toLowerCase(), (cityData.state?.code || "").toLowerCase());
      const nameDist = levenshteinDistance(parsedQuery.state.toLowerCase(), (cityData.state?.name || "").toLowerCase());
      total += Math.min(codeDist, nameDist);
    }

    if (parsedQuery.country) {
      const codeDist = levenshteinDistance(parsedQuery.country.toLowerCase(), (cityData.country?.code || "").toLowerCase());
      const nameDist = levenshteinDistance(parsedQuery.country.toLowerCase(), (cityData.country?.name || "").toLowerCase());
      total += Math.min(codeDist, nameDist);
    }

    scored.push({ city: cityData, totalDistance: total });

    if (total < bestDistance) {
      bestDistance = total;
      bestMatch = cityData;
    }
  });

  if (bestDistance > maxDistance) {
    scored.sort((a, b) => a.totalDistance - b.totalDistance);
    const suggestions = scored.slice(0, 3).map((s) => ({
      city: s.city.city,
      state: s.city.state?.code,
      country: s.city.country?.code,
    }));
    return {
      match: null,
      error: suggestions.length
        ? "No close matches found. Did you mean:\n" + suggestions.map((s) => [s.city, s.state, s.country].filter(Boolean).join(", ")).join("\n")
        : "No close matches found.",
      suggestions,
    };
  }

  return { match: bestMatch, distance: bestDistance };
}

/**
 * Exact (distance 0) match for `queryText` in any provider's view but `skip`.
 *
 * The escape hatch for a city that one provider's view does not contain.
 * `adaptCitiesPayload` filters to the provider asked for, so a Mapillary-only
 * city is correctly absent from the gsv view -- and `findBestMatchingCity`
 * will then happily return a NEIGHBOUR within its distance budget rather than
 * a miss. Asking the other views for an exact match first is what keeps a
 * fuzzy neighbour from standing in for a city we actually hold.
 *
 * Only distance 0 counts here. A second fuzzy search across more views would
 * multiply the same failure rather than bound it.
 *
 * @param {Object} rawCities - the unadapted cities.json.gz payload.
 * @param {string} queryText - the raw ?city= text.
 * @param {string} skip - the provider view already searched.
 * @returns {{provider: string, match: Object}|null}
 */
function findExactMatchInAnyProvider(rawCities, queryText, skip) {
  if (!rawCities) return null;
  for (const provider of Object.keys(PROVIDERS)) {
    if (provider === skip) continue;
    const view = adaptCitiesPayload(rawCities, provider);
    if (!view.cities.length) continue;
    const parsed = parseLocationQuery(queryText, view);
    const result = findBestMatchingCity(parsed, view);
    if (result.match && result.distance === 0) return { provider, match: result.match };
  }
  return null;
}

// ── Temporal plot ──────────────────────────────────────────────

/**
 * The in-mode panos per capture date, for the temporal scatter plot, from the
 * counts kept while the run streamed, so the plot and the map always describe
 * the same pano set. Keyed by the CSV's original date string to avoid the
 * UTC/local shift that would move January/year-precision dates into the
 * previous year.
 *
 * @returns {Array<{date: Date, count: number}>} Sorted oldest-first.
 */
function buildTemporalData() {
  return dateTally.entries(!showAllGsv)
    .map(([d, c]) => ({ date: panoDateOrNull(d), count: c }))
    .sort((a, b) => a.date - b.date);
}

/**
 * Build the Chart.js dataset for a temporalData array (points colored by
 * capture-year age on the active provider's scale).
 *
 * @param {Array<{date: Date, count: number}>} temporalData
 * @returns {Object} A Chart.js scatter dataset.
 */
function buildTemporalDataset(temporalData) {
  const currentYear = new Date().getFullYear();
  return {
    label: "Panoramas",
    data: temporalData.map((d) => ({ x: d.date, y: d.count, opacity: 1 })),
    backgroundColor: temporalData.map((d) => getColor(currentYear - d.date.getFullYear(), providerGlobal)),
    pointBackgroundColor: temporalData.map((d) => getColor(currentYear - d.date.getFullYear(), providerGlobal)),
    pointRadius: 4,
    pointHoverRadius: 6,
    pointBorderWidth: 0,
    pointStyle: "circle",
  };
}

/**
 * Rebuild the temporal plot from the current in-mode counts, updating the
 * existing chart in place. Used after a GSV mode switch — recreating the
 * chart would duplicate the canvas click/keyboard listeners and the live
 * region, so we only swap the dataset and reset the keyboard cursor.
 */
function refreshTemporalPlot() {
  if (!temporalChartGlobal) return;
  temporalDataGlobal = buildTemporalData();
  temporalChartGlobal.data.datasets[0] = buildTemporalDataset(temporalDataGlobal);
  temporalKeyboardIdx = -1;
  temporalChartGlobal.update();
}

/**
 * Render a temporal scatter plot with vertical-line stems and
 * click-to-select date filtering. Called once per page load; later mode
 * switches go through refreshTemporalPlot(). The chart handle and its plotted
 * data live at module scope (temporalChartGlobal/temporalDataGlobal) so the
 * interaction handlers and refreshTemporalPlot() share them.
 *
 * @param {HTMLCanvasElement} canvas
 */
function createTemporalPlot(canvas) {
  const verticalLinePlugin = {
    id: "verticalLines",
    beforeDraw: (chart) => {
      const ctx = chart.ctx;
      const xAxis = chart.scales.x;
      const yAxis = chart.scales.y;

      chart.data.datasets[0].data.forEach((point, i) => {
        const x = xAxis.getPixelForValue(point.x);
        ctx.save();
        ctx.beginPath();
        ctx.strokeStyle = chart.data.datasets[0].backgroundColor[i];
        ctx.globalAlpha = point.opacity === undefined ? 1 : point.opacity;
        ctx.lineWidth = 3;
        ctx.moveTo(x, yAxis.getPixelForValue(point.y));
        ctx.lineTo(x, yAxis.getPixelForValue(0));
        ctx.stroke();
        ctx.restore();
      });
    },
  };

  temporalDataGlobal = buildTemporalData();

  const chart = new Chart(canvas, {
    type: "scatter",
    data: { datasets: [buildTemporalDataset(temporalDataGlobal)] },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: {
          type: "time",
          time: { unit: "year", displayFormats: { year: "YYYY" } },
          grid: { display: false },
          border: { color: CHART_LINE },
          ticks: { color: CHART_TEXT, maxRotation: 0, autoSkipPadding: 12 },
        },
        y: {
          grid: { display: false },
          ticks: { color: CHART_TEXT, maxTicksLimit: 6 },
          border: { color: CHART_LINE },
          beginAtZero: true,
        },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          enabled: true,
          mode: "nearest",
          intersect: true,
          callbacks: {
            label: (ctx) =>
              `Date: ${moment(ctx.raw.x).format("MM/DD/YYYY")}, Count: ${ctx.raw.y}`,
          },
        },
      },
    },
    plugins: [verticalLinePlugin],
  });
  temporalChartGlobal = chart;
  startDateChart = setupCollapsiblePanel({
    containerId: "temporal-plot-container",
    toggleId: "temporal-plot-toggle",
    storageKey: "streetscape-temporal-collapsed",
    what: "capture-date chart",
    onExpand: () => chart.resize(),
  });
  startCharts();

  /** Apply (or toggle off) the date filter for one capture date. */
  function selectFilterDate(date) {
    if (selectedDate && date && selectedDate.getTime() === date.getTime()) {
      date = null; // re-selecting the active date clears the filter
    }
    selectedDate = date;
    // applyDesired unions in every in-mode pano of the date (so the map can't
    // under-show it under the render cap) and restyles the drawn set — matching
    // dots emphasized, the rest dimmed, or all reset when the filter clears.
    if (date) {
      applyToDots();
      updateChartColorsForDate(chart, date);
    } else {
      applyDesired();
      resetChartColors(chart);
    }
  }

  // Date-selection click handler
  canvas.addEventListener("click", (evt) => {
    const points = chart.getElementsAtEventForMode(evt, "nearest", { intersect: true }, true);
    if (points.length) {
      const data = chart.data.datasets[points[0].datasetIndex].data[points[0].index];
      selectFilterDate(new Date(data.x));
    } else {
      selectFilterDate(null);
    }
  });

  // Keyboard path to the same filter — canvas points can't be tabbed to.
  // Left/Right step through capture dates, Home/End jump, Escape clears.
  // Selections are announced through a visually-hidden live region.
  canvas.setAttribute("tabindex", "0");
  canvas.setAttribute("role", "application");
  canvas.setAttribute("aria-label",
    "Panoramas by capture date. Use Left and Right arrow keys to filter the map by date, Escape to clear the filter.");

  const liveRegion = document.createElement("div");
  liveRegion.className = "visually-hidden";
  liveRegion.setAttribute("aria-live", "polite");
  canvas.parentElement.appendChild(liveRegion);

  // temporalKeyboardIdx / temporalDataGlobal are module-level so a GSV mode
  // switch (which reassigns them via refreshTemporalPlot) is reflected here
  // without re-registering this listener.
  canvas.addEventListener("keydown", (e) => {
    if (temporalDataGlobal.length === 0) return;

    if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      e.preventDefault();
      const delta = e.key === "ArrowRight" ? 1 : -1;
      temporalKeyboardIdx = temporalKeyboardIdx === -1
        ? (delta === 1 ? 0 : temporalDataGlobal.length - 1)
        : Math.min(Math.max(temporalKeyboardIdx + delta, 0), temporalDataGlobal.length - 1);
    } else if (e.key === "Home") {
      e.preventDefault();
      temporalKeyboardIdx = 0;
    } else if (e.key === "End") {
      e.preventDefault();
      temporalKeyboardIdx = temporalDataGlobal.length - 1;
    } else if (e.key === "Escape") {
      if (!selectedDate) return; // then it is the panel's
      e.preventDefault();
      temporalKeyboardIdx = -1;
      selectFilterDate(null);
      liveRegion.textContent = "Date filter cleared";
      return;
    } else {
      return;
    }

    const d = temporalDataGlobal[temporalKeyboardIdx];
    selectedDate = null; // force re-apply even if the same date is revisited
    selectFilterDate(d.date);
    liveRegion.textContent =
      `${d.date.toLocaleDateString()}: ${d.count.toLocaleString()} panoramas highlighted`;
  });
}

/**
 * Wire a docked chart's minimize/expand button. The choice persists across runs
 * and reloads in localStorage under `storageKey`, and only a click stores it.
 * In the panel the chart is always open and the button is not shown (city.css).
 *
 * @param {Object} opts
 * @param {string} opts.containerId - The .map-panel element's id.
 * @param {string} opts.toggleId - The header button's id.
 * @param {string} opts.storageKey - localStorage key ("1" = collapsed).
 * @param {string} opts.what - Noun phrase for the button's label ("Minimize <what>").
 * @param {function(): void} [opts.onExpand] - Called whenever the body is shown:
 *   Chart.js cannot measure a display:none parent.
 * @returns {function(function(): boolean): void} Puts the chart in the state last
 *   chosen, or open; then, if the function it is given says that it does not fit,
 *   collapsed, with a note in its title until the next click.
 */
function setupCollapsiblePanel({ containerId, toggleId, storageKey, what, onExpand }) {
  const container = document.getElementById(containerId);
  const toggle = document.getElementById(toggleId);
  const title = container.querySelector(".map-panel-title");
  const baseTitle = title.textContent;

  const show = (open, note = "") => {
    container.classList.toggle("collapsed", !open);
    toggle.setAttribute("aria-expanded", String(open));
    toggle.setAttribute("aria-label", `${open ? "Minimize" : "Expand"} ${what}`);
    title.textContent = baseTitle + note;
    if (open) onExpand?.();
  };
  let chosen = null; // for a browser that refuses storage
  try { chosen = localStorage.getItem(storageKey); } catch { /* storage may be blocked */ }

  toggle.addEventListener("click", () => {
    const open = container.classList.contains("collapsed");
    chosen = open ? "0" : "1";
    try { localStorage.setItem(storageKey, chosen); } catch { /* storage may be blocked */ }
    show(open);
  });
  return (fits) => {
    show(chosen !== "1");
    if (chosen !== "1" && !fits()) show(false, " · collapsed to fit");
  };
}

// ── Marker / chart style helpers ───────────────────────────────
// Map-marker styling for the date filter now lives in restyleMarkers() (which
// iterates only the drawn set) via the pure markerDateStyle() helper;
// the chart-color helpers below are unchanged.

/**
 * Reset chart point colors and opacities to defaults.
 *
 * @param {Chart} chart - The Chart.js instance.
 */
function resetChartColors(chart) {
  const ds = chart.data.datasets[0];
  ds.data.forEach((pt) => { pt.opacity = 1; });
  ds.backgroundColor = ds.data.map((pt) => {
    const age = new Date().getFullYear() - new Date(pt.x).getFullYear();
    return getColor(age, providerGlobal);
  });
  ds.pointBackgroundColor = ds.backgroundColor;
  chart.update();
}

/**
 * Dim chart points that don't match the selected date.
 *
 * @param {Chart} chart - The Chart.js instance.
 * @param {Date} date - The selected date.
 */
function updateChartColorsForDate(chart, date) {
  const ds = chart.data.datasets[0];
  const dateStr = date.toDateString();

  ds.backgroundColor = ds.data.map((pt) => {
    const ptDate = new Date(pt.x);
    const age = new Date().getFullYear() - ptDate.getFullYear();
    const opacity = ptDate.toDateString() === dateStr ? 1 : 0.3;
    pt.opacity = opacity;
    return withAlpha(getColor(age, providerGlobal), opacity);
  });

  ds.pointBackgroundColor = ds.backgroundColor;
  chart.update();
}

// ── Main data loading ──────────────────────────────────────────

/** How old a panorama is, in words: "5 months", "7.8 years". */
function ageText(captureDate) {
  const years = (Date.now() - captureDate) / (1000 * 60 * 60 * 24 * 365.25);
  const months = Math.round(years * 12);
  return years < 1 ? `${months} month${months === 1 ? "" : "s"}` : `${years.toFixed(1)} years`;
}

/** What a pano's dot says on hover: when it was captured and how long ago. */
function panoTipText(marker) {
  const date = panoDateOrNull(panoDetails.rowFor(marker.options.panoIdx).capture_date);
  return `${date.toLocaleDateString()} · ${ageText(date)} old`;
}

/**
 * A pano marker's popup, built when it opens (Leaflet calls this with the
 * marker).
 *
 * @param {L.CircleMarker} marker
 * @returns {string} HTML string.
 */
function panoPopupHtml(marker) {
  const details = panoDetails.rowFor(marker.options.panoIdx);
  const { lat, lng } = marker.getLatLng();
  const captureDate = panoDateOrNull(details.capture_date);
  const row = { ...details, pano_lat: lat, pano_lon: lng };
  return buildPopupHtml(captureDate, ageText(captureDate), details.pano_id, details.credit, row);
}

/**
 * Build a popup HTML string for a panorama marker, deep-linking to the
 * active provider's pano viewer.
 *
 * @param {Date} captureDate
 * @param {string} ageFormatted - Human-readable age string.
 * @param {string} panoId
 * @param {string} photographer - e.g. "Google" or a Mapillary contributor.
 * @param {Object} row - The CSV fields the provider's links read.
 * @returns {string} HTML string.
 */
function buildPopupHtml(captureDate, ageFormatted, panoId, photographer, row) {
  const provider = PROVIDERS[providerGlobal];
  // photographer is third-party content (Mapillary contributor names,
  // archival GSV credits) and pano_id comes straight from the CSV — both
  // must be escaped before entering popup HTML.
  //
  // The row's fields go to the link builder because KartaView addresses its
  // viewer by (sequence_id, sequence_index) rather than by image id, and its
  // map fallback by (pano_lat, pano_lon); a null back from either means that
  // link is not addressable and it is omitted rather than pointed at nothing.
  return `
    <div class="pano-popup">
      <strong>Capture Date:</strong> ${captureDate.toLocaleDateString()}<br>
      <strong>Age:</strong> ${ageFormatted}<br>
      <strong>Photographer:</strong> ${escapeHtml(photographer)}<br>
      <strong>Pano ID:</strong> ${escapeHtml(panoId)}<br>
      ${viewerLinksHtml(provider, panoId, row)}
    </div>
  `;
}

/**
 * Build a popup HTML string for a flat-only marker (issue #116).
 *
 * A FLAT_ONLY row is a presence marker: the grid point has flat/perspective
 * imagery but no 360° pano. It carries the nearest flat image's id and
 * copyright, but its capture_date is deliberately null — flat timestamps are
 * kept out of every dated-stat path — so this popup shows no date or age.
 * The image itself is still viewable, and `viewerUrl` takes any image key,
 * pano or flat, so the deep-link works unchanged.
 *
 * Drops the id and photographer lines when the row carries no image id (every
 * FLAT_ONLY row written to date has one, but a link to nowhere is worse than
 * none) — and still asks for the links, because a provider's fallback may key
 * on geometry rather than on the image id. KartaView's does, so an id-less row
 * with coordinates gets the map link rather than nothing; letting the missing
 * id short-circuit that would be the one row shape where "the fallback covers
 * strictly more rows than the link it backs up" quietly stopped being true.
 *
 * @param {string} panoId - flat image id, possibly empty.
 * @param {string} photographer - contributor credit, possibly empty.
 * @param {Object} [row] - the CSV row, for providers whose viewer is not
 *   addressed by image id (KartaView keys on sequence_id/sequence_index).
 * @returns {string} HTML string.
 */
function buildFlatOnlyPopupHtml(panoId, photographer, row) {
  const provider = PROVIDERS[providerGlobal];
  const note = "Flat imagery only — no 360° panorama here";
  const links = viewerLinksHtml(provider, panoId, row);
  if (!panoId) {
    return `<div class="pano-popup">${note}${links ? `<br><br>${links}` : ""}</div>`;
  }
  // photographer and panoId are third-party content straight from the CSV —
  // both must be escaped before entering popup HTML (cf. buildPopupHtml).
  return `
    <div class="pano-popup">
      ${note}<br><br>
      ${photographer ? `<strong>Photographer:</strong> ${escapeHtml(photographer)}<br>` : ""}
      <strong>Image ID:</strong> ${escapeHtml(panoId)}<br>
      ${links}
    </div>
  `;
}

/**
 * Load, decompress, and parse the CSV data file for the target city.
 *
 * Uses a native browser streaming pipeline to avoid V8's string-length
 * limit on large files:
 *
 *   fetch → TransformStream (progress) → DecompressionStream → TextDecoderStream
 *                                                                      ↓
 *                                              manual reader.read() loop
 *                                                                      ↓
 *                                          PapaParse (fed string chunks)
 *
 * PapaParse does not support WHATWG ReadableStream as a direct input in
 * browser environments (only Node.js streams). We therefore drive the
 * read loop ourselves and hand PapaParse plain strings, which correctly
 * handles quoted fields (e.g. copyright_info values containing commas).
 *
 * Progress is tracked against the *compressed* byte count reported in
 * the city metadata JSON, giving an accurate download percentage.
 */
/**
 * Show a load error in the progress panel. Replaces the old alert(),
 * which blocked the page and left no trace once dismissed; the panel
 * stays visible next to the header's links.
 *
 * @param {string} message
 */
function showLoadError(message) {
  document.getElementById("progress-bar").style.display = "none";
  document.getElementById("progress-container").style.display = "block";
  document.getElementById("progress-text").textContent = message;
}

async function loadData() {
  // A ?file= that was PRESENT and rejected is refused outright — even when
  // ?city= is also present and would resolve something.
  //
  // Falling back to the city query looks helpful and is the same silent
  // substitution issue #338 exists to end: `?file=<a panoramax run>&city=Ames`
  // would quietly drop the run the URL named and render Ames's GSV series
  // instead, complete and error-free, under Google's attribution. The reader
  // asked for one provider's imagery and got another's, with nothing on the
  // page saying so — only a console.warn.
  //
  // Nothing generates that URL shape: every builder in www/ (index.js,
  // grid.js, streets.js, driving.js, and city.js's own snapshot selector)
  // emits `?file=` alone. So this only reaches a hand-edited or stale URL,
  // where naming what was wrong with it is the whole value.
  if (rawCsvFileParam && !csvFile) {
    showLoadError(`Can't render ${quoteForMessage(rawCsvFileParam)} — that isn't a `
      + "published run file for an imagery provider this page knows. Open the "
      + "city from the overview map instead.");
    return;
  }
  if (!csvFile && !decodedCityQuery) {
    showLoadError("No city specified — open this page from the overview map, "
      + "or add ?file= or ?city= to the URL.");
    return;
  }

  // The streaming pipeline needs the native DecompressionStream
  // (Safari < 16.4 lacks it). Fail with a clear message instead of a
  // ReferenceError mid-download.
  if (typeof DecompressionStream === "undefined") {
    showLoadError("This browser can't stream the map data (it lacks "
      + "DecompressionStream). Please use a current Chrome, Firefox, Edge, "
      + "or Safari 16.4+.");
    return;
  }

  const progressContainer = document.getElementById("progress-container");
  const progressFill = document.getElementById("progress-fill");
  const progressText = document.getElementById("progress-text");

  try {
    progressContainer.style.display = "block";

    let targetFile = csvFile;

    // Fetch the aggregate: needed to resolve ?city= queries, and to find
    // this city's run history for the snapshot selector.
    let rawCities = null;
    let citiesData = null;
    // Declared out here because the ?city= resolution below needs to know which
    // view it searched in order to widen the search when that view misses.
    const requestedProvider = urlParams.get("provider");
    const queryProvider = isKnownProvider(requestedProvider) ? requestedProvider : "gsv";
    try {
      progressText.textContent = "Loading city index…";
      rawCities = await fetchGzippedJson(STREETSCAPE_DATA_BASE_URL + "cities.json.gz");
      // ?city= queries resolve against the requested provider's view
      // (?provider=mapillary), defaulting to GSV
      citiesData = adaptCitiesPayload(rawCities, queryProvider);
    } catch (e) {
      // The ?file= path can still work without the aggregate
      console.warn("Could not load cities.json.gz:", e);
    }

    // Resolve city query → filename via the aggregate
    if (!csvFile && decodedCityQuery) {
      if (!citiesData) throw new Error("City index unavailable; cannot resolve ?city= query");
      progressText.textContent = `Finding city data for: ${decodedCityQuery}`;
      const parsedQuery = parseLocationQuery(decodedCityQuery, citiesData);
      let result = findBestMatchingCity(parsedQuery, citiesData);
      // A fuzzy match inside ONE provider's view silently renders a DIFFERENT
      // city whenever the city asked for is collected only by another provider.
      // findBestMatchingCity has no exact-match requirement -- it accepts any
      // weighted Levenshtein distance <= 3 -- so `?city=Charleston, SC` against
      // the gsv view, which a Mapillary-only Charleston SC is correctly absent
      // from, resolves to Charleston, WV at distance 2 and renders a complete,
      // error-free page for the wrong city under the URL the reader typed.
      // Measured over the committed 1,144-city aggregate: 106 cities (9.3%)
      // resolve to a different city this way.
      //
      // So an INEXACT match is not trusted until every other provider's view
      // has been asked for an exact one. That view's record carries its own
      // data_file, and providerGlobal is derived from the filename below, so
      // adopting it switches the page to the provider that actually has the
      // city rather than reporting a miss.
      if (!result.match || result.distance > 0) {
        const elsewhere = findExactMatchInAnyProvider(rawCities, decodedCityQuery, queryProvider);
        if (elsewhere) result = { match: elsewhere.match, distance: 0 };
      }
      if (!result.match) {
        showLoadError(result.error);
        return;
      }
      targetFile = result.match.data_file.filename;
    }

    currentFileGlobal = targetFile;
    // Defence in depth against a malformed aggregate, NOT a route a healthy
    // site takes (issue #338).
    //
    // targetFile has exactly two sources and both are already constrained: the
    // ?file= above passed isValidRunFilename, which IS this lookup succeeding;
    // and the aggregate name is read out of `providers[<key>].latest`, where
    // the key came from Object.keys(PROVIDERS). So an unregistered provider's
    // run cannot arrive here by the obvious route — a frontend that lacks the
    // provider never asks for its view, and so never sees its data_file. What
    // CAN arrive is a record whose filename disagrees with the provider block
    // holding it, which is a published-payload bug rather than a URL.
    //
    // It is still a refusal and not a fallback, because there is no degraded
    // render available: every branch below reads the registry entry for
    // attribution, colour ramp, capture-date floor, viewer link and the
    // copyright toggle, so substituting gsv does not produce a partial page,
    // it produces a complete and plausible one about the wrong provider.
    const resolvedProvider = getProviderFromFilename(targetFile);
    if (resolvedProvider === null) {
      // Two different payload bugs, said apart: a filename that names no
      // provider we know, versus no filename at all. Blaming an absent
      // data_file on "a provider this page doesn't know" sends the reader
      // looking for a deploy problem that isn't there.
      showLoadError(typeof targetFile === "string" && targetFile !== ""
        ? `Can't render ${quoteForMessage(targetFile)} — the city index lists it, but `
          + "it names no imagery provider this page knows about. The site is "
          + "probably mid-deploy; try again later."
        : "The city index has no run file for this city, so there is nothing "
          + "to draw. Please report this.");
      return;
    }
    providerGlobal = resolvedProvider;
    map.attributionControl.addAttribution(PROVIDERS[providerGlobal].attribution);

    // Issue #109: the harvest summary's fetch is STARTED below and awaited
    // just before the first full legend paint, so it overlaps the run's
    // metadata and CSV instead of adding a serial round trip. It resolves to
    // null (never rejects) for a city with no harvest or a failed fetch.
    let captureHistoryPromise = Promise.resolve(null);
    // Canvas text does not repaint when a late font arrives, so the charts wait for
    // it, up to a second.
    const fontPromise = Promise.race([
      document.fonts.load("12px Mulish").catch(() => {}),
      new Promise((resolve) => setTimeout(resolve, 1000)),
    ]);

    // Locate this city's run history for the snapshot selector — only the
    // active provider's runs, so the <select> never mixes provider series
    if (rawCities) {
      const providerCities = adaptCitiesPayload(rawCities, providerGlobal).cities;
      const record = providerCities.find((c) =>
        c.data_file?.filename === targetFile ||
        (c.runs || []).some((r) => r.data_file === targetFile));
      if (record) {
        runsGlobal = record.runs || [];
        cityIdGlobal = record.city_id ?? null; // for the streetwalk manifest lookup
      }
      // Issue #109: the aggregate names this (city, provider)'s harvest
      // summary only when one exists, so an unharvested city -- and every
      // other provider's view of a harvested one -- fetches nothing (no 404,
      // no console noise). `record` is the record adapted for providerGlobal.
      if (record?.capture_history?.json_file) {
        captureHistoryPromise = fetchGzippedJson(
          STREETSCAPE_DATA_BASE_URL + record.capture_history.json_file
        ).catch((e) => {
          console.info("No capture-history summary for this city (skipping):", e.message);
          return null;
        });
      }
    }

    // The streets decide whether the dots are drawn at first, so they are asked for
    // now and awaited before the first plan. Never rejects.
    //
    // Prefer the road-walk (streetwalk) coverage artifact when the manifest
    // advertises one for this city+provider (fractional per-edge coverage,
    // issue #99/#155); otherwise fall back to the grid-attribution
    // "_streets.json.gz" (issue #24). The streetwalk file is NOT derivable from
    // the run filename, so it comes from the sidecar manifest keyed by city_id.
    // A city can have one walk per OSM network type, chosen by ?network= and
    // defaulting to 'drive' (motorized roads), the scheduled series and what
    // this page has always shown. A broad 'all_public' walk covers a much larger
    // network — different street-km denominator, not a better number for the
    // same thing — so it is selected deliberately, never fallen back to.
    const streetsPromise = (async () => {
      const streetwalk = cityIdGlobal
        ? lookupStreetwalk(
            await fetchStreetwalkManifest(), cityIdGlobal, providerGlobal, streetNetworkType)
        : null;
      return {
        streetwalk,
        artifact: await loadStreetArtifact(targetFile, streetwalk?.coverage_filename),
      };
    })().catch((e) => {
      console.warn("Street coverage unavailable:", e);
      return { streetwalk: null, artifact: null };
    });

    // Load city-specific JSON metadata
    progressText.textContent = "Loading city metadata…";
    const metadataUrl = STREETSCAPE_DATA_BASE_URL + targetFile.replace(".csv.gz", ".json.gz");
    const stats = await fetchGzippedJson(metadataUrl);
    changeGlobal = stats.change_from_previous_run || null;

    const totalBytes = stats.data_file.size_bytes;
    const fileSizeMB = (totalBytes / (1024 * 1024)).toFixed(1);
    const cityName = stats.city.name;
    const stateName = stats.city.state?.name ?? null;
    const cityLabel = stateName ? `${cityName}, ${stateName}` : cityName;

    collectionDateGlobal = stats.download?.end_time
      ? new Date(stats.download.end_time).toLocaleDateString()
      : "";

    // Populate global stats for legend overview (available before streaming
    // starts). For GSV the provider block is the Google-copyright subset;
    // other providers' all_panos rows are already all provider imagery.
    statsGlobal = stats;
    copyrightAvailableGlobal = stats.copyright_info_available !== false;
    panoStatsGlobal = stats.google_panos ?? stats.all_panos;
    oldestDateGlobal = panoDateOrNull(panoStatsGlobal.age_stats.oldest_pano_date);
    newestDateGlobal = panoDateOrNull(panoStatsGlobal.age_stats.newest_pano_date);

    showCityName(cityLabel);

    // Draw city bounds outline
    const bounds = stats.city.bounds;
    const regionCoords = [
      [bounds.min_lat, bounds.min_lon],
      [bounds.min_lat, bounds.max_lon],
      [bounds.max_lat, bounds.max_lon],
      [bounds.max_lat, bounds.min_lon],
    ];

    // Pure decoration: no tooltip, and explicitly non-interactive. Under
    // preferCanvas Leaflet hit-tests a polygon's whole interior regardless of
    // `fill: false` (Polygon._containsPoint is a point-in-polygon test), so an
    // interactive region outline would capture every mouseover inside the grid
    // and mask the pano markers' own hovers. The run-level stats it used to
    // show are all in the legend panel (updateLegend, section 1).
    L.polygon(regionCoords, {
      color: "cyan",
      weight: 2,
      opacity: 0.8,
      fill: false,
      interactive: false,
    }).addTo(map);

    // ── Streaming pipeline ─────────────────────────────────────
    //
    // Architecture:
    //   fetch response.body (Uint8Array chunks)
    //     → TransformStream  — counts compressed bytes for progress bar
    //     → DecompressionStream("gzip")  — native browser inflate
    //     → TextDecoderStream  — Uint8Array → UTF-8 string chunks
    //     → reader.read() loop  — feeds string chunks to PapaParse
    //
    // Why not Papa.parse(stream, ...)?
    //   PapaParse's ReadableStream support targets Node.js streams only.
    //   Passing a WHATWG ReadableStream throws a TypeError in _readChunk.

    const response = await fetch(STREETSCAPE_DATA_BASE_URL + targetFile);
    if (!response.ok) throw new Error(`HTTP ${response.status} fetching ${targetFile}`);

    let receivedBytes = 0;
    let lastShownPct = -1;
    const progressStream = new TransformStream({
      transform(chunk, controller) {
        receivedBytes += chunk.length;
        // Only touch the DOM when the whole percent changes — this fires
        // per network chunk (thousands of times on a big city)
        const pct = Math.min(Math.round((receivedBytes / totalBytes) * 100), 99);
        if (pct !== lastShownPct) {
          lastShownPct = pct;
          progressFill.style.width = `${pct}%`;
          progressFill.setAttribute("aria-valuenow", pct);
          progressText.textContent =
            `Downloading ${fileSizeMB} MB for ${cityLabel}… ${pct}%`;
        }
        controller.enqueue(chunk);
      },
    });

    const reader = response.body
      .pipeThrough(progressStream)
      .pipeThrough(new DecompressionStream("gzip"))
      .pipeThrough(new TextDecoderStream())
      .getReader();

    // Per-parse state
    const processedPanos = new Set();
    const inModeBounds = L.latLngBounds([]);
    panoDetails = createPanoDetails(POPUP_ROW_FIELDS[providerGlobal]);

    /**
     * Process a batch of parsed CSV rows: store and count each pano. The first
     * plan draws them, when the map has been fitted to them.
     *
     * GSV runs mix official-Google and contributor (UGC) imagery. Both are
     * kept and tagged with `isGoogle` so the "GSV imagery" toggle can reveal
     * or hide the contributor dots with no refetch; only Google panos
     * are drawn initially (Google-only is the default mode). Other providers'
     * rows are all provider imagery, and archival runs recorded no copyright,
     * so those are tagged isGoogle:true (always in-mode).
     *
     * @param {Object[]} rows - PapaParse output rows.
     */
    function processRows(rows) {
      for (const row of rows) {
        // Flat-only imagery (issue #116): a grid point with flat/perspective
        // Mapillary imagery but no 360° pano. Kept in a separate, off-by-
        // default layer rather than the pano/year machinery (it has no
        // capture date, so it can't be year-bucketed or age-colored).
        if (row.status === "FLAT_ONLY") {
          // == null, not falsy: 0.0 is a valid coordinate (equator/meridian)
          if (row.pano_lat == null || row.pano_lon == null) continue;
          const flatMarker = L.circleMarker([row.pano_lat, row.pano_lon], {
            radius: 2,
            fillColor: FLAT_ONLY_COLOR,
            color: "#000",
            weight: 0,
            fillOpacity: 0.55,
            tip: "Flat photo, no date",
          });
          const html = buildFlatOnlyPopupHtml(row.pano_id, row.copyright_info, row);
          bindRoomyPopup(flatMarker, () => html);
          flatOnlyMarkers.push(flatMarker);
          // By `flatOnMap`, the layer's own state, so a later setFlatShown
          // (the toggle) removes or keeps exactly what this added.
          if (flatOnMap) flatMarker.addTo(map);
          continue;
        }
        // Row admission (status, date, id, position, and the #367 GSV query
        // radius -- source of truth analysis.GSV_QUERY_RADIUS_M) lives in
        // isAdmissiblePanoRow, where it is testable. The CSV keeps a far pano
        // as the provider sent it, so it is refused here too, or the map and
        // temporal plot would draw panos the coverage number excludes. It is
        // asked BEFORE processedPanos records the id: the distance is per ROW,
        // so the same pano reached from a nearer grid point still counts.
        if (!isAdmissiblePanoRow(row, providerGlobal) || processedPanos.has(row.pano_id)) continue;

        processedPanos.add(row.pano_id);

        // panoDateOrNull parses date-only strings as LOCAL midnight so the
        // year bucket/color matches the calendar date in the CSV (a UTC
        // parse shifted Jan/year-precision dates into the previous year
        // for visitors west of UTC).
        const captureDate = panoDateOrNull(row.capture_date);
        // Unreadable and IMPOSSIBLE dates are treated alike (issue #213): the
        // run CSV keeps whatever the provider said, so a contributor
        // photosphere dated 2611 arrives here intact and would otherwise be
        // drawn at age −585 and open a 2611 bucket in the temporal plot. This
        // map is date-coloured throughout, which is why it already draws no
        // NO_DATE pano at all — a date that cannot be true is no more
        // plottable than one that is missing.
        if (!isPlausibleCaptureDate(captureDate, providerGlobal)) continue;

        const year = captureDate.getFullYear();

        // Official-Google iff the whole copyright string is "© Google" or "© YYYY Google" (see
        // isGoogleCopyright). Rows from a provider that publishes no copyright
        // field — and archival rows that recorded none — have no such
        // distinction and are treated as always-visible.
        const isGoogle = !providerHasCopyrightFilter() || !copyrightAvailableGlobal
          || isGoogleCopyright(row.copyright_info);

        // The same capability question as `isGoogle` above: a provider with
        // no copyright field credits the image to whatever it did publish, or
        // to the provider itself.
        const photographer = !providerHasCopyrightFilter()
          ? (row.copyright_info || PROVIDERS[providerGlobal].label)
          : !copyrightAvailableGlobal
            ? (row.copyright_info || "Unknown")
            : isGoogle ? "Google" : (row.copyright_info || "Contributor");

        // The CSV's own date string, so the chart can re-bucket by local date
        // without a UTC shift.
        const dateStr = String(row.capture_date);
        panoColumnsBuilder.push(
          row.pano_lat, row.pano_lon, year, isGoogle, dayNumber(captureDate));
        panoDetails.push(row.pano_id, photographer, dateStr, row);
        yearTally.add(year, isGoogle);
        dateTally.add(dateStr, isGoogle);

        if (isGoogle || showAllGsv) {
          inModeBounds.extend([row.pano_lat, row.pano_lon]);
        }
      }
    }

    // Manual read loop — feeds string chunks to PapaParse.
    //
    // Each chunk from TextDecoderStream is a UTF-8 string of arbitrary
    // size that may split mid-row. We accumulate in `buffer` and flush
    // only complete lines (up to the last newline) to PapaParse, keeping
    // the header row prepended so every batch parses correctly.
    //
    // PapaParse handles quoted fields with embedded commas or quotes
    // correctly on each batch because it sees a well-formed CSV fragment
    // with headers on every call. Caveat: a quoted field containing a
    // literal NEWLINE would be split across batches by the lastIndexOf
    // splitter above. That can't occur here — the writers (METADATA_DTYPES
    // schema, standardize_capture_date, pandas to_csv defaults) never emit
    // multi-line field values.

    // Per-column typing: only coordinates are numeric. Blanket
    // dynamicTyping would coerce pano_id to a float — Mapillary IDs are
    // numeric strings that can exceed 2^53 and would silently round,
    // corrupting the dedup set and viewer deep-links.
    const csvParseOptions = {
      header: true,
      dynamicTyping: { query_lat: true, query_lon: true, pano_lat: true, pano_lon: true },
      skipEmptyLines: true,
    };

    let buffer = "";
    let headerLine = null; // first line of the CSV (column names)

    while (true) {
      const { done, value } = await reader.read();

      if (done) {
        // Flush any remaining content after the last newline
        if (buffer.trim() && headerLine !== null) {
          const result = Papa.parse(`${headerLine}\n${buffer}`, csvParseOptions);
          processRows(result.data);
        }
        break;
      }

      buffer += value;

      // Only process complete lines; hold back any partial trailing line
      const lastNewline = buffer.lastIndexOf("\n");
      if (lastNewline === -1) continue; // no complete line yet

      const completeText = buffer.slice(0, lastNewline + 1);
      buffer = buffer.slice(lastNewline + 1);

      if (headerLine === null) {
        // First chunk: extract the header line, parse remainder
        const firstNewline = completeText.indexOf("\n");
        if (firstNewline === -1) {
          // Entire first chunk is still just the header (very unlikely)
          headerLine = completeText.trimEnd();
          continue;
        }
        headerLine = completeText.slice(0, firstNewline);
        const dataText = completeText.slice(firstNewline + 1);
        if (dataText.trim()) {
          const result = Papa.parse(`${headerLine}\n${dataText}`, csvParseOptions);
          processRows(result.data);
        }
      } else {
        // Same options as the first chunk — a blanket dynamicTyping here
        // would coerce pano_id to a float on every later chunk (Mapillary
        // IDs exceed 2^53 and silently round).
        const result = Papa.parse(`${headerLine}\n${completeText}`, csvParseOptions);
        processRows(result.data);
      }
    }

    // ── Finalise ───────────────────────────────────────────────
    progressFill.style.width = "100%";
    progressFill.setAttribute("aria-valuenow", 100);
    const { streetwalk, artifact } = await streetsPromise; // long since settled in practice
    panoDotsHidden = artifact !== null && !panoramasAsked;
    progressContainer.style.display = "none";

    // The street overlay's callback below keeps this scope alive for as long as
    // the page is open, and every pano's id with it unless they go now.
    processedPanos.clear();

    // Fit the map, then plan the drawn set. Stats/count/plot use the FULL in-mode
    // set, so the cap never changes a reported number.
    //
    // The fit comes BEFORE the first plan (issue #77): a city over the cap is
    // planned from the view, and the view before the fit is [0, 0], which
    // holds nothing — planned there, it would open "complete" with no dots and
    // then announce a switch to squares the moment the fit landed.
    panoCols = panoColumnsBuilder.finish();
    totalInMode = yearTally.total(!showAllGsv);
    totalPanosGlobal = totalInMode;
    // Unanimated, so the view the first plan counts is the fitted one.
    if (inModeBounds.isValid()) {
      // The docked chart first: the view keeps clear of it.
      document.getElementById("temporal-plot-container").hidden = false;
      cityBounds = inModeBounds;
      fitCity();
      cityLng = map.getCenter().lng;
    }
    mapReady = true;
    applyDesired();

    // Long since settled in practice (it raced the whole CSV stream).
    captureHistoryGlobal = await captureHistoryPromise;
    await fontPromise;
    updateLegend();

    createTemporalPlot(document.getElementById("temporal-plot"));

    // No streets: no layer control either, and the dots are drawn already.
    if (!artifact) return;

    // The overlay has no panel of its own (issue #104): it renders into the
    // panel (a section re-derived from the state reported through onChange, and
    // the layer control, which moves there) and the street-type chart. "Panoramas" is a
    // proxy layer whose add/remove goes through the reconcile model, so
    // re-showing respects the mode, year, date and the view's tier (#77), and
    // hiding stays bounded by what is drawn.
    //
    // Deliberately NOT awaited: an overlay failure must not turn into "Failed
    // to load city data" for a page that has already rendered.
    panoLayer = panoVisibilityLayer(setPanoLayerVisible);
    if (!panoDotsHidden) panoLayer.addTo(map); // then its box starts checked
    renderStreetCoverage(map, targetFile, providerGlobal, {
      artifact,
      networkType: streetwalk ? streetNetworkType : null,
      panoLayer,
      tolerance: DOT_TAP_PX,
      onChange: (state) => {
        streetUi = state;
        updateLegend();
      },
      overDot: (event) => dotUnder(event) !== null,
    })
      .then((controller) => {
        streetController = controller;
        controller?.setSquaresDrawn(squaresShown != null);
        if (controller) {
          const layers = document.getElementById("city-layers");
          layers.append(controller.layersControl.getContainer());
          layers.hidden = false;
        }
        if (controller?.chart) {
          startStreetChart = setupCollapsiblePanel({
            containerId: "street-chart-container",
            toggleId: "street-chart-toggle",
            storageKey: "streetscape-street-chart-collapsed",
            what: "street-type chart",
            onExpand: () => controller.chart.resize(),
          });
          startCharts();
        }
      })
      .catch((e) => {
        console.warn("Street-coverage overlay failed:", e);
        setPanoLayerVisible(true); // or the map would stay empty
      });

  } catch (error) {
    console.error("Error loading or parsing city data:", error);
    showLoadError(`Failed to load city data: ${error.message}`);
  }
}

loadData();