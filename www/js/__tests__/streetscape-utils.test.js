// Offline unit tests for the pure helpers in streetscape-utils.js (issue #123).
// Run with `npm test` (Node's built-in test runner) — no network, no jsdom,
// no browser. These cover the numeric/date edge cases behind the B1–B4
// tooltip bugs (Infinity%/NaN) and the 0-pano epoch-date bug (#122/#69).

// Pin a west-of-UTC zone so the date-only-parse tests actually exercise the
// timezone-shift regression (CI runs in UTC, where UTC-parse bugs are
// invisible). Node honors TZ changes for subsequently created Dates.
process.env.TZ = "America/Los_Angeles";

const test = require("node:test");
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { readFileSync } = require("node:fs");

const {
  PROVIDERS,
  LOOSEST_EARLIEST_PLAUSIBLE_CAPTURE,
  METRICS,
  adaptCityRecord,
  escapeHtml,
  infoParts,
  viewerLinksHtml,
  getColor,
  coverageColor,
  getProviderFromFilename,
  isKnownProvider,
  isKnownMetric,
  parseFilterParam,
  isValidRunFilename,
  quoteForMessage,
  ECHOED_VALUE_MAX_CHARS,
  diffFilenameFor,
  isValidDiffFilename,
  recencyColor,
  FRESHNESS_BUCKETS,
  isGoogleCopyright,
  isPlausibleCaptureDate,
  panoDateOrNull,
  googleSharePercent,
  buildFilledHistogram,
  withAlpha,
  fmtYears,
  formatChangeSummary,
  runOptionLabel,
  RENDER_CAP,
  spatialStrideSample,
  computeVisibilityDelta,
  markerDateStyle,
  STREETSCAPE_DATA_BASE_URL,
  CARTO_BASEMAP_KEY,
  addBasemapLayer,
  streetwalkManifestUrl,
  fetchStreetwalkManifest,
  lookupStreetwalk,
  mergeStreetwalkStats,
  providerScreenUrl,
  fetchProviderScreen,
  screenedProviders,
  lookupScreen,
  screenVerdict,
  cityDisplayLabel,
  cityFullLabel,
  GSV_QUERY_RADIUS_M,
  haversineMeters,
  isWithinQueryRadius,
  isAdmissiblePanoRow,
  EARTH_RADIUS_M,
} = require("../streetscape-utils.js");

// --- cityDisplayLabel / cityFullLabel --------------------------------------
// Moved here from table-utils.test.js with the functions themselves: only this
// file is loaded by every page, which is why index.js had been carrying a
// hand-copied duplicate.

test("cityDisplayLabel: renders the published state and country CODES", () => {
  assert.equal(
    cityDisplayLabel({
      city: "Dublin",
      state: { name: "Indiana", code: "IN" },
      country: { name: "United States", code: "US" },
    }),
    "Dublin, IN, US"
  );
});

test("cityDisplayLabel: falls back to the full name wherever a code is absent", () => {
  // Nothing is computed here — the codes come from the aggregate, and a record
  // written before they did (or a country pycountry could not resolve, where
  // get_country_code returns None) still has to render its name rather than a
  // blank. This is also why every pre-existing expectation in the suite was
  // unaffected by the change: their fixtures carry no codes.
  assert.equal(
    cityDisplayLabel({
      city: "Seattle",
      state: { name: "Washington" },
      country: { name: "United States" },
    }),
    "Seattle, Washington, United States"
  );
  // A non-US state: get_state_abbreviation returns the name unchanged, so the
  // code IS the name and the label is simply unabbreviated on that half.
  assert.equal(
    cityDisplayLabel({
      city: "Paris",
      state: { name: "Ile-de-France", code: "Ile-de-France" },
      country: { name: "France", code: "FR" },
    }),
    "Paris, Ile-de-France, FR"
  );
});

test("cityDisplayLabel: a city-state does not repeat itself as a code", () => {
  // The de-duplication compares NAMES even though a CODE is what renders. Test
  // it against a record whose code differs from its name, or the assertion
  // passes for the wrong reason: comparing codes would emit "Singapore, SG".
  assert.equal(
    cityDisplayLabel({
      city: "Singapore",
      state: { name: "Singapore", code: "SG" },
      country: { name: "Singapore", code: "SG" },
    }),
    "Singapore, SG"
  );
  assert.equal(
    cityDisplayLabel({
      city: "Singapore",
      state: { name: "Singapore" },
      country: { name: "Singapore" },
    }),
    "Singapore, Singapore"
  );
  assert.equal(cityDisplayLabel({}), "Unknown");
});

test("cityFullLabel: never abbreviates, even when both codes are present", () => {
  // This is the string the tooltips and the free-text search read, so it has
  // to stay spelled out: abbreviating it too would stop "Indiana" matching.
  const city = {
    city: "Dublin",
    state: { name: "Indiana", code: "IN" },
    country: { name: "United States", code: "US" },
  };
  assert.equal(cityFullLabel(city), "Dublin, Indiana, United States");
  assert.notEqual(cityFullLabel(city), cityDisplayLabel(city));
  assert.equal(cityFullLabel({}), "Unknown");
});

// --- adaptCityRecord: v1/v2/v3 aggregate flattening ------------------------

// A REAL v1 record, mirroring generate_aggregate_summary_as_json's output:
// flat fields, `city` is a bare string, data_file is an object, and NONE of
// the normalized keys (provider/pano_count/pano_age_stats/
// capture_year_histogram) exist. Regression: the adapter used to pass v1
// records through raw, so index.js crashed on
// pano_age_stats.median_pano_age_years with a live pre-v2 cities.json.gz.
const V1_RECORD = {
  city: "Bellingham",
  state: { name: "Washington", code: "WA" },
  country: { name: "United States", code: "us" },
  center: { latitude: 48.75, longitude: -122.48 },
  bounds: { northeast: {}, southwest: {} },
  data_file: {
    filename: "bellingham--wa_width_5000_height_5000_step_20.csv.gz",
    size_bytes: 12345,
  },
  search_area_km2: 25,
  coverage_rate_percent: 51.2,
  panorama_counts: { unique_panos: 100, unique_google_panos: 60 },
  all_panos_age_stats: { median_pano_age_years: 4.2 },
  google_panos_age_stats: { median_pano_age_years: 3.1 },
  collection_info: { start_time: "t0", end_time: "t1", duration_seconds: 60 },
  histogram_of_capture_dates_by_year: {
    all_panos: { 2019: 40, 2020: 60 },
    google_panos: { 2019: 25, 2020: 35 },
  },
};

test("adaptCityRecord: real v1 record gains the normalized keys", () => {
  const gsv = adaptCityRecord(V1_RECORD, "gsv");
  assert.equal(gsv.provider, "gsv");
  // Normalized keys derived from the flat v1 fields, preferring the
  // official-Google subset (same rule as v2/v3).
  assert.equal(gsv.pano_count, 60);
  assert.equal(gsv.pano_age_stats.median_pano_age_years, 3.1);
  assert.deepEqual(gsv.capture_year_histogram, { 2019: 25, 2020: 35 });
  // Fields the UI iterates/branches on must exist even though v1 lacks them.
  assert.deepEqual(gsv.runs, []);
  assert.equal(gsv.change, null);
  assert.equal(gsv.copyright_info_available, true);
  // Historical flat fields survive untouched (index.js reads
  // data_file.filename and the bare-string city name).
  assert.equal(gsv.city, "Bellingham");
  assert.equal(gsv.data_file.filename, V1_RECORD.data_file.filename);
  // v1 is gsv-only.
  assert.equal(adaptCityRecord(V1_RECORD, "mapillary"), null);
});

test("adaptCityRecord: v2 gsv-only providers-less record", () => {
  const v2 = {
    city_id: "x--wa",
    city: { name: "X", state: "WA", country: "USA" },
    latest: {
      run_date: "2026-01-01",
      panorama_counts: { unique_panos: 10, unique_google_panos: 7 },
      histogram_of_capture_dates_by_year: {},
      all_panos_age_stats: {},
      coverage_rate_percent: 1,
      search_area_km2: 1,
      data_file: "a",
      json_file: "b",
    },
    runs: [{ run_date: "2026-01-01" }],
    change: null,
  };
  const gsv = adaptCityRecord(v2, "gsv");
  assert.equal(gsv.provider, "gsv");
  assert.equal(gsv.city, "X");
  assert.equal(gsv.pano_count, 7); // unique_google_panos preferred for gsv
  assert.equal(gsv.latest_run_date, "2026-01-01");
  // v2 has no providers map, so non-gsv views are absent.
  assert.equal(adaptCityRecord(v2, "mapillary"), null);
});

test("adaptCityRecord: v3 per-provider block, null when provider missing", () => {
  const v3 = {
    city_id: "bend--or",
    city: { name: "Bend", state: "OR", country: "USA" },
    providers: {
      gsv: {
        latest: {
          run_date: "2026-07-05",
          panorama_counts: { unique_panos: 100, unique_google_panos: 60 },
          histogram_of_capture_dates_by_year: {
            google_panos: { counts: { 2020: 5 } },
            all_panos: { counts: { 2020: 8 } },
          },
          google_panos_age_stats: { median_pano_age_years: 3 },
          all_panos_age_stats: { median_pano_age_years: 4 },
          coverage_rate_percent: 55,
          search_area_km2: 25,
          data_file: "c",
          json_file: "d",
        },
        runs: [{ run_date: "2026-01-01" }, { run_date: "2026-07-05" }],
        change: { from: "2026-01-01", panos_added: 5 },
      },
    },
  };
  const gsv = adaptCityRecord(v3, "gsv");
  assert.equal(gsv.pano_count, 60);
  assert.equal(gsv.runs.length, 2);
  assert.deepEqual(gsv.capture_year_histogram, { counts: { 2020: 5 } });
  // No mapillary block on this city → adapted record is null (omitted upstream).
  assert.equal(adaptCityRecord(v3, "mapillary"), null);
});

// --- Mapillary quality pass-through (issue #321) ----------------------------

const QUALITY_BLOCK = {
  n_scored: 1200,
  p10: 0.61,
  p25: 0.74,
  p50: 0.83,
  p75: 0.88,
  p90: 0.92,
  pct_ge_good: 14.2,
  pct_lt_poor: 9.8,
  n_sequences: 18,
  seq_p25: 0.7,
  seq_p50: 0.81,
  seq_p75: 0.87,
  p50_on_foot: 0.71,
  p50_vehicle: 0.85,
  n_on_foot: 300,
  n_foot_known: 1000,
};

function mapillaryV4(latestExtra = {}) {
  return {
    city_id: "bend--or",
    city: { name: "Bend", state: "OR", country: "USA" },
    providers: {
      mapillary: {
        latest: {
          run_date: "2026-09-01",
          panorama_counts: { unique_panos: 1200 },
          histogram_of_capture_dates_by_year: { all_panos: {} },
          all_panos_age_stats: { median_pano_age_years: 2 },
          coverage_rate_percent: 40,
          search_area_km2: 25,
          data_file: "c",
          json_file: "d",
          ...latestExtra,
        },
        runs: [],
        change: null,
      },
    },
  };
}

test("adaptCityRecord: the Mapillary quality block passes through as `quality`", () => {
  const meta = { n_images: 1200, median_quality_score: 0.83, quality: QUALITY_BLOCK };
  const rec = adaptCityRecord(mapillaryV4({ mapillary_meta: meta }), "mapillary");
  assert.deepEqual(rec.quality, QUALITY_BLOCK);
  assert.deepEqual(rec.mapillary_meta, meta);
});

test("adaptCityRecord: `quality` is null when absent -- never undefined, never a zero block", () => {
  // A run predating the quality_score column carries a mapillary_meta with no
  // block, and an even older one carries no mapillary_meta at all; both read
  // as one shape, null.
  const noBlock = adaptCityRecord(
    mapillaryV4({ mapillary_meta: { n_images: 5, median_quality_score: null } }),
    "mapillary"
  );
  assert.equal(noBlock.quality, null);
  const noMeta = adaptCityRecord(mapillaryV4(), "mapillary");
  assert.equal(noMeta.quality, null);
  assert.equal(noMeta.mapillary_meta, null);
  assert.equal(adaptCityRecord(V1_RECORD, "gsv").quality, null);
});

test("adaptCityRecord: `quality` is gated on PRESENCE, not on the provider name", () => {
  // The registry is not the payload (#334): a block on any provider's record
  // passes through, and the name "mapillary" alone conjures nothing.
  const other = mapillaryV4({ mapillary_meta: { quality: QUALITY_BLOCK } });
  other.providers = { thirdparty: other.providers.mapillary };
  assert.deepEqual(adaptCityRecord(other, "thirdparty").quality, QUALITY_BLOCK);
});

// --- capture_history (issue #109) ---------------------------------------------
//
// The aggregate puts the harvest pointer INSIDE the provider block it belongs
// to. These pin that the adapter reads it from the block it selected -- so a
// Mapillary view of a gsv-harvested city reads null -- and that every record
// without one reads null rather than undefined.

const HISTORY_BLOCK = {
  harvest_date: "2026-04-10",
  data_file: "bend--or_width_100_height_100_step_20_gsv_history_2026-04-10.csv.gz",
  json_file: "bend--or_width_100_height_100_step_20_gsv_history_2026-04-10.json.gz",
  unique_panos: 6,
  plausibly_dated_panos: 5,
  oldest_capture_date: "2009-06-01",
  newest_capture_date: "2024-06-01",
  years_with_imagery: 4,
};

function twoProviderV4(gsvExtra = {}) {
  const latest = {
    run_date: "2026-09-01",
    panorama_counts: { unique_panos: 10, unique_google_panos: 7 },
    histogram_of_capture_dates_by_year: { all_panos: {} },
    all_panos_age_stats: {},
    coverage_rate_percent: 40,
    search_area_km2: 25,
    data_file: "c",
    json_file: "d",
  };
  return {
    city_id: "bend--or",
    city: { name: "Bend", state: "OR", country: "USA" },
    providers: {
      gsv: { latest, runs: [], change: null, ...gsvExtra },
      mapillary: { latest, runs: [], change: null },
    },
  };
}

test("adaptCityRecord: capture_history is the provider block's own pointer", () => {
  const rec = twoProviderV4({ capture_history: HISTORY_BLOCK });
  assert.deepEqual(adaptCityRecord(rec, "gsv").capture_history, HISTORY_BLOCK);
  // Per (city, provider): the same city's Mapillary view carries nothing.
  assert.equal(adaptCityRecord(rec, "mapillary").capture_history, null);
});

test("adaptCityRecord: capture_history is null -- never undefined -- when absent", () => {
  assert.equal(adaptCityRecord(V1_RECORD, "gsv").capture_history, null);
  assert.equal(adaptCityRecord(twoProviderV4(), "gsv").capture_history, null);
});

