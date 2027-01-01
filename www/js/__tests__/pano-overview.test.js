// Offline unit tests for pano-overview.js — what the city map draws of a city
// over the render cap (issue #77): the slippy-map cell math, the spatial index,
// the exact in-view count and id set, the wide view's squares, and the pure view
// planner. Run with
// `node --test "js/__tests__/**/*.test.js"` — no network, no Leaflet, no DOM.
//
// The planner is where the fast, blocking suite protects this feature: the
// e2e job is advisory, so the tier rule, its hysteresis, the Panoramas and
// flat-only switches and the date semantics are all pinned here.

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const {
  TIER_LEAVE_FACTOR,
  TIER_ANNOUNCEMENTS,
  TIER_ANNOUNCEMENTS_YEAR,
  mercatorCell,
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
} = require("../pano-overview.js");
const { PROVIDERS, getColor } = require("../streetscape-utils.js");

// --- helpers ------------------------------------------------------------------

/** Seeded PRNG (mulberry32), so every random case is reproducible. */
function rng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/**
 * Columns of `n` seeded points uniformly inside a box, with years 2008..2025
 * and roughly a third of them non-official.
 */
function seededColumns(n, { south, west, north, east }, seed) {
  const r = rng(seed);
  const cols = createPanoColumns(4);
  for (let i = 0; i < n; i++) {
    cols.push(
      south + (north - south) * r(),
      west + (east - west) * r(),
      2008 + Math.floor(r() * 18),
      r() > 0.33
    );
  }
  return cols.finish();
}

function bruteIds(cols, bounds, accept) {
  const out = [];
  for (let id = 0; id < cols.length; id++) {
    const la = cols.lat[id];
    const lo = cols.lon[id];
    if (accept(id) && la >= bounds.south && la <= bounds.north && lo >= bounds.west && lo <= bounds.east) {
      out.push(id);
    }
  }
  return out;
}

/** A random sub-box of `box`, sometimes reaching past it. */
function randomView(r, { south, west, north, east }) {
  const dLat = north - south;
  const dLon = east - west;
  const a = south - 0.1 * dLat + 1.2 * dLat * r();
  const b = south - 0.1 * dLat + 1.2 * dLat * r();
  const c = west - 0.1 * dLon + 1.2 * dLon * r();
  const d = west - 0.1 * dLon + 1.2 * dLon * r();
  return { south: Math.min(a, b), north: Math.max(a, b), west: Math.min(c, d), east: Math.max(c, d) };
}

// A city-sized box straddling a zoom-8 tile CORNER (x 42|43, y 90|91), so a
// coarse cell boundary runs through it in both directions.
const Z8_CORNER_LON = (43 / 256) * 360 - 180;
const Z8_CORNER_LAT = (Math.atan(Math.sinh(Math.PI * (1 - (2 * 91) / 256))) * 180) / Math.PI;
const STRADDLING_CITY = {
  south: Z8_CORNER_LAT - 0.15,
  north: Z8_CORNER_LAT + 0.12,
  west: Z8_CORNER_LON - 0.2,
  east: Z8_CORNER_LON + 0.17,
};

const FILTERS = [
  { officialOnly: false, year: null },
  { officialOnly: true, year: null },
  { officialOnly: false, year: 2019 },
  { officialOnly: true, year: 2012 },
];

// --- cell math ------------------------------------------------------------------

test("mercatorCell matches the committed golden (the Python tile math) at every level", () => {
  const golden = JSON.parse(fs.readFileSync(path.join(__dirname, "pano-cell-golden.json"), "utf8"));
  assert.ok(golden.entries.length >= 50);
  for (const e of golden.entries) {
    for (const [level, [x, y]] of Object.entries(e.cells)) {
      assert.deepEqual(mercatorCell(e.lat, e.lon, Number(level)), { x, y }, `${e.name} at level ${level}`);
    }
  }
});

test("mercatorCell keeps x and y inside 0..2^z-1 at the poles and the antimeridian", () => {
  for (let z = 0; z <= 22; z++) {
    const n = 2 ** z;
    for (const lat of [90, 89.999, 89, 85.06, -85.06, -89, -90]) {
      for (const lon of [-180, 0, 179.9999999, 180]) {
        const { x, y } = mercatorCell(lat, lon, z);
        assert.ok(Number.isInteger(x) && x >= 0 && x < n, `x ${x} at z${z}, (${lat}, ${lon})`);
        assert.ok(Number.isInteger(y) && y >= 0 && y < n, `y ${y} at z${z}, (${lat}, ${lon})`);
      }
    }
    // North is row 0 and south the last row, as Leaflet numbers tiles.
    assert.equal(mercatorCell(89, 10, z).y, 0);
    assert.equal(mercatorCell(-89, 10, z).y, n - 1);
  }
});

test("Morton codes round-trip and keep x and y apart", () => {
  const r = rng(3);
  for (let i = 0; i < 2000; i++) {
    const x = Math.floor(r() * 65536);
    const y = Math.floor(r() * 65536);
    const code = mortonEncode(x, y);
    assert.ok(code >= 0 && code < 2 ** 32);
    assert.deepEqual(mortonDecode(code), { x, y });
  }
  assert.equal(mortonEncode(1, 0), 1);
  assert.equal(mortonEncode(0, 1), 2);
});

// --- the index ------------------------------------------------------------------

