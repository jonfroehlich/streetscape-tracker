/**
 * silhouette.js
 * Coverage shapes on the overview map (issue #139): decode a run's
 * `silhouette` block, decide which cities draw one, and paint it.
 *
 * The block is a small raster (at most 64 pixels a side) in the per-run summary
 * JSON, written by streetscape_metadata_tracker/silhouette.py: for each pixel,
 * the share of its grid points with a panorama, with flat imagery only, and
 * with no answer. A city whose rectangle is big enough on screen swaps its flat
 * fill for that shape; index.js does the wiring.
 *
 * Everything here is pure or draws on a context it is handed, so the node suite
 * covers it. Loaded by index.html between streetscape-utils.js and index.js.
 *
 * @module silhouette
 */

// Asked for by a page of another build: replace it (docs/frontend.md).
if (globalThis.document?.currentScript?.src.endsWith("?v=526") === false) {
  document.head.append(Object.assign(document.createElement("script"),
    { src: "js/refresh-page.js?v=526" }));
}

/** Level characters, lowest share first. Mirrors silhouette.py's LEVELS. */
const SILHOUETTE_LEVELS = "0123456789abcdef";

/** A pixel that holds no grid point. Mirrors silhouette.py's NO_POINT. */
const SILHOUETTE_NO_POINT = ".";

/** A city is drawn as its area once its long side is this many CSS px, several
 *  times a dot's, so that the two can never be mistaken for each other... */
const SILHOUETTE_ENTER_PX = 40;

/** ...and as a dot again below this many. The gap stops a flicker at the threshold. */
const SILHOUETTE_LEAVE_PX = 30;

/**
 * Back to the flat rectangle once one raster pixel is wider than this many CSS
 * px: a pixel can be hundreds of metres across, and drawn over a street-level
 * basemap it would read as far more precise than it is.
 */
const SILHOUETTE_MAX_CELL_PX = 16;

/** Per-run JSONs fetched at once. */
const SILHOUETTE_MAX_IN_FLIGHT = 6;

/** Canvas pixels per raster pixel, each way: room to draw a hatch. */
const SILHOUETTE_PAINT_PX = 4;

/** What one raster pixel is drawn as. */
const SILHOUETTE_CELL = { CLEAR: 0, EMPTY: 1, LIT: 2, NO_ANSWER: 3 };

/**
 * Opacity of the sampled-but-empty footprint, relative to a lit pixel's 1. The
 * layer as a whole then carries the rectangle's own fill opacity.
 */
const SILHOUETTE_FOOTPRINT_ALPHA = 0.2;

/** Hatch line colour for "no answer". Never the map's no-data grey. */
const SILHOUETTE_HATCH_COLOR = "#ffffff";

/**
 * Decode a per-run JSON's `silhouette` block.
 *
 * @param {?Object} block - The block as published.
 * @returns {?{width: number, height: number, bounds: Object,
 *   queryRadiusM: ?number, pano: Int8Array, flatOnly: ?Int8Array,
 *   noAnswer: ?Int8Array}} Levels 0-15 per pixel (−1 where the pixel holds no
 *   grid point), row 0 north, column 0 west; or null for a block this build
 *   cannot read (missing, a wrong length, an unknown character).
 *
 * @example
 *   decodeSilhouette({ width: 2, height: 1, bounds, pano: "f." }).pano; // [15, -1]
 */
function decodeSilhouette(block) {
  if (!block?.bounds || !(block.width > 0) || !(block.height > 0)) return null;
  const size = block.width * block.height;
  const channel = (text) => {
    if (typeof text !== "string" || text.length !== size) return null;
    const levels = new Int8Array(size);
    for (let i = 0; i < size; i++) {
      const level = SILHOUETTE_LEVELS.indexOf(text[i]);
      if (level < 0 && text[i] !== SILHOUETTE_NO_POINT) return null;
      levels[i] = level;
    }
    return levels;
  };
  const decoded = {
    width: block.width,
    height: block.height,
    bounds: block.bounds,
    queryRadiusM: block.query_radius_m ?? null,
    pano: channel(block.pano),
    flatOnly: null,
    noAnswer: null,
  };
  if (!decoded.pano) return null;
  // Absent means all zero; present and unreadable means the block is broken.
  for (const [key, text] of [["flatOnly", block.flat_only], ["noAnswer", block.no_answer]]) {
    if (text == null) continue;
    decoded[key] = channel(text);
    if (!decoded[key]) return null;
  }
  return decoded;
}

/**
 * What each raster pixel is drawn as under a metric.
 *
 * A pixel is lit when at least one of its points has imagery; flat-only imagery
 * counts under "Any imagery" alone, as it does in the city's number. A lit
 * pixel stays lit when some of its points also failed: the hatch marks only
 * pixels where nothing was found AND something went unanswered, which are the
 * ones a reader would otherwise take for an absence.
 *
 * @param {Object} raster - From decodeSilhouette.
 * @param {string} metric - Active METRICS key.
 * @returns {Uint8Array} SILHOUETTE_CELL values, in raster order.
 */
function silhouetteCells(raster, metric) {
  const cells = new Uint8Array(raster.pano.length);
  for (let i = 0; i < cells.length; i++) {
    if (raster.pano[i] < 0) cells[i] = SILHOUETTE_CELL.CLEAR;
    else if (raster.pano[i] > 0 || (metric === "coverage_any" && raster.flatOnly?.[i] > 0)) {
      cells[i] = SILHOUETTE_CELL.LIT;
    } else if (raster.noAnswer?.[i] > 0) cells[i] = SILHOUETTE_CELL.NO_ANSWER;
    else cells[i] = SILHOUETTE_CELL.EMPTY;
  }
  return cells;
}

