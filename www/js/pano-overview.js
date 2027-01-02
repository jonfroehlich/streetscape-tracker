/**
 * pano-overview.js
 * What the city map draws of a city over RENDER_CAP (issue #77): a spatial
 * index over the run's dated panoramas, the squares a wide view shows them as,
 * and the pure planner that decides between the two for the current view.
 *
 * Every pano inside the drawn area is a dot whenever they number at most the
 * budget. A view holding more shows small squares instead, coloured by median
 * capture year, in which every dated pano is counted, so a street with imagery
 * is never a dotted line because of sampling. The legend says which of the two
 * the reader is looking at.
 *
 * Everything here is pure (typed arrays and plain values in, plain values
 * out; no Leaflet, no DOM), so the node suite covers it. city.js only wires it
 * up. Loaded by city.html after streetscape-utils.js and before city.js.
 *
 * The cells are the slippy-map pyramid's own cells (the tiles Leaflet draws at
 * zoom `level`), keyed by GLOBAL cell coordinates, so a cell this index reports
 * at any level from its own down to 0 is the cell `mercatorCell` gives for the
 * same point. Nothing is origin-relative, so no city's position can misalign
 * a cell, and nothing is clamped into an edge cell except what Web Mercator
 * itself cannot place (latitudes beyond about ±85.05°, and longitude 180).
 *
 * @module pano-overview
 */

// Asked for by a page of another build: replace it (docs/frontend.md).
if (globalThis.document?.currentScript?.src.endsWith("?v=529") === false) {
  document.head.append(Object.assign(document.createElement("script"),
    { src: "js/refresh-page.js?v=529" }));
}

// ── Cell geometry ───────────────────────────────────────────────

/** Web Mercator's latitude limit, as Leaflet's SphericalMercator uses it. */
const MERCATOR_MAX_LAT = 85.0511287798;

/**
 * Finest level the index ever keys on. A level-16 cell is a zoom-16 tile,
 * about 610 m across at the equator and 430 m at 45°N; its Morton code is
 * 32 bits, which is what lets the per-point code live in a Uint32Array.
 */
const INDEX_MAX_LEVEL = 16;

/**
 * Coarsest level the index keys on (the level used for the largest runs). A
 * zoom-14 tile is about 1.7 km across at 45°N.
 */
const INDEX_MIN_LEVEL = 14;

/**
 * Bits of a Float64 sort key that are exact integers. 2^53 is the first
 * integer a double cannot step past by one, so a key below 2^52 is exact and
 * so is every quotient and remainder by a power of two taken from it.
 */
const SORT_KEY_BITS = 52;

/**
 * Slack, in degrees, when a whole cell is classified as inside or outside a
 * view. A point lies in its cell by `floor()` of the forward projection, and
 * the cell's edges come from the inverse projection, so the two can disagree
 * by a rounding error at the edge. 1e-9° is about 0.1 mm: a cell within that
 * of the view's edge is walked point by point instead, which is exact.
 */
const CELL_EDGE_SLACK_DEG = 1e-9;

/**
 * Fractional position of a point in the unit Web Mercator square: `u` grows
 * east from longitude −180, `v` grows SOUTH from the top, both in [0, 1] for
 * points Mercator can place. The same projection Leaflet's EPSG:3857 tiles use
 * (`SphericalMercator`), so a cell here is a tile there.
 *
 * @param {number} lat - Degrees.
 * @param {number} lon - Degrees, in [−180, 180].
 * @returns {{u: number, v: number}}
 */
function mercatorUnit(lat, lon) {
  const clamped = Math.max(-MERCATOR_MAX_LAT, Math.min(MERCATOR_MAX_LAT, lat));
  const s = Math.sin((clamped * Math.PI) / 180);
  return {
    u: (lon + 180) / 360,
    v: 0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI),
  };
}

/**
 * Integer cell index of a unit coordinate at a level with `n = 2^level`
 * cells per axis, kept inside [0, n − 1]. The keep-inside is what places a
 * point at longitude exactly 180 (u = 1) and a clamped polar latitude.
 *
 * @param {number} t - A unit coordinate from mercatorUnit.
 * @param {number} n - Cells per axis.
 * @returns {number}
 */
function unitToCell(t, n) {
  const c = Math.floor(t * n);
  if (c < 0) return 0;
  return c >= n ? n - 1 : c;
}

/**
 * The slippy-map cell (tile coordinates) holding a point at a zoom level.
 *
 * `x` counts east from longitude −180 and `y` counts SOUTH from the top, as
 * Leaflet's and every XYZ tile server's tile coordinates do; both are always
 * in [0, 2^level − 1], at any latitude.
 *
 * @example
 *   mercatorCell(47.6062, -122.3321, 10); // Seattle -> {x: 164, y: 357}
 *
 * @param {number} lat - Degrees.
 * @param {number} lon - Degrees, in [−180, 180].
 * @param {number} level - Zoom level, 0..30.
 * @returns {{x: number, y: number}}
 */
function mercatorCell(lat, lon, level) {
  const { u, v } = mercatorUnit(lat, lon);
  const n = 2 ** level;
  return { x: unitToCell(u, n), y: unitToCell(v, n) };
}

/**
 * The latitude/longitude box of one cell.
 *
 * @param {number} x - Cell column.
 * @param {number} y - Cell row (from the top).
 * @param {number} level - Zoom level.
 * @returns {{south: number, west: number, north: number, east: number}}
 */
function cellBounds(x, y, level) {
  const n = 2 ** level;
  const lat = (row) => (Math.atan(Math.sinh(Math.PI * (1 - (2 * row) / n))) * 180) / Math.PI;
  return {
    south: lat(y + 1),
    west: (x / n) * 360 - 180,
    north: lat(y),
    east: ((x + 1) / n) * 360 - 180,
  };
}

/**
 * Spread the low 16 bits of `v` over the even bits of a 32-bit word.
 *
 * @param {number} v
 * @returns {number}
 */
function part1by1(v) {
  v &= 0xffff;
  v = (v | (v << 8)) & 0x00ff00ff;
  v = (v | (v << 4)) & 0x0f0f0f0f;
  v = (v | (v << 2)) & 0x33333333;
  v = (v | (v << 1)) & 0x55555555;
  return v;
}

