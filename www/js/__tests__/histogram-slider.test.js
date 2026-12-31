// Offline unit tests for histogram-slider.js — the numeric filter control on
// the pivoted data-table pages (issue #250). Run with `npm test` (Node's
// built-in test runner) — no network, no jsdom.
//
// The helpers are pinned individually below; `createHistogramSlider` is
// exercised against a hand-stubbed root element, because the property that
// matters is their COMPOSITION (raw extent -> step -> snapped domain -> is the
// top of the data a reachable value?) and that is where the bug this control
// was rebuilt around actually lived. Pointer dragging and real layout stay
// with the browser e2e smoke test (tests/e2e/test_smoke.py). In the browser
// these helpers read formatCellNumber from table-utils.js; here we take the
// real one.

const test = require("node:test");
const assert = require("node:assert/strict");

Object.assign(global, require("../table-utils.js"));

const {
  HISTOGRAM_SLIDER_BUCKETS,
  sliderStepFor,
  normalizeSliderRange,
  classifyBuckets,
  sliderValuetext,
  roundSliderValue,
  createHistogramSlider,
} = require("../histogram-slider.js");

/** The smallest element the component actually touches. */
function fakeEl() {
  return {
    value: "",
    innerHTML: "",
    children: [],
    style: {},
    classList: { toggle() {}, add() {}, remove() {} },
    setAttribute(name, v) {
      this[name] = v;
    },
    addEventListener() {},
  };
}

/** A `.control-histogram` shell, as `controlsHtml` emits it. */
function fakeRoot() {
  const els = {
    ".hist-bars": fakeEl(),
    ".hist-slider": fakeEl(),
    ".hist-fill": fakeEl(),
    ".hist-lo": fakeEl(),
    ".hist-hi": fakeEl(),
  };
  return { els, querySelector: (sel) => els[sel] };
}

function fakeSlider(filter = { label: "Grid coverage %", unit: "%", digits: 1 }) {
  const rootEl = fakeRoot();
  return { rootEl, slider: createHistogramSlider({ rootEl, filter }) };
}

// --- sliderStepFor ----------------------------------------------------------

test("sliderStepFor: ~100 keyboard presses across the domain, on a 1/2/5 ladder", () => {
  assert.equal(sliderStepFor(0, 100), 1); // coverage %
  assert.equal(sliderStepFor(0, 1000), 10);
  assert.equal(sliderStepFor(0, 20), 0.2); // median age, years
  assert.equal(sliderStepFor(-60, 40), 1); // a Δ column spanning zero
  for (const [min, max] of [[0, 100], [0, 20], [0, 3], [-60, 40], [0, 8734.2]]) {
    const steps = (max - min) / sliderStepFor(min, max);
    assert.ok(steps >= 20 && steps <= 200, `${min}-${max} needs ${steps} presses`);
  }
});

test("sliderStepFor: NEVER zero, and never NaN — a zero step makes the arrows dead", () => {
  // Degenerate domains are real: one row, or every row at the same value.
  assert.equal(sliderStepFor(5, 5), 1);
  assert.equal(sliderStepFor(0, 0), 1);
  assert.equal(sliderStepFor(0, NaN), 1);
  assert.equal(sliderStepFor(0, Infinity), 1);
  for (const [min, max] of [[0, 0.0001], [0, 1e9], [-1, 1]]) {
    const step = sliderStepFor(min, max);
    assert.ok(Number.isFinite(step) && step > 0, `${min}-${max} yielded ${step}`);
  }
});

// --- normalizeSliderRange ---------------------------------------------------

const DOMAIN = { min: 0, max: 100 };

test("normalizeSliderRange: a full-span brush is NOT a filter and reads as nulls", () => {
  // This is what keeps an untouched slider out of the URL and keeps
  // isFilterUnset agreeing with what the reader sees.
  assert.deepEqual(normalizeSliderRange({ min: 0, max: 100 }, DOMAIN), { min: null, max: null });
  assert.deepEqual(normalizeSliderRange({ min: null, max: null }, DOMAIN), {
    min: null,
    max: null,
  });
  // One-sided brushes keep the bound they set and null the open end.
  assert.deepEqual(normalizeSliderRange({ min: 50, max: 100 }, DOMAIN), { min: 50, max: null });
  assert.deepEqual(normalizeSliderRange({ min: 0, max: 50 }, DOMAIN), { min: null, max: 50 });
});

test("normalizeSliderRange: crossed handles are swapped, not left empty", () => {
  // Typing 90 into the min box while max reads 10 must not blank the table.
  assert.deepEqual(normalizeSliderRange({ min: 90, max: 10 }, DOMAIN), { min: 10, max: 90 });
});

test("normalizeSliderRange: bounds outside the domain clamp to its edges", () => {
  assert.deepEqual(normalizeSliderRange({ min: -20, max: 140 }, DOMAIN), { min: null, max: null });
  assert.deepEqual(normalizeSliderRange({ min: 140, max: 160 }, DOMAIN), { min: 100, max: null });
});

