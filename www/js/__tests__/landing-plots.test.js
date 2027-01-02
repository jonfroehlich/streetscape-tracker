// Offline unit tests for the landing page's scatter plots (issue #529): the
// PLOTS registry in streetscape-utils.js, and the chooser's markup in index.js.
//
// The cities here go through adaptCityRecord and mergeStreetwalkStats, as on the
// page, so a test cannot pass on a record the page never sees.

const test = require("node:test");
const assert = require("node:assert/strict");

const utils = require("../streetscape-utils.js");
const {
  MAIN_ROAD_CLASSES, METRICS, MIN_ROAD_KM, MIN_YEAR_SHARE, PLOTS, PLOT_GROUPS, PROVIDERS,
  RESIDENTIAL_CLASSES, adaptCitiesPayload, captureYears, mergeStreetwalkStats, metricForPlot,
  numbersWithRoom, plotAxisScale, plotCountText, plotPileText, plotPoints, roadClassAge,
  roadClassCoverage, walkIndex,
} = utils;

const PROVIDER_KEYS = Object.keys(PROVIDERS);

/** One published city, with every number of a provider's run derived from `n`. */
function publishedCity(id, n, over = {}) {
  const block = (base) => {
    const stats = {
      median_pano_age_years: base, age_percentiles_years: { p90: base + 5 }, ...over.stats,
    };
    const counts = over.counts ?? { 2020: 50 + base, 2021: 50 };
    return {
      latest: {
        run_date: "2026-12-01", coverage_rate_percent: 70 + base, search_area_km2: 1,
        panorama_counts: { unique_panos: 100 + base, unique_google_panos: 100 + base },
        all_panos_age_stats: stats, google_panos_age_stats: stats,
        histogram_of_capture_dates_by_year: { all_panos: { counts }, google_panos: { counts } },
      },
      runs: [],
    };
  };
  return {
    city_id: id,
    city: { name: id, state: {}, country: {}, center: {}, bounds: {} },
    providers: Object.fromEntries(PROVIDER_KEYS.map((p, i) => [p, block(n + i)])),
  };
}

/** A street class with `km` of road, `pct` of it covered by imagery `age` years old. */
const roads = (km, pct, age = 2) =>
  ({ length_km: km, length_km_covered: (km * pct) / 100, median_covered_age_years: age });

/** A walk of every provider for one city, `n` setting its numbers. */
function publishedWalks(id, n, byHighway) {
  return PROVIDER_KEYS.map((provider, i) => ({
    city_id: id, provider, network_type: "drive", coverage_pct_by_length: n + 10 * i,
    coverage_by_highway: byHighway ??
      { primary: roads(10, n + 10 * i, 1 + i), residential: roads(10, n + i, 3 + i) },
  }));
}

/** What the page has for a provider: its cities, and the plots' context. */
function pageData(records, walks, provider = "gsv") {
  const manifest = { walks };
  const { cities } = adaptCitiesPayload({ cities: records }, provider);
  mergeStreetwalkStats(cities, manifest);
  const index = walkIndex(manifest);
  return { cities, ctx: { provider, walkOf: (p, id) => index.get(`${p}|${id}`) ?? null } };
}

const pointsOf = (key, { cities, ctx }, metric = PLOTS[key].dataset === "grid" ? "age" : "streets") =>
  plotPoints(cities, PLOTS[key], METRICS[metric], ctx).map(({ x, y, city }) => [city.city_id, x, y]);

