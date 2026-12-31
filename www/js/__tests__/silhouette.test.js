// Unit tests for the coverage shapes' pure half (silhouette.js, issue #139).
// What each test kills is in docs/testing.md.

const test = require("node:test");
const assert = require("node:assert/strict");

const {
  SILHOUETTE_CELL,
  SILHOUETTE_FOOTPRINT_ALPHA,
  SILHOUETTE_HATCH_COLOR,
  SILHOUETTE_PAINT_PX,
  decodeSilhouette,
  silhouetteCells,
  planSilhouette,
  paintSilhouette,
  silhouetteLegendHtml,
} = require("../silhouette.js");
const golden = require("./silhouette-golden.json");

const { CLEAR, EMPTY, LIT, NO_ANSWER } = SILHOUETTE_CELL;
const BOUNDS = { min_lat: 0, max_lat: 1, min_lon: 0, max_lon: 1 };

/** @returns {Object} A one-row raster, one character per pixel. */
const raster = (pano, extra = {}) =>
  decodeSilhouette({ width: pano.length, height: 1, bounds: BOUNDS, pano, ...extra });

// ── Decode ──────────────────────────────────────────────────────────────────

test("decodeSilhouette: the block the Python builder writes reads back pixel for pixel", () => {
  // tests/test_silhouette.py asserts the builder still writes this file. The
  // levels are spelled out by hand: row 0 is north, column 0 is west.
  const decoded = decodeSilhouette(golden.block);
  assert.deepEqual([...decoded.pano], [15, 0, 0, 0, 0, 0, -1, 0, 0, 0, 0, 15]);
  assert.deepEqual([...decoded.flatOnly], [0, 0, 0, 15, 0, 0, -1, 0, 0, 0, 0, 0]);
  assert.deepEqual([...decoded.noAnswer], [0, 0, 0, 0, 0, 15, -1, 0, 0, 0, 0, 0]);
  assert.equal(decoded.queryRadiusM, null);
});

test("decodeSilhouette: every level character keeps its order", () => {
  assert.deepEqual([...raster("0123456789abcdef.").pano],
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, -1]);
});

test("decodeSilhouette: a block this build cannot read is null, never a wrong shape", () => {
  const good = { width: 2, height: 2, bounds: BOUNDS, pano: "00ff" };
  assert.ok(decodeSilhouette(good));
  assert.equal(decodeSilhouette({ ...good, pano: "00f" }), null);
  assert.equal(decodeSilhouette({ ...good, no_answer: "00fff" }), null);
  assert.equal(decodeSilhouette({ ...good, flat_only: "00f" }), null);
  assert.equal(decodeSilhouette({ ...good, pano: "00fz" }), null);
  assert.equal(decodeSilhouette({ ...good, bounds: undefined }), null);
  assert.equal(decodeSilhouette({ ...good, width: 0, pano: "" }), null);
  assert.equal(decodeSilhouette(undefined), null);
});

// ── Cells ───────────────────────────────────────────────────────────────────

test("silhouetteCells: any nonzero share is lit, and a missing point is clear", () => {
  assert.deepEqual([...silhouetteCells(raster("01f."), "age")], [EMPTY, LIT, LIT, CLEAR]);
});

test("silhouetteCells: flat-only imagery is lit under Any imagery alone", () => {
  const r = raster("0f", { flat_only: "f0" });
  for (const metric of ["age", "coverage", "freshness"]) {
    assert.deepEqual([...silhouetteCells(r, metric)], [EMPTY, LIT], metric);
  }
  assert.deepEqual([...silhouetteCells(r, "coverage_any")], [LIT, LIT]);
});

test("silhouetteCells: no answer is hatched only where nothing was found", () => {
  const r = raster("00f", { no_answer: "01f" });
  assert.deepEqual([...silhouetteCells(r, "age")], [EMPTY, NO_ANSWER, LIT]);
});

// ── Planner ─────────────────────────────────────────────────────────────────

const LARGE = {
  available: true,
  inView: true,
  sizePx: 100,
  isShape: false,
  metric: "age",
  value: 3,
  raster: raster("0f"),
  cellPx: 2,
};
const plan = (over) => planSilhouette({ ...LARGE, ...over });

test("planSilhouette: a big enough city in view draws its shape, fetching it first", () => {
  assert.equal(plan({}), "shape");
  assert.equal(plan({ raster: undefined, cellPx: undefined }), "fetch");
});

test("planSilhouette: enter at 40 px, leave below 30, and keep state in between", () => {
  assert.equal(plan({ sizePx: 40 }), "shape");
  assert.equal(plan({ sizePx: 39.9 }), "flat");
  assert.equal(plan({ sizePx: 35, isShape: false }), "flat");
  assert.equal(plan({ sizePx: 35, isShape: true }), "shape");
  assert.equal(plan({ sizePx: 30, isShape: true }), "shape");
  assert.equal(plan({ sizePx: 29.9, isShape: true }), "flat");
});

