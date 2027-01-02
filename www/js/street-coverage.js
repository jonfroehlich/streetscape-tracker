/**
 * street-coverage.js
 * OSM street-coverage overlay for the per-city detail view (issue #24).
 *
 * Given a run's data filename, fetches the sibling
 * `{run_stem}_streets.json.gz` GeoJSON (written by
 * streetscape_street_analyzer.analyze) and draws each OSM street segment on
 * the map. Three view modes restyle the same layer in place:
 *
 *   - "age"      covered segments use the provider age scale (matching the
 *                pano dots); uncovered are slate and dashed.
 *   - "coverage" (labeled "Amount") fractional pale→full green ramp per edge
 *                on road-walk artifacts; binary green on grid artifacts.
 *   - "type"     each segment colored by OSM highway class; uncovered
 *                segments are faded + dashed so coverage still reads.
 *
 * A "Highlight gaps" toggle inverts the emphasis in any mode: uncovered
 * segments flip to an unmissable red while covered ones fade to a whisper —
 * the direct answer to "which streets have no imagery?".
 *
 * Since issue #104 the overlay has no panel of its own; it renders into the
 * page's existing chrome, in three places:
 *
 *   - the main legend gains a "Street coverage" section (headline, Color-by,
 *     Highlight gaps, chips) — built by the pure streetLegendSectionHtml from a
 *     StreetUiState that renderStreetCoverage reports through `onChange`;
 *   - a top-left Leaflet layer control lists "Panoramas" (a proxy layer, see
 *     panoVisibilityLayer), "Streets" and, when the walk has one, "Best area"
 *     (the outline of its largest well-covered square, issue #493);
 *   - a bottom-right "coverage by street type" stacked bar chart, stacked above
 *     the capture-date chart. Its covered bars wear each row's type hue with a
 *     matching swatch beside the row label — the chart doubles as the type
 *     legend. Clicking a chart segment spotlights the matching street segments
 *     on the map (all others dim); hovering previews the same.
 *
 * The artifact is optional: most cities have no streets file yet, so a missing
 * file is a silent no-op (no layer, no control, no section, no chart).
 *
 * Color choices are the dataviz skill's validated dark palette (see
 * validate_palette.js): a green/slate presence-absence pair for coverage and
 * the 8-slot categorical theme for street type. The map and the chart panel are
 * dark, and both the covered green and the uncovered slate clear 3:1 against
 * them; on the light legend the chips carry a dark hairline border instead.
 *
 * Relies on globals from streetscape-utils.js: STREETSCAPE_DATA_BASE_URL,
 * PROVIDERS, getColor, fetchGzippedJson, bestAreaText, bestAreaSentence,
 * isBestAreaSquare. Loaded before city.js, which calls
 * renderStreetCoverage().
 *
 * @module street-coverage
 */

// Asked for by a page of another build: replace it (docs/frontend.md).
if (globalThis.document?.currentScript?.src.endsWith("?v=535") === false) {
  document.head.append(Object.assign(document.createElement("script"),
    { src: "js/refresh-page.js?v=535" }));
}

/** Covered segments with no capture date (age unknown) — solid green. */
const STREET_COVERED_NODATE_COLOR = "#2fb974";
/** Binary "covered" color for the coverage view mode. */
const STREET_COVERED_COLOR = "#2fb974";
/** Segments with no imagery coverage — slate, drawn dashed. Brightened from
 *  the original #767c85, which sat too close to the dark basemap: gaps are a
 *  finding, not background. Clears 3:1 on both the dark chart panel and basemap. */
const STREET_UNCOVERED_COLOR = "#9aa3ad";

/** Uncovered segments while "Highlight gaps" is on: an unmissable red. Safe
 *  as an attention color here because the covered hues are simultaneously
 *  dimmed to near-invisible — it never competes with the categorical hues. */
const STREET_GAP_HIGHLIGHT_COLOR = "#ff5252";

/** Pale end of the fractional-coverage ramp (a barely-driven edge). The full
 *  end is STREET_COVERED_COLOR, so a fully-covered edge matches the binary
 *  green exactly — the ramp is continuous with the other modes. Only the
 *  road-walk (streetwalk) artifact carries per-edge `coverage_fraction`; the
 *  grid-attribution artifact is binary and never uses this. */
const STREET_PARTIAL_LOW_COLOR = "#e2f5ea";

/** Midpoint of the fractional ramp. A third stop widens the pale→full sweep —
 *  the old two-stop lerp left a 20%-driven street nearly indistinguishable
 *  from a fully-driven one. Green channel stays monotone across all three. */
const STREET_PARTIAL_MID_COLOR = "#7ccf9f";

/** The best-area outline (issue #493). White, and long-dashed: no street in any
 *  mode is white, the bounds polygon is solid, and an uncovered street's dash is
 *  much shorter, so the square is told apart without its colour. */
const BEST_AREA_STYLE = { color: "#ffffff", weight: 3, opacity: 0.95, dashArray: "14 8" };

/** Chart panel surface (the bottom-right .map-panel stack, city.css); also the
 *  inter-bar gap colour in the street-type chart, so the two must match. */
const STREET_PANEL_BG = "#0f0f0f";

/**
 * Parse a #rrggbb hex to an [r, g, b] triple.
 * @param {string} hex
 * @returns {[number, number, number]}
 */