/**
 * Whether a city is drawn as its area rather than as a dot.
 *
 * @param {number} sizePx - The area's long side on screen, CSS px.
 * @param {boolean} isArea - It is drawn as its area now (hysteresis).
 * @returns {boolean}
 */
function drawsArea(sizePx, isArea) {
  return sizePx >= (isArea ? SILHOUETTE_LEAVE_PX : SILHOUETTE_ENTER_PX);
}

/**
 * Decide how one city is drawn right now.
 *
 * @param {Object} s
 * @param {boolean} s.available - The aggregate says a silhouette exists.
 * @param {boolean} s.inView - The city is in the padded view.
 * @param {boolean} s.isArea - It is drawn as its area now, not as a dot.
 * @param {string} s.metric - Active METRICS key.
 * @param {?number} s.value - The city's value under it.
 * @param {?Object} [s.raster] - From decodeSilhouette; undefined before it is
 *   fetched, null when it could not be read.
 * @param {number} [s.cellPx] - One raster pixel's long side on screen, CSS px.
 * @returns {"flat"|"fetch"|"shape"} "fetch" also draws flat, meanwhile.
 */
function planSilhouette({ available, inView, isArea, metric, value, raster, cellPx }) {
  if (!available || !inView) return "flat";
  // Street coverage is a share of street length: a grid shape under it would
  // put one denominator's picture on the other's number.
  if (metric === "streets" || value == null) return "flat";
  if (!isArea) return "flat";
  if (raster === undefined) return "fetch";
  if (raster === null || cellPx > SILHOUETTE_MAX_CELL_PX) return "flat";
  // Nothing lit would erase the city from the map, so it keeps its rectangle.
  return silhouetteCells(raster, metric).includes(SILHOUETTE_CELL.LIT) ? "shape" : "flat";
}

/**
 * Paint a silhouette at SILHOUETTE_PAINT_PX canvas pixels per raster pixel.
 *
 * One colour and one opacity for every lit pixel: on the dark basemap the
 * metric ramps run dark to bright, so a faded pixel would read as another
 * legend bucket.
 *
 * @param {CanvasRenderingContext2D} ctx - Context of a canvas at least
 *   `width × height × SILHOUETTE_PAINT_PX` in size.
 * @param {Object} raster - From decodeSilhouette.
 * @param {string} metric - Active METRICS key.
 * @param {string} color - The city's colour under that metric.
 */
function paintSilhouette(ctx, raster, metric, color) {
  const px = SILHOUETTE_PAINT_PX;
  silhouetteCells(raster, metric).forEach((cell, i) => {
    if (cell === SILHOUETTE_CELL.CLEAR) return;
    const x = (i % raster.width) * px;
    const y = Math.floor(i / raster.width) * px;
    ctx.fillStyle = color;
    ctx.globalAlpha = cell === SILHOUETTE_CELL.LIT ? 1 : SILHOUETTE_FOOTPRINT_ALPHA;
    ctx.fillRect(x, y, px, px);
    if (cell !== SILHOUETTE_CELL.NO_ANSWER) return;
    // One diagonal per raster pixel; neighbours join into continuous lines.
    ctx.fillStyle = SILHOUETTE_HATCH_COLOR;
    ctx.globalAlpha = 1;
    for (let k = 0; k < px; k++) ctx.fillRect(x + k, y + px - 1 - k, 1, 1);
  });
  ctx.globalAlpha = 1;
}

/**
 * The legend's "Coverage shape" section.
 *
 * What a lit cell means depends on the provider: GSV answers each sampled point
 * with the nearest panorama up to a radius away, while a census assigns each
 * image to its nearest point. The radius comes from the raster itself.
 *
 * @param {Object} o
 * @param {string} o.color - A drawn city's colour, for the lit chip.
 * @param {?number} o.queryRadiusM - From the raster; null for a census.
 * @param {string} o.metric - Active METRICS key.
 * @param {boolean} o.hatched - Some drawn city has a hatched cell.
 * @returns {string} HTML.
 */
function silhouetteLegendHtml({ color, queryRadiusM, metric, hatched }) {
  const imagery = metric === "coverage_any" ? "imagery" : "360° imagery";
  const lit = queryRadiusM != null
    ? `Panorama within ${queryRadiusM} m`
    : `Has ${imagery}`;
  const row = (style, text) => `
    <div class="legend-item">
      <span class="legend-color silhouette-chip" aria-hidden="true"><i style="${style}"></i></span>
      ${text}
    </div>`;
  const hatch = `background:repeating-linear-gradient(135deg,${SILHOUETTE_HATCH_COLOR} 0 1.5px,transparent 1.5px 5px)`;
  return `
    ${row(`background:${color}`, lit)}
    ${row(`background:${color};opacity:${SILHOUETTE_FOOTPRINT_ALPHA}`, "None found")}
    ${hatched ? row(hatch, "Request failed") : ""}
    <div class="control-hint">Not comparable between providers.</div>`;
}

// Node/CommonJS export shim for the unit tests. No-op in the browser.
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    drawsArea,
    SILHOUETTE_CELL,
    SILHOUETTE_ENTER_PX,
    SILHOUETTE_FOOTPRINT_ALPHA,
    SILHOUETTE_HATCH_COLOR,
    SILHOUETTE_LEAVE_PX,
    SILHOUETTE_MAX_CELL_PX,
    SILHOUETTE_MAX_IN_FLIGHT,
    SILHOUETTE_PAINT_PX,
    decodeSilhouette,
    silhouetteCells,
    planSilhouette,
    paintSilhouette,
    silhouetteLegendHtml,
  };
}