test("indexLayout keeps every packed sort key exact in a Float64", () => {
  assert.deepEqual(indexLayout(60000), { level: 16, idBits: 16, packed: true });
  assert.deepEqual(indexLayout(2 ** 20), { level: 16, idBits: 20, packed: true });
  assert.deepEqual(indexLayout(2 ** 20 + 1), { level: 15, idBits: 21, packed: true });
  assert.deepEqual(indexLayout(2 ** 22 + 1), { level: 14, idBits: 23, packed: true });
  assert.deepEqual(indexLayout(2 ** 24), { level: 14, idBits: 24, packed: true });
  assert.deepEqual(indexLayout(2 ** 24 + 1), { level: 14, idBits: 25, packed: false });
  for (let n = 2; n < 2 ** 26; n = Math.ceil(n * 1.7)) {
    const { level, idBits, packed } = indexLayout(n);
    assert.ok(2 ** idBits >= n, `ids fit at n=${n}`);
    if (packed) assert.ok(2 * level + idBits <= 52, `key exact at n=${n}`);
  }
});

test("every point's index cell IS the slippy-map cell, at every level down to 0", () => {
  // The review's C1: an origin-relative code makes coarse cells that straddle
  // real tiles. Asserting actual coordinates (not parent/child sums) is what
  // makes an x/y transposition fail here.
  for (const [box, seed] of [[STRADDLING_CITY, 11], [{ south: 47.4, north: 47.8, west: -122.5, east: -122.1 }, 12]]) {
    const cols = seededColumns(3000, box, seed);
    const index = buildPanoIndex(cols);
    assert.equal(index.level, 16);
    for (let id = 0; id < cols.length; id++) {
      for (let level = index.level; level >= 0; level--) {
        assert.deepEqual(indexCellOf(index, id, level), mercatorCell(cols.lat[id], cols.lon[id], level));
      }
    }
  }
  // ...and the straddling city really does straddle the zoom-8 corner.
  const cols = seededColumns(3000, STRADDLING_CITY, 11);
  const index = buildPanoIndex(cols);
  const z8 = new Set();
  for (let id = 0; id < cols.length; id++) {
    const { x, y } = indexCellOf(index, id, 8);
    z8.add(`${x},${y}`);
  }
  assert.deepEqual([...z8].sort(), ["42,90", "42,91", "43,90", "43,91"]);
});

test("the index orders points by cell then id, and the comparator fallback agrees", () => {
  const cols = seededColumns(5000, STRADDLING_CITY, 21);
  const packed = buildPanoIndex(cols);
  const fallback = buildPanoIndex(cols, { forceComparatorSort: true });
  assert.deepEqual(Array.from(fallback.order), Array.from(packed.order));
  for (let i = 1; i < packed.order.length; i++) {
    const a = packed.order[i - 1];
    const b = packed.order[i];
    assert.ok(packed.morton[a] < packed.morton[b] || (packed.morton[a] === packed.morton[b] && a < b));
  }
  // Each cell's range holds exactly the points of that cell.
  let covered = 0;
  for (let c = 0; c < packed.cellCount; c++) {
    for (let i = packed.cellStart[c]; i < packed.cellEnd[c]; i++) {
      assert.equal(packed.morton[packed.order[i]], packed.cellMorton[c]);
      covered++;
    }
  }
  assert.equal(covered, cols.length);
  assert.ok(indexByteLength(packed) >= 8 * cols.length);
});

test("countInBounds equals a brute-force count on random views, under every filter", () => {
  const cols = seededColumns(8000, STRADDLING_CITY, 31);
  const index = buildPanoIndex(cols);
  const r = rng(32);
  for (const filter of FILTERS) {
    const accept = populationFilter(cols, filter);
    const counts = countPerCell(index, accept);
    for (let k = 0; k < 150; k++) {
      const view = randomView(r, STRADDLING_CITY);
      assert.equal(countInBounds(index, cols, counts, view, accept), bruteIds(cols, view, accept).length,
        `${JSON.stringify(filter)} ${JSON.stringify(view)}`);
    }
    // The whole extent counts every admitted point.
    const all = { south: -90, north: 90, west: -180, east: 180 };
    assert.equal(countInBounds(index, cols, counts, all, accept), bruteIds(cols, all, accept).length);
  }
});

test("idsInBounds is exactly the points in view, edges included", () => {
  const cols = seededColumns(6000, STRADDLING_CITY, 41);
  const index = buildPanoIndex(cols);
  const r = rng(42);
  const accept = populationFilter(cols, { officialOnly: false, year: null });
  for (let k = 0; k < 150; k++) {
    const view = randomView(r, STRADDLING_CITY);
    assert.deepEqual(idsInBounds(index, cols, view, accept).sort((a, b) => a - b), bruteIds(cols, view, accept));
  }
  // A view whose every edge passes exactly through a pano: Leaflet's bounds
  // are inclusive, so those four panos are in view and must be drawn.
  const ids = [7, 99, 1234, 4321];
  const view = {
    south: Math.min(...ids.map((i) => cols.lat[i])),
    north: Math.max(...ids.map((i) => cols.lat[i])),
    west: Math.min(...ids.map((i) => cols.lon[i])),
    east: Math.max(...ids.map((i) => cols.lon[i])),
  };
  const got = new Set(idsInBounds(index, cols, view, accept));
  for (const i of ids) assert.ok(got.has(i), `edge pano ${i} missed`);
  assert.deepEqual([...got].sort((a, b) => a - b), bruteIds(cols, view, accept));
});