test("plotPoints leaves out a city without a value and keeps a measured zero", () => {
  const data = pageData([
    publishedCity("zero", 0, { stats: { median_pano_age_years: 0, age_percentiles_years: { p90: 0 } } }),
    publishedCity("no-median", 1, { stats: { median_pano_age_years: null } }),
    publishedCity("no-p90", 1, { stats: { age_percentiles_years: null } }),
    publishedCity("old-run", 1, { stats: { age_percentiles_years: undefined } }),
    publishedCity("full", 3),
  ], [...publishedWalks("zero", 0), ...publishedWalks("no-median", 5)]);
  assert.deepEqual(pointsOf("spread", data), [["zero", 0, 0], ["full", 3, 8]]);
  // The map's metric decides too: a dot has the color of a mark, and gray is none.
  assert.deepEqual(pointsOf("spread", data, "streets"), [["zero", 0, 0]]);
  assert.deepEqual(pointsOf("roads", data), [["zero", 0, 0], ["no-median", 5, 5]]);
});

test("captureYears counts the years with at least 1% of the panoramas", () => {
  assert.equal(MIN_YEAR_SHARE, 0.01);
  assert.equal(captureYears({ 2019: 7, 2020: 693 }), 2, "exactly 1%");
  assert.equal(captureYears({ 2019: 8, 2020: 692 }), 2, "just over");
  assert.equal(captureYears({ 2019: 6, 2020: 694 }), 1, "just under");
  for (const empty of [{}, null, undefined, { 2020: 0 }]) assert.equal(captureYears(empty), null);
});

test("roadClassCoverage adds kilometres up and never averages percentages", () => {
  assert.deepEqual(MAIN_ROAD_CLASSES, ["motorway", "trunk", "primary", "secondary", "tertiary"]);
  assert.deepEqual(RESIDENTIAL_CLASSES, ["residential", "living_street"]);
  assert.equal(MIN_ROAD_KM, 1);
  const walk = (byHighway) => ({ coverage_by_highway: byHighway });
  const main = (byHighway) => roadClassCoverage(walk(byHighway), MAIN_ROAD_CLASSES);
  assert.equal(main({ motorway: roads(1, 0), tertiary: roads(99, 100) }), 99);
  assert.equal(main({ motorway: roads(0.5, 100), trunk: roads(0.5, 100) }), null, "exactly 1 km");
  assert.equal(main({ motorway: roads(0.5, 100), trunk: roads(0.51, 100) }), 100);
  assert.equal(main({ primary: roads(10, 0) }), 0, "none covered is a value");
  const others = { unclassified: roads(50, 0), other: roads(50, 0) };
  assert.equal(main({ primary: roads(10, 80), ...others }), 80);
  assert.equal(roadClassCoverage(
    walk({ residential: roads(5, 100), living_street: roads(5, 0), ...others }),
    RESIDENTIAL_CLASSES), 50);
  for (const none of [null, {}, walk({}), walk(others)]) {
    assert.equal(roadClassCoverage(none, MAIN_ROAD_CLASSES), null);
  }
});

test("residential streets include living streets by coverage, and not by age", () => {
  const byHighway = {
    primary: roads(10, 50, 1), residential: roads(10, 20, 2), living_street: roads(10, 80, 9),
  };
  const data = pageData([publishedCity("a", 1)], publishedWalks("a", 20, byHighway));
  assert.deepEqual(pointsOf("roads", data), [["a", 50, 50]]);
  assert.deepEqual(pointsOf("roadAge", data), [["a", 1, 2]]);
  assert.match(PLOTS.roads.help(), /living streets/);
  assert.match(PLOTS.roadAge.help(), /without living streets/);
});

test("roadClassAge weighs each class by what is covered of it", () => {
  const walk = {
    coverage_by_highway: {
      // 3 km covered at 1 year, 1 km at 9: 3, where the plain mean is 5 and the
      // mean by street length 7.4.
      primary: roads(10, 30, 1), tertiary: roads(40, 2.5, 9),
      trunk: { length_km: 5, length_km_covered: 0, median_covered_age_years: null },
      residential: roads(10, 50, 4), living_street: roads(100, 100, 18),
    },
  };
  assert.equal(roadClassAge(walk, MAIN_ROAD_CLASSES), 3);
  const data = pageData([publishedCity("a", 1)],
    publishedWalks("a", 1, walk.coverage_by_highway));
  assert.deepEqual(pointsOf("roadAge", data), [["a", 3, 4]], "living streets do not count");
  const covered = (km) => roadClassAge({ coverage_by_highway: { primary: roads(km * 2, 50, 7) } },
    MAIN_ROAD_CLASSES);
  assert.equal(covered(1), null, "1 km covered of 2");
  assert.equal(covered(1.01), 7);
  assert.equal(roadClassAge(null, MAIN_ROAD_CLASSES), null);
});