test("normalizeSliderRange: unparseable bounds mean 'open at that end'", () => {
  assert.deepEqual(normalizeSliderRange({ min: NaN, max: 50 }, DOMAIN), { min: null, max: 50 });
  assert.deepEqual(normalizeSliderRange({ min: "60", max: undefined }, DOMAIN), {
    min: null,
    max: null,
  });
  assert.deepEqual(normalizeSliderRange(null, DOMAIN), { min: null, max: null });
});

test("normalizeSliderRange: a domain that does not start at zero still nulls at ITS edges", () => {
  // A Δ column's domain can be negative on both ends; "no filter" is the
  // domain edge, never the number 0.
  const domain = { min: -60, max: 40 };
  assert.deepEqual(normalizeSliderRange({ min: -60, max: 40 }, domain), { min: null, max: null });
  assert.deepEqual(normalizeSliderRange({ min: 0, max: 40 }, domain), { min: 0, max: null });
});

// --- classifyBuckets --------------------------------------------------------

const BUCKETS = [
  { from: 0, to: 25 },
  { from: 25, to: 50 },
  { from: 50, to: 75 },
  { from: 75, to: 100 },
];

test("classifyBuckets: OVERLAP, not containment — a straddled bucket still holds matches", () => {
  // Dimming a bucket claims "no selected rows here". A bucket cut by a handle
  // still contains rows that pass, so it stays lit.
  assert.deepEqual(classifyBuckets(BUCKETS, { min: 40, max: 60 }), [false, true, true, false]);
  assert.deepEqual(classifyBuckets(BUCKETS, { min: 25, max: 25 }), [true, true, false, false]);
});

test("classifyBuckets: an open end matches everything on that side", () => {
  assert.deepEqual(classifyBuckets(BUCKETS, { min: 60, max: null }), [false, false, true, true]);
  assert.deepEqual(classifyBuckets(BUCKETS, { min: null, max: 30 }), [true, true, false, false]);
  assert.deepEqual(classifyBuckets(BUCKETS, { min: null, max: null }), [true, true, true, true]);
  assert.deepEqual(classifyBuckets(BUCKETS, null), [true, true, true, true]);
});

test("classifyBuckets: an empty bucket list is not an error", () => {
  assert.deepEqual(classifyBuckets([], { min: 10, max: 20 }), []);
});

// --- sliderValuetext / roundSliderValue -------------------------------------

test("sliderValuetext: carries the unit, which is what makes the number mean something", () => {
  // aria-valuenow would announce a bare "58.7".
  assert.equal(sliderValuetext(58.74, { unit: "%", digits: 1 }), "58.7%");
  assert.equal(sliderValuetext(3, { unit: " yrs", digits: 1 }), "3.0 yrs");
  assert.equal(sliderValuetext(-12.5, { unit: " pp", digits: 1 }), "-12.5 pp");
  assert.equal(sliderValuetext(7), "7");
});

test("roundSliderValue: kills the float noise a stepped range input accumulates", () => {
  assert.equal(roundSliderValue(0.1 + 0.2), 0.3);
  assert.equal(roundSliderValue(18.442000000000004), 18.442);
  // ...without rounding away a real figure.
  assert.equal(roundSliderValue(85.1), 85.1);
  assert.equal(roundSliderValue(-0.0001), -0.0001);
});

test("HISTOGRAM_SLIDER_BUCKETS is the strip's cap, so the two read at one resolution", () => {
  assert.equal(HISTOGRAM_SLIDER_BUCKETS, 24);
});

// --- createHistogramSlider: the composition ---------------------------------

// The measured axes from the two pivoted pages, plus the shapes that break the
// arithmetic: a domain spanning zero, a sub-unit one, and a degenerate one.
const DOMAINS = [
  [0, 85.1], // grid coverage %
  [-85.1, 47.6], // Δ coverage, pp — spans zero
  [3.2, 3841.7], // street km
  [0, 0.37], // sub-unit
  [0, 100], // already whole
  [5, 5], // one row, or every row at the same value
];