/**
 * Gather the even bits of a 32-bit word back into 16 bits (part1by1's inverse).
 *
 * @param {number} v
 * @returns {number}
 */
function compact1by1(v) {
  v &= 0x55555555;
  v = (v | (v >>> 1)) & 0x33333333;
  v = (v | (v >>> 2)) & 0x0f0f0f0f;
  v = (v | (v >>> 4)) & 0x00ff00ff;
  v = (v | (v >>> 8)) & 0x0000ffff;
  return v;
}

/**
 * Morton (Z-order) code of a cell: x in the even bits, y in the odd bits.
 * Unsigned, in [0, 2^32). Because the bits interleave from the top, the code
 * of a cell's parent is this code shifted right by two (see mortonAtLevel),
 * so every cell at a coarser level is one contiguous run of codes.
 *
 * @param {number} x - Cell column, < 2^16.
 * @param {number} y - Cell row, < 2^16.
 * @returns {number}
 */
function mortonEncode(x, y) {
  return (part1by1(x) | (part1by1(y) << 1)) >>> 0;
}

/**
 * Cell coordinates of a Morton code (mortonEncode's inverse).
 *
 * @param {number} code
 * @returns {{x: number, y: number}}
 */
function mortonDecode(code) {
  return { x: compact1by1(code), y: compact1by1(code >>> 1) };
}

/**
 * The Morton code, at a coarser level, of the cell holding a finer cell.
 *
 * @param {number} code - Morton code at `fromLevel`.
 * @param {number} fromLevel
 * @param {number} toLevel - <= fromLevel.
 * @returns {number}
 */
function mortonAtLevel(code, fromLevel, toLevel) {
  const shift = 2 * (fromLevel - toLevel);
  // JS shifts take their count mod 32, so `code >>> 32` would be `code`.
  return shift >= 32 ? 0 : code >>> shift;
}

// ── Columns ─────────────────────────────────────────────────────

/**
 * Growable typed columns for the run's dated panos, appended in file order, so
 * a pano's id is its index here and in createPanoDetails.
 *
 * 23 bytes of data per pano: lat and lon as Float64, the capture YEAR as
 * Uint16 (the year filter's key), whether the pano is official imagery (the
 * Google-only mode's key) as Uint8, and the capture DAY (dayNumber) as Int32,
 * which the wide view's squares are highlighted by. The buffers grow by
 * doubling and `finish()` returns views rather than copies, so up to twice that
 * is retained: 23 to 46 bytes per pano, depending on how far the count sits
 * past a power of two.
 *
 * @example
 *   const cols = createPanoColumns();
 *   cols.push(47.6, -122.3, 2019, true, 20190704);
 *   const { lat, lon, year, official, day, length } = cols.finish();
 *
 * @param {number} [initialCapacity=1024]
 * @returns {{push: function(number, number, number, boolean, number=): number,
 *   length: number, finish: function(): PanoColumns}}
 */
function createPanoColumns(initialCapacity = 1024) {
  let cap = Math.max(1, initialCapacity);
  let lat = new Float64Array(cap);
  let lon = new Float64Array(cap);
  let year = new Uint16Array(cap);
  let official = new Uint8Array(cap);
  let day = new Int32Array(cap);
  let n = 0;
  const grow = () => {
    cap *= 2;
    const nl = new Float64Array(cap); nl.set(lat); lat = nl;
    const no = new Float64Array(cap); no.set(lon); lon = no;
    const ny = new Uint16Array(cap); ny.set(year); year = ny;
    const nf = new Uint8Array(cap); nf.set(official); official = nf;
    const nd = new Int32Array(cap); nd.set(day); day = nd;
  };
  return {
    /** Append one pano; returns its id. */
    push(la, lo, yr, isOfficial, dayNo = 0) {
      if (n === cap) grow();
      lat[n] = la;
      lon[n] = lo;
      year[n] = yr;
      official[n] = isOfficial ? 1 : 0;
      day[n] = dayNo;
      return n++;
    },
    get length() {
      return n;
    },
    /**
     * Trimmed views of the columns (no copy).
     * @returns {PanoColumns}
     */
    finish() {
      return {
        lat: lat.subarray(0, n),
        lon: lon.subarray(0, n),
        year: year.subarray(0, n),
        official: official.subarray(0, n),
        day: day.subarray(0, n),
        length: n,
      };
    },
  };
}

/**
 * @typedef {Object} PanoColumns
 * @property {Float64Array} lat
 * @property {Float64Array} lon
 * @property {Uint16Array} year - Capture year.
 * @property {Uint8Array} official - 1 = in mode under Google-only.
 * @property {Int32Array} day - Capture day as dayNumber gives it; 0 = not given.
 * @property {number} length
 */

/**
 * A date as one integer, by its LOCAL calendar day: the same day the date
 * filter's `toDateString()` keys name.
 *
 * @example
 *   dayNumber(new Date(2019, 6, 4)); // 20190704
 *
 * @param {Date} date
 * @returns {number}
 */
function dayNumber(date) {
  return date.getFullYear() * 10000 + (date.getMonth() + 1) * 100 + date.getDate();
}

/**
 * The predicate for "this pano is in the population the map draws from": in
 * the current imagery mode and, when a year is selected, of that year. The
 * same rule the run streams its dots by, plus the year filter.
 *
 * @param {PanoColumns} cols
 * @param {{officialOnly: boolean, year: ?number}} filter
 * @returns {function(number): boolean} id -> admitted
 */
function populationFilter(cols, { officialOnly, year }) {
  const { official, year: years } = cols;
  const anyYear = year == null;
  if (!officialOnly && anyYear) return () => true;
  if (!officialOnly) return (id) => years[id] === year;
  if (anyYear) return (id) => official[id] === 1;
  return (id) => official[id] === 1 && years[id] === year;
}

/**
 * Every id in a population, oldest capture year first and file order within a
 * year. Dots are drawn in this order, so where two overlap the newer is on top.
 *
 * @example
 *   populationIds(cols, { officialOnly: true, year: null }); // Uint32Array [2, 0, 1]
 *
 * @param {PanoColumns} cols
 * @param {{officialOnly: boolean, year: ?number}} filter
 * @returns {Uint32Array}
 */