test("a pano Mercator cannot place is still counted where it really is", () => {
  // Latitude 88 lands in row 0, whose box ends at ~85.05; longitude 180 lands
  // in the last column. Such a cell's box does not bound its points, so it
  // must be walked point by point, never summed or skipped whole.
  const cols = createPanoColumns();
  cols.push(88, 10, 2020, true);
  cols.push(85.04, 10.001, 2020, true);
  cols.push(-88, 10, 2020, true);
  cols.push(10, 180, 2020, true);
  cols.push(10.0001, 179.99999, 2020, true);
  const c = cols.finish();
  const index = buildPanoIndex(c);
  const accept = populationFilter(c, { officialOnly: false, year: null });
  const counts = countPerCell(index, accept);
  for (const view of [
    { south: 80, north: 86, west: 9, east: 11 },
    { south: 87, north: 89, west: 9, east: 11 },
    { south: -89, north: -87, west: 9, east: 11 },
    { south: 9, north: 11, west: 179, east: 179.999999 },
    { south: 9, north: 11, west: 179, east: 180 },
  ]) {
    const want = bruteIds(c, view, accept);
    assert.equal(countInBounds(index, c, counts, view, accept), want.length, JSON.stringify(view));
    assert.deepEqual(idsInBounds(index, c, view, accept).sort((a, b) => a - b), want, JSON.stringify(view));
  }
});

test("populationFilter is the mode and year rule", () => {
  const cols = seededColumns(500, STRADDLING_CITY, 51);
  for (const { officialOnly, year } of FILTERS) {
    const accept = populationFilter(cols, { officialOnly, year });
    for (let id = 0; id < cols.length; id++) {
      const want = (!officialOnly || cols.official[id] === 1) && (year == null || cols.year[id] === year);
      assert.equal(accept(id), want);
    }
  }
});

// --- the wide view's squares -------------------------------------------------------

/** A square's side on the ground at a latitude, from the projection itself. */
const squareMetres = (level, lat) => (2 * Math.PI * 6378137 * Math.cos((lat * Math.PI) / 180)) / 2 ** level;

/** Columns of [lat, lon, year, official, day] rows. */
function columnsOf(rows) {
  const cols = createPanoColumns(2);
  for (const row of rows) cols.push(...row);
  return cols.finish();
}

const EVERY = { officialOnly: false, year: null, day: null };

test("squareLevel: 2 px squares, floored in ground metres at the city's latitude, for every provider", () => {
  assert.deepEqual(Object.keys(SQUARE_FLOOR_M).sort(), Object.keys(PROVIDERS).sort());
  for (const provider of Object.keys(PROVIDERS)) {
    const floor = SQUARE_FLOOR_M[provider];
    assert.ok(floor > 0, provider);
    for (const lat of [0, 40.44, 42.8, 43.1, 60, -61.2]) {
      for (let zoom = 3; zoom <= 19; zoom++) {
        const level = squareLevel(zoom, lat, provider);
        assert.ok(level >= zoom && level <= zoom + 7, `${provider} z${zoom}: ${level}`);
        const at = `${provider} at ${lat}, z${zoom}`;
        // On the ground: never under the floor (unless the tile itself is)...
        assert.ok(level === zoom || squareMetres(level, lat) >= floor, at);
        // ...and never coarser than it has to be: a finer level breaks one rule.
        assert.ok(level === zoom + 7 || squareMetres(level + 1, lat) < floor, at);
      }
    }
  }
  // Spelled out. The same zoom and provider differ by latitude: level 21 is
  // 14.5 m in Pittsburgh, but 13.9 m at 43.3 N and 9.2 m in Anchorage.
  assert.equal(squareLevel(12, 40.44, "gsv"), 19);
  assert.equal(squareLevel(16, 40.44, "gsv"), 21);
  assert.equal(squareLevel(16, 43.3, "gsv"), 20);
  assert.equal(squareLevel(16, 61.2, "gsv"), 20);
  assert.equal(squareLevel(17, 42.35, "mapillary"), 23);
  // Past the floor's own level a square is a whole tile, never more than one.
  assert.equal(squareLevel(22, 40.44, "gsv"), 22);
  assert.throws(() => squareLevel(12, 40, "nobody"), RangeError);
});

test("binSquares: tiles covering a city hold every admitted pano once, in the square mercatorCell names", () => {
  const box = STRADDLING_CITY;
  const seeded = seededColumns(3000, box, 77);
  const rows = [];
  for (let id = 0; id < seeded.length; id++) {
    rows.push([seeded.lat[id], seeded.lon[id], seeded.year[id], seeded.official[id] === 1]);
  }
  // Panos exactly on tile edges: whole columns of a zoom-12 tile lie on dyadic
  // longitudes, which the projection reproduces exactly.
  for (let k = 0; k < 8; k++) {
    rows.push([Z8_CORNER_LAT + 0.01 * k, ((43 * 16 + k) / 4096) * 360 - 180, 2015, true]);
  }
  const cols = columnsOf(rows);
  const index = buildPanoIndex(cols);
  // Zooms on both sides of the index level (16), where a tile is one of an
  // index cell's descendants rather than its ancestor.
  for (const [z, level] of [[9, 16], [12, 19], [17, 19]]) {
    for (const filter of FILTERS) {
      const accept = squaresFilter(cols, { ...filter, day: null });
      const want = new Map();
      const tiles = new Map();
      let population = 0;
      for (let id = 0; id < cols.length; id++) {
        if (!accept(id)) continue;
        population++;
        const { x, y } = mercatorCell(cols.lat[id], cols.lon[id], level);
        want.set(`${x},${y}`, (want.get(`${x},${y}`) ?? 0) + 1);
        // Every tile that touches the pano, so a double count would show.
        const t = mercatorCell(cols.lat[id], cols.lon[id], z);
        for (const dx of [-1, 0]) for (const dy of [-1, 0]) {
          tiles.set(`${t.x + dx},${t.y + dy}`, { x: t.x + dx, y: t.y + dy, z });
        }
      }
      let total = 0;
      const got = new Map();
      for (const tile of tiles.values()) {
        const bins = binSquares(index, cols, tile, level, accept);
        assert.equal(bins.side, 2 ** (level - z));
        bins.count.forEach((k, s) => {
          if (!k) return;
          total += k;
          got.set(`${tile.x * bins.side + (s % bins.side)},${tile.y * bins.side + Math.floor(s / bins.side)}`, k);
        });
      }
      const what = `z${z} ${JSON.stringify(filter)}`;
      assert.equal(total, population, what);
      assert.deepEqual([...got].sort(), [...want].sort(), what);
    }
  }
});