test("filename lookups: a capture-history harvest is not a run file", () => {
  // The JS half of tests/test_naming.py's history-artifact pin (#109): the
  // harvest CSV is published beside the runs, and must never resolve to a
  // provider or pass as a ?file= run.
  const name = "bend--or_width_5000_height_5000_step_20_gsv_history_2026-07-08.csv.gz";
  assert.equal(getProviderFromFilename(name), null);
  assert.equal(isValidRunFilename(name), false);
});

// --- the registry is the authority, not a two-provider `if` ----------------
//
// These drive a THIRD provider that is not in PROVIDERS today. Every one of
// them passed before the registry flags existed -- by accident, because the
// old `isGsv ? ... : ...` happened to fall to Mapillary's shape. What they pin
// is that the fallback is a decision the registry makes, not a coincidence.

const THIRD_PROVIDER_V3 = {
  city_id: "bend--or",
  city: { name: "Bend", state: "OR", country: "USA" },
  providers: {
    thirdparty: {
      latest: {
        run_date: "2026-07-05",
        panorama_counts: { unique_panos: 40, unique_google_panos: 7 },
        histogram_of_capture_dates_by_year: {
          google_panos: { counts: { 2020: 1 } },
          all_panos: { counts: { 2021: 3 } },
        },
        google_panos_age_stats: { median_pano_age_years: 1 },
        all_panos_age_stats: { median_pano_age_years: 5 },
        coverage_rate_percent: 50,
        search_area_km2: 25,
        data_file: "c",
        json_file: "d",
      },
      runs: [],
      change: null,
    },
  },
};

test("adaptCityRecord: a provider with no copyright filter reads the all-panos blocks", () => {
  // Not registered at all, so hasCopyrightFilter is absent -> false. A census
  // provider must never inherit GSV's google-filtered preference, or its
  // headline pano count silently becomes a subset it does not publish.
  const rec = adaptCityRecord(THIRD_PROVIDER_V3, "thirdparty");
  assert.equal(rec.pano_count, 40);
  assert.deepEqual(rec.pano_age_stats, { median_pano_age_years: 5 });
  assert.deepEqual(rec.capture_year_histogram, { counts: { 2021: 3 } });
});

test("adaptCityRecord: the copyright-filtered preference is read off the registry", () => {
  // The same record, adapted as a provider the registry DOES mark as
  // copyright-filtered, must take the google_* blocks -- proving the choice
  // follows the flag rather than the literal string "gsv".
  const restore = PROVIDERS.thirdparty;
  PROVIDERS.thirdparty = { ...PROVIDERS.gsv, hasCopyrightFilter: true };
  try {
    const rec = adaptCityRecord(THIRD_PROVIDER_V3, "thirdparty");
    assert.equal(rec.pano_count, 7);
    assert.deepEqual(rec.pano_age_stats, { median_pano_age_years: 1 });
    assert.deepEqual(rec.capture_year_histogram, { counts: { 2020: 1 } });
  } finally {
    if (restore === undefined) delete PROVIDERS.thirdparty;
    else PROVIDERS.thirdparty = restore;
  }
});

test("every registered provider declares both capability flags", () => {
  // A missing flag is falsy, so an omission is not an error -- it silently
  // means "no flat imagery, no copyright filter", which for a census provider
  // is wrong in a way nothing else would surface.
  for (const [key, p] of Object.entries(PROVIDERS)) {
    assert.equal(typeof p.hasCopyrightFilter, "boolean", key);
    assert.equal(typeof p.hasFlatImagery, "boolean", key);
  }
});

test("every registered provider declares the two fields the pivoted tables render", () => {
  // Both fall back rather than throw, which is exactly why an omission
  // survives review: `shortLabel ?? label` still renders a leaf, and a missing
  // panoCountingModel just drops the "(census)"/"(sample)" parenthetical --
  // the one label telling a reader NOT to subtract a census count from a
  // sampled one. KartaView shipped without both for three releases (#295)
  // because it was registered (#225) before the pivot (#250) added them.
  for (const [key, p] of Object.entries(PROVIDERS)) {
    assert.equal(typeof p.shortLabel, "string", key);
    assert.ok(p.shortLabel.length > 0, key);
    assert.ok(
      p.panoCountingModel === "sample" || p.panoCountingModel === "census",
      `${key}: panoCountingModel must be "sample" or "census", got ${p.panoCountingModel}`
    );
  }
});

test("KartaView is declared a census, the way it is actually collected", () => {
  // The specific value, not just "one of the two": the sweep enumerates every
  // image in the circle rather than picking a nearest one per grid point, so
  // its counts are unbounded by the grid and must not be subtracted from GSV's
  // sampled ones. Krabi reads 52,224 KartaView panos against 18,784 sampled
  // GSV ones, which is exactly the subtraction the "(census)" parenthetical
  // exists to stop.
  //
  // What is deliberately NOT asserted here (#296 review): that a census
  // provider never declares hasCopyrightFilter. The two fields are orthogonal
  // capabilities -- how panos are COUNTED, and whether the provider publishes
  // a copyright field -- and today's three entries only happen to correlate
  // them. Pinning that would force the first census provider with a copyright
  // field to either fail CI or mis-declare itself, and the failure would read
  // as "your registry entry is wrong". The real coupling, that pano_count
  // follows hasCopyrightFilter, is pinned behaviourally above.
  assert.equal(PROVIDERS.kartaview.panoCountingModel, "census");
});

test("every registered provider declares whether it has a viewer fallback", () => {
  // Declared on all three, null where there is none, for the same reason the
  // capability flags are: an omitted key is falsy, which reads as "no
  // fallback" whether that was decided or forgotten. viewerLinksHtml would
  // still render, one link short, and silently.
  for (const [key, p] of Object.entries(PROVIDERS)) {
    const url = p.fallbackViewerUrl;
    assert.ok(url === null || typeof url === "function", `${key}: fallbackViewerUrl`);
    const label = p.fallbackViewerLabel;
    assert.ok(label === null || typeof label === "string", `${key}: fallbackViewerLabel`);
    assert.equal(url === null, label === null, `${key}: a fallback needs both a URL and a label`);
  }
});

test("only KartaView carries a fallback, and it is the provider whose viewer is broken", () => {
  // Issue #312. A second entry here would mean either that a working viewer
  // was given a fallback it does not need, or that this one was copied rather
  // than read -- and the caveat wording only makes sense on the provider it
  // was measured about.
  const withFallback = Object.entries(PROVIDERS)
    .filter(([, p]) => p.fallbackViewerUrl)
    .map(([key]) => key);
  assert.deepEqual(withFallback, ["kartaview"]);
  assert.match(PROVIDERS.kartaview.viewerLabel, /broken/);
});

test("KartaView's fallback needs only a position, so it covers rows the photo link cannot", () => {
  // The point of keying on geometry: a KartaView row can legitimately carry no
  // sequence (the decoder keeps a null rather than inventing one), which makes
  // the photo link unbuildable. Before #312 such a row got no link at all.
  const noSequence = { pano_lat: 8.061405, pano_lon: 98.917865 };
  assert.equal(PROVIDERS.kartaview.viewerUrl("1855176953", noSequence), null);
  assert.equal(
    PROVIDERS.kartaview.fallbackViewerUrl(noSequence),
    "https://kartaview.org/map/@8.061405,98.917865,19z"
  );

  // ...and a row with no position is not addressable by either.
  for (const row of [
    { pano_lat: null, pano_lon: 98.917865 },
    { pano_lat: 8.061405, pano_lon: undefined },
    { pano_lat: "", pano_lon: "" },
    {},
    undefined,
  ]) {
    assert.equal(PROVIDERS.kartaview.fallbackViewerUrl(row), null);
  }
});

test("a popup puts the link that works first", () => {
  // Order is the whole change: both URL builders were already correct before
  // #312, and the popup still offered only the one that opens an error page.
  const row = { sequence_id: "8313353", sequence_index: 936, pano_lat: 8.061405, pano_lon: 98.917865 };
  const html = viewerLinksHtml(PROVIDERS.kartaview, "1855176953", row);
  assert.ok(html.indexOf("kartaview.org/map/@") < html.indexOf("kartaview.org/details/"));
  assert.match(html, /rel="noopener"/);

  // A provider with no fallback renders exactly one link, as before.
  const gsv = viewerLinksHtml(PROVIDERS.gsv, "abc123", {});
  assert.equal(gsv.match(/<a /g).length, 1);
  assert.match(gsv, /map_action=pano/);

  // Neither link addressable -> no markup at all, rather than an empty <a>.
  assert.equal(viewerLinksHtml(PROVIDERS.kartaview, "1855176953", {}), "");

  // An image id is not a precondition for the fallback: a row with a position
  // and no id at all still gets the map link. This is the shape a FLAT_ONLY
  // popup can be handed, and gating the whole call on the id is what would
  // quietly make "covers strictly more rows" false.
  const idless = viewerLinksHtml(PROVIDERS.kartaview, "", {
    pano_lat: 8.061405,
    pano_lon: 98.917865,
  });
  assert.equal(idless.match(/<a /g).length, 1);
  assert.match(idless, /kartaview\.org\/map\/@/);
});

test("an id-addressed viewer builds no link without an id", () => {
  // Regression from #312's own fix: #314 hoisted viewerLinksHtml ABOVE
  // buildFlatOnlyPopupHtml's missing-id early return, so a provider whose
  // viewerUrl interpolates the id unconditionally started rendering `...pKey=`
  // -- a link to nowhere, which is the thing that early return existed to
  // prevent. Mapillary is the one this reaches: FLAT_ONLY rows only exist
  // where hasFlatImagery is true, which gsv is not.
  //
  // Asserted against the registry and viewerLinksHtml rather than against the
  // popup builder, because city.js builds a Leaflet map at load and cannot be
  // imported here. These assertions do fail on the pre-fix registry, so they
  // pin the defect; what pins the popup's call ORDER is the source check
  // further down this file, not this test.
  assert.equal(PROVIDERS.gsv.viewerUrl(""), null);
  assert.equal(PROVIDERS.mapillary.viewerUrl(""), null);
  assert.equal(viewerLinksHtml(PROVIDERS.mapillary, "", {}), "");

  // KartaView is NOT id-addressed, so an id-less row with a sequence keeps its
  // photo link -- the guard belongs to each builder, not to viewerLinksHtml.
  const row = { sequence_id: "8313353", sequence_index: 936 };
  assert.match(PROVIDERS.kartaview.viewerUrl("", row), /details\/8313353\/936/);
});

test("no registered provider builds a link it has no address for", () => {
  // The sweep the test above is not. That one names gsv and mapillary, so a
  // provider registered later inherits none of the rule -- and this is not
  // hypothetical: it was written while vis.PROVIDER_DISPLAY's panoramax entry
  // (#316) interpolated the id unconditionally, predicting that a verbatim
  // port would render a link to nowhere with this whole suite green.
  // Panoramax landed here in #334 guarded, which is the sweep working rather
  // than the prediction being wrong -- and it publishes flat imagery, so a
  // FLAT_ONLY row with no id is the same reachable shape as Mapillary's.
  //
  // KartaView passes vacuously -- it is addressed by (sequence_id,
  // sequence_index), and its own guard rejects a row carrying neither -- which
  // is the point of sweeping viewerUrl rather than the id: the rule is "no
  // link without something to address it with", not "no link without an id".
  for (const [key, p] of Object.entries(PROVIDERS)) {
    assert.equal(p.viewerUrl("", {}), null, `${key}: empty id`);
    assert.equal(p.viewerUrl(undefined, undefined), null, `${key}: no id and no row`);
  }
});

test("Panoramax links the federation viewer, addressed by picture id", () => {
  // Measured 2026-09-10 and browser-verified before shipping (#334): the
  // meta-catalog root IS the official web-viewer, its permalink params are
  // query-string, and `/api/pictures/<uuid>` resolves federation-wide -- so a
  // link needs no instance, which is what the earlier "picture JPEG" rationale
  // believed it did. A real Ames pano id.
  assert.equal(
    PROVIDERS.panoramax.viewerUrl("599c8ad1-3a21-4311-9179-82e31ed23d32", {}),
    "https://api.panoramax.xyz/?focus=pic&pic=599c8ad1-3a21-4311-9179-82e31ed23d32"
  );

  // Id-addressed, so an id-less row is unlinkable -- and unlike gsv this is
  // REACHABLE: Panoramax declares hasFlatImagery, so a FLAT_ONLY popup can be
  // handed an empty id. (The sweep above asserts the null; this says why it
  // matters here.)
  assert.equal(PROVIDERS.panoramax.viewerUrl("", { pano_lat: 42.078, pano_lon: -93.705 }), null);

  // One link and no fallback: the popup offers the viewer alone, because the
  // viewer works. A second link here would mean #312's rule was copied rather
  // than read.
  const html = viewerLinksHtml(PROVIDERS.panoramax, "599c8ad1-3a21-4311-9179-82e31ed23d32", {});
  assert.equal(html.match(/<a /g).length, 1);
  assert.match(html, /api\.panoramax\.xyz\/\?focus=pic&pic=/);
  assert.match(html, /rel="noopener"/);
});

test("a Panoramax id cannot break out of the href it is interpolated into", () => {
  // The id-addressed half of the escaping contract below. pano_id is a
  // nullable STRING column here as everywhere else, and this URL puts it in a
  // query parameter behind an existing `&`, so an unencoded `&` or `"` would
  // add a parameter or end the attribute rather than merely look wrong.
  const url = PROVIDERS.panoramax.viewerUrl('a" onmouseover=alert(1)&x=1', {});
  for (const bad of ['"', " ", "&x=", "<", ">"]) {
    assert.equal(url.includes(bad), false, `left ${bad} unencoded in ${url}`);
  }
  assert.match(url, /\?focus=pic&pic=a%22/);
});

test("a row value cannot break out of the href it is interpolated into", () => {
  // viewerLinksHtml states, as a contract on the registry, that every builder
  // percent-encodes what it takes from a row -- because the URL goes into
  // popup markup with no further escaping. sequence_id is a nullable STRING
  // column, so a corrupt or hostile value is a decode away, not a schema
  // violation, and a raw quote would end the attribute and start a new one.
  const hostile = {
    sequence_id: '1" onmouseover="alert(1)',
    sequence_index: 1,
    pano_lat: 8.0,
    pano_lon: 98.0,
  };
  const html = viewerLinksHtml(PROVIDERS.kartaview, "p", hostile);
  assert.equal(html.match(/<a /g).length, 2);
  assert.equal(html.includes('onmouseover="'), false);
  assert.match(html, /details\/1%22%20onmouseover%3D%22alert\(1\)\/1/);
});