function populationIds(cols, filter) {
  const accept = populationFilter(cols, filter);
  const { year, length } = cols;
  const next = new Map(); // year -> where its next id goes; first its count
  let n = 0;
  for (let id = 0; id < length; id++) {
    if (!accept(id)) continue;
    next.set(year[id], (next.get(year[id]) ?? 0) + 1);
    n++;
  }
  let start = 0;
  for (const y of [...next.keys()].sort((a, b) => a - b)) {
    const count = next.get(y);
    next.set(y, start);
    start += count;
  }
  const out = new Uint32Array(n);
  for (let id = 0; id < length; id++) {
    if (!accept(id)) continue;
    const at = next.get(year[id]);
    out[at] = id;
    next.set(year[id], at + 1);
  }
  return out;
}

/**
 * The ids captured on one day in the imagery mode, of ANY year filter.
 *
 * @param {PanoColumns} cols
 * @param {{officialOnly: boolean}} filter
 * @param {number} day - As dayNumber gives it.
 * @returns {number[]}
 */
function idsOnDay(cols, { officialOnly }, day) {
  const accept = populationFilter(cols, { officialOnly, year: null });
  const out = [];
  for (let id = 0; id < cols.length; id++) {
    if (cols.day[id] === day && accept(id)) out.push(id);
  }
  return out;
}

// ── What is kept per pano instead of a marker ───────────────────

/**
 * Counts per key (a capture year, or a raw capture_date string) for both
 * imagery modes at once. Right after every `add`, not only at the end, because
 * the legend can be rebuilt while the run streams.
 *
 * @example
 *   const t = createModeTally();
 *   t.add(2019, true);
 *   t.add(2019, false);     // a contributor's pano
 *   t.count(2019, true);    // 1 (official only)
 *   t.count(2019, false);   // 2 (all)
 *
 * @returns {{add: function(*, boolean): void, keys: function(): Iterable,
 *   count: function(*, boolean): number, total: function(boolean): number,
 *   entries: function(boolean): Array<[*, number]>}} `entries` leaves out a key
 *   the mode has none of.
 */
function createModeTally() {
  const counts = new Map(); // key -> [official, all]
  const totals = [0, 0];
  const slot = (officialOnly) => (officialOnly ? 0 : 1);
  return {
    add(key, isOfficial) {
      let c = counts.get(key);
      if (!c) counts.set(key, (c = [0, 0]));
      c[1]++;
      totals[1]++;
      if (isOfficial) {
        c[0]++;
        totals[0]++;
      }
    },
    keys: () => counts.keys(),
    count: (key, officialOnly) => counts.get(key)?.[slot(officialOnly)] ?? 0,
    total: (officialOnly) => totals[slot(officialOnly)],
    entries: (officialOnly) =>
      [...counts].map(([key, c]) => [key, c[slot(officialOnly)]]).filter(([, n]) => n > 0),
  };
}

/**
 * The CSV columns each provider's popup links read, beyond the pano's id and
 * position. A provider absent here needs none. The node suite fails when a link
 * builder (streetscape-utils.js, PROVIDERS) reads a field this does not name.
 */
const POPUP_ROW_FIELDS = { kartaview: ["sequence_id", "sequence_index"] };

/**
 * What a pano's popup says that the columns do not hold, by id.
 *
 * Credits and dates repeat across a run, so each distinct string is held once
 * and the rest are references to it.
 *
 * @example
 *   const details = createPanoDetails(POPUP_ROW_FIELDS.kartaview);
 *   details.push("2627370567", "KartaView", "2019-07-01", row);
 *   details.rowFor(0).sequence_id; // the row's own
 *
 * @param {string[]} [rowFields=[]] - CSV columns to keep as parsed.
 * @returns {{push: function(string, string, string, Object): void,
 *   rowFor: function(number): Object}}
 */
function createPanoDetails(rowFields = []) {
  const shared = new Map();
  const one = (text) => {
    if (!shared.has(text)) shared.set(text, text);
    return shared.get(text);
  };
  const ids = [];
  const credits = [];
  const dates = [];
  const kept = rowFields.map(() => []);
  return {
    push(panoId, credit, captureDate, row) {
      ids.push(panoId);
      credits.push(one(credit));
      dates.push(one(captureDate));
      rowFields.forEach((field, k) => kept[k].push(row[field]));
    },
    rowFor(id) {
      const out = { pano_id: ids[id], credit: credits[id], capture_date: dates[id] };
      rowFields.forEach((field, k) => { out[field] = kept[k][id]; });
      return out;
    },
  };
}

// ── Index ───────────────────────────────────────────────────────

/**
 * The index's key layout for `n` points.
 *
 * Bit budget: a point's sort key is `morton * 2^idBits + id`, where the Morton
 * code at level L takes 2L bits and the id takes `idBits = ceil(log2 n)`. The
 * key is exact while 2L + idBits <= SORT_KEY_BITS (52), so L is the largest
 * level that fits, kept between INDEX_MIN_LEVEL and INDEX_MAX_LEVEL:
 *
 *   n <= 2^20 (1,048,576)  -> L = 16, key < 2^52
 *   n <= 2^22 (4,194,304)  -> L = 15, key < 2^52
 *   n <= 2^24 (16,777,216) -> L = 14, key < 2^52
 *   n >  2^24              -> L = 14, and the packed key no longer fits, so
 *                             ids are sorted with a comparator instead
 *
 * @param {number} n - Point count.
 * @returns {{level: number, idBits: number, packed: boolean}}
 */
function indexLayout(n) {
  const idBits = Math.max(1, Math.ceil(Math.log2(Math.max(n, 2))));
  const fit = Math.floor((SORT_KEY_BITS - idBits) / 2);
  const level = Math.max(INDEX_MIN_LEVEL, Math.min(INDEX_MAX_LEVEL, fit));
  return { level, idBits, packed: 2 * level + idBits <= SORT_KEY_BITS };
}