test("binSquares: a square's year is the lower median of its panos, any year at all", () => {
  const yearsAt = (years) => {
    const cols = columnsOf(years.map((y) => [40.44, -80, y, true]));
    const tile = { ...mercatorCell(40.44, -80, 12), z: 12 };
    const bins = binSquares(buildPanoIndex(cols), cols, tile, 19, () => true);
    const lit = [...bins.count.keys()].filter((s) => bins.count[s]);
    assert.equal(lit.length, 1);
    assert.equal(bins.count[lit[0]], years.length);
    assert.equal(bins.year.filter((y) => y).length, 1, "an empty square has no year");
    return bins.year[lit[0]];
  };
  assert.equal(yearsAt([2010, 2020, 2020]), 2020);
  assert.equal(yearsAt([2024, 2010, 2011]), 2011); // neither newest, mean nor first
  assert.equal(yearsAt([2020, 2010]), 2010);
  assert.equal(yearsAt([1987]), 1987);
  assert.equal(yearsAt([2044, 2044, 2008]), 2044);
});

test("squaresFilter: the selected day joins the year's panos, in the imagery mode only", () => {
  const cols = columnsOf([
    [40, -80, 2019, true, 20190704],
    [40, -80, 2022, true, 20220501],
    [40, -80, 2022, false, 20220501],
    [40, -80, 2022, true, 20220502],
  ]);
  const admitted = (filter) => [0, 1, 2, 3].filter(squaresFilter(cols, filter));
  assert.deepEqual(admitted({ officialOnly: true, year: 2019, day: 20220501 }), [0, 1]);
  assert.deepEqual(admitted({ officialOnly: false, year: 2019, day: 20220501 }), [0, 1, 2]);
  assert.deepEqual(admitted({ officialOnly: true, year: 2019, day: null }), [0]);
  // With no year filter a date narrows nothing.
  assert.deepEqual(admitted({ officialOnly: true, year: null, day: 20220501 }), [0, 1, 3]);
});

test("squaresKey changes with the mode, the year and the date, and not otherwise", () => {
  const base = { officialOnly: true, year: null, day: null };
  const keys = [
    base, { ...base, officialOnly: false }, { ...base, year: 2019 }, { ...base, year: 2020 },
    { ...base, day: 20190704 }, { ...base, day: 20190705 }, { ...base, year: 2019, day: 20190704 },
  ].map(squaresKey);
  assert.equal(new Set(keys).size, keys.length);
  assert.equal(squaresKey({ ...base }), squaresKey(base));
});

test("squarePixels: the median year's colour; a date dims every square that lacks it", () => {
  // Three squares apart in one tile: 2012; 2020 with the date; 2020 without.
  const day = dayNumber(new Date(2020, 4, 1));
  assert.equal(day, 20200501);
  const cols = columnsOf([
    [40.44, -80.00, 2012, true, 20120501],
    [40.44, -79.98, 2020, true, day],
    [40.44, -79.98, 2020, true, 20200502],
    [40.44, -79.96, 2020, true, 20200502],
  ]);
  const tile = { ...mercatorCell(40.44, -80, 10), z: 10 };
  const bins = binSquares(buildPanoIndex(cols), cols, tile, 17, squaresFilter(cols, EVERY), day);
  const lit = [...bins.count.keys()].filter((s) => bins.count[s]).sort((a, b) => a % bins.side - (b % bins.side));
  assert.equal(lit.length, 3);
  const colorOf = (y) => getColor(2026 - y, "gsv");
  const full = Math.round(255 * SQUARE_ALPHA);
  const dim = Math.round(255 * SQUARE_DIM_ALPHA);
  assert.ok(dim < full / 2);
  const rgb = (y) => colorOf(y).match(/\d+/g).map(Number);
  const at = (pixels, s) => [...pixels.subarray(4 * s, 4 * s + 4)];
  const plain = squarePixels(bins, colorOf, false);
  assert.deepEqual(lit.map((s) => at(plain, s)), [[...rgb(2012), full], [...rgb(2020), full], [...rgb(2020), full]]);
  const dated = squarePixels(bins, colorOf, true);
  assert.deepEqual(lit.map((s) => at(dated, s)), [[...rgb(2012), dim], [...rgb(2020), full], [...rgb(2020), dim]]);
  // Nothing else is painted, in either.
  for (const pixels of [plain, dated]) {
    assert.equal(pixels.filter((v, i) => i % 4 === 3 && v > 0).length, 3);
  }
});

// --- the view planner -------------------------------------------------------------

const BUDGET = 40000;
const LEAVE = Math.floor(BUDGET * TIER_LEAVE_FACTOR);

/** A planner state whose thunks return tagged arrays; overrides win. */
function state(overrides = {}) {
  return {
    budget: BUDGET,
    populationSize: 250000,
    renderAll: false,
    panosHidden: false,
    prevTier: "overview",
    freezeTier: false,
    flatOn: false,
    populationItems: () => ["p1", "p2", "p3"],
    countInView: () => 1000,
    viewItems: () => ["v1", "v2", "v3", "v4"],
    dateItems: null,
    pinnedItem: null,
    ...overrides,
  };
}

const boom = (what) => () => {
  throw new Error(`${what} must not be called`);
};

