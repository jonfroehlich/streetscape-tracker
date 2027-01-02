/**
 * map-panel.js
 * The one panel of a map page: docked at the left, or a phone's bottom sheet
 * (docs/frontend.md, "The overview's one panel"). Shared by index.js and
 * city.js, which put their own controls in it; map-panel.css is its look.
 *
 * Needs the page's #map-panel markup, and Leaflet only through the map that
 * initMapPanel is given.
 */

// Asked for by a page of another build: replace it (docs/frontend.md).
if (globalThis.document?.currentScript?.src.endsWith("?v=535") === false) {
  document.head.append(Object.assign(document.createElement("script"),
    { src: "js/refresh-page.js?v=535" }));
}

// ── Layout ────────────────────────────────────────────────────
//
// The window decides where the panel sits. The queries are the ones
// map-panel.css uses, tried in the same order: short beats wide, because a
// phone on its side has no height to spare.

/** Layout modes and the media query that selects each; "wide" is the rest. */
const LAYOUT_QUERIES = [
  ["sheet", "(width <= 700px)"],
  ["short", "(height <= 500px)"],
  ["side", "(width < 1100px)"],
];

/** Gap kept between a popup (or the first view) and anything floating. */
const CHROME_GAP_PX = 12;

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

/** True while only the panel's head shows. */
function isPanelClosed() {
  return document.getElementById("map-panel").classList.contains("collapsed");
}

/** What initMapPanel was given. */
let panelPage = null;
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
  panelPage.onLayout(mode);
  setPanelOpen(mode === "wide");
}

// ── The phone's sheet ─────────────────────────────────────────
//
// Three heights: closed (its head), half (the page's main controls, with
// the map above them answering) and full. Everywhere else the panel is open or
// closed.

/** Less than this between half and full is no place of its own. */
const SHEET_MIN_STEP_PX = 64;

/** The least map the half sheet leaves between the parts at the top and itself, the attribution's lines included. */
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
 * @param {number} sheet.top - What the page's parts at the top take of it.
 * @returns {{half: ?number, full: number}} `half` is null where there is no room
 *   for a third place, as on a small phone on its side.
 *
 * @example
 *   sheetHeights({ content: 800, stops: [80, 124, 300], head: 64, window: 844, top: 190 });
 *   // { half: 300, full: 544 }
 */
function sheetHeights({ content, stops, head, window, top }) {
  // A window too low for every choice ends between two rows, never through one.
  const whole = (room) => stops.findLast((stop) => stop <= room) ?? room;
  const room = Math.max(80, Math.min(content, 0.72 * window - head, window - top - head));
  const full = room < stops.at(-1) ? whole(room) : room;
  const half = whole(Math.max(window / 2, window - top - SHEET_MAP_PX) - head);
  return { half: full - half >= SHEET_MIN_STEP_PX ? Math.round(half) : null, full: Math.round(full) };
}

/** sheetHeights for the page as it is. */
function currentSheetHeights() {
  const scroller = document.querySelector("#map-panel .panel-scroll");
  const top = scroller.getBoundingClientRect().top - scroller.scrollTop;
  const end = (el) => Math.ceil(el.getBoundingClientRect().bottom - top);
  return sheetHeights({
    content: [...scroller.children].reduce((sum, el) => sum + el.offsetHeight, 0),
    stops: panelPage.stops(end),
    head: document.querySelector(".panel-head").offsetHeight,
    window: window.innerHeight,
    top: panelPage.topInset,
  });
}