/**
 * Build the spatial index: every point's cell at the index level, the points
 * ordered by cell (Morton order, then id), and the list of non-empty cells
 * with each cell's range in that order and its latitude/longitude box.
 *
 * Memory (stated because the page's limit is heap, issue #77): 8 bytes per
 * point that persist (the per-point Morton code and the order, both Uint32),
 * a transient 8 bytes per point for the sort key while building, and 44 bytes
 * per non-empty cell (Morton, start and end as Uint32, and four Float64
 * edges). The cell count is at most the point count and in practice the
 * number of level-14..16 tiles a city touches: a few thousand.
 *
 * @example
 *   const index = buildPanoIndex(cols);       // once, after the stream
 *   const accept = populationFilter(cols, { officialOnly: true, year: null });
 *   const counts = countPerCell(index, accept); // once per filter
 *   countInBounds(index, cols, counts, bounds, accept); // per view
 *
 * @param {PanoColumns} cols
 * @param {{forceComparatorSort?: boolean}} [opts] - `forceComparatorSort`
 *   takes the >2^24-point path on any input, so a test can hold the two sorts
 *   to the same order.
 * @returns {PanoIndex}
 */
function buildPanoIndex(cols, opts = {}) {
  const n = cols.length;
  const { level, idBits, packed } = indexLayout(n);
  const cellsPerAxis = 2 ** level;
  const morton = new Uint32Array(n);
  for (let id = 0; id < n; id++) {
    const { u, v } = mercatorUnit(cols.lat[id], cols.lon[id]);
    morton[id] = mortonEncode(unitToCell(u, cellsPerAxis), unitToCell(v, cellsPerAxis));
  }

  const order = new Uint32Array(n);
  if (packed && !opts.forceComparatorSort) {
    const scale = 2 ** idBits;
    const keys = new Float64Array(n);
    for (let id = 0; id < n; id++) keys[id] = morton[id] * scale + id;
    keys.sort();
    for (let i = 0; i < n; i++) order[i] = keys[i] % scale;
  } else {
    for (let id = 0; id < n; id++) order[id] = id;
    order.sort((a, b) => morton[a] - morton[b] || a - b);
  }

  let cellCount = 0;
  for (let i = 0; i < n; i++) {
    if (i === 0 || morton[order[i]] !== morton[order[i - 1]]) cellCount++;
  }
  const cellMorton = new Uint32Array(cellCount);
  const cellStart = new Uint32Array(cellCount);
  const cellEnd = new Uint32Array(cellCount);
  const cellSouth = new Float64Array(cellCount);
  const cellWest = new Float64Array(cellCount);
  const cellNorth = new Float64Array(cellCount);
  const cellEast = new Float64Array(cellCount);
  const cellAtLimit = new Uint8Array(cellCount);
  let c = -1;
  for (let i = 0; i < n; i++) {
    const code = morton[order[i]];
    if (c < 0 || code !== cellMorton[c]) {
      if (c >= 0) cellEnd[c] = i;
      c++;
      cellMorton[c] = code;
      cellStart[c] = i;
      const { x, y } = mortonDecode(code);
      const b = cellBounds(x, y, level);
      cellSouth[c] = b.south;
      cellWest[c] = b.west;
      cellNorth[c] = b.north;
      cellEast[c] = b.east;
      // The outermost rows and columns are where unitToCell keeps a point
      // that Mercator could not place, so their boxes do not bound their
      // points: such a cell is always walked point by point.
      cellAtLimit[c] = x === 0 || y === 0 || x === cellsPerAxis - 1 || y === cellsPerAxis - 1 ? 1 : 0;
    }
  }
  if (c >= 0) cellEnd[c] = n;

  return {
    level,
    length: n,
    morton,
    order,
    cellCount,
    cellMorton,
    cellStart,
    cellEnd,
    cellSouth,
    cellWest,
    cellNorth,
    cellEast,
    cellAtLimit,
  };
}

/**
 * @typedef {Object} PanoIndex
 * @property {number} level - The index level (14..16).
 * @property {number} length - Point count.
 * @property {Uint32Array} morton - Per point id: Morton code at `level`.
 * @property {Uint32Array} order - Point ids in (cell, id) order.
 * @property {number} cellCount - Non-empty cells.
 * @property {Uint32Array} cellMorton - Per cell: Morton code, ascending.
 * @property {Uint32Array} cellStart - Per cell: first position in `order`.
 * @property {Uint32Array} cellEnd - Per cell: one past the last position.
 * @property {Float64Array} cellSouth
 * @property {Float64Array} cellWest
 * @property {Float64Array} cellNorth
 * @property {Float64Array} cellEast
 * @property {Uint8Array} cellAtLimit - 1 = on the pyramid's outer edge.
 */

/**
 * The cell the index places a point in, at the index level or any coarser
 * level. Read from the index's own per-point Morton code, so a test can hold
 * it to `mercatorCell` for every level.
 *
 * @param {PanoIndex} index
 * @param {number} id - Point id.
 * @param {number} level - 0..index.level.
 * @returns {{x: number, y: number}}
 */
function indexCellOf(index, id, level) {
  if (level > index.level || level < 0) {
    throw new RangeError(`level ${level} is outside 0..${index.level}`);
  }
  return mortonDecode(mortonAtLevel(index.morton[id], index.level, level));
}

/**
 * Bytes the index holds (typed arrays only), for the measurement writeup.
 *
 * @param {PanoIndex} index
 * @returns {number}
 */
function indexByteLength(index) {
  return [
    index.morton, index.order, index.cellMorton, index.cellStart, index.cellEnd,
    index.cellSouth, index.cellWest, index.cellNorth, index.cellEast, index.cellAtLimit,
  ].reduce((sum, a) => sum + a.byteLength, 0);
}

/**
 * How many admitted points each cell holds: one pass over the points, redone
 * only when the population filter changes (mode or year), never per view.
 * One Uint32 per non-empty cell, so its size is bounded by the cell count.
 *
 * @param {PanoIndex} index
 * @param {function(number): boolean} accept - From populationFilter.
 * @returns {Uint32Array} Per cell count.
 */
function countPerCell(index, accept) {
  const counts = new Uint32Array(index.cellCount);
  const { order, cellStart, cellEnd } = index;
  for (let c = 0; c < index.cellCount; c++) {
    let k = 0;
    for (let i = cellStart[c]; i < cellEnd[c]; i++) if (accept(order[i])) k++;
    counts[c] = k;
  }
  return counts;
}

