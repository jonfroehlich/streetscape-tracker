/**
 * year-strip.js
 * The city page's capture-year strip: one bar per year in that year's color,
 * which is also the year filter, and the readout under it. Pure, so it is
 * node-tested; city.js draws it from its counts and wires it.
 *
 * Loaded by city.html between streetscape-utils.js and city.js.
 *
 * @module year-strip
 */

// Asked for by a page of another build: replace it (docs/frontend.md).
if (globalThis.document?.currentScript?.src.endsWith("?v=535") === false) {
  document.head.append(Object.assign(document.createElement("script"),
    { src: "js/refresh-page.js?v=535" }));
}

/** The tallest bar, and the shortest, which still shows that a year has some. */
const YEAR_BAR_PX = 44;
const YEAR_BAR_MIN_PX = 2;

/** Fewer years than this between two labels of the axis run into each other. */
const YEAR_LABEL_GAP = 3;

/**
 * One year of the strip.
 *
 * @typedef {Object} StripYear
 * @property {number} year
 * @property {number} count - Panoramas in the current imagery mode.
 * @property {string} color - The year's color on the map.
 */

/**
 * Every year from the first with a panorama to the last, the empty ones
 * between them included.
 *
 * @param {number[]} years - In any order.
 * @param {function(number): number} countOf
 * @param {function(number): string} colorOf
 * @returns {StripYear[]} Oldest first; empty when no year has any.
 */
function stripYears(years, countOf, colorOf) {
  const some = years.filter((year) => countOf(year) > 0);
  if (some.length === 0) return [];
  const first = Math.min(...some);
  return Array.from({ length: Math.max(...some) - first + 1 }, (_, i) => {
    const year = first + i;
    return { year, count: countOf(year), color: colorOf(year) };
  });
}

/**
 * A year and its count in words.
 *
 * @example
 *   yearText({ year: 2024, count: 10912 }); // "2024 · 10,912 panoramas"
 */
function yearText({ year, count }) {
  return `${year} · ${count.toLocaleString()} panorama${count === 1 ? "" : "s"}`;
}

/**
 * The bars. A year without panoramas keeps its place and its color and has no
 * bar; it is no button, as there is nothing to filter to.
 *
 * @param {StripYear[]} strip - From stripYears.
 * @param {?number} active - The year filtered to.
 * @returns {string} HTML, "" for an empty strip.
 */
function yearStripHtml(strip, active) {
  if (strip.length === 0) return "";
  const most = Math.max(...strip.map((s) => s.count));
  const [first, last] = [strip[0].year, strip[strip.length - 1].year];
  const columns = strip.map((s) => {
    const ramp = `<span class="year-ramp" style="background:${s.color}"></span>`;
    const dimmed = active != null && s.year !== active ? " dimmed" : "";
    if (s.count === 0) {
      return `<span class="year-column${dimmed}" data-empty-year="${s.year}">${ramp}</span>`;
    }
    // Square root, so that a year with a hundredth of the most can be seen.
    const px = Math.max(YEAR_BAR_MIN_PX, Math.round(YEAR_BAR_PX * Math.sqrt(s.count / most)));
    return `<button type="button" class="year-column year-item${s.year === active ? " active-item" : dimmed}"
      data-year="${s.year}" aria-pressed="${s.year === active}"
      aria-label="Filter to year ${s.year}, ${s.count.toLocaleString()} panorama${s.count === 1 ? "" : "s"}"
      onclick="toggleYear(${s.year})"><span class="year-bar"
      style="height:${px}px;background:${s.color}"></span>${ramp}<span
      class="year-count visually-hidden">(${s.count.toLocaleString()})</span></button>`;
  });
  const labelled = (year) => year === first || year === last ||
    (year % 5 === 0 && year - first >= YEAR_LABEL_GAP && last - year >= YEAR_LABEL_GAP);
  const axis = strip.map(({ year }) => `<span>${labelled(year) ? year : ""}</span>`);
  return `<div class="year-columns">${columns.join("")}</div>
    <div class="year-axis" aria-hidden="true">${axis.join("")}</div>`;
}

/**
 * The year a stepper button goes to. From no filter, back starts at the newest
 * year and forward at the oldest. Years without panoramas are passed over.
 *
 * @param {StripYear[]} strip
 * @param {?number} active
 * @param {number} step - 1 for later, -1 for earlier.
 * @returns {?number} null at the end of the strip.
 */
function stepYear(strip, active, step) {
  const years = strip.filter((s) => s.count > 0).map((s) => s.year);
  if (active == null) return years.at(step > 0 ? 0 : -1) ?? null;
  return years[years.indexOf(active) + step] ?? null;
}

/**
 * The row under the strip: what is shown, and the buttons that do what a narrow
 * bar does. At an end a button stays focusable and says it is unavailable.
 *
 * @param {StripYear[]} strip
 * @param {?number} active
 * @returns {string} HTML
 */
function yearReadoutHtml(strip, active) {
  const button = (id, label, step, path) => `
      <button type="button" id="${id}" class="btn year-step" aria-label="${label}"
              aria-disabled="${stepYear(strip, active, step) == null}"
              onclick="stepToYear(${step})"><svg viewBox="0 0 16 16" aria-hidden="true"><path
              d="${path}" /></svg></button>`;
  const shown = strip.find((s) => s.year === active);
  return `
    <div class="year-readout-row">${button("year-earlier", "Earlier year", -1, "m10 3-5 5 5 5")}
      <span id="year-readout">${shown ? yearText(shown) : "All years"}</span>${
    shown ? `
      <button type="button" id="year-clear" class="btn year-step" aria-label="Show all years"
              onclick="toggleYear(${active})"><svg viewBox="0 0 16 16" aria-hidden="true"><path
              d="m4 4 8 8M12 4l-8 8" /></svg></button>` : ""}${
    button("year-later", "Later year", 1, "m6 3 5 5-5 5")}
    </div>`;
}

// Node/CommonJS export shim for the unit tests. No-op in the browser, where
// these are plain globals loaded via <script>.
if (typeof module !== "undefined" && module.exports) {
  module.exports = { stepYear, stripYears, yearReadoutHtml, yearStripHtml, yearText };
}