test("planner: a city at or under the budget takes the pre-#77 path and never counts a view", () => {
  for (const populationSize of [0, 1, 39999, BUDGET]) {
    const plan = planMapView(state({
      populationSize,
      prevTier: null,
      countInView: boom("countInView"),
      viewItems: boom("viewItems"),
    }));
    assert.equal(plan.mode, "all");
    assert.equal(plan.tier, "complete");
    assert.deepEqual([...plan.desired], ["p1", "p2", "p3"]);
    assert.equal(plan.announce, null);
    assert.equal(isViewDependent({ populationSize, budget: BUDGET, renderAll: false }), false);
  }
  assert.equal(isViewDependent({ populationSize: BUDGET + 1, budget: BUDGET, renderAll: false }), true);
  // "Render all" is the same whole-population path, whatever the size.
  const all = planMapView(state({ renderAll: true, countInView: boom("countInView") }));
  assert.equal(all.mode, "all");
  assert.equal(isViewDependent({ populationSize: 10 ** 7, budget: BUDGET, renderAll: true }), false);
});

test("planner: a view within the budget draws every pano in it", () => {
  for (const count of [0, 1, BUDGET]) {
    const plan = planMapView(state({ countInView: () => count }));
    assert.equal(plan.mode, "view");
    assert.equal(plan.tier, "complete");
    assert.equal(plan.inViewCount, count);
    assert.deepEqual([...plan.desired], ["v1", "v2", "v3", "v4"]);
  }
  const over = planMapView(state({ countInView: () => BUDGET + 1 }));
  assert.equal(over.mode, "squares");
  assert.equal(over.tier, "overview");
  assert.equal(over.desired.size, 0);
});

test("planner: hysteresis — enter at the budget, stay through the band, leave above it", () => {
  // Enter: from the sample, only at <= budget.
  assert.equal(planMapView(state({ prevTier: "overview", countInView: () => BUDGET })).tier, "complete");
  assert.equal(planMapView(state({ prevTier: "overview", countInView: () => BUDGET + 1 })).tier, "overview");
  // Stay: once complete, anywhere in the band.
  for (const count of [BUDGET + 1, Math.floor(BUDGET * 1.1), LEAVE]) {
    const plan = planMapView(state({ prevTier: "complete", countInView: () => count }));
    assert.equal(plan.tier, "complete", `count ${count}`);
    assert.equal(plan.announce, null);
  }
  // Leave: only above 1.25 x budget.
  const left = planMapView(state({ prevTier: "complete", countInView: () => LEAVE + 1 }));
  assert.equal(left.tier, "overview");
  assert.equal(LEAVE, 50000);
});

test("planner: a 'complete' from mode all earns no band — the view re-enters at the budget", () => {
  // PR #470 review 3: a 45,000-pano city whose smaller imagery mode fits the
  // budget is drawn whole there (mode "all", tier "complete"), as it is under
  // Render all; leaving either must not then hold 45,000 dots in the band.
  const size = 45000;
  const all = planMapView(state({ populationSize: BUDGET - 1, prevTier: "overview" }));
  assert.equal(all.mode, "all");
  assert.equal(all.tier, "complete");
  assert.equal(completeFromView(all), false);
  const back = planMapView(state({
    populationSize: size, prevTier: all.tier, prevPlan: all, countInView: () => size,
  }));
  assert.equal(back.tier, "overview");
  assert.equal(back.mode, "squares");
  assert.equal(back.announce, TIER_ANNOUNCEMENTS.overview);
  // Render all off, the same.
  const renderAll = planMapView(state({ populationSize: size, renderAll: true }));
  const capped = planMapView(state({
    populationSize: size, prevTier: renderAll.tier, prevPlan: renderAll, countInView: () => size,
  }));
  assert.equal(capped.tier, "overview");
  // A frozen tier (a popup's auto-pan) holds no "all"-earned "complete" either.
  const frozen = planMapView(state({
    populationSize: size, prevTier: "complete", prevPlan: all, freezeTier: true, countInView: () => size,
  }));
  assert.equal(frozen.tier, "overview");
  // The freeze was refused, so what is drawn changed: that is announced.
  assert.equal(frozen.announce, TIER_ANNOUNCEMENTS.overview);
  // The band still holds a "complete" the view earned...
  const entered = planMapView(state({ populationSize: size, prevTier: "overview", countInView: () => BUDGET }));
  assert.equal(entered.mode, "view");
  assert.equal(completeFromView(entered), true);
  const held = planMapView(state({
    populationSize: size, prevTier: entered.tier, prevPlan: entered, countInView: () => size,
  }));
  assert.equal(held.tier, "complete");
  assert.equal(held.announce, null);
  // ...and turning the Panoramas layer off and on keeps or withholds it as before.
  for (const [prev, want] of [[all, "overview"], [entered, "complete"]]) {
    const hidden = planMapView(state({ panosHidden: true, prevTier: prev.tier, prevPlan: prev }));
    const shown = planMapView(state({
      populationSize: size, prevTier: hidden.tier, prevPlan: hidden, countInView: () => size,
    }));
    assert.equal(shown.tier, want, `after ${prev.mode}`);
  }
});