/** Height of the sheet's body where it rests half way, with map above it; else null. */
function halfSheetHeight() {
  const { classList } = document.getElementById("map-panel");
  if (layoutMode() !== "sheet" || classList.contains("collapsed") || !classList.contains("half")) {
    return null;
  }
  return currentSheetHeights().half;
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
  if (open && layoutMode() === "sheet") panelPage.map.closePopup(); // the sheet would cover it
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
      panelPage.map.closePopup();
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
      panelPage.onToggle(rest > 0, rest < drag.places.length - 1);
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

/** The open (i) text that Escape closes from an element: the nearest in its panel. */
function infoToClose(from) {
  const open = (root) => [...root.querySelectorAll(".info-button[aria-expanded='true']")]
    .filter((button) => {
      const text = document.getElementById(button.getAttribute("aria-controls"));
      return text.getClientRects().length > 0 && getComputedStyle(text).visibility === "visible";
    });
  // Safari does not focus a clicked button, so the key may come from <body>.
  if (from === document.body) return open(from).at(-1);
  const panel = from.closest(".panel");
  for (let el = from.parentElement; panel?.contains(el); el = el.parentElement) {
    const [button] = open(el);
    if (button) return button;
  }
  return undefined;
}

/**
 * Wire every `.info-button[aria-controls]`, also those a page has yet to draw:
 * the button shows and hides its text, and Escape closes a text before it
 * closes anything else.
 */
function initInfo() {
  const show = (button, open) => {
    document.getElementById(button.getAttribute("aria-controls")).hidden = !open;
    button.setAttribute("aria-expanded", String(open));
  };
  document.addEventListener("click", (e) => {
    const button = e.target.closest?.(".info-button[aria-controls]");
    if (button) show(button, button.getAttribute("aria-expanded") !== "true");
  });
  document.addEventListener("keydown", (e) => {
    const button = e.key === "Escape" && infoToClose(document.activeElement);
    if (!button) return;
    e.stopPropagation();
    show(button, false);
    button.focus();
  }, true);
}

/**
 * Wire the panel, its (i) buttons and the layout, and arrange the page.
 *
 * @param {Object} page
 * @param {L.Map} page.map
 * @param {function(function(Element): number): number[]} page.stops - Heights the
 *   half sheet may end at, lowest first; it is given a function that measures
 *   where an element of the panel ends.
 * @param {number} page.topInset - Px of a phone's window the sheet keeps clear of.
 * @param {function(boolean, boolean=): void} page.onToggle - The visitor asked for it
 *   open or closed, and a phone's sheet half or full: pass both to setPanelOpen, and
 *   give an untouched map its new room.
 * @param {function(string): void} page.onLayout - The mode changed: move the charts.
 * @param {function(): void} [page.onResize] - The panel's size changed.
 */
function initMapPanel(page) {
  panelPage = page;
  const panel = document.getElementById("map-panel");
  const toggle = document.getElementById("map-panel-toggle");
  toggle.addEventListener("click", () => page.onToggle(isPanelClosed()));
  document.getElementById("map-panel-size").addEventListener("click", () =>
    page.onToggle(true, !panel.classList.contains("half")));
  initSheetDrag();
  initInfo();
  panel.addEventListener("keydown", (e) => {
    // Only where the panel opened over the map: docked, it is part of the page,
    // and Escape after moving a slider is not a wish to lose it.
    if (e.key !== "Escape" || e.defaultPrevented || layoutMode() === "wide") return;
    if (isPanelClosed()) return;
    page.onToggle(false);
    toggle.focus();
  });
  new ResizeObserver(() => {
    liftAttribution();
    page.onResize?.();
  }).observe(panel);
  // Its contents change height: the (i) text, a legend, larger type.
  const contents = new ResizeObserver(fitSheet);
  panel.querySelectorAll(".panel-section").forEach((section) => contents.observe(section));
  LAYOUT_QUERIES.forEach(([, query]) =>
    window.matchMedia(query).addEventListener("change", applyLayout));
  applyLayout();
}

/** Keep the attribution on top of the phone's sheet. */
function liftAttribution() {
  panelPage.map.getContainer().style.setProperty("--map-bottom-inset", layoutMode() === "sheet"
    ? `${document.getElementById("map-panel").offsetHeight}px` : "0px");
}

// Node/CommonJS export shim for the unit tests. No-op in the browser, where
// these are plain globals loaded via <script>.
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    CHROME_GAP_PX,
    halfSheetHeight,
    initMapPanel,
    layoutMode,
    prefersReducedMotion,
    sheetHeights,
    sheetRest,
  };
}