test("planSilhouette: flat again once a raster pixel is over 16 px", () => {
  assert.equal(plan({ cellPx: 16 }), "shape");
  assert.equal(plan({ cellPx: 16.1 }), "flat");
});

// Each gate also stops the request: an undefined raster would say "fetch".
for (const [name, over] of [
  ["no silhouette published", { available: false }],
  ["out of view", { inView: false }],
  ["the Street coverage metric", { metric: "streets" }],
  ["no value under the metric", { value: null }],
]) {
  test(`planSilhouette: flat, with no request, for ${name}`, () => {
    assert.equal(plan(over), "flat");
    assert.equal(plan({ ...over, raster: undefined }), "flat");
  });
}

test("planSilhouette: a raster that failed to load or lights nothing stays flat", () => {
  assert.equal(plan({ raster: null }), "flat");
  assert.equal(plan({ raster: raster("00", { no_answer: "ff" }) }), "flat");
  const flatOnly = raster("00", { flat_only: "0f" });
  assert.equal(plan({ raster: flatOnly }), "flat");
  assert.equal(plan({ raster: flatOnly, metric: "coverage_any" }), "shape");
});

test("planSilhouette: a value of zero is a value", () => {
  assert.equal(plan({ value: 0 }), "shape");
});

// ── Painter ─────────────────────────────────────────────────────────────────

/** Paint and return each raster pixel's fills as `color@alpha:pixels`. */
function painted(r, metric = "age") {
  const calls = [];
  const ctx = {
    fillStyle: null,
    globalAlpha: 1,
    fillRect(x, y, w, h) {
      calls.push({ cell: Math.floor(x / SILHOUETTE_PAINT_PX)
          + Math.floor(y / SILHOUETTE_PAINT_PX) * r.width,
        fill: `${this.fillStyle}@${this.globalAlpha}`, area: w * h });
    },
  };
  paintSilhouette(ctx, r, metric, "#123456");
  const cells = Array.from({ length: r.pano.length }, () => ({}));
  for (const { cell, fill, area } of calls) cells[cell][fill] = (cells[cell][fill] ?? 0) + area;
  return cells;
}

const FULL = SILHOUETTE_PAINT_PX ** 2;
const FOOTPRINT = { [`#123456@${SILHOUETTE_FOOTPRINT_ALPHA}`]: FULL };

test("paintSilhouette: every nonzero share is painted at one opacity", () => {
  assert.deepEqual(painted(raster("18f")), Array(3).fill({ "#123456@1": FULL }));
});

test("paintSilhouette: empty is a faint footprint, and no grid point is left transparent", () => {
  assert.deepEqual(painted(raster("0.")), [FOOTPRINT, {}]);
});

test("paintSilhouette: no answer is a hatch over the footprint, not a fill", () => {
  assert.deepEqual(painted(raster("0", { no_answer: "f" })),
    [{ ...FOOTPRINT, [`${SILHOUETTE_HATCH_COLOR}@1`]: SILHOUETTE_PAINT_PX }]);
});

test("paintSilhouette: rows go down the canvas", () => {
  const r = decodeSilhouette({ width: 1, height: 2, bounds: BOUNDS, pano: "0f" });
  assert.deepEqual(painted(r), [FOOTPRINT, { "#123456@1": FULL }]);
});

// ── Legend ──────────────────────────────────────────────────────────────────

test("silhouetteLegendHtml: a lit cell is described by the provider's own rule", () => {
  const base = { color: "#123456", metric: "age", hatched: false };
  assert.match(silhouetteLegendHtml({ ...base, queryRadiusM: 50 }),
    /panorama within 50 m of a sampled point/);
  const census = silhouetteLegendHtml({ ...base, queryRadiusM: null });
  assert.match(census, /Lit: 360° imagery assigned to a sampled point/);
  assert.doesNotMatch(census, /within/);
  assert.match(silhouetteLegendHtml({ ...base, queryRadiusM: null, metric: "coverage_any" }),
    /Lit: imagery assigned to a sampled point/);
  assert.match(census, /Not comparable between providers/);
});

test("silhouetteLegendHtml: the hatch has a row only while something is hatched", () => {
  const base = { color: "#123456", metric: "age", queryRadiusM: 50 };
  assert.match(silhouetteLegendHtml({ ...base, hatched: true }), /Hatched/);
  assert.doesNotMatch(silhouetteLegendHtml({ ...base, hatched: false }), /Hatched/);
});