test("one plot compares Google with Mapillary whatever is shown, and the others follow it", () => {
  const records = [publishedCity("a", 1)];
  const walks = publishedWalks("a", 20);
  const drawn = (key) => PROVIDER_KEYS.map((p) =>
    JSON.stringify(pointsOf(key, pageData(records, walks, p))));
  assert.deepEqual(new Set(drawn("providers")), new Set([JSON.stringify([["a", 20, 30]])]));
  for (const key of Object.keys(PLOTS).filter((k) => k !== "providers")) {
    assert.equal(new Set(drawn(key)).size, PROVIDER_KEYS.length, key);
  }
});

test("only drive walks feed the plots", () => {
  const walks = publishedWalks("a", 20);
  const broad = walks.map((w) => ({ ...w, network_type: "all_public", coverage_pct_by_length: 99 }));
  assert.deepEqual(pointsOf("providers", pageData([publishedCity("a", 1)], [...broad, ...walks])),
    [["a", 20, 30]]);
  assert.equal(walkIndex(null).size, 0);
  assert.equal(walkIndex({ walks: "nope" }).size, 0);
});

test("grid and road-walk figures never meet on one plot", () => {
  const WALK_FIELDS = ["street_walk", "street_coverage_pct_by_length"];
  const GRID_FIELDS = ["pano_age_stats", "pano_count", "capture_year_histogram",
    "coverage_rate_percent", "any_imagery_coverage_rate_percent", "search_area_km2"];
  const poison = (city, fields) => {
    const copy = { ...city };
    for (const field of fields) {
      assert.ok(field in copy, field);
      Object.defineProperty(copy, field, { get() { throw new Error(`read ${field}`); } });
    }
    return copy;
  };
  const { cities: [city], ctx } = pageData([publishedCity("a", 1)], publishedWalks("a", 20));
  for (const [key, plot] of Object.entries(PLOTS)) {
    const grid = plot.dataset === "grid";
    const record = poison(city, grid ? WALK_FIELDS : GRID_FIELDS);
    const context = grid ? { ...ctx, walkOf() { throw new Error("read a walk"); } } : ctx;
    for (const axis of [plot.x, plot.y]) {
      assert.equal(typeof axis.valueOf(record, context), "number", key);
    }
  }
});

test("every plot has what the chooser and the chart need", () => {
  assert.deepEqual(Object.keys(PLOTS), ["spread", "years", "size", "roads", "roadAge", "providers"]);
  assert.deepEqual(Object.keys(PLOT_GROUPS), ["grid", "walk"]);
  const unit = (axis) => axis.title.match(/\(([^)]+)\)$/)?.[1] ?? "count";
  for (const [key, plot] of Object.entries(PLOTS)) {
    assert.ok(plot.dataset in PLOT_GROUPS, key);
    assert.ok(plot.name.length <= 25, `${key}: the closed menu has 206px`);
    for (const axis of [plot.x, plot.y]) {
      assert.ok(axis.title && axis.noun && axis.format(3), key);
      assert.ok(unit(axis) !== "count" || ["log", "count"].includes(axis.scale), `${key}: no unit`);
    }
    // y = x means something only where both axes are read alike.
    assert.equal(plot.line, unit(plot.x) === unit(plot.y) && plot.x.scale === plot.y.scale, key);
    for (const provider of Object.values(PROVIDERS)) {
      assert.match(plot.help(provider), /^[A-Z].*\.$/, key);
    }
  }
  assert.equal(new Set(Object.values(PLOTS).map((p) => p.name)).size, Object.keys(PLOTS).length);
  // A sample records what is served today; a census has every upload.
  assert.match(PLOTS.years.help(PROVIDERS.gsv), /available now/);
  for (const key of PROVIDER_KEYS.filter((k) => k !== "gsv")) {
    assert.doesNotMatch(PLOTS.years.help(PROVIDERS[key]), /available now/);
  }
  assert.deepEqual(Object.entries(METRICS).filter(([, m]) => m.dataset === "walk").map(([k]) => k),
    ["streets"]);
  for (const [key, metric] of Object.entries(METRICS)) assert.ok(metric.dataset in PLOT_GROUPS, key);
});