test("createHistogramSlider: the top of the data is REACHABLE at every step the ladder picks", () => {
  // The defect this control was rebuilt around: a range input snaps its value
  // DOWN to the last whole step, so a domain max that is not a whole number of
  // steps above min leaves the high thumb resting just below the top of the
  // data. Full span then never reads as "no filter", and the highest-valued
  // rows silently drop out the moment the OTHER handle moves. The individual
  // helpers are each pinned above; this is their COMPOSITION, which is where
  // that bug actually lived.
  for (const [min, max] of DOMAINS) {
    const { rootEl, slider } = fakeSlider();
    const domain = slider.setDomain({ min, max });
    const at = `${min}–${max}`;

    assert.ok(Number.isFinite(domain.step) && domain.step > 0, `${at}: step ${domain.step}`);
    // Snapped OUTWARD, so the axis contains the data...
    assert.ok(domain.min <= min, `${at}: floor ${domain.min} is above the data`);
    assert.ok(domain.max >= max, `${at}: ceiling ${domain.max} is below the data`);
    // ...on a whole number of steps, which is what makes BOTH ends reachable.
    const steps = (domain.max - domain.min) / domain.step;
    assert.ok(Math.abs(steps - Math.round(steps)) < 1e-9, `${at}: ${steps} steps`);
    // ...and by at most one step, so the axis never runs far past the data.
    assert.ok(min - domain.min < domain.step, `${at}: floor overshoots`);
    if (max > min) assert.ok(domain.max - max < domain.step, `${at}: ceiling overshoots`);

    // The attributes the browser actually snaps against say the same thing.
    assert.equal(rootEl.els[".hist-lo"].min, String(domain.min), `${at}: lo min`);
    assert.equal(rootEl.els[".hist-hi"].max, String(domain.max), `${at}: hi max`);
    assert.equal(rootEl.els[".hist-hi"].step, String(domain.step), `${at}: hi step`);

    // Full span is not a filter, at the SNAPPED ends as well as by omission.
    slider.setValue({ min: domain.min, max: domain.max });
    assert.deepEqual(slider.getValue(), { min: null, max: null }, `${at}: full span filters`);
  }
});

test("createHistogramSlider: setDomain hands back the SNAPPED axis, not its argument", () => {
  // The caller draws the bars over this while the component positions the
  // thumbs and the fill over it, both across the same 100% width — so an echo
  // of the raw extent here is exactly the two-axes bug (measured 1.05% of the
  // track at the data max on a 0–85.1 coverage axis).
  const { slider } = fakeSlider();
  const raw = { min: 0, max: 85.1 };
  const domain = slider.setDomain(raw);
  assert.deepEqual(domain, { min: 0, max: 86, step: 1 });
  assert.notEqual(domain.max, raw.max, "setDomain echoed the raw extent");
  assert.deepEqual(slider.getDomain(), domain, "setDomain and getDomain disagree");
});

test("createHistogramSlider: a re-seeded axis re-normalizes the window it is holding", () => {
  // What a scope change does when the chassis does NOT clear the window (the
  // initial seed from the URL, where the field arrived with its window rather
  // than having changed under it): a bound that no longer sits inside the new
  // domain comes back clamped rather than filtering everything out.
  const { slider } = fakeSlider();
  slider.setDomain({ min: 0, max: 100 });
  slider.setValue({ min: 80, max: 90 });
  assert.deepEqual(slider.getValue(), { min: 80, max: 90 });

  // Mapillary's coverage tops out far below GSV's.
  const narrowed = slider.setDomain({ min: 0, max: 47.6 });
  assert.ok(narrowed.max >= 47.6);
  const value = slider.getValue();
  assert.ok(
    value.min <= narrowed.max && value.max == null,
    `held ${JSON.stringify(value)} against ${JSON.stringify(narrowed)}`
  );
});

test("createHistogramSlider: destroy() detaches every listener it attached", () => {
  // The component outlives nothing today — one per filter, for the page's
  // lifetime — so this is the API being kept honest rather than a live path.
  const listeners = [];
  const rootEl = fakeRoot();
  for (const el of Object.values(rootEl.els)) {
    el.addEventListener = (type, fn, opts) => listeners.push({ type, opts });
  }
  const slider = createHistogramSlider({ rootEl, filter: { label: "x" } });
  assert.ok(listeners.length > 0, "nothing was wired");
  // Every one goes through the shared `on`, so one abort takes them all.
  const signals = new Set(listeners.map((l) => l.opts?.signal));
  assert.equal(signals.size, 1, "listeners were attached with different signals");
  const [signal] = signals;
  assert.equal(signal.aborted, false);
  slider.destroy();
  assert.equal(signal.aborted, true);
});

test("createHistogramSlider: a descriptor's own step and noun win over the defaults", () => {
  // A ladder of whole kilometres (#493): 0.04 km steps would leave the thumb
  // announcing "2 km" at 2.36, and a bar there counts squares, not table rows.
  const { slider, rootEl } = fakeSlider({ label: "Side", unit: " km", digits: 0, step: 1, countNoun: "square" });
  assert.deepEqual(slider.setDomain({ min: 2, max: 6 }), { min: 2, max: 6, step: 1 });
  slider.setHistogram({ buckets: [{ from: 2, to: 6, count: 2 }] });
  assert.match(rootEl.els[".hist-bars"].innerHTML, /2 km–6 km: 2 squares/);
  // A bar narrower than the printed precision names one value, not "3 km–3 km".
  slider.setHistogram({ buckets: [{ from: 2.8, to: 3, count: 1 }] });
  assert.match(rootEl.els[".hist-bars"].innerHTML, /title="3 km: 1 square"/);
});