/**
 * Where a cell sits against a view: entirely inside (1), entirely outside
 * (−1), or across its edge (0), with CELL_EDGE_SLACK_DEG of slack so a cell
 * is only called inside or outside when every point in it certainly is.
 *
 * @param {PanoIndex} index
 * @param {number} c - Cell.
 * @param {{south: number, west: number, north: number, east: number}} b
 * @returns {number}
 */
function classifyCell(index, c, b) {
  const e = CELL_EDGE_SLACK_DEG;
  const s = index.cellSouth[c] - e;
  const n = index.cellNorth[c] + e;
  const w = index.cellWest[c] - e;
  const ea = index.cellEast[c] + e;
  if (n < b.south || s > b.north || ea < b.west || w > b.east) {
    return index.cellAtLimit[c] ? 0 : -1;
  }
  if (!index.cellAtLimit[c] && s >= b.south && n <= b.north && w >= b.west && ea <= b.east) {
    return 1;
  }
  return 0;
}

/**
 * Whether a point lies in a view (edges inclusive, as Leaflet's
 * `LatLngBounds.contains` treats them).
 *
 * @param {number} lat
 * @param {number} lon
 * @param {{south: number, west: number, north: number, east: number}} b
 * @returns {boolean}
 */
function inBounds(lat, lon, b) {
  return lat >= b.south && lat <= b.north && lon >= b.west && lon <= b.east;
}

/**
 * EXACTLY how many admitted points lie in a view: whole cells inside the view
 * are summed from `cellCounts`, and only the cells across its edge are walked
 * point by point. Memory: none beyond the inputs.
 *
 * @param {PanoIndex} index
 * @param {PanoColumns} cols
 * @param {Uint32Array} cellCounts - From countPerCell with the same `accept`.
 * @param {{south: number, west: number, north: number, east: number}} bounds
 * @param {function(number): boolean} accept
 * @returns {number}
 */
function countInBounds(index, cols, cellCounts, bounds, accept) {
  const { order, cellStart, cellEnd } = index;
  const { lat, lon } = cols;
  let total = 0;
  for (let c = 0; c < index.cellCount; c++) {
    const where = classifyCell(index, c, bounds);
    if (where === 1) {
      total += cellCounts[c];
    } else if (where === 0) {
      for (let i = cellStart[c]; i < cellEnd[c]; i++) {
        const id = order[i];
        if (accept(id) && inBounds(lat[id], lon[id], bounds)) total++;
      }
    }
  }
  return total;
}

/**
 * The ids of EXACTLY the admitted points in a view, in index order.
 *
 * @param {PanoIndex} index
 * @param {PanoColumns} cols
 * @param {{south: number, west: number, north: number, east: number}} bounds
 * @param {function(number): boolean} accept
 * @returns {number[]}
 */
function idsInBounds(index, cols, bounds, accept) {
  const { order, cellStart, cellEnd } = index;
  const { lat, lon } = cols;
  const out = [];
  for (let c = 0; c < index.cellCount; c++) {
    const where = classifyCell(index, c, bounds);
    if (where < 0) continue;
    for (let i = cellStart[c]; i < cellEnd[c]; i++) {
      const id = order[i];
      if (!accept(id)) continue;
      if (where === 1 || inBounds(lat[id], lon[id], bounds)) out.push(id);
    }
  }
  return out;
}

// ── The wide view's squares ─────────────────────────────────────

/** Web Mercator's equator in metres (its sphere's radius is 6,378,137 m). */
const EQUATOR_M = 40075016.686;

/** A 256 px tile holds 2^7 squares a side when a square is 2 CSS px. */
const SQUARE_LEVELS = 7;

/**
 * Smallest a square may be on the ground, per provider, so that neighbouring
 * panoramas along a covered street land in touching squares and the street
 * stays a line. GSV's official panoramas are about 10 m apart; a census's are
 * a metre or two apart. Every registered provider needs a row.
 * docs/experiments/city-map-wide-view.md has the spacing behind both numbers;
 * KartaView's is the census value, unmeasured.
 */
const SQUARE_FLOOR_M = {
  gsv: 14,
  kartaview: 3.5,
  mapillary: 3.5,
  panoramax: 3.5,
};

/**
 * The slippy-map level whose cells are the squares at a zoom: 2 CSS px, or the
 * finest level still at least the provider's floor on the ground, whichever is
 * coarser. Never coarser than the tile itself.
 *
 * @example
 *   squareLevel(12, 40.44, "gsv"); // 19: 2 px
 *   squareLevel(16, 40.44, "gsv"); // 21: 14.5 m, 8 px
 *   squareLevel(16, 61.2, "gsv");  // 20: 18.4 m; level 21 would be 9.2 m
 *
 * @param {number} zoom - The tile zoom.
 * @param {number} lat - The city's latitude, one for the whole run.
 * @param {string} provider - Provider registry key.
 * @returns {number}
 */
function squareLevel(zoom, lat, provider) {
  const floor = SQUARE_FLOOR_M[provider];
  if (!(floor > 0)) throw new RangeError(`no square size for provider ${provider}`);
  const finest = Math.floor(Math.log2((EQUATOR_M * Math.cos((lat * Math.PI) / 180)) / floor));
  return Math.max(zoom, Math.min(zoom + SQUARE_LEVELS, finest));
}

/**
 * The predicate for "this pano is counted in the squares": the population,
 * plus the selected day's panos in the current imagery mode, so that a date
 * outside the year filter is still shown (as it is at street level, where a
 * selected date only ever adds).
 *
 * @param {PanoColumns} cols
 * @param {{officialOnly: boolean, year: ?number, day: ?number}} filter
 * @returns {function(number): boolean} id -> admitted
 */
function squaresFilter(cols, { officialOnly, year, day }) {
  const inPopulation = populationFilter(cols, { officialOnly, year });
  if (year == null || day == null) return inPopulation;
  const inMode = populationFilter(cols, { officialOnly, year: null });
  return (id) => inPopulation(id) || (cols.day[id] === day && inMode(id));
}

/**
 * Names what the squares show. The run's columns never change once loaded, so
 * equal keys mean equal squares and a map move needs no rebuild.
 *
 * @param {{officialOnly: boolean, year: ?number, day: ?number}} filter
 * @returns {string}
 */
function squaresKey({ officialOnly, year, day }) {
  return `${officialOnly}|${year}|${day}`;
}