test("planner: the band holds only while the zoom is unchanged", () => {
  // Issue #478: a zoom-in earned "complete" on a 45,000-pano city, and the band
  // then drew every one of its panos at every zoom for the rest of the session.
  const entered = planMapView(state({ prevTier: "overview", zoom: 16, countInView: () => BUDGET }));
  assert.equal(entered.tier, "complete");
  assert.equal(entered.zoom, 16);
  const next = (zoom, count) => planMapView(state({
    prevTier: entered.tier, prevPlan: entered, zoom, countInView: () => count,
  }));
  // Same zoom (a pan): the band, as before.
  const panned = next(16, LEAVE);
  assert.equal(panned.tier, "complete");
  assert.equal(panned.announce, null);
  // Zoomed out: the budget, and the change is said.
  const out = next(15, LEAVE);
  assert.equal(out.tier, "overview");
  assert.equal(out.announce, TIER_ANNOUNCEMENTS.overview);
  assert.equal(out.zoom, 15);
  // Zoomed out to a view that still fits the budget: nothing to leave.
  assert.equal(next(15, BUDGET).tier, "complete");
  // Zoomed in is a zoom too.
  assert.equal(next(17, LEAVE).tier, "overview");
  // The freeze is not zoom-gated: a frozen plan keeps the tier whatever its zoom.
  assert.equal(planMapView(state({
    prevTier: entered.tier, prevPlan: entered, zoom: 15, freezeTier: true, countInView: () => LEAVE,
  })).tier, "complete");
});

test("planner: a hidden plan carries the zoom of the plan it hid", () => {
  // Moves are not planned while the Panoramas layer is off, but a date click
  // is, so the current zoom must not be recorded as the one that earned the tier.
  const entered = planMapView(state({ prevTier: "overview", zoom: 16, countInView: () => BUDGET }));
  const hide = (prev) => planMapView(state({
    panosHidden: true, prevTier: prev.tier, prevPlan: prev, zoom: 12,
  }));
  const hidden = hide(hide(entered));
  assert.equal(hidden.mode, "hidden");
  const show = (zoom) => planMapView(state({
    prevTier: hidden.tier, prevPlan: hidden, zoom, countInView: () => LEAVE,
  }));
  assert.equal(show(12).tier, "overview");
  assert.equal(show(16).tier, "complete");
});

test("planner: announces once per actual tier change, never on the first plan or a plain pan", () => {
  assert.equal(
    planMapView(state({ prevTier: "overview", countInView: () => 10 })).announce,
    TIER_ANNOUNCEMENTS.complete
  );
  assert.equal(
    planMapView(state({ prevTier: "complete", countInView: () => LEAVE + 1 })).announce,
    TIER_ANNOUNCEMENTS.overview
  );
  assert.equal(planMapView(state({ prevTier: "complete", countInView: () => 10 })).announce, null);
  assert.equal(planMapView(state({ prevTier: "overview", countInView: () => 10 ** 6 })).announce, null);
  assert.equal(planMapView(state({ prevTier: null, countInView: () => 10 })).announce, null);
  assert.match(TIER_ANNOUNCEMENTS.overview, /zoom in/i);
});

test("planner: under a year filter the announcement says 'of this year', as the notice does", () => {
  // PR #470 review 4: the live region said "Every panorama in view is now
  // drawn." while the visible notice said "...of this year in view".
  const complete = planMapView(state({ prevTier: "overview", countInView: () => 10, yearFiltered: true }));
  assert.equal(complete.announce, TIER_ANNOUNCEMENTS_YEAR.complete);
  assert.match(complete.announce, /of this year in view/);
  const overview = planMapView(state({ prevTier: "complete", countInView: () => LEAVE + 1, yearFiltered: true }));
  assert.equal(overview.announce, TIER_ANNOUNCEMENTS_YEAR.overview);
  assert.match(overview.announce, /panoramas of this year\..*zoom in/i);
  // Render all is mode "all": same words.
  const all = planMapView(state({ renderAll: true, prevTier: "overview", yearFiltered: true }));
  assert.equal(all.mode, "all");
  assert.equal(all.announce, TIER_ANNOUNCEMENTS_YEAR.complete);
  // The wording never decides the tier.
  for (const [prevTier, count] of [["overview", 10], ["complete", LEAVE + 1], ["complete", LEAVE]]) {
    const bare = planMapView(state({ prevTier, countInView: () => count }));
    const year = planMapView(state({ prevTier, countInView: () => count, yearFiltered: true }));
    assert.deepEqual([year.mode, year.tier], [bare.mode, bare.tier]);
  }
});

test("planner: a popup's own auto-pan never re-tiers", () => {
  const frozen = planMapView(state({ prevTier: "complete", freezeTier: true, countInView: () => 10 ** 6 }));
  assert.equal(frozen.tier, "complete");
  assert.equal(frozen.announce, null);
  const frozenOverview = planMapView(state({ prevTier: "overview", freezeTier: true, countInView: () => 1 }));
  assert.equal(frozenOverview.tier, "overview");
  assert.equal(frozenOverview.mode, "squares");
  // ...and the open popup's pano is kept drawn.
  const pinned = planMapView(state({ prevTier: "complete", countInView: () => 5, pinnedItem: "popup" }));
  assert.ok(pinned.desired.has("popup"));
});

test("planner: flat-only points follow their own switch, never the Panoramas layer", () => {
  for (const flatOn of [false, true]) {
    for (const panosHidden of [false, true]) {
      const plan = planMapView(state({ flatOn, panosHidden }));
      assert.equal(plan.flatShown, flatOn, `flatOn=${flatOn} panosHidden=${panosHidden}`);
      if (panosHidden) {
        assert.equal(plan.mode, "hidden");
        assert.equal(plan.desired.size, 0);
      } else {
        // Turning flat points on or off changes nothing about the pano dots.
        const other = planMapView(state({ flatOn: !flatOn, panosHidden }));
        assert.deepEqual([...plan.desired], [...other.desired]);
        assert.equal(plan.tier, other.tier);
      }
    }
  }
});

test("planner: the Panoramas layer off hides every dot and keeps the tier, so turning it on is silent", () => {
  const hidden = planMapView(state({ panosHidden: true, prevTier: "overview", countInView: boom("countInView") }));
  assert.equal(hidden.tier, "overview");
  assert.equal(hidden.announce, null);
  const back = planMapView(state({ prevTier: hidden.tier, countInView: () => BUDGET + 5 }));
  assert.equal(back.announce, null);
});