test("city.js renders provider links only through viewerLinksHtml", () => {
  // A source check for the same reason as the basemap one below: a popup that
  // interpolated provider.viewerUrl(...) directly would render perfectly, with
  // the broken KartaView link back on top and nothing to notice it.
  const src = stripComments(readFileSync(require.resolve("../city.js"), "utf8"));
  assert.equal(
    /viewerUrl\s*\(/.test(src),
    false,
    "city.js builds a viewer link itself; call viewerLinksHtml(provider, panoId, row) instead"
  );
  assert.equal((src.match(/viewerLinksHtml\s*\(/g) || []).length, 2, "both popup builders");

  // The flat-only builder must ask for its links BEFORE the missing-id early
  // return, not after it. KartaView's fallback keys on position, so a row with
  // coordinates and no image id is exactly the row the fallback was added for
  // -- and gating the call on the id put that row back to no link at all,
  // silently, while every test above still passed.
  const flatBuilder = src.slice(src.indexOf("function buildFlatOnlyPopupHtml"));
  assert.ok(
    flatBuilder.indexOf("viewerLinksHtml(") < flatBuilder.indexOf("if (!panoId)"),
    "buildFlatOnlyPopupHtml returns before building its links; hoist the call"
  );
});

/**
 * Drop comments from JS source so a source-inspection test reads only code.
 *
 * Deliberately crude: block comments, and lines that are ENTIRELY a line
 * comment. A trailing `// …` on a code line survives, which is fine here —
 * the point is that a comment ABOUT the old branch (there is one, in city.js's
 * providerHasCopyrightFilter docblock) must not read as the branch itself.
 *
 * @param {string} src - JavaScript source.
 * @returns {string} The same source with comments blanked out.
 */
function stripComments(src) {
  return src
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .split("\n")
    .filter((line) => !/^\s*\/\//.test(line))
    .join("\n");
}

test("city.js asks the registry for the copyright split, not for the provider's name", () => {
  // A source check because no behavioural one can catch this: city.js has FOUR
  // branches deciding the same thing (does this provider publish a copyright
  // field?), and with only gsv and mapillary registered, `=== "gsv"` and
  // hasCopyrightFilter agree on every input. The fifth site that spells it the
  // old way would therefore ship green and only misbehave for a provider that
  // does not exist yet.
  //
  // Scoped to city.js on purpose: index.js still compares against "gsv" in
  // setProvider and at load, but those are the URL-param DEFAULT (?provider=
  // is omitted for gsv), not a question about what the provider publishes.
  const src = stripComments(readFileSync(require.resolve("../city.js"), "utf8"));
  for (const forbidden of [
    'providerGlobal === "gsv"',
    'providerGlobal !== "gsv"',
    'providerGlobal === "mapillary"',
    'providerGlobal !== "mapillary"',
  ]) {
    assert.ok(!src.includes(forbidden), `city.js still branches on ${forbidden}`);
  }
  // ...and what it asks instead is a flag the registry actually declares.
  assert.match(src, /PROVIDERS\[providerGlobal\]\?\.hasCopyrightFilter/);
  assert.equal(typeof PROVIDERS.gsv.hasCopyrightFilter, "boolean");
});

test("the unknown-provider date floor is the loosest registered one, not a named provider", () => {
  const floors = Object.values(PROVIDERS).map((p) => p.earliestPlausibleCapture.getTime());
  assert.equal(LOOSEST_EARLIEST_PLAUSIBLE_CAPTURE.getTime(), Math.min(...floors));
  // An unknown provider drops as little as possible: a too-tight fallback
  // deletes real imagery from the map, which is the more expensive error.
  const old = panoDateOrNull("2005-06-01");
  assert.equal(isPlausibleCaptureDate(old, "notaprovider"), true);
  assert.equal(isPlausibleCaptureDate(old, "gsv"), false);
});

// --- issue #367: the GSV query radius --------------------------------------

test("haversineMeters is great-circle, not planar: 1° of longitude at 60°N is ~55.6 km", () => {
  // The planar sqrt(dlat²+dlon²)·111000 the Python stats used before #367
  // said 111 km here; it ignored cos(latitude).
  assert.ok(Math.abs(haversineMeters(60, 0, 60, 1) - 55597) < 1);
  assert.ok(Math.abs(haversineMeters(0, 0, 1, 0) - 111195) < 1);
  // A missing coordinate is NaN, never 0 (0 would read as "on the point").
  assert.ok(Number.isNaN(haversineMeters(47, -122, null, -122)));
  assert.ok(Number.isNaN(haversineMeters(47, -122, undefined, -122)));
});

test("isWithinQueryRadius drops only a GSV pano strictly beyond GSV_QUERY_RADIUS_M", () => {
  assert.equal(GSV_QUERY_RADIUS_M, 50);
  // 1 m of latitude is 1/111195 degrees, so these sit at ~49 m and ~51 m.
  const at = (m) => ({ query_lat: 47, query_lon: -122, pano_lat: 47 + m / 111195, pano_lon: -122 });
  assert.equal(isWithinQueryRadius(at(49), "gsv"), true);
  assert.equal(isWithinQueryRadius(at(51), "gsv"), false);
  // Anchorage query, Kerala pano (#367's worst case): far, and dropped.
  const kerala = { query_lat: 61.2, query_lon: -149.9, pano_lat: 9.5, pano_lon: 76.34 };
  assert.equal(isWithinQueryRadius(kerala, "gsv"), false);
  // An unset provider defaults to gsv, as isPlausibleCaptureDate does.
  assert.equal(isWithinQueryRadius(kerala, null), false);
  // Census providers are never filtered; neither is an unmeasurable row.
  assert.equal(isWithinQueryRadius(kerala, "mapillary"), true);
  assert.equal(isWithinQueryRadius({ ...kerala, pano_lat: null }, "gsv"), true);
});

// One ULP up or down from a double, so a test can land on an exact float.
function nextFloat(x, up) {
  const f = new Float64Array([x]);
  const b = new BigInt64Array(f.buffer);
  b[0] += up ? 1n : -1n; // x > 0 here, so the bit pattern orders like the value
  return f[0];
}

test("isWithinQueryRadius: a pano at EXACTLY GSV_QUERY_RADIUS_M is within it", () => {
  // Strictly greater-than, as analysis.apply_query_radius. A 49/51 pair
  // cannot tell > from >=, so walk ULPs until the distance is exactly 50.
  let lat = GSV_QUERY_RADIUS_M / (EARTH_RADIUS_M * Math.PI / 180);
  let d = haversineMeters(0, 0, lat, 0);
  for (let i = 0; i < 64 && d !== GSV_QUERY_RADIUS_M; i++) {
    lat = nextFloat(lat, d < GSV_QUERY_RADIUS_M);
    d = haversineMeters(0, 0, lat, 0);
  }
  assert.equal(d, GSV_QUERY_RADIUS_M, "no float latitude lands exactly on 50 m");
  assert.equal(isWithinQueryRadius({ query_lat: 0, query_lon: 0, pano_lat: lat, pano_lon: 0 }, "gsv"), true);
});

test("isAdmissiblePanoRow: city.js draws a dated, located OK row within the query radius", () => {
  const ok = {
    status: "OK", capture_date: "2024-06-01", pano_id: "p",
    query_lat: 47, query_lon: -122, pano_lat: 47 + 10 / 111195, pano_lon: -122,
  };
  assert.equal(isAdmissiblePanoRow(ok, "gsv"), true);
  // #367: the same row 1.1 km from its query point is not drawn for gsv...
  const far = { ...ok, pano_lat: 47.01 };
  assert.equal(isAdmissiblePanoRow(far, "gsv"), false);
  // ...but is for a census provider, which has no radius to overshoot.
  assert.equal(isAdmissiblePanoRow(far, "mapillary"), true);
  // The pre-existing admission rules, now in one place.
  assert.equal(isAdmissiblePanoRow({ ...ok, status: "NO_DATE" }, "gsv"), false);
  assert.equal(isAdmissiblePanoRow({ ...ok, capture_date: "" }, "gsv"), false);
  assert.equal(isAdmissiblePanoRow({ ...ok, pano_id: "" }, "gsv"), false);
  assert.equal(isAdmissiblePanoRow({ ...ok, pano_lat: null }, "gsv"), false);
  // 0.0 is a valid coordinate, not a missing one.
  assert.equal(
    isAdmissiblePanoRow({ ...ok, query_lat: 0, query_lon: 0, pano_lat: 0, pano_lon: 0 }, "gsv"),
    true,
  );
});

test("city.js processRows admits pano rows only through isAdmissiblePanoRow", () => {
  // city.js has no export shim, so its call site is pinned by source: a
  // processRows that stopped asking the helper would draw far GSV panos with
  // every test above still green.
  const src = readFileSync(require.resolve("../city.js"), "utf8");
  const body = src.slice(src.indexOf("function processRows(rows)"));
  assert.match(body, /if \(!isAdmissiblePanoRow\(row, providerGlobal\) \|\| processedPanos\.has\(row\.pano_id\)\) continue;/);
  // ...and asks it BEFORE recording the id, so a far row cannot shadow a near one.
  assert.ok(body.indexOf("isAdmissiblePanoRow(row") < body.indexOf("processedPanos.add(row.pano_id)"));
});

// --- issue #116: any-imagery coverage stratification -----------------------

test("adaptCityRecord: mapillary any-imagery coverage is surfaced and exceeds 360°", () => {
  const v3 = {
    city_id: "bend--or",
    city: { name: "Bend", state: "OR", country: "USA" },
    providers: {
      mapillary: {
        latest: {
          run_date: "2026-07-05",
          panorama_counts: { unique_panos: 40 },
          histogram_of_capture_dates_by_year: { all_panos: { counts: { 2021: 3 } } },
          all_panos_age_stats: { median_pano_age_years: 5 },
          coverage_rate_percent: 50,
          any_imagery_coverage_rate_percent: 75,
          num_flat_images: 120,
          search_area_km2: 25,
          data_file: "c",
          json_file: "d",
        },
        runs: [{ run_date: "2026-07-05", coverage_rate_percent: 50,
                 any_imagery_coverage_rate_percent: 75 }],
        change: null,
      },
    },
  };
  const mly = adaptCityRecord(v3, "mapillary");
  assert.equal(mly.coverage_rate_percent, 50);
  assert.equal(mly.any_imagery_coverage_rate_percent, 75);
  assert.equal(mly.num_flat_images, 120);
});

test("adaptCityRecord: any-imagery falls back to 360° when absent (GSV / pre-v7)", () => {
  const v2 = {
    city_id: "x--y",
    city: { name: "X", state: null, country: "USA" },
    latest: {
      run_date: "2026-07-05",
      panorama_counts: { unique_panos: 10, unique_google_panos: 8 },
      histogram_of_capture_dates_by_year: { all_panos: { counts: {} } },
      all_panos_age_stats: { median_pano_age_years: 2 },
      coverage_rate_percent: 88,
      // no any_imagery_coverage_rate_percent, no num_flat_images
      search_area_km2: 9,
      data_file: "c",
      json_file: "d",
    },
    runs: [],
  };
  const gsv = adaptCityRecord(v2, "gsv");
  assert.equal(gsv.any_imagery_coverage_rate_percent, 88); // === 360° rate
  assert.equal(gsv.num_flat_images, null);
});

// --- schema v12: grid size in sample points --------------------------------

test("adaptCityRecord: grid size and geometry are surfaced from a v3 record", () => {
  const v3 = {
    city_id: "corvallis--or",
    city: { name: "Corvallis", state: "OR", country: "USA" },
    providers: {
      gsv: {
        latest: {
          run_date: "2026-07-05",
          panorama_counts: { unique_panos: 10, unique_google_panos: 8 },
          histogram_of_capture_dates_by_year: {},
          all_panos_age_stats: {},
          coverage_rate_percent: 40,
          search_area_km2: 25,
          total_search_points: 62_500,
          grid: { width_meters: 5000, height_meters: 5000, step_length_meters: 20 },
          data_file: "c",
          json_file: "d",
        },
        runs: [],
      },
    },
  };
  const gsv = adaptCityRecord(v3, "gsv");
  // The denominator coverage_rate_percent is a percentage OF: without it a
  // village's 40% and a metro's 40% are indistinguishable.
  assert.equal(gsv.total_search_points, 62_500);
  assert.deepEqual(gsv.grid, {
    width_meters: 5000,
    height_meters: 5000,
    step_length_meters: 20,
  });
});

test("adaptCityRecord: grid keys are null — not undefined, not all-null objects — when absent", () => {
  // v2 records will never carry them, and v1 predates them entirely. Both must
  // read as an explicit null so a consumer can write `if (rec.grid)` and get a
  // sound answer; an object of nulls would be truthy and render "null × null".
  const v2 = {
    city_id: "x--y",
    city: { name: "X", state: null, country: "USA" },
    latest: {
      run_date: "2026-07-05",
      panorama_counts: { unique_panos: 10 },
      histogram_of_capture_dates_by_year: {},
      all_panos_age_stats: {},
      coverage_rate_percent: 88,
      search_area_km2: 9,
      data_file: "c",
      json_file: "d",
    },
    runs: [],
  };
  const fromV2 = adaptCityRecord(v2, "gsv");
  assert.equal(fromV2.total_search_points, null);
  assert.equal(fromV2.grid, null);

  const fromV1 = adaptCityRecord(V1_RECORD, "gsv");
  assert.equal(fromV1.total_search_points, null);
  assert.equal(fromV1.grid, null);
});

test("METRICS.coverage_any: reads any-imagery rate, falls back to 360°", () => {
  const m = METRICS.coverage_any;
  assert.equal(isKnownMetric("coverage_any"), true);
  // Prefers the any-imagery number when present...
  assert.equal(
    m.valueOf({ any_imagery_coverage_rate_percent: 75, coverage_rate_percent: 50 }),
    75
  );
  // ...falls back to the 360° rate when it's missing (GSV / old data)...
  assert.equal(m.valueOf({ coverage_rate_percent: 50 }), 50);
  // ...and is null when neither exists.
  assert.equal(m.valueOf({}), null);
  // Reuses the coverage color scale (provider-independent, like `coverage`).
  assert.equal(m.color(50), METRICS.coverage.color(50));
});

// --- escapeHtml: XSS guard for data-derived strings -------------------------

test("escapeHtml: neutralizes markup in third-party strings", () => {
  // A hostile Mapillary contributor name must not survive as markup.
  assert.equal(
    escapeHtml('<img src=x onerror=alert(1)>'),
    "&lt;img src=x onerror=alert(1)&gt;"
  );
  assert.equal(
    escapeHtml(`"quoted" & 'single' <tag>`),
    "&quot;quoted&quot; &amp; &#39;single&#39; &lt;tag&gt;"
  );
  // Benign strings pass through unchanged.
  assert.equal(escapeHtml("© Mapillary contributor 42"), "© Mapillary contributor 42");
});

test("escapeHtml: non-string inputs are safe", () => {
  assert.equal(escapeHtml(null), "");
  assert.equal(escapeHtml(undefined), "");
  assert.equal(escapeHtml(12345), "12345");
});

// --- isValidRunFilename: ?file= URL-parameter validation --------------------

test("isValidRunFilename: accepts every run-filename generation", () => {
  // Legacy undated
  assert.ok(isValidRunFilename("bend--or_width_5000_height_5000_step_20.csv.gz"));
  // Buggy float step
  assert.ok(isValidRunFilename("bend--or_width_5000_height_5000_step_20.0.csv.gz"));
  // Dated, tokenless (gsv)
  assert.ok(isValidRunFilename("bend--or_width_5000_height_5000_step_20_2026-07-05.csv.gz"));
  // Dated, provider-tagged
  assert.ok(
    isValidRunFilename("bend--or_width_5000_height_5000_step_20_mapillary_2026-07-05.csv.gz")
  );
  // Slug with interior period (st.-louis rule)
  assert.ok(
    isValidRunFilename("st.-louis--mo_width_5000_height_5000_step_20_2026-07-05.csv.gz")
  );
});

test("isValidRunFilename: rejects traversal and non-run artifacts", () => {
  // Path traversal / separators — the attack the validator exists for.
  assert.equal(isValidRunFilename("../../../etc/passwd"), false);
  assert.equal(
    isValidRunFilename("../other/x_width_1_height_1_step_1_2026-01-01.csv.gz"),
    false
  );
  assert.equal(
    isValidRunFilename("a\\b_width_1_height_1_step_1_2026-01-01.csv.gz"),
    false
  );
  // URL metacharacters that could smuggle a query/fragment.
  assert.equal(
    isValidRunFilename("a?b_width_1_height_1_step_1_2026-01-01.csv.gz"),
    false
  );
  // Non-run artifacts: diff files, history files, working files.
  assert.equal(isValidRunFilename("bend--or_diff_2026-04-01_to_2026-07-01.csv.gz"), false);
  assert.equal(
    isValidRunFilename("bend--or_width_5000_height_5000_step_20_gsv_history_2026-07-05.csv.gz"),
    false
  );
  assert.equal(
    isValidRunFilename("bend--or_width_5000_height_5000_step_20_2026-07-05.csv.gz.rejected"),
    false
  );
  assert.equal(isValidRunFilename("cities.json.gz"), false);
  assert.equal(isValidRunFilename(""), false);
  assert.equal(isValidRunFilename(null), false);
});

test("isValidRunFilename: rejects a provider token this build doesn't know", () => {
  // Issue #338. Structurally this IS a run filename -- it is exactly what
  // naming.generate_run_filename would emit for a provider we have not
  // registered -- and it used to pass, whereupon getProviderFromFilename
  // called it gsv and city.js rendered it as Google's. naming.parse_filename
  // has always raised ValueError on this name; the JS mirror now refuses it
  // too, so ?file= treats it as absent rather than as a Street View run.
  assert.equal(
    isValidRunFilename("bend--or_width_5000_height_5000_step_20_notaprovider_2026-07-05.csv.gz"),
    false
  );
  // The undated variant of the same mistake (the token is optional and so is
  // the date, so both orders of "present" have to be checked).
  assert.equal(
    isValidRunFilename("bend--or_width_5000_height_5000_step_20_notaprovider.csv.gz"),
    false
  );
  // A prototype member as the token: `PROVIDERS["constructor"]` is truthy, so
  // a lookup that is not Object.hasOwn-based would accept this one.
  assert.equal(
    isValidRunFilename("bend--or_width_5000_height_5000_step_20_constructor_2026-07-05.csv.gz"),
    false
  );
  // ...while a REGISTERED token in the same position still passes, so the
  // rejection above is about the registry and not about the shape.
  assert.ok(
    isValidRunFilename("bend--or_width_5000_height_5000_step_20_kartaview_2026-07-05.csv.gz")
  );
});

test("isValidRunFilename: is exactly 'getProviderFromFilename resolved'", () => {
  // The two used to be separate regexes that had to agree, which is how they
  // came to disagree: the validator accepted an unknown token and the lookup
  // silently renamed it gsv (#338). Pinning the equivalence means a future
  // widening of one cannot open a hole in the other.
  const names = [
    "bend--or_width_5000_height_5000_step_20.csv.gz",
    "bend--or_width_5000_height_5000_step_20.0.csv.gz",
    "bend--or_width_5000_height_5000_step_20_2026-07-05.csv.gz",
    "bend--or_width_5000_height_5000_step_20_mapillary_2026-07-05.csv.gz",
    "bend--or_width_5000_height_5000_step_20_notaprovider_2026-07-05.csv.gz",
    "bend--or_diff_2026-04-01_to_2026-07-01.csv.gz",
    "../../../etc/passwd",
    "cities.json.gz",
    "",
    null,
    undefined,
    42,
  ];
  for (const name of names) {
    assert.equal(
      isValidRunFilename(name),
      getProviderFromFilename(name) !== null,
      `disagreement on ${JSON.stringify(name)}`
    );
  }
});

// --- isKnownProvider / getProviderFromFilename: prototype-safe lookups ------

test("isKnownProvider: real keys yes, prototype members no", () => {
  assert.equal(isKnownProvider("gsv"), true);
  assert.equal(isKnownProvider("mapillary"), true);
  assert.equal(isKnownProvider("notaprovider"), false);
  // Object.prototype members are truthy via PROVIDERS[key] but are NOT
  // providers — ?provider=constructor used to break the whole UI.
  assert.equal(isKnownProvider("constructor"), false);
  assert.equal(isKnownProvider("hasOwnProperty"), false);
  assert.equal(isKnownProvider(null), false);
  assert.equal(isKnownProvider(undefined), false);
});

test("getProviderFromFilename: token detection is prototype-safe", () => {
  assert.equal(
    getProviderFromFilename("bend--or_width_5000_height_5000_step_20_2026-07-05.csv.gz"),
    "gsv");
  assert.equal(
    getProviderFromFilename("bend--or_width_5000_height_5000_step_20_mapillary_2026-07-05.csv.gz"),
    "mapillary");
  // Unknown and prototype-member tokens are BOTH null, not gsv (#338). A
  // prototype member is the sharper of the two: `PROVIDERS["constructor"]` is
  // truthy, so only an Object.hasOwn lookup rejects it.
  assert.equal(
    getProviderFromFilename("bend--or_width_5000_height_5000_step_20_notaprovider_2026-07-05.csv.gz"),
    null);
  assert.equal(
    getProviderFromFilename("bend--or_width_5000_height_5000_step_20_constructor_2026-07-05.csv.gz"),
    null);
});

test("getProviderFromFilename: no token means gsv, an UNKNOWN token means null", () => {
  // The distinction issue #338 is entirely about. "No token means gsv" is a
  // contract that must not change -- pre-2026 undated files carry no token
  // and their published URLs have to keep resolving -- so the fix could not
  // simply stop defaulting. Both legacy generations are pinned here beside
  // the case that now refuses, so a later tightening cannot take the legacy
  // names with it.
  assert.equal(
    getProviderFromFilename("bend--or_width_5000_height_5000_step_20.csv.gz"), "gsv");
  assert.equal(
    getProviderFromFilename("bend--or_width_5000_height_5000_step_20.0.csv.gz"), "gsv");
  assert.equal(
    getProviderFromFilename("bend--or_width_5000_height_5000_step_20_2026-07-05.csv.gz"), "gsv");
  // An unknown token, dated and undated.
  assert.equal(
    getProviderFromFilename("bend--or_width_5000_height_5000_step_20_notaprovider_2026-07-05.csv.gz"),
    null);
  assert.equal(
    getProviderFromFilename("bend--or_width_5000_height_5000_step_20_notaprovider.csv.gz"),
    null);
});

test("getProviderFromFilename: a name that is not a run filename resolves to nothing", () => {
  // These used to answer "gsv" as confidently as a real Street View run does,
  // because the old regex only looked for a token and defaulted on a miss --
  // so a caller could not tell a legacy GSV run from a diff file, an
  // aggregate, or a traversal attempt. The JS mirror of
  // naming.parse_filename's "doesn't match expected format" ValueError.
  for (const notARun of [
    "bend--or_diff_2026-04-01_to_2026-07-01.csv.gz",
    "cities.json.gz",
    "bend--or_width_5000_height_5000_step_20_2026-07-05.csv.gz.rejected",
    "../other/x_width_1_height_1_step_1_2026-01-01.csv.gz",
    "a?b_width_1_height_1_step_1_2026-01-01.csv.gz",
    "",
    null,
    undefined,
    42,
    {},
  ]) {
    assert.equal(getProviderFromFilename(notARun), null,
      `expected null for ${JSON.stringify(notARun)}`);
  }
});

test("getProviderFromFilename: every registered provider round-trips its own filename", () => {
  // Sweeps the registry rather than naming providers, so adding one cannot
  // land with a token the lookup does not resolve. Together with
  // test_the_js_registry_covers_every_known_provider_too (tests/test_vis.py),
  // which pins PROVIDERS to naming.KNOWN_PROVIDERS, this closes the chain:
  // every provider Python can WRITE a filename for, JS can READ one for.
  for (const provider of Object.keys(PROVIDERS)) {
    // The generation rule from naming.generate_run_filename: gsv emits no
    // token, everyone else emits theirs.
    const token = provider === "gsv" ? "" : `_${provider}`;
    const name = `bend--or_width_5000_height_5000_step_20${token}_2026-07-05.csv.gz`;
    assert.equal(getProviderFromFilename(name), provider, `round-trip failed for ${provider}`);
    assert.ok(isValidRunFilename(name), `${provider} run rejected by isValidRunFilename`);
  }
});

test("getProviderFromFilename: a real Panoramax run resolves to panoramax, not gsv", () => {
  // The actual name of the committed Ames run (issue #334). Before the
  // registry entry existed this returned "gsv" -- an unknown token falls back
  // rather than failing -- so city.js rendered 135,389 Panoramax pictures
  // under Google's attribution, colour ramp and 2007 date floor, behind a
  // "Google only" toggle whose default mode hid every one of them. Nothing
  // about that page looked broken, which is why it is pinned here.
  const name =
    "ames--iowa--united-states_width_14683_height_11442_step_20_panoramax_2026-09-06.csv.gz";
  assert.equal(getProviderFromFilename(name), "panoramax");
  assert.equal(isValidRunFilename(name), true);
  assert.equal(isKnownProvider("panoramax"), true);
});

// --- quoteForMessage: echoing an untrusted value back at the reader ---------

test("quoteForMessage: quotes a short value whole and caps a long one", () => {
  // A real run filename must survive intact -- the message is worthless if it
  // truncates the thing it is refusing.
  const realName =
    "ames--iowa--united-states_width_14683_height_11442_step_20_panoramax_2026-09-06.csv.gz";
  assert.ok(realName.length <= ECHOED_VALUE_MAX_CHARS);
  assert.equal(quoteForMessage(realName), `"${realName}"`);

  // Over the cap: truncated, ellipsised, and still delimited at both ends so
  // the echoed span has a visible end.
  const long = "x".repeat(ECHOED_VALUE_MAX_CHARS + 500);
  const quoted = quoteForMessage(long);
  assert.equal(quoted, `"${"x".repeat(ECHOED_VALUE_MAX_CHARS)}…"`);
  assert.ok(quoted.length < long.length);
});

test("quoteForMessage: bounds an attacker's echo on the trusted origin", () => {
  // ?file= is attacker-chosen and the refusal message renders it on
  // makeabilitylab.cs.washington.edu. It is not an injection -- showLoadError
  // writes textContent -- but an UNBOUNDED echo lets a crafted link publish a
  // paragraph of arbitrary prose under the lab's domain, which is a different
  // and real problem. Pin the bound, not the wording.
  const scam = "SECURITY ALERT: your account is locked. Call +1-555-0100 to restore access. "
    .repeat(40);
  const quoted = quoteForMessage(scam);
  assert.equal(Array.from(quoted).length, ECHOED_VALUE_MAX_CHARS + 3); // 2 quotes + ellipsis
  // ~3,000 characters in, under 100 out: the cap has to bite hard enough that
  // the message cannot carry a paragraph, not merely trim one.
  assert.ok(Array.from(quoted).length < scam.length / 10);
});

test("quoteForMessage: a cap landing mid-emoji does not emit a lone surrogate", () => {
  // Sliced by code point, not by .length. A lone surrogate is invalid UTF-16
  // and renders as a replacement character, which looks like OUR bug in an
  // error message that is already about something being malformed.
  const emoji = "🛰".repeat(ECHOED_VALUE_MAX_CHARS + 10);
  const quoted = quoteForMessage(emoji);
  assert.equal(quoted, `"${"🛰".repeat(ECHOED_VALUE_MAX_CHARS)}…"`);
  for (const ch of quoted) assert.ok(ch.codePointAt(0) < 0xd800 || ch.codePointAt(0) > 0xdfff);
});

test("quoteForMessage: non-strings and empties stringify rather than throw", () => {
  assert.equal(quoteForMessage(null), '""');
  assert.equal(quoteForMessage(undefined), '""');
  assert.equal(quoteForMessage(""), '""');
  assert.equal(quoteForMessage(42), '"42"');
});

// --- display helpers shared by index.js and city.js -------------------------

test("withAlpha: rgb and rgba inputs gain the alpha; others pass through", () => {
  assert.equal(withAlpha("rgb(253, 141, 60)", 0.3), "rgba(253, 141, 60, 0.3)");
  assert.equal(withAlpha("rgba(1,2,3,0.9)", 0.5), "rgba(1, 2, 3, 0.5)");
  assert.equal(withAlpha("#ff0000", 0.3), "#ff0000");
  assert.equal(withAlpha(null, 0.3), null);
});

test("fmtYears: value and null", () => {
  assert.equal(fmtYears(4.2), "4.2 years");
  assert.equal(fmtYears(0), "0.0 years");
  assert.equal(fmtYears(null), "—");
  assert.equal(fmtYears(undefined), "—");
});

test("formatChangeSummary: full block, minimal block, and absent", () => {
  assert.equal(formatChangeSummary(null), null);
  assert.equal(formatChangeSummary(undefined), null);

  const full = formatChangeSummary({
    from: "2026-01-15",
    panos_added: 1234,
    panos_removed: 56,
    capture_date_changed: 7,
    coverage_delta_pct: -0.25,
  });
  assert.equal(full.from, "2026-01-15");
  assert.equal(full.added, `+${(1234).toLocaleString()} new`);
  assert.equal(full.removed, "−56 removed");
  assert.equal(full.redated, "7 panos re-dated");
  assert.equal(full.coverage, "-0.25 pct points");

  // city.js's per-run JSON uses from_run_date; zero/absent fields degrade
  const minimal = formatChangeSummary({ from_run_date: "2026-04-01" });
  assert.equal(minimal.from, "2026-04-01");
  assert.equal(minimal.added, "+0 new");
  assert.equal(minimal.removed, "−0 removed");
  assert.equal(minimal.redated, null);
  assert.equal(minimal.coverage, null);

  // Positive coverage gets an explicit sign
  assert.equal(
    formatChangeSummary({ from: "x", coverage_delta_pct: 1.5 }).coverage,
    "+1.50 pct points");
  // What rounds to nothing has no sign of a loss.
  assert.equal(
    formatChangeSummary({ from: "x", coverage_delta_pct: -0.004 }).coverage,
    "+0.00 pct points");
});

// --- isGoogleCopyright: whole-string © [YYYY ]Google match ----------------

test("isGoogleCopyright: matches only the two official whole strings", () => {
  assert.equal(isGoogleCopyright("© Google"), true);
  // From 2026-10-21 Google stamps the year into the official copyright.
  assert.equal(isGoogleCopyright("© 2026 Google"), true);
  // Real contributor names that contain "Google", one with a year.
  assert.equal(isGoogleCopyright("© MIB 2023 - Google Virtual Tours Agency"), false);
  assert.equal(isGoogleCopyright("© IWorkForGoogleForFree"), false);
  assert.equal(isGoogleCopyright("© A Google User"), false);
  assert.equal(isGoogleCopyright("© 26 Google"), false);
  assert.equal(isGoogleCopyright("© 2026 Google "), false);
  // Photographer names can contain "Google" — must NOT match on substring.
  assert.equal(isGoogleCopyright("Google Street View contributor"), false);
  assert.equal(isGoogleCopyright("© Google, Inc"), false);
  assert.equal(isGoogleCopyright("© Jane Doe"), false);
  assert.equal(isGoogleCopyright(null), false);
  assert.equal(isGoogleCopyright(undefined), false);
  assert.equal(isGoogleCopyright(""), false);
});

// --- isPlausibleCaptureDate: the JS mirror of the #213 bound ----------------

test("isPlausibleCaptureDate: rejects impossible dates, keeps real ones", () => {
  assert.equal(isPlausibleCaptureDate(panoDateOrNull("2022-06-01"), "gsv"), true);
  // The two shapes seen in production contributor EXIF
  assert.equal(isPlausibleCaptureDate(panoDateOrNull("2611-09-01"), "gsv"), false);
  assert.equal(isPlausibleCaptureDate(panoDateOrNull("1970-08-01"), "gsv"), false);
  // Absent/unparseable is handled here too, so callers need one check
  assert.equal(isPlausibleCaptureDate(null, "gsv"), false);
  assert.equal(isPlausibleCaptureDate(panoDateOrNull("nonsense"), "gsv"), false);
});

test("isPlausibleCaptureDate: the floor is per-provider, not the color-scale launch date", () => {
  // 2005 predates Street View but is ordinary for Mapillary, whose
  // contributors upload genuinely old photographs.
  assert.equal(isPlausibleCaptureDate(panoDateOrNull("2005-06-01"), "gsv"), false);
  assert.equal(isPlausibleCaptureDate(panoDateOrNull("2005-06-01"), "mapillary"), true);
  // ...and the bound is NOT PROVIDERS[p].launchDate, which anchors the color
  // ramp: 2010 Mapillary imagery predates that date and must still pass.
  assert.ok(panoDateOrNull("2010-01-01") < PROVIDERS.mapillary.launchDate);
  assert.equal(isPlausibleCaptureDate(panoDateOrNull("2010-01-01"), "mapillary"), true);
  // An unknown provider falls back to the loosest floor rather than dropping
  // everything before 2007.
  assert.equal(isPlausibleCaptureDate(panoDateOrNull("2005-06-01"), "who"), true);
});

test("isPlausibleCaptureDate: an absent provider means gsv, not the loose fallback", () => {
  // A default parameter fires only on undefined, so an explicit null or "" —
  // an unset provider threaded in from a caller — used to skip it, miss
  // PROVIDERS, and land on Mapillary's deliberately-loose 2004 floor, quietly
  // accepting a GSV pano dated 2005. Failing open is the wrong direction for a
  // helper whose signature advertises gsv.
  for (const absent of [undefined, null, ""]) {
    assert.equal(isPlausibleCaptureDate(panoDateOrNull("2005-06-01"), absent), false);
    assert.equal(isPlausibleCaptureDate(panoDateOrNull("2022-06-01"), absent), true);
  }
});

test("isPlausibleCaptureDate: the mirrored floors match analysis.EARLIEST_PLAUSIBLE_CAPTURE", () => {
  // Asserted on LOCAL fields, not toISOString(): the floors are built in the
  // same frame as the dates they bound (see below), so a UTC reading of them
  // is off by a day in half the world.
  const floors = [
    [PROVIDERS.gsv.earliestPlausibleCapture, 2007],
    [PROVIDERS.mapillary.earliestPlausibleCapture, 2004],
    [PROVIDERS.kartaview.earliestPlausibleCapture, 2004],
    [PROVIDERS.panoramax.earliestPlausibleCapture, 2004],
  ];
  for (const [floor, year] of floors) {
    assert.equal(floor.getFullYear(), year);
    assert.equal(floor.getMonth(), 0);
    assert.equal(floor.getDate(), 1);
  }
  // This table is spelled out rather than derived from PROVIDERS, so a new
  // provider is silently EXCLUDED from the sync guarantee instead of failing
  // it. Assert the coverage too, or the mirror rots one provider at a time.
  assert.equal(floors.length, Object.keys(PROVIDERS).length);
});

test("isPlausibleCaptureDate: the floor is inclusive in every timezone", () => {
  // The floor must be built the way panoDateOrNull builds its input — local
  // midnight — or the comparison mixes frames and a capture dated exactly ON
  // the floor is rejected east of UTC while analysis.plausible_capture_mask
  // (an inclusive `between`) keeps it in every published artifact. The map's
  // pano set would then depend on the viewer's timezone.
  for (const p of Object.keys(PROVIDERS)) {
    assert.equal(PROVIDERS[p].earliestPlausibleCapture.getHours(), 0);
    const onTheFloor = panoDateOrNull(
      `${PROVIDERS[p].earliestPlausibleCapture.getFullYear()}-01-01`);
    assert.equal(isPlausibleCaptureDate(onTheFloor, p), true);
  }
  // Under TZ=UTC the two spellings coincide, so the assertions above cannot
  // catch a regression on a CI runner that sets no timezone. Re-check in a
  // zone on each side of UTC, in a child process — TZ has to be set before the
  // module builds its Date constants.
  const probe = `
    const {panoDateOrNull, isPlausibleCaptureDate} = require(${JSON.stringify(
      require.resolve("../streetscape-utils.js"))});
    const ok = isPlausibleCaptureDate(panoDateOrNull("2007-01-01"), "gsv")
      && isPlausibleCaptureDate(panoDateOrNull("2004-01-01"), "mapillary");
    process.stdout.write(ok ? "inclusive" : "EXCLUSIVE");
  `;
  for (const tz of ["Asia/Tokyo", "America/Los_Angeles", "UTC"]) {
    const out = execFileSync(process.execPath, ["-e", probe], {
      env: { ...process.env, TZ: tz },
      encoding: "utf8",
    });
    assert.equal(out, "inclusive", `floor is exclusive under TZ=${tz}`);
  }
});

// --- googleSharePercent: divide-by-zero guard (B1–B4) ----------------------

test("googleSharePercent: normal and 0-total (no Infinity%)", () => {
  assert.equal(googleSharePercent(60, 100), "60.0");
  assert.equal(googleSharePercent(1, 3), "33.3");
  // A 0-pano run must render "0.0", never "Infinity" or "NaN".
  assert.equal(googleSharePercent(0, 0), "0.0");
  assert.equal(googleSharePercent(3, 0), "0.0");
});

// --- buildFilledHistogram: empty/missing guard (#69) -----------------------

test("buildFilledHistogram: gap-fills through currentYear", () => {
  assert.deepEqual(buildFilledHistogram({ 2018: 2, 2020: 5 }, 2021), {
    2018: 2,
    2019: 0,
    2020: 5,
    2021: 0,
  });
});

test("buildFilledHistogram: empty/missing histogram yields {} (no Infinity loop)", () => {
  assert.deepEqual(buildFilledHistogram({}, 2021), {});
  assert.deepEqual(buildFilledHistogram(undefined, 2021), {});
  assert.deepEqual(buildFilledHistogram(null, 2021), {});
});

// --- panoDateOrNull: epoch guard (#122 / #69) ------------------------------

test("panoDateOrNull: falsy inputs return null, not the Unix epoch", () => {
  assert.equal(panoDateOrNull(null), null);
  assert.equal(panoDateOrNull(undefined), null);
  assert.equal(panoDateOrNull(""), null);
  assert.equal(panoDateOrNull(0), null);
});

test("panoDateOrNull: valid ISO date parses to a Date", () => {
  const d = panoDateOrNull("2020-06-15");
  assert.ok(d instanceof Date);
  assert.ok(!Number.isNaN(d.getTime()));
  assert.equal(d.getUTCFullYear(), 2020);
});

test("panoDateOrNull: month- and year-precision dates parse at LOCAL midnight", () => {
  // city.js streams the run CSV itself, and the legacy pre-2026 runs carry
  // MONTH precision and are never rewritten (issue #226), so these shapes
  // reach this function verbatim. Matching only YYYY-MM-DD sent them through
  // `new Date("2022-09")` — a UTC parse — which west of UTC read back as
  // August, and turned "2022-01" into 2021: the wrong color bucket, the wrong
  // year filter and the wrong bar in the temporal histogram.
  //
  // Asserted on the LOCAL getters, never toISOString(): a UTC-built date and a
  // local-built one agree on the ISO string in exactly the timezone that hides
  // the bug, so an ISO comparison passes everywhere and protects nowhere.
  const sept = panoDateOrNull("2022-09");
  assert.equal(sept.getFullYear(), 2022);
  assert.equal(sept.getMonth(), 8);   // September, not August
  assert.equal(sept.getDate(), 1);    // pinned to the 1st, as Python pins it

  const jan = panoDateOrNull("2022-01");
  assert.equal(jan.getFullYear(), 2022); // not 2021
  assert.equal(jan.getMonth(), 0);

  const year = panoDateOrNull("2019");
  assert.equal(year.getFullYear(), 2019);
  assert.equal(year.getMonth(), 0);
  assert.equal(year.getDate(), 1);

  // Day precision is unchanged, and still local rather than UTC
  const day = panoDateOrNull("2020-06-15");
  assert.equal(day.getFullYear(), 2020);
  assert.equal(day.getMonth(), 5);
  assert.equal(day.getDate(), 15);
});

test("panoDateOrNull: widening the shapes did not start accepting non-dates", () => {
  // The regex is anchored, so anything that is not one of the three ISO date
  // shapes still falls through to `new Date` exactly as before. Unreadable
  // values yield an Invalid Date, which isPlausibleCaptureDate rejects —
  // widening the fast path must not turn one into a plausible-looking date.
  //
  // Only genuinely unparseable values are listed. V8's non-ISO fallback is
  // very lenient ("2022-", "2022/09" and "2022-9" all parse, at LOCAL midnight),
  // and that is untouched by this change: those shapes missed the old regex too
  // and reached the same `new Date`. Pinning them here would test V8, not us.
  for (const bad of ["nonsense", "not-a-date", "20226"]) {
    assert.equal(isPlausibleCaptureDate(panoDateOrNull(bad), "gsv"), false, bad);
  }
  // A full timestamp keeps parsing natively (it carries its own offset).
  const ts = panoDateOrNull("2022-09-15T12:00:00Z");
  assert.ok(!Number.isNaN(ts.getTime()));
});

test("panoDateOrNull: out-of-range months and days do not roll over into plausible dates", () => {
  // The failure this pins is specific and is the widening's own: `new Date(y,
  // m, d)` ROLLS OVER, so an unbounded month group turns "2022-13" into Jan
  // 2023 and "2022-00" into Dec 2021 — dates isPlausibleCaptureDate ACCEPTS.
  // A corrupt field would then be drawn on the map and counted in a year
  // bucket, while Python's ISO8601 parse coerces the same value to NaT. A
  // plausible wrong date is worse than an honest null, so the two readers have
  // to agree that these are not dates.
  //
  // "2022-09-32" is the same hole one field over and PREDATES the widening: it
  // matched the old `\d{2}` day group and rolled to Oct 2.
  //
  // Asserted through isPlausibleCaptureDate rather than on getMonth(), because
  // what matters is the verdict the map acts on, not which wrong date was
  // produced.
  for (const bad of ["2022-13", "2022-00", "2022-09-32", "2022-09-00"]) {
    assert.equal(isPlausibleCaptureDate(panoDateOrNull(bad), "gsv"), false, bad);
  }
  // ...while every in-range spelling still parses on the fast path.
  assert.equal(panoDateOrNull("2022-12").getMonth(), 11);
  assert.equal(panoDateOrNull("2022-01-31").getDate(), 31);
  assert.equal(panoDateOrNull("2022-10-01").getMonth(), 9);
});

// --- getColor: YlOrRd age color scale boundaries ----------------------------
//
// The scale's documented stops: age 0 → rgb(255, 255, 178) (light yellow),
// age max/2 → rgb(253, 141, 60) (orange), age >= provider max →
// rgb(189, 0, 38) (dark red). The provider max is wall-clock-derived
// (years since the provider's launch), so tests pin the stops with ages
// that are max-independent: 0, an age far beyond any max, and max/2
// recomputed from the exported PROVIDERS launch dates.

test("getColor: age 0 is the light-yellow newest stop for every provider", () => {
  assert.equal(getColor(0), "rgb(255, 255, 178)");
  assert.equal(getColor(0, "gsv"), "rgb(255, 255, 178)");
  assert.equal(getColor(0, "mapillary"), "rgb(255, 255, 178)");
});

test("getColor: ages at/beyond the provider max clamp to dark red", () => {
  // 1e6 years dwarfs any provider's launch-anchored max, so the ratio must
  // clamp to 1 instead of extrapolating past the dark-red stop.
  assert.equal(getColor(1e6, "gsv"), "rgb(189, 0, 38)");
  assert.equal(getColor(1e6, "mapillary"), "rgb(189, 0, 38)");
});

test("getColor: half the provider max is the orange middle stop", () => {
  // Recompute the provider max exactly as the module does (years since
  // launch, 365.25-day years). Both interpolation branches meet at the
  // 0.5 boundary with the same color, so the sub-millisecond clock drift
  // between module load and this call cannot flip the rounded result.
  const msPerYear = 1000 * 60 * 60 * 24 * 365.25;
  const gsvMax = (Date.now() - PROVIDERS.gsv.launchDate.getTime()) / msPerYear;
  assert.equal(getColor(gsvMax / 2, "gsv"), "rgb(253, 141, 60)");
});

test("getColor: unknown provider falls back to the gsv scale", () => {
  assert.equal(getColor(7, "notaprovider"), getColor(7, "gsv"));
});

test("getColor: null age (0-pano run) coerces to the newest stop, not NaN", () => {
  // index.js passes pano_age_stats.median_pano_age_years straight through,
  // and that field is null for a 0-pano run. null/maxAge coerces to 0, so
  // the color must be the valid age-0 stop — never "rgb(NaN, NaN, NaN)".
  assert.equal(getColor(null), "rgb(255, 255, 178)");
  assert.equal(getColor(null, "mapillary"), "rgb(255, 255, 178)");
});

// --- coverageColor: sequential teal coverage scale ---------------------------

test("coverageColor: exact stops at 0%, 50%, and 100%", () => {
  assert.equal(coverageColor(0), "rgb(21, 86, 97)");
  assert.equal(coverageColor(50), "rgb(69, 170, 176)");
  assert.equal(coverageColor(100), "rgb(127, 244, 227)");
});

test("coverageColor: out-of-range percentages clamp to the end stops", () => {
  assert.equal(coverageColor(-5), coverageColor(0));
  assert.equal(coverageColor(150), coverageColor(100));
});

test("coverageColor: lightness increases monotonically with coverage", () => {
  // Higher coverage must always read brighter on the dark basemap. Use the
  // channel sum as a lightness proxy — sufficient for a single-hue ramp.
  const lightness = (pct) => {
    const [, r, g, b] = /^rgb\((\d+), (\d+), (\d+)\)$/.exec(coverageColor(pct));
    return Number(r) + Number(g) + Number(b);
  };
  for (let pct = 10; pct <= 100; pct += 10) {
    assert.ok(lightness(pct) > lightness(pct - 10),
      `coverageColor(${pct}) must be lighter than coverageColor(${pct - 10})`);
  }
});

// --- METRICS / isKnownMetric: the "color by" registry ------------------------

test("isKnownMetric: real keys yes, prototype members no", () => {
  assert.equal(isKnownMetric("age"), true);
  assert.equal(isKnownMetric("coverage"), true);
  assert.equal(isKnownMetric("panos"), false);
  // ?metric= is attacker-controlled: Object.prototype member names must
  // not pass (same guard as isKnownProvider).
  assert.equal(isKnownMetric("constructor"), false);
  assert.equal(isKnownMetric("hasOwnProperty"), false);
  assert.equal(isKnownMetric(null), false);
  assert.equal(isKnownMetric(undefined), false);
});

test("METRICS: every entry carries the titles a cached index.js reads (#526)", () => {
  for (const metric of Object.values(METRICS)) {
    assert.ok(metric.legendTitle && metric.titleNoun, metric.label);
  }
  assert.equal(new Set(Object.values(METRICS).map((m) => m.legendTitle)).size, 5);
});

test("METRICS: every entry carries what the panel needs to show it", () => {
  for (const [key, metric] of Object.entries(METRICS)) {
    assert.ok(metric.description.length > 20, `${key}: description`);
    assert.ok(["low", "high"].includes(metric.best), `${key}: best`);
    assert.equal(metric.rampEnds([0, 20]).length, 2, `${key}: rampEnds`);
  }
});

/** WCAG relative luminance, and the contrast ratio built on it. */
const luminance = (css) => {
  const rgb = css.startsWith("#")
    ? css.slice(1).match(/../g).map((h) => parseInt(h, 16))
    : css.match(/[\d.]+/g).slice(0, 3).map(Number);
  const [r, g, b] = rgb.map((v) => v / 255)
    .map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};

test("every color ramp stands out from the map and runs one way in lightness", () => {
  const values = {
    age: Array.from({ length: 21 }, (_, i) => i + 0.5),
    freshness: [1, 4, 8, 14, 30],
  };
  const surface = luminance("#0f0f0f"); // the basemap's own tone
  for (const [key, metric] of Object.entries(METRICS)) {
    const steps = (values[key] ?? Array.from({ length: 11 }, (_, i) => i * 10))
      .map((v) => luminance(metric.color(v)));
    steps.forEach((l, i) => {
      const contrast = (l + 0.05) / (surface + 0.05);
      assert.ok(contrast >= 2, `${key} step ${i}: ${contrast.toFixed(2)}:1`);
    });
    const turns = steps.slice(1).map((l, i) => Math.sign(Math.round((l - steps[i]) * 1e4)));
    assert.equal(new Set(turns.filter(Boolean)).size, 1, `${key} is monotone`);
  }
});

test("METRICS.age: valueOf null-guards missing age stats", () => {
  assert.equal(
    METRICS.age.valueOf({ pano_age_stats: { median_pano_age_years: 4.2 } }),
    4.2);
  assert.equal(METRICS.age.valueOf({ pano_age_stats: {} }), null);
  assert.equal(METRICS.age.valueOf({}), null);
});

test("METRICS.age: buckets and labels match the historical legend", () => {
  assert.equal(METRICS.age.bucketOf(4.9), 4);
  assert.equal(METRICS.age.bucketLabel(1), "1 year");
  assert.equal(METRICS.age.bucketLabel(3), "3 years");
  // 0..ceil(max) ascending, and safe on an all-no-data provider view
  assert.deepEqual(METRICS.age.legendBuckets([0.5, 7.2]),
    [0, 1, 2, 3, 4, 5, 6, 7, 8]);
  assert.deepEqual(METRICS.age.legendBuckets([]), [0]);
});

test("METRICS.coverage: valueOf, decile buckets, and labels", () => {
  assert.equal(METRICS.coverage.valueOf({ coverage_rate_percent: 51.2 }), 51.2);
  assert.equal(METRICS.coverage.valueOf({}), null);
  assert.equal(METRICS.coverage.bucketOf(0), 0);
  assert.equal(METRICS.coverage.bucketOf(9.99), 0);
  assert.equal(METRICS.coverage.bucketOf(10), 1);
  assert.equal(METRICS.coverage.bucketOf(95), 9);
  // 100% must fold into the top decile, not a phantom bucket 10
  assert.equal(METRICS.coverage.bucketOf(100), 9);
  assert.equal(METRICS.coverage.bucketLabel(0), "0–10%");
  assert.equal(METRICS.coverage.bucketLabel(9), "90–100%");
  // Best coverage listed first
  assert.deepEqual(METRICS.coverage.legendBuckets([]),
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]);
  assert.equal(METRICS.coverage.formatValue(51.25), "51.3%");
});

test("METRICS rangeLabel: age singular/plural, coverage decile edges", () => {
  // Single-bucket ranges read like the bucket rows themselves
  assert.equal(METRICS.age.rangeLabel(1, 1), "1 year");
  assert.equal(METRICS.age.rangeLabel(2, 2), "2 years");
  assert.equal(METRICS.age.rangeLabel(2, 5), "2–5 years");
  // Decile bucket b spans [10b, 10b+10) — a single decile matches its
  // bucketLabel, and the top bucket's upper edge is 100%, never 90%
  assert.equal(METRICS.coverage.rangeLabel(3, 3),
    METRICS.coverage.bucketLabel(3));
  assert.equal(METRICS.coverage.rangeLabel(2, 7), "20–80%");
  assert.equal(METRICS.coverage.rangeLabel(0, 9), "0–100%");
});

test("parseFilterParam: valid ranges parse, hostile input is rejected", () => {
  // URL-supplied ?filter=MIN-MAX against an age span of buckets 0..18
  assert.deepEqual(parseFilterParam("2-5", 0, 18), { min: 2, max: 5 });
  assert.deepEqual(parseFilterParam("0-18", 0, 18), { min: 0, max: 18 });
  assert.deepEqual(parseFilterParam("7-7", 0, 9), { min: 7, max: 7 });

  // Rejected (null), never clamped or half-applied
  assert.equal(parseFilterParam("5-2", 0, 18), null);   // inverted
  assert.equal(parseFilterParam("2-25", 0, 18), null);  // beyond span
  assert.equal(parseFilterParam("-1-3", 0, 18), null);  // negative / malformed
  assert.equal(parseFilterParam("2-", 0, 18), null);
  assert.equal(parseFilterParam("2-5-7", 0, 18), null);
  assert.equal(parseFilterParam("abc", 0, 18), null);
  assert.equal(parseFilterParam("", 0, 18), null);
  assert.equal(parseFilterParam(null, 0, 18), null);
  assert.equal(parseFilterParam(undefined, 0, 18), null);
});

test("panoDateOrNull: date-only strings are local calendar dates (no TZ shift)", () => {
  // Regression: `new Date("2023-01-01")` is UTC midnight, so local getters
  // west of UTC (TZ pinned to America/Los_Angeles above) read it back as
  // Dec 31, 2022 — putting every Jan/year-precision capture date in the
  // previous year's filter bucket and color.
  const d = panoDateOrNull("2023-01-01");
  assert.equal(d.getFullYear(), 2023);
  assert.equal(d.getMonth(), 0);
  assert.equal(d.getDate(), 1);
  assert.equal(d.toLocaleDateString("en-US"), "1/1/2023");
  // Full timestamps (with a time component) keep native parsing.
  const ts = panoDateOrNull("2026-07-05T12:34:56+00:00");
  assert.ok(ts instanceof Date && !Number.isNaN(ts.getTime()));
  assert.equal(ts.getUTCHours(), 12);
});

// --- Render cap: spatialStrideSample (issues #77/#58) ---------------------

test("spatialStrideSample: returns all indices when total <= cap", () => {
  const pts = [[0, 0], [1, 1], [2, 2]];
  assert.deepEqual(spatialStrideSample(pts, 5), [0, 1, 2]);
  assert.deepEqual(spatialStrideSample(pts, 3), [0, 1, 2]); // exactly at cap
  assert.deepEqual(spatialStrideSample([], 10), []);
});

test("spatialStrideSample: caps to exactly `cap` indices when total > cap", () => {
  const pts = Array.from({ length: 100 }, (_, i) => [i, 0]);
  const idx = spatialStrideSample(pts, 10);
  assert.equal(idx.length, 10);
  // Every index is valid and unique.
  assert.equal(new Set(idx).size, 10);
  idx.forEach((i) => assert.ok(i >= 0 && i < 100));
});

test("spatialStrideSample: guards non-positive / non-finite cap", () => {
  const pts = [[0, 0], [1, 1]];
  assert.deepEqual(spatialStrideSample(pts, 0), []);
  assert.deepEqual(spatialStrideSample(pts, -5), []);
  assert.deepEqual(spatialStrideSample(pts, Infinity), []);
  assert.deepEqual(spatialStrideSample(pts, NaN), []);
});

test("spatialStrideSample: deterministic for the same input", () => {
  const pts = Array.from({ length: 50 }, (_, i) => [Math.sin(i), Math.cos(i)]);
  assert.deepEqual(spatialStrideSample(pts, 12), spatialStrideSample(pts, 12));
});

test("spatialStrideSample: subset spans the full spatial extent (no clumping)", () => {
  // Points laid out along a diagonal; a head-of-list or single-corner sample
  // would collapse the lat/lon range. The stride must keep near-full spread.
  const n = 1000;
  const pts = Array.from({ length: n }, (_, i) => [i / n, i / n]);
  const idx = spatialStrideSample(pts, 20);
  const lats = idx.map((i) => pts[i][0]);
  assert.ok(Math.min(...lats) <= 0.05, "samples reach the low end");
  assert.ok(Math.max(...lats) >= 0.95, "samples reach the high end");
});

test("spatialStrideSample: orders by latitude then longitude before striding", () => {
  // Reverse-sorted input; a cap of 2 over 4 points strides the SORTED order,
  // so it must pick from the low end first, not the input's head.
  const pts = [[9, 0], [8, 0], [1, 0], [0, 0]];
  const idx = spatialStrideSample(pts, 2);
  const lats = idx.map((i) => pts[i][0]).sort((a, b) => a - b);
  // Lowest-latitude point (0) is always the first stride pick.
  assert.equal(lats[0], 0);
});

// --- Render cap: computeVisibilityDelta -----------------------------------

test("computeVisibilityDelta: identical sets → no work", () => {
  const a = {}, b = {}, c = {};
  const onMap = new Set([a, b, c]);
  const { toAdd, toRemove } = computeVisibilityDelta(onMap, new Set([a, b, c]));
  assert.deepEqual(toAdd, []);
  assert.deepEqual(toRemove, []);
});

test("computeVisibilityDelta: empty on-map → add everything (initial render)", () => {
  const a = {}, b = {};
  const { toAdd, toRemove } = computeVisibilityDelta(new Set(), [a, b]);
  assert.deepEqual(new Set(toAdd), new Set([a, b]));
  assert.deepEqual(toRemove, []);
});

test("computeVisibilityDelta: disjoint sets → full swap", () => {
  const a = {}, b = {}, c = {}, d = {};
  const { toAdd, toRemove } = computeVisibilityDelta(new Set([a, b]), new Set([c, d]));
  assert.deepEqual(new Set(toAdd), new Set([c, d]));
  assert.deepEqual(new Set(toRemove), new Set([a, b]));
});

test("computeVisibilityDelta: overlap → only the difference moves", () => {
  const a = {}, b = {}, c = {};
  const { toAdd, toRemove } = computeVisibilityDelta(new Set([a, b]), new Set([b, c]));
  assert.deepEqual(toAdd, [c]);
  assert.deepEqual(toRemove, [a]);
});

test("computeVisibilityDelta: accepts an array target", () => {
  const a = {}, b = {};
  const { toAdd, toRemove } = computeVisibilityDelta(new Set([a]), [a, b]);
  assert.deepEqual(toAdd, [b]);
  assert.deepEqual(toRemove, []);
});

// --- Render cap: markerDateStyle ------------------------------------------

test("markerDateStyle: no selected date → default style", () => {
  assert.deepEqual(markerDateStyle("Mon Jan 02 2023", null), { fillOpacity: 0.8, radius: 3 });
  assert.deepEqual(markerDateStyle("Mon Jan 02 2023", ""), { fillOpacity: 0.8, radius: 3 });
});

test("markerDateStyle: matching date → emphasized", () => {
  assert.deepEqual(
    markerDateStyle("Mon Jan 02 2023", "Mon Jan 02 2023"),
    { fillOpacity: 1, radius: 4 },
  );
});

test("markerDateStyle: non-matching date → dimmed", () => {
  assert.deepEqual(
    markerDateStyle("Tue Jan 03 2023", "Mon Jan 02 2023"),
    { fillOpacity: 0.05, radius: 3 },
  );
});

test("RENDER_CAP is a positive finite number", () => {
  assert.ok(Number.isFinite(RENDER_CAP) && RENDER_CAP > 0);
});

// --- Streetwalk manifest (issue #155) --------------------------------------
//
// These helpers moved here from street-coverage.js when the overview map and
// streets.html grew a need for them. fetchGzippedJson is now an in-module
// call, so the fetch tests stub the browser primitives (fetch + pako) rather
// than the helper itself.

/** Serve one JSON payload through the fetch+pako path fetchGzippedJson uses. */
function stubGzippedFetch(payload, { ok = true } = {}) {
  const seen = [];
  global.pako = { inflate: (bytes) => Buffer.from(bytes).toString("utf8") };
  global.fetch = async (url) => {
    seen.push(url);
    return {
      ok,
      status: ok ? 200 : 404,
      arrayBuffer: async () => Buffer.from(JSON.stringify(payload), "utf8"),
    };
  };
  return seen;
}

function restoreGzippedFetch() {
  delete global.pako;
  delete global.fetch;
}

test("streetwalkManifestUrl points at streetwalks.json.gz under the data base URL", () => {
  assert.equal(
    streetwalkManifestUrl(),
    STREETSCAPE_DATA_BASE_URL + "streetwalks.json.gz"
  );
});

test("fetchStreetwalkManifest: reads streetwalks.json.gz from the data base URL", async () => {
  const seen = stubGzippedFetch({
    schema_version: 1,
    walks: [{ city_id: "bend--or", provider: "gsv" }],
  });
  try {
    const manifest = await fetchStreetwalkManifest();
    assert.deepEqual(seen, [STREETSCAPE_DATA_BASE_URL + "streetwalks.json.gz"]);
    assert.equal(manifest.walks.length, 1);
  } finally {
    restoreGzippedFetch();
  }
});

test("fetchStreetwalkManifest: a missing/unreadable manifest resolves null, never throws", async () => {
  // Most deployments have no manifest yet — the road-walk layer is optional, so
  // a 404 must degrade to "no street coverage" rather than reject into the page.
  stubGzippedFetch({}, { ok: false });
  try {
    assert.equal(await fetchStreetwalkManifest(), null);
  } finally {
    restoreGzippedFetch();
  }
});

// --- the provider growth screen (issue #349) --------------------------------

test("fetchProviderScreen: reads provider_screen.json.gz from the data base URL", async () => {
  const seen = stubGzippedFetch({ schema_version: 1, providers: {} });
  try {
    const doc = await fetchProviderScreen();
    assert.deepEqual(seen, [STREETSCAPE_DATA_BASE_URL + "provider_screen.json.gz"]);
    assert.equal(providerScreenUrl(), seen[0]);
    assert.equal(doc.schema_version, 1);
  } finally {
    restoreGzippedFetch();
  }
});

test("fetchProviderScreen: a missing or unreadable screen resolves null, never rejects", async () => {
  // grid.html must render exactly as before #349 when the file is absent, so
  // a 404 (or a corrupt body) cannot be allowed to reject into the page.
  const realInfo = console.info;
  console.info = () => {};
  try {
    stubGzippedFetch({}, { ok: false });
    assert.equal(await fetchProviderScreen(), null);
    global.pako = { inflate: () => "not json{" };
    assert.equal(await fetchProviderScreen(), null);
  } finally {
    restoreGzippedFetch();
    console.info = realInfo;
  }
});

test("screenedProviders: reads the PAYLOAD, never the registry (#334)", () => {
  const doc = {
    providers: {
      // Not a registered provider: published data still counts as screened.
      notregistered: { cities: [{ city_id: "a--b", pictures_360_upper_bound: 0 }] },
      panoramax: { cities: [{ city_id: "a--b", pictures_360_upper_bound: 4 }] },
      // An entry that screened nothing is not a screened provider.
      mapillary: { cities: [] },
    },
  };
  assert.ok(!("notregistered" in PROVIDERS), "the fixture key must be unregistered");
  assert.deepEqual(screenedProviders(doc), ["notregistered", "panoramax"]);
  // Registered providers absent from the document are not listed.
  assert.ok(!screenedProviders(doc).includes("gsv"));
  assert.deepEqual(screenedProviders(null), []);
  assert.deepEqual(screenedProviders({}), []);
  assert.deepEqual(screenedProviders({ providers: {} }), []);
});

test("lookupScreen: finds the city's record per provider, null on any miss", () => {
  const zero = { city_id: "zero--x", pictures_360_upper_bound: 0, screen_date: "2026-09-16" };
  const rich = { city_id: "rich--x", pictures_360_upper_bound: 512, screen_date: "2026-09-16" };
  const doc = { providers: { panoramax: { cities: [zero, rich] } } };
  assert.equal(lookupScreen(doc, "panoramax", "zero--x"), zero);
  assert.equal(lookupScreen(doc, "panoramax", "rich--x"), rich);
  assert.equal(lookupScreen(doc, "panoramax", "absent--x"), null);
  assert.equal(lookupScreen(doc, "mapillary", "zero--x"), null);
  assert.equal(lookupScreen(null, "panoramax", "zero--x"), null);
});

test("screenVerdict: no imagery is 'none', flat only is 'flat', a 360° bound is 'hint'", () => {
  const rec = (any, b360) => ({ pictures_upper_bound: any, pictures_360_upper_bound: b360 });
  assert.equal(screenVerdict(rec(0, 0)), "none");
  // A zero 360° bound under a positive any-imagery bound is NOT the
  // conclusive zero: on the live screen that was 284 cities.
  assert.equal(screenVerdict(rec(40, 0)), "flat");
  assert.equal(screenVerdict(rec(1, 1)), "hint");
  assert.equal(screenVerdict(rec(900, 512)), "hint");
  assert.equal(screenVerdict(null), null);
  assert.equal(screenVerdict(undefined), null);
  // A record without the bound it needs is neither a fact nor a hint.
  assert.equal(screenVerdict({ pictures_upper_bound: 9 }), null);
  assert.equal(screenVerdict({ pictures_360_upper_bound: null }), null);
  // "none" is reserved for an any-imagery bound of exactly 0, so a zero 360°
  // bound with no readable any-imagery bound cannot claim it.
  assert.equal(screenVerdict({ pictures_360_upper_bound: 0 }), null);
  assert.equal(screenVerdict(rec(Number.NaN, 0)), null);
  // A positive 360° bound is a hint whatever the other bound says.
  assert.equal(screenVerdict({ pictures_360_upper_bound: 3 }), "hint");
});

test("lookupStreetwalk: finds by city_id+provider, null on miss or absent manifest", () => {
  const manifest = {
    walks: [
      { city_id: "seattle--wa", provider: "gsv", coverage_filename: "seattle_gsv.json.gz" },
      { city_id: "seattle--wa", provider: "mapillary", coverage_filename: "seattle_mly.json.gz" },
    ],
  };
  assert.equal(
    lookupStreetwalk(manifest, "seattle--wa", "gsv").coverage_filename,
    "seattle_gsv.json.gz"
  );
  assert.equal(
    lookupStreetwalk(manifest, "seattle--wa", "mapillary").coverage_filename,
    "seattle_mly.json.gz"
  );
  assert.equal(lookupStreetwalk(manifest, "portland--or", "gsv"), null);
  assert.equal(lookupStreetwalk(null, "seattle--wa", "gsv"), null);
  assert.equal(lookupStreetwalk({}, "seattle--wa", "gsv"), null);
});

test("lookupStreetwalk: selects on network type, defaulting to drive", () => {
  // A city can carry one walk per network type. Taking the first match would
  // render whichever the manifest happened to list first — and drive vs
  // all_public coverage divide by different street-km denominators.
  const manifest = {
    walks: [
      {
        city_id: "seattle--wa",
        provider: "gsv",
        network_type: "all_public",
        coverage_filename: "seattle_gsv_allpublic.json.gz",
      },
      {
        city_id: "seattle--wa",
        provider: "gsv",
        network_type: "drive",
        coverage_filename: "seattle_gsv_drive.json.gz",
      },
    ],
  };
  assert.equal(
    lookupStreetwalk(manifest, "seattle--wa", "gsv").coverage_filename,
    "seattle_gsv_drive.json.gz"
  );
  assert.equal(
    lookupStreetwalk(manifest, "seattle--wa", "gsv", "all_public").coverage_filename,
    "seattle_gsv_allpublic.json.gz"
  );
  assert.equal(lookupStreetwalk(manifest, "seattle--wa", "gsv", "walk"), null);
});

test("lookupStreetwalk: a walk with no network_type is a drive walk", () => {
  // Manifest entries published before network types existed carry no field.
  const manifest = {
    walks: [{ city_id: "seattle--wa", provider: "gsv", coverage_filename: "legacy.json.gz" }],
  };
  assert.equal(lookupStreetwalk(manifest, "seattle--wa", "gsv").coverage_filename, "legacy.json.gz");
  assert.equal(lookupStreetwalk(manifest, "seattle--wa", "gsv", "all_public"), null);
});

test("mergeStreetwalkStats: joins by city_id+provider and counts the matches", () => {
  const cities = [
    { city_id: "seattle--wa", provider: "gsv" },
    { city_id: "bend--or", provider: "gsv" },
  ];
  const manifest = {
    walks: [
      { city_id: "seattle--wa", provider: "gsv", coverage_pct_by_length: 98.4 },
    ],
  };
  assert.equal(mergeStreetwalkStats(cities, manifest), 1);
  assert.equal(cities[0].street_coverage_pct_by_length, 98.4);
  assert.equal(cities[0].street_walk.coverage_pct_by_length, 98.4);
  // Unwalked cities get explicit nulls, not missing keys, so METRICS.streets
  // and the popup both read a defined property.
  assert.equal(cities[1].street_coverage_pct_by_length, null);
  assert.equal(cities[1].street_walk, null);
});

test("mergeStreetwalkStats: a walk for the other provider does not leak across", () => {
  // Each provider is an independent run series on the same grid — a Mapillary
  // walk must never color the GSV view (and today there are no Mapillary walks).
  const cities = [{ city_id: "seattle--wa", provider: "gsv" }];
  const manifest = {
    walks: [
      { city_id: "seattle--wa", provider: "mapillary", coverage_pct_by_length: 42 },
    ],
  };
  assert.equal(mergeStreetwalkStats(cities, manifest), 0);
  assert.equal(cities[0].street_coverage_pct_by_length, null);
});

test("mergeStreetwalkStats: a null manifest leaves every city unwalked", () => {
  const cities = [{ city_id: "seattle--wa", provider: "gsv" }];
  assert.equal(mergeStreetwalkStats(cities, null), 0);
  assert.equal(cities[0].street_coverage_pct_by_length, null);
});

test("mergeStreetwalkStats: a malformed manifest is treated as no walks", () => {
  const cities = [{ city_id: "seattle--wa", provider: "gsv" }];
  assert.equal(mergeStreetwalkStats(cities, {}), 0);
  assert.equal(mergeStreetwalkStats(cities, { walks: "nope" }), 0);
  assert.equal(cities[0].street_walk, null);
});

test("mergeStreetwalkStats: duplicate manifest keys keep the first walk", () => {
  // The manifest is latest-per-(city, provider) by construction, so duplicates
  // shouldn't occur — but the join indexes the walks rather than scanning them
  // per city, and that index must resolve a duplicate the same way the old
  // `find` did, so a malformed manifest can't change what the map shows.
  const cities = [{ city_id: "seattle--wa", provider: "gsv" }];
  const manifest = {
    walks: [
      { city_id: "seattle--wa", provider: "gsv", coverage_pct_by_length: 98.4 },
      { city_id: "seattle--wa", provider: "gsv", coverage_pct_by_length: 11.1 },
    ],
  };
  assert.equal(mergeStreetwalkStats(cities, manifest), 1);
  assert.equal(cities[0].street_coverage_pct_by_length, 98.4);
});

test("mergeStreetwalkStats: only drive walks feed the overview metric", () => {
  // METRICS.streets compares cities to each other. A broad walk's coverage %
  // divides by a much larger street-km denominator, so joining it would put two
  // incompatible scales in one choropleth. A city with only a broad walk is
  // honestly "not measured" for the drive metric.
  const cities = [
    { city_id: "seattle--wa", provider: "gsv" },
    { city_id: "corvallis--or", provider: "gsv" },
  ];
  const manifest = {
    walks: [
      {
        city_id: "seattle--wa",
        provider: "gsv",
        network_type: "all_public",
        coverage_pct_by_length: 61.2,
      },
      {
        city_id: "seattle--wa",
        provider: "gsv",
        network_type: "drive",
        coverage_pct_by_length: 98.4,
      },
      {
        city_id: "corvallis--or",
        provider: "gsv",
        network_type: "all_public",
        coverage_pct_by_length: 44.0,
      },
    ],
  };
  assert.equal(mergeStreetwalkStats(cities, manifest), 1);
  assert.equal(cities[0].street_coverage_pct_by_length, 98.4);
  // Walked, but not on the drive network — so no drive number to show.
  assert.equal(cities[1].street_coverage_pct_by_length, null);
  assert.equal(cities[1].street_walk, null);
});

test("mergeStreetwalkStats: joins every city once at catalog scale", () => {
  // Both sides grow to ~1,150 cities x 2 providers now that street collection
  // is scheduled, and this re-runs on every provider/metric toggle — so the
  // join is indexed rather than a scan per city. Correctness at size is what
  // this asserts; the speedup is the reason.
  const cities = [];
  const walks = [];
  for (let i = 0; i < 1200; i += 1) {
    for (const provider of ["gsv", "mapillary"]) {
      cities.push({ city_id: `city-${i}`, provider });
      // Only every third city has been walked.
      if (i % 3 === 0) {
        walks.push({ city_id: `city-${i}`, provider, coverage_pct_by_length: i % 100 });
      }
    }
  }
  const matched = mergeStreetwalkStats(cities, { walks });
  assert.equal(matched, walks.length);
  assert.equal(cities[0].street_coverage_pct_by_length, 0);
  assert.equal(cities[2].street_walk, null); // city-1, unwalked
});

test("METRICS.streets: reads the merged manifest value, shares coverage's buckets", () => {
  const metric = METRICS.streets;
  assert.equal(metric.valueOf({ street_coverage_pct_by_length: 98.4 }), 98.4);
  // NOT a fallback to grid coverage — a different denominator entirely
  // (street-km driven vs. grid points with imagery), so an unwalked city is
  // "no data", never its grid rate.
  assert.equal(metric.valueOf({ coverage_rate_percent: 77 }), null);
  assert.equal(metric.formatValue(98.4), "98.4%");
  assert.equal(metric.bucketOf(98.4), 9);
  assert.equal(metric.bucketLabel(9), "90–100%");
});

// --- METRICS.freshness: months-since-collection recency buckets --------------

test("METRICS.freshness: valueOf is months since latest_run_date, null when absent", () => {
  const metric = METRICS.freshness;
  assert.equal(metric.valueOf({}), null);
  assert.equal(metric.valueOf({ latest_run_date: null }), null);
  // A run dated today is ~0 months old.
  const today = new Date();
  const iso = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;
  const months = metric.valueOf({ latest_run_date: iso });
  assert.ok(months >= 0 && months < 1, `expected ~0 months, got ${months}`);
});

test("METRICS.freshness: bucket boundaries land at 3/6/12/18 months", () => {
  const metric = METRICS.freshness;
  assert.equal(metric.bucketOf(0), 0);
  assert.equal(metric.bucketOf(3), 0); // inclusive upper edge
  assert.equal(metric.bucketOf(3.1), 1);
  assert.equal(metric.bucketOf(6), 1);
  assert.equal(metric.bucketOf(12), 2);
  assert.equal(metric.bucketOf(18), 3);
  assert.equal(metric.bucketOf(19), 4);
  assert.equal(metric.bucketOf(200), 4); // no age falls off the scale
});

test("METRICS.freshness: fixed non-negative-integer buckets, freshest first", () => {
  // parseFilterParam only accepts non-negative integers, so the slider/URL
  // machinery works iff every bucket id is one.
  const buckets = METRICS.freshness.legendBuckets([1, 40]);
  assert.deepEqual(buckets, [0, 1, 2, 3, 4]);
  for (const b of buckets) {
    assert.ok(Number.isInteger(b) && b >= 0);
    assert.equal(typeof METRICS.freshness.bucketLabel(b), "string");
  }
  assert.equal(METRICS.freshness.bucketLabel(0), "Last 3 months");
  assert.equal(buckets.length, FRESHNESS_BUCKETS.length);
});

test("recencyColor: five distinct colors, clamped outside the bucket range", () => {
  const colors = [0, 1, 2, 3, 4].map(recencyColor);
  assert.equal(new Set(colors).size, 5);
  assert.equal(recencyColor(-1), recencyColor(0));
  assert.equal(recencyColor(99), recencyColor(4));
});

test("METRICS.freshness: formatValue reads as a recency, not a bare number", () => {
  assert.equal(METRICS.freshness.formatValue(0.4), "collected this month");
  assert.equal(METRICS.freshness.formatValue(17.5), "collected 17.5 months ago");
});

// --- diffFilenameFor / isValidDiffFilename (change-overlay plumbing) ---------

test("diffFilenameFor: GSV is tokenless, other providers carry their token", () => {
  // Mirrors diff.generate_diff_filename (diff.py) — the provider token sits
  // between "diff" and the date pair, and gsv emits none so pre-provider
  // names stay stable.
  assert.equal(
    diffFilenameFor("bend--or", "gsv", "2026-04-01", "2026-07-01"),
    "bend--or_diff_2026-04-01_to_2026-07-01.csv.gz"
  );
  assert.equal(
    diffFilenameFor("bend--or", "mapillary", "2026-04-01", "2026-07-01"),
    "bend--or_diff_mapillary_2026-04-01_to_2026-07-01.csv.gz"
  );
});

test("isValidDiffFilename: accepts published diff names, dotted city ids included", () => {
  assert.ok(isValidDiffFilename("bend--or_diff_2026-04-01_to_2026-07-01.csv.gz"));
  assert.ok(isValidDiffFilename("bend--or_diff_mapillary_2026-04-01_to_2026-07-01.csv.gz"));
  // sanitize_city_query_str preserves interior periods (st.-louis).
  assert.ok(isValidDiffFilename("st.-louis--mo_diff_2025-02-03_to_2026-07-01.csv.gz"));
  // Constructed and validated names agree by construction.
  assert.ok(isValidDiffFilename(diffFilenameFor("a--b", "gsv", "2025-01-01", "2025-04-01")));
});

test("isValidDiffFilename: rejects traversal, hostile chars, and non-diff names", () => {
  assert.equal(isValidDiffFilename(null), false);
  assert.equal(isValidDiffFilename(""), false);
  assert.equal(isValidDiffFilename("../../../etc/passwd"), false);
  assert.equal(isValidDiffFilename("a/b_diff_2026-04-01_to_2026-07-01.csv.gz"), false);
  assert.equal(isValidDiffFilename("a\\b_diff_2026-04-01_to_2026-07-01.csv.gz"), false);
  assert.equal(isValidDiffFilename("a?x=1_diff_2026-04-01_to_2026-07-01.csv.gz"), false);
  assert.equal(isValidDiffFilename("a#f_diff_2026-04-01_to_2026-07-01.csv.gz"), false);
  assert.equal(isValidDiffFilename("bend--or_diff_2026-04-01.csv.gz"), false); // no _to_ pair
  assert.equal(isValidDiffFilename("bend--or_diff_2026-04-01_to_2026-07-01.csv"), false);
});

test("run and diff filename contracts stay disjoint", () => {
  // ?file= must never fetch a diff, and the diff path must never accept a
  // run file — each validator rejects the other's names.
  const runName = "bend--or_width_5000_height_5000_step_20_2026-07-05.csv.gz";
  const diffName = "bend--or_diff_2026-04-01_to_2026-07-01.csv.gz";
  assert.ok(isValidRunFilename(runName));
  assert.equal(isValidDiffFilename(runName), false);
  assert.ok(isValidDiffFilename(diffName));
  assert.equal(isValidRunFilename(diffName), false);
});

// --- CARTO basemap key ----------------------------------------------------
//
// These pin the fix for the 2026-08-28 outage, which no ordinary assertion
// could have caught: CARTO began requiring a key, and serves a KEYLESS request
// HTTP 200 with "API KEY REQUIRED" burned into the tile PNG. A wrong param
// name, a mangled key and a revoked key all return that same byte-identical
// watermarked tile, so the browser sees a perfectly good image and every
// behavioural check stays green while every map on the site is broken.
//
// What is pinnable offline is the SHAPE of the request we make. Whether the
// key is still accepted is a live question, and lives in
// tests/e2e/test_basemap_key.py, which diffs a keyed tile against a keyless
// one over the network.

test("addBasemapLayer sends the key under the param CARTO validates", () => {
  const calls = [];
  const previousL = global.L;
  global.L = {
    tileLayer(url, options) {
      calls.push({ url, options });
      return { addTo: (m) => ({ addedTo: m }) };
    },
  };
  try {
    const map = { id: "map" };
    const layer = addBasemapLayer(map);

    assert.equal(calls.length, 1);
    assert.deepEqual(layer, { addedTo: map }, "the layer must be added to the map it was given");

    const [base, query] = calls[0].url.split("?");
    assert.equal(
      base,
      "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png",
      "the {s}/{r} placeholders are Leaflet's, and CARTO serves this shorthand style path"
    );

    // Read through URLSearchParams rather than matching the raw string: it
    // undoes the encodeURIComponent, so this asserts the key CARTO actually
    // RECEIVES, and keeps passing if a rotated key needs escaping. The param
    // name is the load-bearing half — `api_key` is the plausible typo, and it
    // returns the watermarked tile rather than an error.
    const params = new URLSearchParams(query);
    assert.equal(params.get("key"), CARTO_BASEMAP_KEY);
    assert.ok(CARTO_BASEMAP_KEY.length > 0, "an empty key is a keyless request");

    // The free tier is conditioned on the credit, so the attribution is part
    // of the contract rather than decoration.
    assert.match(calls[0].options.attribution, /CARTO/);
    assert.match(calls[0].options.attribution, /OpenStreetMap/);
  } finally {
    global.L = previousL;
  }
});

test("index.js and city.js take their basemap only from addBasemapLayer", () => {
  // A source check because no behavioural one can catch this: a page script
  // that rebuilt the URL inline would still render, and would render
  // WATERMARKED, which is the exact bug the helper exists to make
  // unrepeatable. The two call sites were byte-identical duplicates before
  // they were collapsed, so the duplicate is the natural thing for the next
  // edit to reintroduce.
  for (const name of ["../index.js", "../city.js"]) {
    const src = stripComments(readFileSync(require.resolve(name), "utf8"));
    assert.equal(
      /L\.tileLayer\s*\(/.test(src),
      false,
      name + " builds its own tile layer; call addBasemapLayer(map) instead, so the " +
        "key and the attribution keep exactly one home"
    );
    assert.ok(/addBasemapLayer\s*\(/.test(src), name + " never adds a basemap at all");
  }
});

// Issue #508: a census crawl longer than a day publishes `observed_from`.
test("runOptionLabel: names the census window only when observed_from is present", () => {
  assert.equal(runOptionLabel({ run_date: "2026-12-28" }), "2026-12-28");
  assert.equal(
    runOptionLabel({ run_date: "2026-12-28", observed_from: "2026-12-16" }),
    "2026-12-28 (observed from 2026-12-16)",
  );
  assert.equal(
    runOptionLabel({ run_date: "2026-12-28", observed_from: null }),
    "2026-12-28",
  );
  assert.equal(
    runOptionLabel({ run_date: "2026-01-01", is_baseline: true }),
    "2026-01-01 (baseline)",
  );
});

test("adaptCityRecord: passes observed_from through, null when absent", () => {
  const block = (latestExtra) => ({
    latest: {
      run_date: "2026-12-28",
      panorama_counts: { unique_panos: 10 },
      histogram_of_capture_dates_by_year: {},
      all_panos_age_stats: {},
      coverage_rate_percent: 1,
      search_area_km2: 1,
      data_file: "a",
      json_file: "b",
      ...latestExtra,
    },
    runs: [{ run_date: "2026-12-28", ...latestExtra }],
    change: null,
  });
  const rec = {
    schema_version: 4,
    city_id: "x--wa",
    city: { name: "X", state: "WA", country: "USA" },
    providers: {
      mapillary: block({ observed_from: "2026-12-16" }),
      gsv: block({}),
    },
  };
  const m = adaptCityRecord(rec, "mapillary");
  assert.equal(m.latest_observed_from, "2026-12-16");
  assert.equal(m.runs[0].observed_from, "2026-12-16");
  assert.equal(adaptCityRecord(rec, "gsv").latest_observed_from, null);
});

// --- the best area (issue #493) ---------------------------------------------

test("bestAreaText: the four readings, and an unknown status is not computed", () => {
  const { bestAreaText } = require("../streetscape-utils.js");
  const found = (o) => ({ status: "found", coverage_pct: 95, length_km: 50, ...o });
  assert.equal(bestAreaText(found({ side_km: 2, capped: false })), "2 km");
  assert.equal(bestAreaText(found({ side_km: 6, capped: true })), "6+ km");
  // `capped` decides, not the number: a ladder that grew past 6 would still
  // publish an uncapped 6.
  assert.equal(bestAreaText(found({ side_km: 6, capped: false })), "6 km");
  assert.equal(bestAreaText({ status: "below_threshold" }), "none ≥ 90%");
  assert.equal(bestAreaText({ status: "no_urban_area" }), "no urban area");
  for (const absent of [undefined, null, {}, { status: "someday" }]) {
    assert.equal(bestAreaText(absent), null);
  }
});

test("bestAreaSentence: the square's figures, or why there is none", () => {
  const { bestAreaSentence } = require("../streetscape-utils.js");
  const found = {
    status: "found", side_km: 3, capped: false, coverage_pct: 99.6, length_km: 126.04,
    median_age_years: 2.34, fresh_pct: 11.2, dated_pct: 100,
  };
  assert.equal(
    bestAreaSentence(found),
    "99.6% of 126.0 km of street covered; median age 2.3 yrs; 11.2% captured within 2 years of the walk"
  );
  // Undated coverage, as the writer publishes it (no median, 0.0% fresh): no
  // "null yrs", and no "0.0% captured within 2 years" of dates nobody knows.
  assert.equal(
    bestAreaSentence({ ...found, median_age_years: null, fresh_pct: 0, dated_pct: 0 }),
    "99.6% of 126.0 km of street covered; no dated imagery"
  );
  assert.match(bestAreaSentence({ status: "below_threshold" }), /2 km .* 90%/);
  assert.match(bestAreaSentence({ status: "no_urban_area" }), /enough streets/);
  assert.equal(bestAreaSentence(undefined), null);
});

test("a found block missing a figure is not computed, and never throws", () => {
  const { bestAreaText, bestAreaSentence, isBestAreaSquare } = require("../streetscape-utils.js");
  const whole = { status: "found", side_km: 3, coverage_pct: 99.6, length_km: 126 };
  assert.equal(isBestAreaSquare(whole), true);
  for (const key of ["side_km", "coverage_pct", "length_km"]) {
    for (const value of [null, undefined, NaN, "3"]) {
      const block = { ...whole, [key]: value };
      assert.equal(isBestAreaSquare(block), false, key);
      assert.equal(bestAreaText(block), null, key);
      assert.equal(bestAreaSentence(block), null, key);
    }
  }
  // The two optional figures are left out when unusable; the square stands.
  for (const bad of ["2.3", NaN]) {
    assert.equal(
      bestAreaSentence({ ...whole, median_age_years: bad, fresh_pct: 10 }),
      "99.6% of 126.0 km of street covered"
    );
    assert.equal(
      bestAreaSentence({ ...whole, median_age_years: 2.3, fresh_pct: bad }),
      "99.6% of 126.0 km of street covered; median age 2.3 yrs"
    );
  }
  assert.equal(isBestAreaSquare({ ...whole, status: "someday" }), false);
  assert.equal(isBestAreaSquare(null), false);
});

test("adaptCityRecord: has_silhouette is a boolean on every record version (#139)", () => {
  const latest = { run_date: "2026-12-28", json_file: "x.json.gz" };
  const v4 = (extra) => ({
    city_id: "x", city: {}, providers: { gsv: { latest: { ...latest, ...extra } } },
  });
  assert.equal(adaptCityRecord(v4({ has_silhouette: true })).has_silhouette, true);
  assert.equal(adaptCityRecord(v4({})).has_silhouette, false);
  const v2 = { city_id: "x", city: {}, latest: { ...latest, has_silhouette: true } };
  assert.equal(adaptCityRecord(v2).has_silhouette, true);
  assert.equal(adaptCityRecord({ city: "X" }).has_silhouette, false);
});

test("infoParts: a button that names its text, closed at first, without the absent definitions", () => {
  const { button, text } = infoParts("help", 'About "x"', ["<strong>A:</strong> one", 0, false, "", null, "two"]);
  assert.match(button, /class="info-button" aria-label="About &quot;x&quot;"/);
  assert.match(button, /aria-expanded="false" aria-controls="help"/);
  assert.equal(text,
    '<div id="help" class="control-hint" hidden><p><strong>A:</strong> one</p><p>two</p></div>');
});