/**
 * First index-cell whose Morton code is at least `code` (cellMorton ascends).
 *
 * @param {PanoIndex} index
 * @param {number} code
 * @returns {number}
 */
function firstCellFrom(index, code) {
  let lo = 0;
  let hi = index.cellCount;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (index.cellMorton[mid] < code) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

/**
 * Bin one map tile's admitted panos into squares: how many each holds, their
 * median capture year (the LOWER median, so it is always a year that occurs),
 * and whether any was captured on the selected day.
 *
 * A pano belongs to the square `mercatorCell` names, so tiles share no pano and
 * miss none, wherever the pano sits on an edge. Only the index cells under the
 * tile are walked: they are one contiguous run of Morton codes.
 *
 * @example
 *   const bins = binSquares(index, cols, { x: 284, y: 385, z: 10 }, 17, accept);
 *   bins.count[row * bins.side + col]; // panos in that square
 *
 * @param {PanoIndex} index
 * @param {PanoColumns} cols
 * @param {{x: number, y: number, z: number}} tile
 * @param {number} level - From squareLevel; >= tile.z.
 * @param {function(number): boolean} accept - From squaresFilter.
 * @param {?number} [day] - The selected day (dayNumber), or null.
 * @returns {{side: number, count: Uint32Array, year: Uint16Array, marked: Uint8Array}}
 *   Row by row from the north-west; `year` is 0 where `count` is.
 */
function binSquares(index, cols, { x, y, z }, level, accept, day = null) {
  const side = 2 ** (level - z);
  const cellsPerAxis = 2 ** level;
  const count = new Uint32Array(side * side);
  const year = new Uint16Array(side * side);
  const marked = new Uint8Array(side * side);

  const keyLevel = Math.min(z, index.level);
  const code = mortonEncode(x >> (z - keyLevel), y >> (z - keyLevel));
  const span = 4 ** (index.level - keyLevel);
  const first = firstCellFrom(index, code * span);
  const last = firstCellFrom(index, (code + 1) * span);
  const from = first < last ? index.cellStart[first] : 0;
  const to = first < last ? index.cellEnd[last - 1] : 0;

  const squareOf = new Uint32Array(to - from);
  const yearOf = new Uint16Array(to - from);
  let n = 0;
  for (let i = from; i < to; i++) {
    const id = index.order[i];
    if (!accept(id)) continue;
    const { u, v } = mercatorUnit(cols.lat[id], cols.lon[id]);
    const col = unitToCell(u, cellsPerAxis) - x * side;
    const row = unitToCell(v, cellsPerAxis) - y * side;
    if (col < 0 || row < 0 || col >= side || row >= side) continue;
    const square = row * side + col;
    squareOf[n] = square;
    yearOf[n++] = cols.year[id];
    count[square]++;
    if (day != null && cols.day[id] === day) marked[square] = 1;
  }

  // Group the years by square, then take each group's lower median.
  const next = new Uint32Array(side * side);
  for (let s = 1; s < next.length; s++) next[s] = next[s - 1] + count[s - 1];
  const grouped = new Uint16Array(n);
  for (let k = 0; k < n; k++) grouped[next[squareOf[k]]++] = yearOf[k];
  for (let s = 0; s < count.length; s++) {
    if (count[s] === 0) continue;
    const years = grouped.subarray(next[s] - count[s], next[s]);
    if (count[s] > 1) years.sort();
    year[s] = years[(count[s] - 1) >> 1];
  }
  return { side, count, year, marked };
}

/**
 * A box holding every indexed pano: the index cells' own edges.
 *
 * @param {PanoIndex} index - At least one pano.
 * @returns {{south: number, west: number, north: number, east: number}}
 */
function indexBounds(index) {
  const least = (edges) => edges.reduce((a, b) => Math.min(a, b));
  const most = (edges) => edges.reduce((a, b) => Math.max(a, b));
  return {
    south: least(index.cellSouth),
    west: least(index.cellWest),
    north: most(index.cellNorth),
    east: most(index.cellEast),
  };
}

/** Opacity of a square, and of one dimmed because it lacks the selected date. */
const SQUARE_ALPHA = 0.9;
const SQUARE_DIM_ALPHA = 0.2;

/**
 * One tile's squares as RGBA pixels, one pixel a square; an empty square is
 * transparent.
 *
 * @param {{side: number, count: Uint32Array, year: Uint16Array, marked: Uint8Array}} bins
 * @param {function(number): string} colorOf - Year -> "rgb(r, g, b)".
 * @param {boolean} dateSelected - Dim every square without a pano of the date.
 * @returns {Uint8ClampedArray} For `new ImageData(pixels, side, side)`.
 */
function squarePixels(bins, colorOf, dateSelected) {
  const pixels = new Uint8ClampedArray(4 * bins.count.length);
  const rgbOf = new Map();
  for (let s = 0; s < bins.count.length; s++) {
    if (bins.count[s] === 0) continue;
    const y = bins.year[s];
    if (!rgbOf.has(y)) rgbOf.set(y, colorOf(y).match(/\d+/g).map(Number));
    pixels.set(rgbOf.get(y), 4 * s);
    const alpha = dateSelected && !bins.marked[s] ? SQUARE_DIM_ALPHA : SQUARE_ALPHA;
    pixels[4 * s + 3] = Math.round(255 * alpha);
  }
  return pixels;
}

// ── The view planner ────────────────────────────────────────────

/**
 * The every-pano tier, once entered, is left only when the drawn area holds
 * more than this multiple of the budget. Without the band a few pixels of pan
 * across the threshold would swap every dot for squares and back, and
 * announce each swap. It holds only while the zoom is unchanged (planMapView).
 */
const TIER_LEAVE_FACTOR = 1.25;

/**
 * Words for the polite live region, said once per actual tier change.
 */
const TIER_ANNOUNCEMENTS = {
  complete: "Every panorama in view is now drawn.",
  overview: "Too many panoramas in view to draw each one: the map now shows squares colored by "
    + "median capture year. Zoom in to see each panorama.",
};

/**
 * The same words under a year filter, matching the legend's notice
 * (drawnNoticeText): the counts are then that year's panoramas only, so the
 * bare form would tell a screen-reader user every panorama is drawn while the
 * visible notice says "of this year" (PR #470 review 4).
 */
const TIER_ANNOUNCEMENTS_YEAR = {
  complete: "Every panorama of this year in view is now drawn.",
  overview: "Too many panoramas in view to draw each one: the map now shows squares where there "
    + "are panoramas of this year. Zoom in to see each panorama.",
};

/**
 * Whether what is drawn depends on the view at all. False exactly when the
 * city fits the budget or "Render all" is on: those take the pre-#77 path,
 * which draws the whole population and never counts a view.
 *
 * `populationSize` ignores the year filter. A year that fits the budget would
 * otherwise be thick dots while a bigger one is fine squares, and less imagery
 * would look like more.
 *
 * @param {{populationSize: number, budget: number, renderAll: boolean}} s
 * @returns {boolean}
 */
function isViewDependent({ populationSize, budget, renderAll }) {
  return !renderAll && populationSize > budget;
}

/**
 * Whether the previous plan's "complete" tier was earned by a view's count,
 * so the leave band (and a frozen tier) may hold it. Mode "all" is also
 * "complete", but it drew the whole population because the POPULATION fit
 * (or Render all), which says nothing about how many panos a view holds:
 * banding it would let a city of up to TIER_LEAVE_FACTOR × budget panos draw
 * every one at every zoom, depending only on history (PR #470 review 3).
 *
 * @example
 *   completeFromView({ mode: "view" });  // true
 *   completeFromView({ mode: "all" });   // false
 *   completeFromView(null);              // true: no history, trust prevTier
 *
 * @param {?Object} prevPlan - The plan the map shows now, or null.
 * @returns {boolean}
 */
function completeFromView(prevPlan) {
  if (prevPlan == null) return true;
  if (prevPlan.mode === "hidden") return prevPlan.completeFromView !== false;
  return prevPlan.mode !== "all";
}

/**
 * Decide what the pano layer draws. Pure: the expensive inputs are thunks, so
 * a plan only pays for what its branch needs, and a test can assert that the
 * under-cap path never counts a view.
 *
 * Tiers. "complete" means every population pano in the drawn area is a dot;
 * "overview" means the area holds too many, so the map shows squares instead.
 * Modes say how: "all" (the city fits, or Render all: draw the population
 * whole, the pre-#77 path), "view" (complete, from the view), "squares", and
 * "hidden" (the Panoramas layer is off: nothing is drawn and the tier is left
 * as it was, so turning it back on announces nothing).
 *
 * The tier rule, counted over the same padded bounds that are drawn, and over
 * every year whatever the year filter: enter "complete" at a count <= budget,
 * and once in it stay, while the zoom is unchanged, until the count passes
 * TIER_LEAVE_FACTOR × budget. A plan with
 * `freezeTier` (the move was a popup's own auto-pan) keeps the previous tier
 * whatever the count; it is not zoom-gated, since an auto-pan never zooms. Both hold
 * only a "complete" tier a VIEW earned (completeFromView): mode "all" is
 * "complete" too, but its population count says nothing about this view, so
 * after it the next view-dependent plan enters at the budget like a first one.
 * A view-dependent plan therefore draws at most TIER_LEAVE_FACTOR × budget
 * panos (plus the date's and the pin), and more than the budget only while
 * staying in a "complete" tier that a view holding at most the budget entered.
 * A zoom ends the band (issue #478): it exists so a small pan does not flicker,
 * and held across zooms it let a city of at most TIER_LEAVE_FACTOR × budget
 * panos draw every one at every zoom once a zoom-in had earned "complete". So a
 * plan at another zoom than the previous plan's enters at the budget. At ONE
 * zoom the band still holds by design: pan away until the drawn area holds at
 * most the budget, pan back, and the tier stays complete up to the band's limit
 * until the next zoom.
 *
 * A tier change is announced unless the freeze held the tier (then nothing
 * changed); a freeze the band rule refused is a real change and is announced.
 *
 * The selected capture date never decides the tier or narrows the set. Among
 * dots its panos are unioned in, as before #77, so the map cannot under-show
 * the date the chart reports, and city.js only dims the rest. Among squares it
 * adds no dot: city.js draws the squares holding it at full strength.
 *
 * An open popup's pano (`pinnedItem`) is kept drawn on EVERY re-plan, whatever
 * caused it (a move, a date, the flat toggle, Render all), because removing a
 * Leaflet marker closes its popup. It is dropped only when it has left the
 * population (`inPopulation` is false: a year or imagery mode that excludes
 * it), which is a filter the reader chose, and when the layer is off. It is the
 * only dot drawn among squares.
 *
 * Flat-only points are not pano dots and never enter `desired`; `flatShown`
 * is the flat layer's own switch and ignores the Panoramas layer.
 *
 * @example
 *   const plan = planMapView({
 *     budget: 40000, populationSize: 250000, renderAll: false,
 *     panosHidden: false, prevTier: "overview", freezeTier: false, flatOn: false,
 *     populationItems: () => all, countInView: () => 31000, viewItems: () => inView,
 *     dateItems: null, pinnedItem: null,
 *   });
 *   // plan.tier === "complete", plan.mode === "view",
 *   // plan.announce === "Every panorama in view is now drawn."
 *
 * @param {Object} s
 * @param {number} s.budget - Most dots drawn at once (RENDER_CAP).
 * @param {number} s.populationSize - Panos in the current mode, of ANY year.
 * @param {boolean} s.renderAll - The legend's "Render all" override.
 * @param {boolean} s.panosHidden - The Panoramas layer is off.
 * @param {?string} s.prevTier - The previous plan's tier, or null at first.
 * @param {number} [s.zoom] - The map's zoom now; the leave band holds only
 *   while it equals the previous plan's.
 * @param {boolean} s.freezeTier - Keep prevTier (a popup auto-pan moved the map).
 * @param {boolean} s.flatOn - The flat-only toggle.
 * @param {function(): Iterable} s.populationItems - The mode's and year's panos.
 * @param {function(): number} s.countInView - The mode's panos in the drawn
 *   area, of ANY year.
 * @param {function(): Iterable} s.viewItems - The mode's and year's panos in
 *   the drawn area.
 * @param {?function(): Iterable} s.dateItems - The selected date's in-mode
 *   panos, or null when no date is selected.
 * @param {*} [s.pinnedItem] - An open popup's pano, kept drawn; or null.
 * @param {function(*): boolean} [s.inPopulation] - Whether the pinned pano is
 *   still in the population (mode and year); absent = always.
 * @param {?Object} [s.prevPlan] - The plan the map shows now, or null.
 * @param {boolean} [s.yearFiltered] - A year filter is active; picks the
 *   announcement's wording (TIER_ANNOUNCEMENTS_YEAR), never the tier.
 * @returns {{mode: string, tier: ?string, desired: Set, inViewCount: ?number,
 *   announce: ?string, flatShown: boolean, zoom: (number|undefined),
 *   completeFromView?: boolean}} A "hidden" plan carries `completeFromView` and
 *   `zoom` from the plan it hid, not from the view it was made on (a date
 *   click re-plans while the layer is off, a move does not), so turning the
 *   layer back on keeps the band only at the zoom that earned it.
 */
function planMapView(s) {
  const flatShown = Boolean(s.flatOn);
  const fromView = completeFromView(s.prevPlan);
  if (s.panosHidden) {
    return {
      mode: "hidden", tier: s.prevTier, desired: new Set(), inViewCount: null, announce: null,
      flatShown, completeFromView: fromView, zoom: s.prevPlan ? s.prevPlan.zoom : s.zoom,
    };
  }

  let mode;
  let tier;
  let inViewCount = null;
  if (!isViewDependent(s)) {
    mode = "all";
    tier = "complete";
  } else {
    inViewCount = s.countInView();
    const sameZoom = s.prevPlan == null || s.prevPlan.zoom === s.zoom;
    const viewComplete = s.prevTier === "complete" && fromView && sameZoom;
    if (s.freezeTier && s.prevTier && (s.prevTier !== "complete" || fromView)) {
      tier = s.prevTier;
    } else {
      const limit = viewComplete ? Math.floor(s.budget * TIER_LEAVE_FACTOR) : s.budget;
      tier = inViewCount <= limit ? "complete" : "overview";
    }
    mode = tier === "complete" ? "view" : "squares";
  }

  const desired = new Set(
    mode === "all" ? s.populationItems() : mode === "view" ? s.viewItems() : []
  );
  if (mode !== "squares" && s.dateItems) for (const item of s.dateItems()) desired.add(item);
  if (s.pinnedItem != null && (!s.inPopulation || s.inPopulation(s.pinnedItem))) {
    desired.add(s.pinnedItem);
  }

  // A freeze that held the tier leaves tier === prevTier, so it is never
  // announced; one completeFromView refused changed what is drawn, and is.
  const changed = s.prevTier != null && tier !== s.prevTier;
  return {
    mode,
    tier,
    desired,
    inViewCount,
    announce: changed ? (s.yearFiltered ? TIER_ANNOUNCEMENTS_YEAR : TIER_ANNOUNCEMENTS)[tier] : null,
    flatShown,
    zoom: s.zoom,
  };
}

/**
 * The legend's line about what the pano layer is drawing, true in every
 * state. Shown only for a city over RENDER_CAP (city.js decides that).
 *
 * @example
 *   drawnNoticeText({ mode: "squares", population: 250000, visible: null, yearFiltered: false });
 *   // "Showing all 250,000 dated panoramas as squares colored by their median
 *   //  capture year. Zoom in to see each one."
 *
 * @param {Object} s
 * @param {string} s.mode - A plan's mode.
 * @param {number} s.population - Panos in the current mode and year.
 * @param {?number} s.visible - Population panos inside the visible map (not
 *   the padded drawn area), for the "view" mode.
 * @param {boolean} s.yearFiltered - A year filter is active.
 * @param {boolean} [s.renderAll]
 * @param {boolean} [s.dateSelected] - A capture date is selected; said among
 *   squares only, where it dims the others.
 * @param {boolean} [s.overStreets] - The squares lie over the lines of the
 *   streets with imagery, hiding their colors.
 * @returns {string}
 */
function drawnNoticeText(s) {
  const f = (v) => Number(v).toLocaleString();
  const ofYear = s.yearFiltered ? " of this year" : "";
  if (s.mode === "hidden") return "Panoramas are hidden (the Panoramas layer is off).";
  if (s.renderAll) return `Drawing all ${f(s.population)} panoramas; this can be slow.`;
  if (s.mode === "all") return `Showing all ${f(s.population)} panoramas${ofYear}.`;
  if (s.mode === "view") {
    return `Showing all ${f(s.visible)} panorama${s.visible === 1 ? "" : "s"}${ofYear} in view.`;
  }
  // No threshold is quoted: the tier is counted over the drawn area (the view
  // plus a margin) with hysteresis, so "N or fewer in view" would be false for
  // a view holding fewer than N that still shows squares.
  const meaning = s.yearFiltered ? "" : " colored by their median capture year";
  const date = s.dateSelected ? "The brighter squares hold the selected date. " : "";
  const streets = s.overStreets
    ? "The squares cover the streets with imagery: turn off Panoramas to see those streets' colors. " : "";
  return `Showing all ${f(s.population)} dated panoramas${ofYear} as squares${meaning}. `
    + `${date}${streets}Zoom in to see each one.`;
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    MERCATOR_MAX_LAT,
    INDEX_MAX_LEVEL,
    INDEX_MIN_LEVEL,
    TIER_LEAVE_FACTOR,
    TIER_ANNOUNCEMENTS,
    TIER_ANNOUNCEMENTS_YEAR,
    mercatorCell,
    cellBounds,
    mortonEncode,
    mortonDecode,
    createPanoColumns,
    dayNumber,
    populationFilter,
    populationIds,
    idsOnDay,
    createModeTally,
    POPUP_ROW_FIELDS,
    createPanoDetails,
    SQUARE_FLOOR_M,
    SQUARE_ALPHA,
    SQUARE_DIM_ALPHA,
    squareLevel,
    squaresFilter,
    squaresKey,
    binSquares,
    squarePixels,
    indexBounds,
    indexLayout,
    buildPanoIndex,
    indexCellOf,
    indexByteLength,
    countPerCell,
    countInBounds,
    idsInBounds,
    isViewDependent,
    completeFromView,
    planMapView,
    drawnNoticeText,
  };
}