test("planner: a selected date only adds its panos to the dots; it never decides the tier or narrows the set", () => {
  for (const [count, prevTier] of [[10, "overview"], [LEAVE, "complete"]]) {
    const without = planMapView(state({ prevTier, countInView: () => count }));
    const withDate = planMapView(state({ prevTier, countInView: () => count, dateItems: () => ["d1", "v1"] }));
    assert.equal(withDate.tier, without.tier);
    assert.equal(withDate.inViewCount, without.inViewCount);
    assert.deepEqual([...withDate.desired].sort(), [...new Set([...without.desired, "d1", "v1"])].sort());
  }
  const under = planMapView(state({ populationSize: 10, dateItems: () => ["d1"] }));
  assert.deepEqual([...under.desired].sort(), ["d1", "p1", "p2", "p3"]);
});

test("planner: an open popup's pano is kept on every re-plan, and dropped only when it leaves the population", () => {
  // The planner takes no "cause": a move, a date key, the flat toggle and a
  // Render-all round trip all re-plan through it, and each must keep the pin.
  const causes = {
    move: {},
    date: { dateItems: () => ["d1"], dateKey: "Mon Apr 13 2026" },
    flatToggle: { flatOn: true },
    renderAllOn: { renderAll: true },
    renderAllOff: { renderAll: false },
  };
  for (const [prevTier, count] of [["complete", 5], ["overview", 10 ** 6]]) {
    for (const [cause, extra] of Object.entries(causes)) {
      const plan = planMapView(state({
        prevTier, countInView: () => count, pinnedItem: "popup", inPopulation: () => true, ...extra,
      }));
      assert.ok(plan.desired.has("popup"), `${cause} in ${prevTier}`);
    }
  }
  // A year or imagery mode the reader chose that excludes the pano drops it.
  const excluded = planMapView(state({ countInView: () => 5, pinnedItem: "popup", inPopulation: () => false }));
  assert.equal(excluded.desired.has("popup"), false);
  // So does turning the Panoramas layer off.
  assert.equal(planMapView(state({ panosHidden: true, pinnedItem: "popup" })).desired.size, 0);
});

test("planner: among squares the only dot is an open popup's pano", () => {
  const wide = {
    countInView: () => 10 ** 6, populationItems: boom("populationItems"), viewItems: boom("viewItems"),
  };
  assert.equal(planMapView(state(wide)).desired.size, 0);
  // Not even the selected date's: its biggest day in Pittsburgh is 56,915 panos.
  const dated = planMapView(state({ ...wide, dateItems: boom("dateItems") }));
  assert.equal(dated.mode, "squares");
  assert.equal(dated.desired.size, 0);
  const pinned = planMapView(state({ ...wide, dateItems: boom("dateItems"), pinnedItem: "popup" }));
  assert.deepEqual([...pinned.desired], ["popup"]);
  const excluded = planMapView(state({ ...wide, pinnedItem: "popup", inPopulation: () => false }));
  assert.equal(excluded.desired.size, 0);
});

test("indexBounds holds every pano, of either imagery mode", () => {
  const cols = seededColumns(400, STRADDLING_CITY, 5);
  const b = indexBounds(buildPanoIndex(cols));
  assert.equal(bruteIds(cols, b, () => true).length, cols.length);
  // Tight to a level-16 tile (0.0055 degrees), not the whole world.
  assert.ok(b.north - b.south < STRADDLING_CITY.north - STRADDLING_CITY.south + 0.011);
  assert.ok(b.east - b.west < STRADDLING_CITY.east - STRADDLING_CITY.west + 0.011);
});

test("drawnNoticeText makes no claim the overview tier's own band falsifies", () => {
  // Review 1's reproduction: 1,791 panos in the visible map, 2,577 in the padded
  // area the tier is counted on, budget 2,000. The tier stays the overview, so any
  // "every pano once N or fewer are in view" would be false in this state.
  const budget = 2000;
  const plan = planMapView(state({ budget, populationSize: 59316, prevTier: "overview", countInView: () => 2577 }));
  assert.equal(plan.tier, "overview");
  const text = drawnNoticeText({ mode: plan.mode, population: 59316, visible: null });
  assert.doesNotMatch(text, /in view/);
  assert.doesNotMatch(text, /or fewer/);
  assert.equal(text, "Showing all 59,316 dated panoramas as squares colored by their median capture year. "
    + "Zoom in to see each one.");
});