test("an axis says which metric it is, and it is right about that", () => {
  const records = [publishedCity("a", 1), publishedCity("b", 7)];
  const byHighway = { primary: roads(10, 11), residential: roads(10, 12) };
  const walks = [...publishedWalks("a", 20, byHighway), ...publishedWalks("b", 40, byHighway)];
  const named = [];
  for (const provider of PROVIDER_KEYS) {
    const { cities, ctx } = pageData(records, walks, provider);
    for (const [key, plot] of Object.entries(PLOTS)) {
      for (const [side, axis] of [["x", plot.x], ["y", plot.y]]) {
        for (const [name, metric] of Object.entries(METRICS)) {
          const same = cities.every((c) => axis.valueOf(c, ctx) === metric.valueOf(c));
          assert.equal(axis.metricOf?.(ctx.provider) === name, same, `${provider} ${key}.${side} ${name}`);
          if (same) named.push(`${provider} ${key}.${side}`);
        }
      }
    }
  }
  assert.deepEqual(named.sort(), [
    ...PROVIDER_KEYS.flatMap((p) => [`${p} spread.x`, `${p} size.y`]),
    "gsv providers.x", "mapillary providers.y"].sort());
});

test("a square-root axis gives back what it was given, and always has numbers on it", () => {
  const { to, from, ticks } = plotAxisScale("sqrt");
  for (const years of [0, 0.25, 3, 19.6]) assert.ok(Math.abs(from(to(years)) - years) < 1e-9);
  assert.ok(to(4) === 2 * to(1), "a square root");
  assert.deepEqual(ticks(0, 20), [0, 1, 2, 5, 10, 15, 20]);
  assert.deepEqual(ticks(0, 12), [0, 1, 2, 5, 10]);
  // Two of the usual numbers, as in the first, are not enough.
  for (const [min, max] of [[1.5, 6], [1.05, 1.95], [0, 0.8], [6, 9], [2.31, 2.34], [11, 19.9]]) {
    const shown = ticks(min, max);
    assert.ok(shown.length >= 3 && shown.length <= 8, `${min}-${max}: ${shown}`);
    assert.ok(shown.every((v) => v >= min && v <= max), `${min}-${max}: ${shown}`);
    assert.equal(new Set(shown.map(String)).size, shown.length);
  }
  assert.deepEqual(ticks(1.05, 1.95), [1.2, 1.4, 1.6, 1.8]);
  assert.deepEqual(ticks(3, 3), []);
});

test("a log axis has the powers of ten, and finer numbers between two of them", () => {
  const { to, ticks } = plotAxisScale("log");
  assert.equal(to(1000), 1000, "Chart.js does the logarithm");
  assert.deepEqual(ticks(8, 200000), [10, 100, 1000, 10000, 100000]);
  assert.deepEqual(ticks(50, 500), [100, 200, 300, 400, 500], "one power is not enough");
  assert.deepEqual(ticks(150, 850), [200, 400, 600, 800]);
  assert.deepEqual(ticks(0.09, 2000), [0.1, 1, 10, 100, 1000], "a village is under 1 km²");
  assert.deepEqual(ticks(0.3, 0.9), [0.4, 0.6, 0.8]);
});