function hexToRgb(hex) {
  const n = parseInt(hex.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

/**
 * Sequential green ramp for a fractional per-edge coverage value: pale green at
 * ~0 (mostly uncovered) → mid green → the full covered green at 1 (driven end
 * to end). Three stops, so the low half of the range is visually spread out
 * instead of collapsing into near-identical greens.
 * @param {number} frac - Coverage fraction in [0, 1].
 * @returns {string} An rgb() color.
 */
function fractionColor(frac) {
  const f = Math.max(0, Math.min(1, Number(frac) || 0));
  const stops = [STREET_PARTIAL_LOW_COLOR, STREET_PARTIAL_MID_COLOR, STREET_COVERED_COLOR]
    .map(hexToRgb);
  const [lo, hi, t] = f < 0.5
    ? [stops[0], stops[1], f * 2]
    : [stops[1], stops[2], (f - 0.5) * 2];
  const mix = (a, b) => Math.round(a + (b - a) * t);
  return `rgb(${mix(lo[0], hi[0])}, ${mix(lo[1], hi[1])}, ${mix(lo[2], hi[2])})`;
}

/**
 * Street-type categorical palette: the dataviz dark categorical slots assigned
 * to OSM highway classes in importance order. Exactly eight hues, and that is a
 * ceiling, not an accident — the dataviz rule is that a 9th category is never a
 * generated hue.
 *
 * The Python side's `_HIGHWAY_BUCKETS` (street_coverage.py) is much wider: a
 * broad-network walk (`--network-type all_public`) emits alleys, footways,
 * paths, pedestrian streets, cycleways, steps, tracks and bridleways too. Do
 * NOT "sync" the two by adding hues here. Extra classes are encoded without
 * new color instead:
 *
 *   - Service subtypes (alley, driveway, parking_aisle) are all `highway=service`
 *     and inherit the service hue via STREET_TYPE_FAMILY — a family mapping, not
 *     a new slot.
 *   - Non-motorized classes fold into the neutral "minor" gray, and render
 *     thinner in type mode (they are physically narrower ways). Thickness is
 *     the only free channel left: dash already means "uncovered" and opacity
 *     already means "not spotlighted".
 *   - To isolate one specific class, click its bar in the street-type chart — the
 *     existing spotlight filters the map by {highway, covered}, which scales to
 *     any number of classes without a single new hue.
 */
const STREET_TYPE_COLORS = {
  motorway: "#3987e5",
  trunk: "#199e70",
  primary: "#c98500",
  secondary: "#008300",
  tertiary: "#9085e9",
  residential: "#e66767",
  unclassified: "#d55181",
  service: "#d95926",
};

/**
 * Classes that borrow another class's hue because they are a subtype of it.
 * `highway=service` + `service=alley|driveway|parking_aisle` are all service
 * roads; the analyzer splits them because an alley is a real back street while
 * a driveway is not, but on the map they belong to one visual family.
 */
const STREET_TYPE_FAMILY = {
  alley: "service",
  driveway: "service",
  parking_aisle: "service",
};

/**
 * Non-motorized OSM classes, present only in broad-network walks. They share
 * the minor gray and are drawn thinner — see STREET_TYPE_COLORS on why they get
 * no hue of their own.
 */
const STREET_TYPE_NON_MOTORIZED = new Set([
  "pedestrian",
  "footway",
  "path",
  "cycleway",
  "steps",
  "track",
  "bridleway",
]);

/** Fallback for highway classes outside STREET_TYPE_COLORS. */
const STREET_TYPE_MINOR_COLOR = "#8a8f97";

/**
 * Categorical color for an OSM highway bucket.
 * @param {string} highway - The segment's `highway` bucket.
 * @returns {string} A CSS color; the neutral "minor" gray for unlisted classes.
 */
function streetTypeColor(highway) {
  const key = STREET_TYPE_FAMILY[highway] || highway;
  return Object.prototype.hasOwnProperty.call(STREET_TYPE_COLORS, key)
    ? STREET_TYPE_COLORS[key]
    : STREET_TYPE_MINOR_COLOR;
}

/**
 * Whether a bucket is a non-motorized way (footpath, park trail, steps, ...).
 * @param {string} highway - The segment's `highway` bucket.
 * @returns {boolean}
 */
function isNonMotorizedType(highway) {
  return STREET_TYPE_NON_MOTORIZED.has(highway);
}

/**
 * Legend entries for type mode: one per DISTINCT rendered style, not one per
 * class. Extra classes are encoded by reusing a hue (the service subtypes) or by
 * line thickness (the non-motorized ways), so a broad-network walk has up to ten
 * classes drawn in two colors — a swatch each would show ten labels against two
 * hues and read as a broken palette rather than the deliberate family grouping
 * it is. Merging them states what is actually true: these classes look the same
 * on the map. Groups keep the artifact's own class order (streetTypeOrder),
 * anchored at each group's first member.
 *
 * @param {string[]} present - Highway buckets actually in the artifact.
 * @returns {{color: string, thin: boolean, labels: string[]}[]}
 */
function typeLegendGroups(present) {
  const groups = [];
  const byStyle = new Map();
  for (const type of [...present].sort((a, b) => streetTypeOrder(a) - streetTypeOrder(b))) {
    const color = streetTypeColor(type);
    const thin = isNonMotorizedType(type);
    const key = `${color}|${thin}`;
    let group = byStyle.get(key);
    if (!group) {
      group = { color, thin, labels: [] };
      byStyle.set(key, group);
      groups.push(group);
    }
    group.labels.push(type);
  }
  return groups;
}

/**
 * The artifact's highway buckets in canonical display order (streetTypeOrder).
 * The chart rows, the type-mode map legend, and the artifact's own key order
 * all follow this one hierarchy — the chart used to sort by length instead,
 * which put the same categories in a different order than the legend chips
 * right above it.
 * @param {Object} byType - The metadata `coverage_by_highway` block.
 * @returns {string[]}
 */
function orderedStreetTypes(byType) {
  return Object.keys(byType).sort((a, b) => streetTypeOrder(a) - streetTypeOrder(b));
}

/**
 * Derive the streets artifact URL from a run's CSV filename.
 * Mirrors naming.streets_filename_for_run on the Python side — keep in sync,
 * including its suffix validation: a name that isn't a run csv.gz has no
 * sibling artifact, so throw rather than silently return a bogus URL (the
 * regex replace would be a no-op and we'd fetch the CSV itself).
 * @param {string} dataFile - e.g. "city_..._2026-07-06.csv.gz"
 * @returns {string} Full URL to the sibling "_streets.json.gz".
 * @throws {Error} If dataFile does not end in ".csv.gz".
 */
function streetsUrlForDataFile(dataFile) {
  if (!/\.csv\.gz$/.test(dataFile)) {
    throw new Error(`Not a run csv.gz filename: ${dataFile}`);
  }
  return STREETSCAPE_DATA_BASE_URL + dataFile.replace(/\.csv\.gz$/, "_streets.json.gz");
}

/**
 * Leaflet style for the "age" view mode: covered segments use the provider
 * age color (like the pano dots); uncovered segments are gray and dashed.
 * @param {Object} feature - GeoJSON feature with coverage properties.
 * @param {string} provider - Provider key for the age color scale.
 * @returns {Object} Leaflet path style.
 */
function styleStreetFeature(feature, provider) {
  const p = feature.properties || {};
  if (!p.covered) {
    return { color: STREET_UNCOVERED_COLOR, weight: 2, opacity: 0.75, dashArray: "4 4" };
  }
  const age = p.nearest_pano_age_years;
  const color = age == null ? STREET_COVERED_NODATE_COLOR : getColor(age, provider);
  return { color, weight: 3, opacity: 0.9 };
}

/**
 * Leaflet style for the "coverage" view mode. Binary covered green vs uncovered
 * slate (dashed) for the grid-attribution artifact; when the feature carries a
 * per-edge `coverage_fraction` (the road-walk artifact), covered edges instead
 * graduate along the sequential green ramp so a street driven end-to-end reads
 * differently from one glimpsed at a single intersection — the whole point of
 * the fractional modality.
 * @param {Object} feature - GeoJSON feature with coverage properties.
 * @returns {Object} Leaflet path style.
 */
function styleStreetByCoverage(feature) {
  const p = feature.properties || {};
  if (!p.covered) {
    return { color: STREET_UNCOVERED_COLOR, weight: 2, opacity: 0.75, dashArray: "4 4" };
  }
  if (p.coverage_fraction != null) {
    return { color: fractionColor(p.coverage_fraction), weight: 3, opacity: 0.95 };
  }
  return { color: STREET_COVERED_COLOR, weight: 3, opacity: 0.9 };
}

/**
 * Leaflet style for the "type" view mode: colored by highway class. Uncovered
 * segments keep their type color but are faded and dashed so coverage still
 * reads at a glance.
 *
 * Non-motorized ways (footpaths, park trails, steps — only present in a
 * broad-network walk) are drawn a step thinner. They share the minor gray with
 * living_street/other, so thickness is what separates "a narrow way for people"
 * from "a road class we don't give a hue to"; see STREET_TYPE_COLORS.
 *
 * @param {Object} feature - GeoJSON feature with coverage properties.
 * @returns {Object} Leaflet path style.
 */
function styleStreetByType(feature) {
  const p = feature.properties || {};
  const color = streetTypeColor(p.highway);
  const thin = isNonMotorizedType(p.highway) ? 1 : 0;
  if (!p.covered) {
    return { color, weight: 2 - thin * 0.5, opacity: 0.5, dashArray: "4 4" };
  }
  return { color, weight: 3 - thin, opacity: 0.9 };
}

/**
 * Dispatch to the per-mode base styler.
 * @param {Object} feature - GeoJSON feature.
 * @param {string} mode - "age" | "coverage" | "type".
 * @param {string} provider - Provider key (age mode only).
 * @returns {Object} Leaflet path style.
 */
function styleForMode(feature, mode, provider) {
  if (mode === "coverage") return styleStreetByCoverage(feature);
  if (mode === "type") return styleStreetByType(feature);
  return styleStreetFeature(feature, provider);
}

/**
 * Style override while "Highlight gaps" is on: uncovered segments flip to the
 * unmissable red at full opacity; covered segments dim to a whisper. Pure and
 * Leaflet-free (node-testable) — the per-feature decision behind the toggle.
 * @param {Object} base - The mode's base style for this feature.
 * @param {boolean} covered - The feature's coverage flag.
 * @returns {Object} Leaflet path style.
 */
function styleWithGapHighlight(base, covered) {
  if (covered) return { ...base, opacity: 0.15 };
  return { color: STREET_GAP_HIGHLIGHT_COLOR, weight: 3, opacity: 1, dashArray: "4 4" };
}

/** What a covered street keeps of its width and opacity under the wide view's squares (#77). */
const STREET_UNDER_SQUARES = { weight: 1 / 3, opacity: 2 / 3 };

/** The street pane's z-index: under the squares (240, city.js), and over them. */
const STREET_PANE_Z = { under: 230, over: 250 };

/** The squares' opacity while the reader asks about the streets. */
const SQUARES_FADED_OPACITY = 0.3;

/**
 * Style for a street lying under the wide view's capture-year squares. A covered
 * street has squares along it, and at full width its edges stick out on both
 * sides of them; thinned, it shows only where no square is. An uncovered street
 * is the finding and is drawn over the squares, so it keeps its own style.
 * @param {Object} base - The mode's base style for this feature.
 * @param {boolean} covered - The feature's coverage flag.
 * @returns {Object} Leaflet path style.
 */
function styleUnderSquares(base, covered) {
  if (!covered) return base;
  return {
    ...base,
    weight: base.weight * STREET_UNDER_SQUARES.weight,
    opacity: base.opacity * STREET_UNDER_SQUARES.opacity,
  };
}

/**
 * Restyle the whole street layer for the current mode, applying a spotlight
 * when a selection is active: segments matching {highway, covered} keep full
 * opacity and thicken; everything else dims. With `gapsOnly`, the gap
 * highlight replaces the spotlight entirely (the two answer different
 * questions and never compose).
 * @param {L.GeoJSON} layer - The street layer.
 * @param {string} mode - Current view mode.
 * @param {string} provider - Provider key.
 * @param {?{type: string, covered: boolean}} selection - Active spotlight, or null.
 * @param {boolean} [gapsOnly=false] - "Highlight gaps" toggle state.
 * @param {boolean} [underSquares=false] - The squares lie over the streets. Never
 *   with a spotlight or the gap highlight, which bring the streets on top.
 */
function applyStreetStyles(
  layer, mode, provider, selection, gapsOnly = false, underSquares = false) {
  layer.setStyle((feature) => {
    const base = styleForMode(feature, mode, provider);
    if (gapsOnly) return styleWithGapHighlight(base, Boolean(feature.properties?.covered));
    if (underSquares) return styleUnderSquares(base, Boolean(feature.properties?.covered));
    if (!selection) return base;
    const p = feature.properties;
    const match = p.highway === selection.type && Boolean(p.covered) === selection.covered;
    if (match) return { ...base, opacity: 1, weight: base.weight + 2 };
    return { ...base, opacity: 0.12 };
  });
}

// NOTE: the streetwalk-manifest helpers (streetwalkManifestUrl,
// fetchStreetwalkManifest, lookupStreetwalk) used to live here, but the
// overview map and streets.html need them too — they now live in
// streetscape-utils.js and reach this file as globals, like getColor.

/**
 * Normalize either street-coverage artifact into the single internal shape the
 * styling, legend and chart code consumes, so one renderer serves both:
 *
 *   - grid-attribution `_streets.json.gz` (from `analyze`) — already in shape;
 *     binary per-edge `covered`, no fractional signal.
 *   - road-walk `_streetwalk_..._coverage.json.gz` (from `collect`, #99) — uses
 *     `median_covered_age_years` for the age color and `edges`/`edges_any_coverage`
 *     in its totals, and adds per-edge `coverage_fraction`.
 *
 * Mutates the fetched object in place (it's ours) and returns it plus the
 * derived `hasFractional` flag. Idempotent for the grid artifact (its keys are
 * already canonical), so `kind` only gates the aliasing that the grid data
 * doesn't need.
 *
 * @param {Object} fc - The parsed GeoJSON FeatureCollection.
 * @param {"grid"|"streetwalk"} kind - Which artifact this is.
 * @returns {{fc: Object, meta: ?Object, hasFractional: boolean}}
 */
function normalizeStreetArtifact(fc, kind) {
  let hasFractional = false;
  for (const feat of fc.features || []) {
    const p = feat.properties || (feat.properties = {});
    if (kind === "streetwalk" && p.nearest_pano_age_years == null) {
      // The road-walk age signal is the median age of an edge's covered
      // samples; the styler colors edges by `nearest_pano_age_years`.
      p.nearest_pano_age_years = p.median_covered_age_years ?? null;
    }
    if (p.coverage_fraction != null) hasFractional = true;
  }

  const meta = fc.properties && fc.properties.metadata;
  if (meta && meta.totals && kind === "streetwalk") {
    const t = meta.totals;
    // The legend headline reads `segments`/`covered`; the road-walk totals name
    // these `edges`/`edges_any_coverage` (an edge with ≥1 covered sample).
    if (t.segments == null) t.segments = t.edges;
    if (t.covered == null) t.covered = t.edges_any_coverage;
  }

  return { fc, meta, hasFractional };
}

/**
 * The street section's view state, as city.js holds it between legend
 * rebuilds. `renderStreetCoverage` reports a fresh copy through
 * `options.onChange` after every change, and `streetLegendSectionHtml` turns it
 * back into markup — the legend is rebuilt with innerHTML on every click, so
 * the section has to be re-derivable from this alone (issue #104).
 *
 * @typedef {Object} StreetUiState
 * @property {"age"|"coverage"|"type"} mode - Current colour mode.
 * @property {boolean} gapsOnly - "Highlight gaps" toggle.
 * @property {boolean} hasFractional - Road-walk artifact with per-edge fractions.
 * @property {string} provider - Registry key of the run being viewed.
 * @property {string} providerLabel - PROVIDERS[provider].label (escaped by the builder).
 * @property {?string} networkLabel - streetNetworkLabel(networkType) for a
 *   manifest walk; null for the derived grid artifact, which declares none.
 * @property {number} coveredPct - totals.coverage_pct_by_length.
 * @property {number} covered - totals.covered (aliased from edges_any_coverage).
 * @property {number} segments - totals.segments (aliased from edges).
 * @property {?Object} bestArea - The walk's `best_area` block, or null when it
 *   was not computed (issue #493).
 * @property {boolean} bestAreaDrawn - Its outline is on offer in the layer control.
 * @property {boolean} shown - The Streets layer is on.
 */

/** The three colour modes, in the order the legend radiogroup lists them. */
const STREET_MODES = [
  {
    mode: "age",
    label: "Age",
    meaning: "how old a street's imagery is, in the colors of the dots.",
  },
  {
    mode: "coverage",
    label: "Amount",
    meaning: "how much of a street's length has imagery.",
  },
  {
    mode: "type",
    label: "Type",
    meaning: "OpenStreetMap's class, such as residential.",
  },
];

/**
 * The scale the covered streets are colored by, newest or least covered first.
 *
 * @param {StreetUiState} state
 * @returns {?{background: string, from: string, to: string}} A CSS background and the
 *   words for its ends (`to` is "" for one color); null by type, whose legend is the
 *   street-type chart.
 */
function streetScale(state) {
  const ramp = (stops) => `linear-gradient(90deg,${stops.join(",")})`;
  if (state.mode === "type") return null;
  if (state.mode === "age") {
    const stops = [0, 3, 6, 10].map((age) => getColor(age, state.provider));
    return { background: ramp(stops), from: "newer", to: "older" };
  }
  if (!state.hasFractional) return { background: STREET_COVERED_COLOR, from: "covered", to: "" };
  const stops = [STREET_PARTIAL_LOW_COLOR, STREET_PARTIAL_MID_COLOR, STREET_COVERED_COLOR];
  return { background: ramp(stops), from: "partial", to: "full" };
}

/**
 * One legend chip. Dashed chips paint their stripes and border with
 * currentColor, so `color` (not background) carries the hue — that is what
 * lets the "no coverage" chip flip to the gap-highlight red. The swatch is
 * decorative (the label carries the meaning), hence aria-hidden.
 * @param {string} background - A CSS background value (colour or gradient).
 * @param {string} label - Visible chip text.
 * @param {boolean} [dashed=false] - Draw as the dashed no-coverage line.
 * @param {boolean} [thin=false] - Draw as a thin line (non-motorized ways).
 * @returns {string} HTML.
 */
function streetChipHtml(background, label, dashed = false, thin = false) {
  const cls = [dashed ? "dashed" : "", thin ? "thin" : ""].filter(Boolean).join(" ");
  const style = dashed ? `color:${background}` : `background:${background}`;
  const clsAttr = cls ? ` class="${cls}"` : "";
  return `<span class="street-chip"><i${clsAttr} style="${style}" aria-hidden="true"></i>${label}</span>`;
}

/**
 * Chip HTML for the current colour mode. Pure: everything it reads is on the
 * state, so the legend can re-derive it on every rebuild.
 *
 *   - coverage: the pale→full ramp on a fractional (road-walk) artifact, the
 *     solid covered green on the binary grid artifact; plus the gap chip.
 *   - type: only the gap chip — the street-type chart IS the type legend
 *     (type-coloured bars with swatched row labels).
 *   - age: the provider's newest→oldest ramp; plus the gap chip.
 *
 * @param {StreetUiState} state
 * @returns {string} HTML.
 */
function streetLegendChipsHtml(state) {
  const gapColor = state.gapsOnly ? STREET_GAP_HIGHLIGHT_COLOR : STREET_UNCOVERED_COLOR;
  const gapChip = streetChipHtml(gapColor, "no coverage", true);
  const scale = streetScale(state);
  if (!scale) return gapChip;
  const label = [scale.from, scale.to].filter(Boolean).join(" → ");
  return streetChipHtml(scale.background, label) + gapChip;
}

/**
 * The best-area line (issue #493): the same words as the table cell. The figures
 * or the reason are behind the section's (i). Empty when not computed. The swatch
 * appears only with an outline to key.
 *
 * @param {StreetUiState} state
 * @returns {string} HTML, or "".
 */
function bestAreaLegendHtml(state) {
  const text = bestAreaText(state.bestArea);
  if (text == null) return "";
  const swatch = state.bestAreaDrawn
    ? `<span class="street-chip"><i class="best-area" aria-hidden="true"></i></span>`
    : "";
  return `
      <p class="street-best-area">${swatch}Best area: <strong>${escapeHtml(text)}</strong></p>`;
}

/**
 * The best-area square as an unfilled Leaflet rectangle, or null when the walk
 * has none to draw. No tooltip: the pointer over it is asking about a street,
 * and the legend line carries the figures.
 *
 * @param {?Object} block - The artifact's `best_area`; `bounds` is
 *   [west, south, east, north].
 * @returns {?L.Rectangle}
 */
function bestAreaLayer(block) {
  const bounds = block?.bounds;
  if (!isBestAreaSquare(block)) return null;
  if (!Array.isArray(bounds) || bounds.length !== 4 || !bounds.every(Number.isFinite)) return null;
  const [west, south, east, north] = bounds;
  return L.rectangle([[south, west], [north, east]], {
    ...BEST_AREA_STYLE,
    pane: "bestArea",
    fill: false,
    interactive: false,
  });
}

/**
 * The colour mode an arrow key moves to inside the Color-by radiogroup: Right
 * and Down step forward, Left and Up step back, wrapping at either end (the
 * WAI-ARIA radio-group pattern). Any other key, or an unknown mode, is null —
 * so Enter, Space and Tab keep their native button behaviour.
 *
 * @example
 *   nextStreetMode("age", "ArrowRight"); // "coverage"
 *   nextStreetMode("age", "ArrowLeft");  // "type" (wraps)
 *   nextStreetMode("age", "Enter");      // null
 *
 * @param {string} mode - The mode of the focused radio.
 * @param {string} key - A KeyboardEvent `key`.
 * @returns {?string} The mode to check and focus, or null.
 */
function nextStreetMode(mode, key) {
  const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[key];
  const i = STREET_MODES.findIndex((m) => m.mode === mode);
  if (!step || i < 0) return null;
  return STREET_MODES[(i + step + STREET_MODES.length) % STREET_MODES.length].mode;
}

/**
 * The panel's "Street coverage" section (issue #104): header, best area, Color-by
 * radiogroup, Highlight-gaps checkbox and the per-mode chips. Pure, so it is
 * node-testable; city.js inserts it on every redraw. The percentage is one of
 * the panel's key figures, and the segment counts are in its Details.
 *
 * @param {StreetUiState} state
 * @returns {string} HTML.
 */
function streetLegendSectionHtml(state) {
  const header = state.networkLabel
    ? `Street coverage · ${escapeHtml(state.networkLabel)}`
    : "Street coverage";
  const sentence = bestAreaSentence(state.bestArea);
  const info = infoParts("streets-help", "About street coverage", [
    `<strong>Streets with imagery:</strong> the share of street length with ${
      escapeHtml(state.providerLabel)} imagery.`,
    sentence && `<strong>Best area:</strong> ${escapeHtml(sentence)}.`,
    ...STREET_MODES.map(({ label, meaning }) => `<strong>${label}:</strong> ${meaning}`),
    "<strong>Highlight gaps:</strong> the streets without imagery, in red.",
  ]);
  const buttons = STREET_MODES.map(({ mode, label }) => {
    const on = mode === state.mode;
    return `
        <button type="button" class="gsv-mode-btn street-mode-btn${on ? " active" : ""}"
                role="radio" aria-checked="${on}" data-mode="${mode}"
                onclick="setStreetMode('${mode}')">${label}</button>`;
  }).join("");
  return `
    <div id="street-legend-section">
      <div class="panel-label-row">
        <span class="panel-label legend-year-header">${header}</span>${info.button}
      </div>${info.text}${bestAreaLegendHtml(state)}
      <div class="street-mode" role="radiogroup" aria-label="Color streets by"
           onkeydown="streetModeKeydown(event)">${buttons}
      </div>
      <label class="check-row street-gaps-toggle">
        <input type="checkbox" id="street-gaps-toggle"${state.gapsOnly ? " checked" : ""}
               onchange="toggleStreetGaps(this.checked)"> Highlight gaps
      </label>
      <div class="street-legend" id="street-legend">${streetLegendChipsHtml(state)}</div>
    </div>`;
}

/**
 * A Leaflet layer the layer control can toggle that stands in for the pano
 * dots. The dots are reconciled individually by city.js (not a LayerGroup), so
 * this empty group only RELAYS: Leaflet fires `add`/`remove` on it when the
 * control's checkbox flips, and `setVisible` routes that through the reconcile
 * model, which hides the dots in work proportional to what is drawn, never to
 * the city's whole pano count.
 *
 * @example
 *   const panoLayer = panoVisibilityLayer((v) => { panoDotsHidden = !v; applyDesired(); });
 *   panoLayer.addTo(map); // checks its box and shows the dots
 *
 * @param {function(boolean):void} setVisible - Called with true on add, false on remove.
 * @returns {L.LayerGroup}
 */
function panoVisibilityLayer(setVisible) {
  const proxy = L.layerGroup();
  proxy.on("add", () => setVisible(true));
  proxy.on("remove", () => setVisible(false));
  return proxy;
}

/**
 * Let the streets answer the pointer from under the canvases above them.
 *
 * Every canvas pane covers the whole map, so the topmost one (the pano dots', or
 * the change dots') takes each mouse event and Leaflet hit-tests only what that
 * canvas draws: a street's tooltip never opened. This hands the same event to
 * the street canvas, whose own hover code then opens and closes the tooltips.
 * Not over a dot, which has its own (city.js): never two at once.
 *
 * Listens on the DOM, not on the map: that hover code fires the map's own
 * `mousemove`, which would come straight back here. `_onMouseMove` and
 * `_handleMouseOut` are private to Leaflet (1.9.4); there is no public hit test.
 *
 * @param {L.Map} map
 * A tap sends the same `mousemove` before its click, but on a touch screen Leaflet
 * closes every tooltip at a click, so the click opens the street's again. A popup
 * that the click opened takes the tooltip's place.
 *
 * @param {L.Canvas[]} renderers - The street canvases, top first. Where a street on
 *   one crosses a street on the next, only the upper one's tooltip opens.
 * @param {function(MouseEvent): boolean} [overDot] - Whether a dot is under the pointer.
 */
function relayHoverToStreets(map, renderers, overDot = () => false) {
  const container = map.getContainer();
  const mapPane = map.getPane("mapPane");
  let last = null;
  container.addEventListener("mousemove", (e) => {
    last = e;
    const onMap = e.target === container
      || (e.target.tagName === "CANVAS" && mapPane.contains(e.target));
    // Over the legend, a control or a popup, no street is; a dot answers for itself.
    let found = !onMap || overDot(e);
    for (const renderer of renderers) {
      if (found) renderer._handleMouseOut(e);
      // The canvas on top has had the event from Leaflet already.
      else if (e.target !== renderer._container) renderer._onMouseMove(e);
      found ||= Boolean(renderer._hoveredLayer);
    }
  });
  container.addEventListener("click", (e) => {
    const street = renderers.map((renderer) => renderer._hoveredLayer).find(Boolean);
    street?.openTooltip(map.mouseEventToLatLng(e));
  });
  map.on("popupopen", () => {
    if (last) for (const renderer of renderers) renderer._handleMouseOut(last);
  });
  container.addEventListener("mouseleave", (e) => {
    for (const renderer of renderers) renderer._handleMouseOut(e);
  });
}

/**
 * What `renderStreetCoverage` resolves to once the overlay exists: the handle
 * city.js drives from the legend's controls.
 *
 * @typedef {Object} StreetCoverageController
 * @property {L.GeoJSON} layer - The street layer.
 * @property {L.Control.Layers} layersControl - The top-left layer control.
 * @property {?Chart} chart - The street-type chart, or null without a DOM.
 * @property {?{type: string, covered: boolean}} selection - Pinned chart spotlight.
 * @property {function(): StreetUiState} getState - A copy of the current state.
 * @property {function(string): void} setMode - Switch colour mode (unknown modes are ignored).
 * @property {function(boolean): void} setGaps - Toggle "Highlight gaps".
 * @property {function(?{type: string, covered: boolean}): void} setSelection - Pin/clear a spotlight.
 * @property {function(?{type: string, covered: boolean}): void} preview - Show a
 *   spotlight without pinning it; null goes back to what is pinned.
 * @property {function(boolean): void} setSquaresDrawn - Say whether the wide view's
 *   squares are on the map.
 */

/**
 * A run's street-coverage artifact, fetched and checked.
 *
 * Prefers the road-walk (streetwalk) artifact when the caller supplies its filename
 * (from the manifest); otherwise derives the grid-attribution `_streets.json.gz` from
 * the run file.
 *
 * @param {string} dataFile - The active run's CSV filename.
 * @param {?string} [streetwalkFile] - Road-walk coverage artifact filename.
 * @returns {Promise<?{fc: Object, meta: Object, hasFractional: boolean,
 *   kind: "grid"|"streetwalk"}>} null when there is none that can be drawn; never rejects.
 */
async function loadStreetArtifact(dataFile, streetwalkFile) {
  const kind = streetwalkFile ? "streetwalk" : "grid";
  let fc;
  try {
    fc = await fetchGzippedJson(streetwalkFile
      ? STREETSCAPE_DATA_BASE_URL + streetwalkFile
      : streetsUrlForDataFile(dataFile));
  } catch (e) {
    console.info("No street-coverage artifact for this run (skipping):", e.message);
    return null;
  }
  if (!fc?.features?.length) return null;
  const artifact = { ...normalizeStreetArtifact(fc, kind), kind };
  // A malformed artifact (partial upload, schema mismatch): the legend section and
  // the chart are driven entirely by these two blocks.
  if (!artifact.meta?.totals || !artifact.meta.coverage_by_highway) {
    console.warn("Street-coverage artifact missing its metadata block (skipping overlay).");
    return null;
  }
  return artifact;
}

/**
 * Fetch and render the street-coverage overlay, its layer control and its
 * street-type chart. The legend section is NOT built here: this reports state
 * through `options.onChange` and city.js re-derives the section from it with
 * `streetLegendSectionHtml` on every legend rebuild (issue #104).
 *
 * Resolves null — touching nothing — when no usable artifact exists
 * (`loadStreetArtifact`).
 *
 * @param {L.Map} map - The Leaflet map (pano markers already added).
 * @param {string} dataFile - The active run's CSV filename.
 * @param {string} provider - Provider registry key.
 * @param {Object} [options] - Optional hooks from the caller.
 * @param {string} [options.streetwalkFile] - Road-walk coverage artifact filename
 *   (from the streetwalk manifest); when set, render it instead of the grid file.
 * @param {Object} [options.artifact] - What loadStreetArtifact resolved to, when
 *   the caller has asked for it already.
 * @param {?string} [options.networkType] - The walk's OSM network type; named in
 *   the legend header, and only for a manifest walk (the grid artifact has none).
 * @param {L.Layer} [options.panoLayer] - The pano-dot proxy (panoVisibilityLayer),
 *   listed in the layer control as "Panoramas", checked when it is on the map.
 * @param {number} [options.tolerance] - Px beside a street that still hit it.
 * @param {function(StreetUiState): void} [options.onChange] - Called with a copy of
 *   the state once the overlay exists and after every change.
 * @param {function(MouseEvent): boolean} [options.overDot] - Whether a dot is under the
 *   pointer; then no street's tooltip opens.
 * @returns {Promise<?StreetCoverageController>}
 */
async function renderStreetCoverage(map, dataFile, provider, options = {}) {
  const artifact = await (options.artifact ?? loadStreetArtifact(dataFile, options.streetwalkFile));
  if (!artifact) return null;
  const { fc, meta, hasFractional, kind } = artifact;

  // For the fractional (road-walk) artifact the coverage ramp is the payoff, so
  // open on it; the binary grid artifact opens on the age scale (matches the
  // pano dots).
  const initialMode = hasFractional ? "coverage" : "age";

  // Dedicated pane below the pano markers (overlayPane, z-index 400) so the
  // dots always draw on top of the street lines. The wide view's squares go over
  // that pane, so what must stay on top of them has its own: the streets with no
  // imagery, or a square of a nearby street hides them, and the best-area outline.
  const streetPane = map.getPane("streetCoverage") ?? map.createPane("streetCoverage");
  streetPane.style.zIndex = STREET_PANE_Z.over;
  (map.getPane("streetGaps") ?? map.createPane("streetGaps")).style.zIndex = 255;
  (map.getPane("bestArea") ?? map.createPane("bestArea")).style.zIndex = 260;

  // Before the lines are: each works out its hit box as it is added.
  const rendererOf = (pane) => map.getRenderer({ options: { pane } });
  const streetRenderer = rendererOf("streetCoverage");
  const tapPx = options.tolerance ?? 0;
  for (const pane of ["streetCoverage", "streetGaps"]) rendererOf(pane).options.tolerance = tapPx;

  const layer = L.geoJSON(fc, {
    pane: "streetCoverage",
    style: (feature) => styleForMode(feature, initialMode, provider),
    onEachFeature: (feature, lyr) => {
      const p = feature.properties || {};
      if (!p.covered && lyr.options) lyr.options.pane = "streetGaps";
      const frac =
        p.coverage_fraction != null ? ` ${Math.round(p.coverage_fraction * 100)}%` : "";
      const status = p.covered
        ? `covered${frac}${p.nearest_pano_date ? ` · ${p.nearest_pano_date}` : ""}`
        : "no coverage";
      lyr.bindTooltip(`${p.highway} · ${status}`, { sticky: true });
    },
  }).addTo(map);
  relayHoverToStreets(map, [rendererOf("streetGaps"), streetRenderer], options.overDot);

  // ── Layer control (top-left) ─────────────────────────────────
  // Expanded, never collapsed: Leaflet's collapsed control expands on hover,
  // which is the part keyboard and touch users lose. Created only here, so a
  // city without a street artifact gets no one-entry control. Panoramas first,
  // then Streets, then the best area drawn over them (DOM order is reading
  // order).
  const overlays = {};
  if (options.panoLayer) overlays.Panoramas = options.panoLayer;
  overlays.Streets = layer;
  // Only a road walk computes one; the derived grid artifact has no such block.
  const bestArea = (kind === "streetwalk" && meta.best_area) || null;
  const bestAreaRect = bestAreaLayer(bestArea);
  if (bestAreaRect) overlays["Best area"] = bestAreaRect.addTo(map);
  const layersControl = L.control
    .layers(null, overlays, { position: "topleft", collapsed: false })
    .addTo(map);
  const controlEl = layersControl.getContainer();
  controlEl.setAttribute("role", "group");
  controlEl.setAttribute("aria-label", "Map layers");

  const totals = meta.totals;
  const state = {
    mode: initialMode,
    gapsOnly: false,
    hasFractional,
    provider,
    providerLabel: PROVIDERS[provider]?.label ?? provider,
    networkLabel:
      kind === "streetwalk" && options.networkType
        ? streetNetworkLabel(options.networkType)
        : null,
    coveredPct: totals.coverage_pct_by_length,
    covered: totals.covered,
    segments: totals.segments,
    bestArea,
    bestAreaDrawn: bestAreaRect != null,
    shown: true,
  };

  /** Whether the wide view's squares are on the map (city.js says so). */
  let squaresDrawn = false;
  /** The spotlight last painted, pinned or only pointed at. */
  let spotlight = null;

  /**
   * Repaint the street layer for the current mode and gaps state and a spotlight.
   *
   * While the squares are drawn the covered streets lie under them, thinned, so
   * the map shows capture age. "Highlight gaps" and a spotlight ask about the
   * streets, so either one brings them on top at full width and fades the squares.
   * With the Streets layer off there is nothing to cover or to bring forward.
   */
  function repaint(selection = controller.selection) {
    const onMap = map.hasLayer(layer);
    const asked = onMap && (state.gapsOnly || Boolean(selection));
    spotlight = selection;
    const under = squaresDrawn && onMap && !asked;
    const squaresPane = map.getPane("panoSquares");
    if (squaresPane) squaresPane.style.opacity = asked ? SQUARES_FADED_OPACITY : 1;
    streetPane.style.zIndex = under ? STREET_PANE_Z.under : STREET_PANE_Z.over;
    // Give the pointer back what thinning takes from each side of a 3 px line.
    // Before the restyle, which is when each line's hit box is worked out.
    streetRenderer.options.tolerance =
      tapPx + (under ? (3 * (1 - STREET_UNDER_SQUARES.weight)) / 2 : 0);
    applyStreetStyles(layer, state.mode, provider, selection, state.gapsOnly, under);
  }
  layer.on("add remove", () => {
    state.shown = map.hasLayer(layer);
    repaint();
    emit();
  });

  /** Report a copy of the state so city.js can rebuild the legend section. */
  function emit() {
    if (typeof options.onChange === "function") options.onChange({ ...state });
  }

  /** Show the chart's "clear" button only while a spotlight is pinned. */
  function syncClearButton() {
    const btn = document.getElementById("street-clear-selection");
    if (btn) btn.hidden = controller.selection == null;
  }

  /** @type {StreetCoverageController} */
  const controller = {
    layer,
    layersControl,
    chart: null,
    selection: null,
    getState: () => ({ ...state }),
    setMode(mode) {
      if (!STREET_MODES.some((m) => m.mode === mode) || mode === state.mode) return;
      state.mode = mode;
      repaint();
      emit();
    },
    setGaps(on) {
      const next = Boolean(on);
      if (next === state.gapsOnly) return;
      state.gapsOnly = next;
      if (next && controller.selection) {
        // The gap highlight replaces the spotlight — clear it rather than
        // leave a pinned chart selection that no longer matches the map.
        controller.selection = null;
        syncClearButton();
        if (controller.chart) paintChartSelection(controller.chart, null);
      }
      repaint();
      emit();
    },
    setSelection(next) {
      controller.selection = next;
      syncClearButton();
      repaint();
    },
    preview(hovered) {
      const next = hovered ?? controller.selection;
      // Chart.js reports every move of the mouse, most of them along one bar.
      if (next?.type === spotlight?.type && next?.covered === spotlight?.covered) return;
      repaint(next);
    },
    setSquaresDrawn(on) {
      if (on === squaresDrawn) return;
      squaresDrawn = on;
      repaint();
    },
  };

  controller.chart = buildStreetCoverageChart(controller, meta);
  emit();
  return controller;
}

/**
 * Build the stacked covered-vs-uncovered length bar chart by street type in
 * the bottom-right `#street-chart-container` panel, and unhide that panel.
 * Hovering a bar previews its {type, covered} spotlight on the map; clicking
 * pins it (the panel's "clear" button unpins).
 *
 * Returns null without touching anything when the panel is not in the page —
 * which is what keeps renderStreetCoverage's node tests DOM-free.
 *
 * @param {StreetCoverageController} controller - Owns the layer, state and selection.
 * @param {Object} meta - The artifact's `properties.metadata` block.
 * @returns {?Chart}
 */
function buildStreetCoverageChart(controller, meta) {
  const container = document.getElementById("street-chart-container");
  if (!container) return null;
  const byType = meta.coverage_by_highway;

  // Chart rows follow the canonical class hierarchy, the same order the
  // artifact writes coverage_by_highway in — one order everywhere.
  const types = orderedStreetTypes(byType);
  const coveredKm = types.map((t) => byType[t].length_km_covered);
  const uncoveredKm = types.map((t) => byType[t].length_km - byType[t].length_km_covered);

  // Chart.js cannot measure a `hidden` parent, so unhide before constructing.
  container.hidden = false;

  // Size the chart to fit one labeled row per street type (Chart.js otherwise
  // auto-skips y labels once rows get short).
  const wrap = document.getElementById("street-chart-wrap");
  wrap.style.height = `${Math.max(120, types.length * 30 + 44)}px`;

  const chart = new Chart(document.getElementById("street-coverage-chart"), {
    type: "bar",
    data: {
      labels: types,
      datasets: [
        {
          // Covered length wears each row's TYPE hue (with a matching swatch
          // beside the row label, via streetTypeSwatchPlugin) — the chart is
          // its own type legend.
          label: "Covered",
          data: coveredKm,
          backgroundColor: types.map((t) => streetTypeColor(t)),
          borderColor: STREET_PANEL_BG,
          borderWidth: 2,
          borderRadius: 2,
          borderSkipped: false,
        },
        {
          label: "No coverage",
          data: uncoveredKm,
          backgroundColor: types.map(() => STREET_UNCOVERED_COLOR),
          borderColor: STREET_PANEL_BG,
          borderWidth: 2,
          borderRadius: 2,
          borderSkipped: false,
        },
      ],
    },
    options: {
      indexAxis: "y",
      responsive: true,
      maintainAspectRatio: false,
      onHover: (evt, elements) => {
        evt.native.target.style.cursor = elements.length ? "pointer" : "default";
        // Preview only when nothing is pinned and the gaps view isn't on.
        if (controller.selection || controller.getState().gapsOnly) return;
        controller.preview(elements.length ? selectionFor(elements[0]) : null);
      },
      onClick: (evt, elements) => {
        if (controller.getState().gapsOnly || !elements.length) return;
        const clicked = selectionFor(elements[0]);
        if (!clicked) return; // zero-length segment
        const sel = controller.selection;
        const same = sel && sel.type === clicked.type && sel.covered === clicked.covered;
        controller.setSelection(same ? null : clicked);
        paintChartSelection(chart, controller.selection);
      },
      scales: {
        x: {
          stacked: true,
          title: { display: true, text: "Street length (km)", color: "#c3c7cc" },
          ticks: { color: "#c3c7cc" },
          grid: { color: "rgba(255,255,255,0.10)" },
        },
        y: {
          stacked: true,
          // padding reserves the gutter the row swatches draw into
          ticks: { color: "#e6e6e6", autoSkip: false, padding: 14 },
          grid: { display: false },
        },
      },
      plugins: {
        // No built-in legend: the type hue + row swatch identify each row,
        // and the neutral remainder is explained by the map legend's
        // "no coverage" chip.
        legend: { display: false },
        tooltip: {
          callbacks: {
            label: (ctx) => {
              const t = byType[ctx.label];
              return ctx.datasetIndex === 0
                ? `Covered: ${t.length_km_covered.toFixed(1)} km (${t.coverage_pct_by_length}%)`
                : `No coverage: ${(t.length_km - t.length_km_covered).toFixed(1)} km`;
            },
          },
        },
      },
    },
    plugins: [coveragePctLabelPlugin, streetTypeSwatchPlugin],
  });

  // Reset the map spotlight when the pointer leaves the chart (unless pinned
  // or the gaps view owns the styling).
  wrap.addEventListener("mouseleave", () => {
    if (!controller.selection && !controller.getState().gapsOnly) controller.preview(null);
  });

  document.getElementById("street-clear-selection").addEventListener("click", () => {
    // The chart first: its update replays the last mouse event it saw, and with
    // nothing pinned that previews the bar the pointer left, for good.
    paintChartSelection(chart, null);
    controller.setSelection(null);
  });

  /**
   * Map a clicked/hovered Chart.js element to a spotlight selection.
   * @param {{datasetIndex: number, index: number}} el
   * @returns {?{type: string, covered: boolean}} null if the segment is empty.
   */
  function selectionFor(el) {
    const type = types[el.index];
    const covered = el.datasetIndex === 0;
    const value = (covered ? coveredKm : uncoveredKm)[el.index];
    if (!value) return null;
    return { type, covered };
  }

  return chart;
}

/**
 * Importance rank of a highway bucket (for legend ordering); unlisted classes
 * sort last.
 *
 * Ordered in three runs so a broad-network walk reads top-to-bottom as a
 * hierarchy: motorized road classes by descending importance, then the
 * service-road family (alley is a real back street, driveway and parking aisle
 * are not), then non-motorized ways. `other` is deliberately absent and sorts
 * last.
 *
 * This list is the same order the analyzer writes `coverage_by_highway` in
 * (`_BUCKET_DISPLAY_ORDER` in street_coverage.py) — the artifact's key order is
 * a contract, so the legend must not present a different hierarchy than a
 * consumer reading the file straight through would get. Keep the two in sync.
 *
 * @param {string} highway
 * @returns {number}
 */
function streetTypeOrder(highway) {
  const order = [
    "motorway",
    "trunk",
    "primary",
    "secondary",
    "tertiary",
    "residential",
    "unclassified",
    "service",
    "living_street",
    "alley",
    "driveway",
    "parking_aisle",
    "pedestrian",
    "footway",
    "path",
    "cycleway",
    "steps",
    "track",
    "bridleway",
  ];
  const i = order.indexOf(highway);
  return i === -1 ? order.length : i;
}

/**
 * Base bar color for a chart cell: the row's type hue for the covered
 * dataset, the neutral gap slate for the uncovered one.
 * @param {number} datasetIndex - 0 = covered, 1 = no coverage.
 * @param {string} label - The row's highway bucket.
 * @returns {string} A #rrggbb hex.
 */
function chartBarBaseColor(datasetIndex, label) {
  return datasetIndex === 0 ? streetTypeColor(label) : STREET_UNCOVERED_COLOR;
}

/**
 * Fade the chart's non-selected segments to echo the map spotlight; pass null
 * to restore full color. Mutates per-bar backgroundColor arrays in place.
 * @param {Chart} chart
 * @param {?{type: string, covered: boolean}} selection
 */
function paintChartSelection(chart, selection) {
  const labels = chart.data.labels;
  chart.data.datasets.forEach((ds, di) => {
    ds.backgroundColor = labels.map((label) => {
      const base = chartBarBaseColor(di, label);
      if (!selection) return base;
      const match = label === selection.type && di === (selection.covered ? 0 : 1);
      return match ? base : withStreetAlpha(base, 0.22);
    });
  });
  chart.update("none");
}

/**
 * Apply an alpha to a #rrggbb hex, returning an rgba() string.
 * @param {string} hex
 * @param {number} alpha
 * @returns {string}
 */
function withStreetAlpha(hex, alpha) {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
}

/**
 * In-bar label ink for a given bar fill: near-black on light fills, white on
 * dark ones. The covered bars now wear the categorical type hues, which span
 * light (residential coral) to dark (secondary green) — one fixed label color
 * cannot clear both.
 * @param {string} color - #rrggbb bar fill.
 * @returns {string} "#0e1a12" or "#fff".
 */
function labelTextColorFor(color) {
  const [r, g, b] = hexToRgb(color);
  const luma = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
  return luma > 0.45 ? "#0e1a12" : "#fff";
}

/**
 * Inline Chart.js plugin: draw each covered segment's coverage % at the right
 * edge of its bar, when the segment is wide enough to fit the text. Keeps the
 * headline number close to the data without an external datalabels dependency.
 */
const coveragePctLabelPlugin = {
  id: "coveragePctLabel",
  afterDatasetsDraw(chart) {
    const { ctx } = chart;
    const meta = chart.getDatasetMeta(0); // covered dataset
    if (!meta || meta.hidden) return;
    ctx.save();
    ctx.font = `600 11px ${Chart.defaults.font.family}`;
    ctx.textBaseline = "middle";
    ctx.textAlign = "right";
    meta.data.forEach((bar, i) => {
      const width = Math.abs(bar.x - bar.base);
      if (width < 26) return; // too narrow for a label
      const pct = chart.data.datasets[0].data[i];
      const total = pct + chart.data.datasets[1].data[i];
      if (!total) return;
      // Ink follows the row's base hue (not the possibly-dimmed live color).
      ctx.fillStyle = labelTextColorFor(chartBarBaseColor(0, chart.data.labels[i]));
      const label = `${Math.round((100 * pct) / total)}%`;
      ctx.fillText(label, bar.x - 4, bar.y);
    });
    ctx.restore();
  },
};

/**
 * Inline Chart.js plugin: a small type-hue swatch beside each y-axis row
 * label, in the gutter the y ticks' `padding` reserves — the "colored boxes
 * next to the names" that let the chart double as the type legend.
 */
const streetTypeSwatchPlugin = {
  id: "streetTypeSwatch",
  afterDraw(chart) {
    const yScale = chart.scales.y;
    if (!yScale) return;
    const { ctx, chartArea } = chart;
    ctx.save();
    chart.data.labels.forEach((label, i) => {
      const py = yScale.getPixelForTick(i);
      ctx.fillStyle = streetTypeColor(label);
      ctx.fillRect(chartArea.left - 11, py - 4, 8, 8);
    });
    ctx.restore();
  },
};

// Node/CommonJS export shim for the unit tests (issue #123). This is a no-op
// in the browser, where these symbols are plain globals loaded via <script>.
// renderStreetCoverage is tested against Leaflet stubs; its chart builder needs
// a DOM + Chart.js and returns early without one.
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    streetsUrlForDataFile,
    loadStreetArtifact,
    streetLegendChipsHtml,
    streetLegendSectionHtml,
    streetScale,
    nextStreetMode,
    panoVisibilityLayer,
    styleStreetFeature,
    styleStreetByCoverage,
    styleStreetByType,
    styleForMode,
    styleWithGapHighlight,
    styleUnderSquares,
    applyStreetStyles,
    streetTypeColor,
    streetTypeOrder,
    orderedStreetTypes,
    isNonMotorizedType,
    typeLegendGroups,
    withStreetAlpha,
    fractionColor,
    hexToRgb,
    labelTextColorFor,
    chartBarBaseColor,
    normalizeStreetArtifact,
    renderStreetCoverage,
    STREET_UNCOVERED_COLOR,
    STREET_COVERED_COLOR,
    STREET_COVERED_NODATE_COLOR,
    STREET_PARTIAL_LOW_COLOR,
    STREET_PARTIAL_MID_COLOR,
    STREET_GAP_HIGHLIGHT_COLOR,
    STREET_TYPE_COLORS,
    STREET_TYPE_MINOR_COLOR,
    STREET_TYPE_FAMILY,
  };
}