test("drawnNoticeText says, in words, which state the map is in", () => {
  const n = (v) => v.toLocaleString();
  const squares = drawnNoticeText({ mode: "squares", population: 250000, visible: null });
  assert.equal(squares, `Showing all ${n(250000)} dated panoramas as squares colored by their median capture year. `
    + "Zoom in to see each one.");
  const view = drawnNoticeText({ mode: "view", population: 250000, visible: 1234 });
  assert.equal(view, `Showing all ${n(1234)} panoramas in view.`);
  assert.equal(drawnNoticeText({ mode: "view", population: 9, visible: 1 }), "Showing all 1 panorama in view.");
  assert.equal(drawnNoticeText({ mode: "all", population: 9, yearFiltered: true }),
    "Showing all 9 panoramas of this year.");
  // Under a year filter the in-view count is that year's, so the words say so
  // (review 2: "all 498 in view" while 7,195 dated panoramas were in view).
  assert.equal(drawnNoticeText({ mode: "view", population: 3420, visible: 498, yearFiltered: true }),
    "Showing all 498 panoramas of this year in view.");
  // ...and so is the count of panoramas in the squares.
  assert.equal(drawnNoticeText({ mode: "squares", population: 3420, visible: null, yearFiltered: true }),
    `Showing all ${n(3420)} dated panoramas of this year as squares. Zoom in to see each one.`);
  // A date dims every square but its own, which would otherwise go unexplained...
  assert.equal(drawnNoticeText({ mode: "squares", population: 3420, visible: null, dateSelected: true }),
    `Showing all ${n(3420)} dated panoramas as squares colored by their median capture year. `
    + "The brighter squares hold the selected date. Zoom in to see each one.");
  // The squares lie over the streets, whose own legend would otherwise describe colors nobody sees.
  assert.equal(drawnNoticeText({ mode: "squares", population: 3420, visible: null, overStreets: true }),
    `Showing all ${n(3420)} dated panoramas as squares colored by their median capture year. `
    + "The squares cover the streets with imagery: turn off Panoramas to see those streets' colors. Zoom in to see each one.");
  assert.equal(drawnNoticeText({ mode: "view", population: 250000, visible: 1234, overStreets: true }), view);
  // ...and among dots there is no square to explain.
  assert.equal(drawnNoticeText({ mode: "view", population: 250000, visible: 1234, dateSelected: true }), view);
  assert.match(drawnNoticeText({ mode: "all", population: 50001, renderAll: true }), /all 50,001.*slow/);
  assert.match(drawnNoticeText({ mode: "hidden" }), /hidden/);
});

// --- what is kept per pano instead of a marker ---------------------------------

test("populationIds is the brute-force population, oldest year first, file order within a year", () => {
  const cols = seededColumns(3000, { south: 47, west: -123, north: 48, east: -122 }, 77);
  for (const officialOnly of [true, false]) {
    for (const year of [null, 2012, 1999]) {
      const want = [];
      for (let id = 0; id < cols.length; id++) {
        if (officialOnly && cols.official[id] !== 1) continue;
        if (year != null && cols.year[id] !== year) continue;
        want.push(id);
      }
      want.sort((a, b) => cols.year[a] - cols.year[b] || a - b);
      const got = populationIds(cols, { officialOnly, year });
      assert.deepEqual([...got], want, `officialOnly ${officialOnly}, year ${year}`);
      assert.equal(want.length > 0, year !== 1999, "precondition: only 1999 is empty");
    }
  }
});

test("idsOnDay holds one capture day's panos in the mode, whatever the year filter", () => {
  const b = createPanoColumns(2);
  b.push(1, 1, 2019, true, 20190704);
  b.push(1, 1, 2019, true, 20190705); // the same year, another day
  b.push(1, 1, 2019, false, 20190704); // a contributor's
  b.push(1, 1, 2019, true, 20190704);
  const cols = b.finish();
  assert.deepEqual(idsOnDay(cols, { officialOnly: true }, 20190704), [0, 3]);
  assert.deepEqual(idsOnDay(cols, { officialOnly: false }, 20190704), [0, 2, 3]);
  assert.deepEqual(idsOnDay(cols, { officialOnly: false }, 20180101), []);
});

test("a mode tally counts official and all panos, right after each add", () => {
  // Read after every add: the legend can be rebuilt while the run streams.
  const t = createModeTally();
  assert.deepEqual([t.total(true), t.total(false), t.count(2019, false)], [0, 0, 0]);
  t.add(2019, true);
  assert.deepEqual([t.count(2019, true), t.count(2019, false)], [1, 1]);
  t.add(2019, false);
  assert.deepEqual([t.count(2019, true), t.count(2019, false)], [1, 2]);
  t.add(2008, false);
  assert.deepEqual([t.total(true), t.total(false)], [1, 3]);
  assert.deepEqual([...t.keys()], [2019, 2008]);
});

test("a date tally keeps each date string its own key and leaves out what the mode has none of", () => {
  const t = createModeTally();
  t.add("2019-07", true); // month precision, as legacy runs carry it
  t.add("2019-07-01", true);
  t.add("2019-07-01", false);
  t.add("2020-02-03", false);
  assert.deepEqual(t.entries(true), [["2019-07", 1], ["2019-07-01", 1]]);
  assert.deepEqual(t.entries(false), [["2019-07", 1], ["2019-07-01", 2], ["2020-02-03", 1]]);
});

test("every row field a provider's links read is kept for its popups", () => {
  for (const [token, provider] of Object.entries(PROVIDERS)) {
    const read = new Set();
    // Truthy for every field, so no builder takes an early exit before its later reads.
    const row = new Proxy({}, { get: (_, field) => { read.add(field); return "1"; } });
    provider.viewerUrl("id", row);
    provider.fallbackViewerUrl?.(row);
    const fromTheMarker = ["pano_lat", "pano_lon"];
    assert.deepEqual(
      [...read].filter((f) => !fromTheMarker.includes(f)).sort(),
      [...(POPUP_ROW_FIELDS[token] ?? [])].sort(),
      `${token}: POPUP_ROW_FIELDS must name what its link builders read`
    );
  }
});

test("pano details give back each row's own values, falsy ones included", () => {
  const details = createPanoDetails(["sequence_id", "sequence_index"]);
  const rows = [
    ["a", "Google", "2019-07-01", { sequence_id: "9", sequence_index: "0" }],
    ["b", "Someone", "2019-07", { sequence_id: "", sequence_index: 0 }],
    ["c", "Google", "2019-07-01", {}],
    ["d", "", "2020-01-01", { sequence_id: "7", sequence_index: "3", other: "not kept" }],
  ];
  for (const r of rows) details.push(...r);
  rows.forEach(([pano_id, credit, capture_date, row], id) => {
    assert.deepEqual(details.rowFor(id), {
      pano_id, credit, capture_date,
      sequence_id: row.sequence_id, sequence_index: row.sequence_index,
    });
  });
});