test("a log axis writes no number over another, and still has three", () => {
  const { ticks } = plotAxisScale("log");
  const shown = (min, max, width) => ticks(min, max, (values) => numbersWithRoom(values,
    (v) => width * Math.log(v / min) / Math.log(max / min), () => 28));
  assert.deepEqual(shown(50, 500, 1000), [100, 200, 300, 400, 500], "room for all");
  assert.deepEqual(shown(50, 500, 225), [100, 200, 300, 500]);
  assert.deepEqual(shown(12, 760, 225), [100, 200, 400], "even steps leave two: 200 and 400");
  assert.deepEqual(shown(8, 200000, 225), [10, 100, 1000, 10000, 100000]);
  assert.deepEqual(numbersWithRoom([10, 42, 73], (v) => v, () => 28), [10, 42], "4px is enough");
  assert.deepEqual(numbersWithRoom([900, 1000, 1100], (v) => v / 10, () => 8), [1000],
    "the power of ten, not the first");
  assert.deepEqual(numbersWithRoom([0.09, 0.1, 0.11], (v) => v * 100, () => 8), [0.1]);
});

test("a percent axis always has three numbers", () => {
  const { ticks } = plotAxisScale("percent");
  assert.deepEqual(ticks(0, 100), [0, 20, 40, 60, 80, 100]);
  assert.deepEqual(ticks(20.4, 79.4), [30, 40, 50, 60, 70], "two of the usual ones are not enough");
});

test("the (i) says how many cities have a value", () => {
  assert.equal(plotCountText(479, 1335), "479 of 1,335 cities have a value.");
  assert.equal(plotCountText(1, 883), "1 of 883 cities has a value.");
  assert.equal(plotCountText(1, 1), "1 of 1 city has a value.");
  assert.match(PLOTS.roadAge.help(), /averaged by covered length/);
});

test("the map follows the plot, and comes back to what it showed", () => {
  for (const [plot, { dataset }] of Object.entries(PLOTS)) {
    for (const [metric, { dataset: shown }] of Object.entries(METRICS)) {
      for (const last of ["age", "coverage", "coverage_any", "freshness"]) {
        const next = metricForPlot(plot, metric, last);
        assert.equal(METRICS[next].dataset, dataset, "never a plot of the other data");
        if (shown === dataset) assert.equal(next, metric, "nothing to change");
        else assert.equal(next, dataset === "walk" ? "streets" : last);
      }
    }
  }
});

test("a pile of cities at zero is counted, on the one plot that can have it", () => {
  const points = (zero, rest) => [
    ...Array.from({ length: zero }, () => ({ x: 0, y: 0 })),
    ...Array.from({ length: rest }, (_, i) => ({ x: 0, y: i + 1 })),
  ];
  assert.equal(plotPileText(PLOTS.roads, points(842, 12)), "842 of 854 cities at 0%");
  assert.equal(plotPileText(PLOTS.roads, points(1000, 3000)), "1,000 of 4,000 cities at 0%");
  assert.equal(plotPileText(PLOTS.roads, points(999, 3001)), null);
  assert.equal(plotPileText(PLOTS.roads, []), null);
  assert.equal(plotPileText(PLOTS.providers, points(842, 12)), null);
});

// Two whole records as they are published, and where landing_plot_pairs.py, the
// analysis these plots were chosen with, puts them.
test("published records are where the analysis has them", () => {
  const { cities, walks, dots } = require("./landing-plot-sample.json");
  for (const [provider, plots] of Object.entries(dots)) {
    const data = pageData(cities, walks, provider);
    assert.deepEqual(Object.keys(plots), Object.keys(PLOTS));
    for (const [key, expected] of Object.entries(plots)) {
      const points = pointsOf(key, data);
      assert.equal(points.length, 2, `${key}, ${provider}`);
      for (const [city, ...at] of points) {
        at.forEach((value, i) => assert.ok(Math.abs(value - expected[city][i]) < 1e-9,
          `${key}, ${provider}, ${city}: ${at} is not ${expected[city]}`));
      }
    }
  }
});
