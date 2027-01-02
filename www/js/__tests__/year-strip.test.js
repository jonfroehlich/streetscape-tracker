// Offline unit tests for the city page's capture-year strip (year-strip.js).

const test = require("node:test");
const assert = require("node:assert/strict");
const {
  stepYear, stripYears, yearReadoutHtml, yearStripHtml, yearText,
} = require("../year-strip.js");

const COUNTS = { 2012: 4, 2015: 400, 2016: 1, 2019: 100 };
const strip = stripYears([2019, 2012, 2016, 2015, 2024], (y) => COUNTS[y] ?? 0, (y) => `c${y}`);
const heights = (html) => [...html.matchAll(/height:(\d+)px/g)].map((m) => Number(m[1]));

test("stripYears: every year between the first and last with any, empty ones included", () => {
  assert.deepEqual(strip.map((s) => s.year), [2012, 2013, 2014, 2015, 2016, 2017, 2018, 2019]);
  assert.deepEqual(strip[1], { year: 2013, count: 0, color: "c2013" });
  assert.deepEqual(stripYears([2012], () => 0, String), []);
});

test("yearStripHtml: a column per year, a bar per year with panoramas, in its color", () => {
  const html = yearStripHtml(strip, null);
  assert.equal(html.match(/class="year-column[ "]/g).length, 8);
  assert.deepEqual([...html.matchAll(/data-year="(\d+)"/g)].map((m) => m[1]),
    ["2012", "2015", "2016", "2019"]);
  assert.deepEqual([...html.matchAll(/data-empty-year="(\d+)"/g)].map((m) => m[1]),
    ["2013", "2014", "2017", "2018"]);
  assert.match(html, /height:44px;background:c2015/);
  // Square root: a quarter of the most is half as tall, and one panorama shows.
  assert.deepEqual(heights(html), [4, 44, 2, 22]);
  assert.equal(yearStripHtml([], null), "");
});

test("yearStripHtml: the chosen year is pressed and the others fade", () => {
  const html = yearStripHtml(strip, 2015);
  assert.match(html, /active-item"\s+data-year="2015" aria-pressed="true"/);
  assert.equal(html.match(/ dimmed"/g).length, 7);
  assert.doesNotMatch(yearStripHtml(strip, null), /dimmed|aria-pressed="true"/);
});

test("yearStripHtml: the axis names both ends and no year too close to them", () => {
  const axis = (from, to) => [...yearStripHtml(stripYears(
    Array.from({ length: to - from + 1 }, (_, i) => from + i), () => 1, String), null)
    .split("year-axis")[1].matchAll(/<span>(\d+)<\/span>/g)].map((m) => Number(m[1]));
  assert.deepEqual(axis(2007, 2026), [2007, 2010, 2015, 2020, 2026]);
  assert.deepEqual(axis(2013, 2022), [2013, 2022]);
  assert.deepEqual(axis(2020, 2020), [2020]);
});

test("stepYear: over the empty years, from either end without a filter, null past an end", () => {
  assert.equal(stepYear(strip, null, 1), 2012);
  assert.equal(stepYear(strip, null, -1), 2019);
  assert.equal(stepYear(strip, 2012, 1), 2015);
  assert.equal(stepYear(strip, 2019, -1), 2016);
  assert.equal(stepYear(strip, 2012, -1), null);
  assert.equal(stepYear(strip, 2019, 1), null);
  assert.equal(stepYear([], null, 1), null);
});

test("yearReadoutHtml: the year and its count, and a clear button only under a filter", () => {
  assert.equal(yearText({ year: 2024, count: 10912 }), "2024 · 10,912 panoramas");
  assert.equal(yearText({ year: 2016, count: 1 }), "2016 · 1 panorama");
  assert.match(yearReadoutHtml(strip, null), />All years</);
  assert.doesNotMatch(yearReadoutHtml(strip, null), /year-clear|aria-disabled="true"/);
  const last = yearReadoutHtml(strip, 2019);
  assert.match(last, />2019 · 100 panoramas</);
  assert.match(last, /id="year-clear"/);
  // Disabled for real, a button at the end would drop the keyboard's focus.
  assert.match(last, /id="year-later"[^>]*aria-disabled="true"/);
  assert.doesNotMatch(last, / disabled[ >]/);
});
