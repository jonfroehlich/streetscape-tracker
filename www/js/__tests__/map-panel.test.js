// Offline unit tests for the map pages' shared panel (map-panel.js): which
// layout a window gets, and where a phone's sheet can rest.

const test = require("node:test");
const assert = require("node:assert/strict");
const { layoutMode, sheetHeights, sheetRest } = require("../map-panel.js");

/** A media-query test for a window of this size, reading map-panel.js's own syntax. */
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

test("sheetHeights: half shows the choices, and only where it is a place of its own", () => {
  const sheet = { content: 800, stops: [75, 119, 205, 249, 300], head: 64, window: 844, top: 190 };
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
