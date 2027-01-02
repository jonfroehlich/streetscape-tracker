/**
 * streetscape-utils.js
 * Shared utilities for the Streetscape City Explorer.
 *
 * Provides the data-host base URL, the shared dark basemap layer, the
 * provider registry (GSV/Mapillary), the YlOrRd color scale,
 * filename→provider detection, gzip JSON fetching, and the aggregate-record
 * adapter — used by both the overview map (index.js) and the per-city
 * detail view (city.js).
 *
 * @module streetscape-utils
 */

// Asked for by a page of another build: replace it (docs/frontend.md).
if (globalThis.document?.currentScript?.src.endsWith("?v=535") === false) {
  document.head.append(Object.assign(document.createElement("script"),
    { src: "js/refresh-page.js?v=535" }));
}

/** Base URL for all Streetscape Tracker data files. */
const STREETSCAPE_DATA_BASE_URL =
  "https://makeabilitylab.cs.washington.edu/public/streetscape-tracker/data/";

/**
 * CARTO basemap API key — public on purpose, not a secret.
 *
 * CARTO now requires a key on basemaps.cartocdn.com (observed 2026-08-28).
 * A keyless request still returns HTTP 200: the tile PNG itself comes back
 * stamped "API KEY REQUIRED", so the break renders as a styling bug rather
 * than an outage, and no amount of error handling on our side can see it.
 *
 * The token ships in static JS because it has to: the browser sends it to
 * CARTO on every tile request, so it is readable off the deployed page no
 * matter where the repo keeps it, and the site has no build step to hide it
 * behind (ADR 0001). CARTO asks for a domain when issuing the key but does
 * NOT enforce it — a tile request with a mismatched Referer and one with no
 * Referer at all both returned the same keyed bytes (checked 2026-08-28) —
 * so treat this as bearer-style. Rotate by replying to the issuing email; the
 * key lives in this one const so that stays a one-line change.
 *
 * The free ceiling is 5M tile requests per calendar month, counted across the
 * raster AND vector services, conditioned on crediting CARTO and
 * OpenStreetMap — which is why addBasemapLayer sets the attribution.
 *
 * Exposure is unavoidable; ABUSE is a separate question, and that one IS
 * mitigable. The key is readable off the deployed page and out of this public
 * repo both, and CARTO does not enforce the domain it collected — so a
 * scraped copy spends our shared 5M ceiling, and exhaustion degrades to the
 * same silent watermark as no key at all. Hence a detection path rather than
 * a promise: tests/e2e/test_basemap_key.py asserts a keyed tile differs
 * byte-wise from a keyless one, the one check that fails on a revoked,
 * mistyped, mangled or exhausted key. Ask CARTO to enforce the domain if they
 * ever offer it.
 *
 * CARTO says it is CONSIDERING stopping raster data updates and has announced
 * no end date (FAQ, read 2026-08-28) — weaker than a retirement date, and
 * the difference matters to anyone budgeting a migration against it. Vector
 * will require this same key eventually (CARTO: coming, not live yet), so
 * leaving raster is a rendering-stack decision and not a way off the key:
 * Leaflet cannot draw MVT, and maplibre-gl is ~273 KB gzipped against
 * Leaflet's ~42 KB. Measured, with the caveats:
 * docs/experiments/carto-basemap-key.md.
 *
 * @see https://docs.carto.com/faqs/carto-basemaps
 */
const CARTO_BASEMAP_KEY = "cb1_2g44_1_b50596cc0f87c5ea43d9b94b";

/**
 * Add the shared dark basemap to a Leaflet map.
 *
 * The overview map (index.js) and the per-city detail map (city.js) draw the
 * same tiles. They call this instead of each repeating the URL so the key and
 * the required attribution have exactly one place to be updated — two copies
 * of a key that must match is how one map silently keeps the watermark.
 *
 * The key is encodeURIComponent'd rather than pasted in raw. Today's value is
 * URL-safe, but a rotated one carrying `+`, `/`, `=` or `&` would be mangled
 * in the query string — and a mangled key returns HTTP 200 with the
 * watermark, indistinguishable from sending no key. The rotation the docblock
 * above calls a one-line change has to actually stay one line.
 *
 * @param {L.Map} map - Map to add the basemap to.
 * @returns {L.TileLayer} The tile layer, already added to the map.
 */
function addBasemapLayer(map) {
  return L.tileLayer(
    "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png" +
      `?key=${encodeURIComponent(CARTO_BASEMAP_KEY)}`,
    {
      attribution: "© OpenStreetMap contributors © CARTO",
      maxZoom: 19,
    }
  ).addTo(map);
}

/**
 * The pano-dot budget of the city map (issues #77/#58). Dense cities hold
 * 10^5–10^6 panos; drawing one Leaflet marker layer each makes the map
 * unreadable at low zoom and freezes on every interaction. For a city over this
 * count the pano dots are view-dependent (planMapView, pano-overview.js): a
 * view whose padded area holds at most this many draws every pano in it, and a
 * wider view draws squares coloured by median capture year (binSquares).
 * Once a view has entered that every-pano tier it stays in it, until the next
 * zoom, up to TIER_LEAVE_FACTOR (1.25) × this count, so a pan across the
 * threshold does not flicker; that band is the one way more than this many are
 * drawn without "Render all" (plus a selected date's panos, all drawn there).
 * A zoom ends it (issue #478), and a tier no view earned ("Render all" drawing
 * the whole population) leaves none behind.
 * "Render all" stays as the opt-in override. The diff overlay (diff-overlay.js)
 * still stride-samples, at a quarter of this cap, at every zoom. Reported
 * stats/counts/plot always use the FULL in-memory set — only the drawn dots are
 * capped.
 */
const RENDER_CAP = 40000;

/**
 * Imagery provider registry. Each provider's color scale is anchored to
 * its launch date (oldest possible imagery = dark red), and each supplies
 * its own pano viewer deep-link and required attribution.
 *
 * `earliestPlausibleCapture` is a SEPARATE date from `launchDate` and must
 * stay that way: the launch date anchors the color ramp, while this is the
 * floor below which a capture date cannot be true (issue #213). It mirrors
 * analysis.EARLIEST_PLAUSIBLE_CAPTURE — Mapillary's is far earlier than its
 * founding because contributors upload genuinely old photographs.
 *
 * It is built with the LOCAL-midnight constructor, not `new Date("2007-01-01")`,
 * because it is compared against `panoDateOrNull` output, which parses a
 * date-only string as local midnight (deliberately — see that function). Mixing
 * the two makes the floor exclusive east of UTC and inclusive west of it, so a
 * pano captured exactly on the floor would be kept in every published artifact
 * (analysis.plausible_capture_mask uses an inclusive `between`) but dropped
 * from the map for some visitors. `launchDate` stays an ISO literal: it only
 * anchors a color ramp, where a one-day shift is invisible.
 *
 * The `has*` entries are CAPABILITIES, not identity. Every UI branch that used
 * to ask `provider === "gsv"` asks one of them instead (issue #225), so adding
 * a third provider is a registry edit rather than a hunt through the `=== "gsv"`
 * comparisons that were scattered over three files:
 *   hasCopyrightFilter — publishes a copyright field, so its imagery splits
 *     into an official-fleet subset and contributor uploads (GSV's `© Google`).
 *   hasFlatImagery — publishes flat/perspective imagery alongside 360°
 *     panoramas, so a coverage number has to say which of the two it counts.
 *
 * `description` is the one-line "what is this provider's data" text; index.js
 * renders it as the provider toggle's tooltip, so a newly registered provider
 * arrives in that radio group with its own explanation rather than a blank.
 *
 * `viewerUrl(panoId, row)` takes the whole CSV row, not just the image key,
 * because not every provider addresses an image by its own id: KartaView's
 * viewer is keyed on (sequence_id, sequence_index) and cannot build a link from
 * the photo id at all. GSV, Mapillary and Panoramax ignore the second
 * argument. It may return null — meaning "this row is not addressable" — and
 * the popup builders render that as no link rather than a dead one.
 *
 * `fallbackViewerUrl(row)` / `fallbackViewerLabel` are the SECOND link a popup
 * may carry, for a provider whose own viewer cannot be relied on (issue #312).
 * Null on every provider whose viewer works, so a popup renders one link as
 * before; see the KartaView entry for the measurement that earned it one.
 */
const PROVIDERS = {
  gsv: {
    label: "Google Street View",
    // Column-header form (issue #250). The pivoted grid/streets tables put one
    // sub-column PER PROVIDER under a grouped header, so the leaf label is
    // repeated across every metric group and has to be short enough that four
    // of them fit a measure. Consumers fall back to `label`, so a provider
    // registered without one still renders.
    shortLabel: "GSV",
    // How a provider's raw pano COUNT is arrived at — the reason those counts
    // are not comparable across providers even though the coverage
    // percentages are. Rendered as the parenthetical on the pivot's
    // "Panoramas" leaves, which is the one place the two numbers sit side by
    // side and most invite being subtracted.
    panoCountingModel: "sample",
    description: "the nearest panorama to each grid point",
    panoNoun: "Google Panoramas",
    launchDate: new Date("2007-05-25"),
    earliestPlausibleCapture: new Date(2007, 0, 1), // local midnight; see above
    attribution: "Panorama metadata © Google",
    viewerLabel: "View in Google Street View",
    // Null without an id, because this viewer is addressed BY the id: an empty
    // one builds `...&pano=`, a truthy string that every consumer renders as a
    // link to nowhere rather than as no link.
    //
    // The guard sits on each id-addressed entry rather than on
    // viewerLinksHtml, because "needs the image id" is a property of the
    // provider's VIEWER and not of the popup: KartaView's is addressed by
    // (sequence_id, sequence_index) and must keep its link for a row that has
    // no id at all. Centralising the check would have taken that away.
    //
    // On gsv this is defence in depth and nothing more, so read no reachability
    // into it: gsv declares hasFlatImagery false and no fallback, so the
    // FLAT_ONLY popup -- the one caller that can pass an empty id -- never runs
    // with gsv selected. The mapillary entry below is where it is reachable.
    viewerUrl: (panoId) =>
      panoId
        ? `https://www.google.com/maps/@?api=1&map_action=pano&pano=${encodeURIComponent(panoId)}`
        : null,
    fallbackViewerLabel: null,
    fallbackViewerUrl: null,
    hasCopyrightFilter: true,
    hasFlatImagery: false,
  },
  mapillary: {
    label: "Mapillary",
    shortLabel: "Mapillary",
    panoCountingModel: "census",
    description: "every 360° panorama, crowdsourced",
    panoNoun: "Mapillary Panoramas",
    launchDate: new Date("2014-01-01"),
    earliestPlausibleCapture: new Date(2004, 0, 1), // local midnight; see above
    attribution:
      'Image metadata © <a href="https://www.mapillary.com">Mapillary</a>, CC BY-SA',
    viewerLabel: "View in Mapillary",
    // Null without an id, for the reason spelled out on the gsv entry above --
    // and this is the entry that reason is REAL for, so it is the one to read
    // if the rule ever looks like ceremony. A FLAT_ONLY row can carry no image
    // id, and mapillary is the only ID-ADDRESSED provider publishing flat
    // imagery: kartaview publishes it too but is addressed by sequence, so no
    // id-less kartaview row ever depended on this. The dead `?pKey=` link the
    // guard prevents is one #314 actually shipped.
    viewerUrl: (panoId) =>
      panoId ? `https://www.mapillary.com/app/?pKey=${encodeURIComponent(panoId)}` : null,
    fallbackViewerLabel: null,
    fallbackViewerUrl: null,
    hasCopyrightFilter: false,
    hasFlatImagery: true,
  },
  kartaview: {
    label: "KartaView",
    shortLabel: "KartaView",
    // A census, like Mapillary: the sweep enumerates every image in the
    // circle rather than picking a nearest one per grid point. Absent until
    // #295 because the provider was registered (#225) before the pivot (#250)
    // introduced this field, and grid.js's leaf label is a ternary on it --
    // no model means no "(census)" parenthetical, silently, which is the one
    // label stopping a reader from subtracting KartaView's 52,224 panos at
    // Krabi from GSV's sampled 18,784.
    panoCountingModel: "census",
    description: "every 360° panorama, mostly from Grab's fleet",
    panoNoun: "KartaView Panoramas",
    // KartaView launched as OpenStreetView in 2016. The ramp anchor only.
    launchDate: new Date("2016-01-01"),
    // 2004, mirroring analysis.EARLIEST_PLAUSIBLE_CAPTURE["kartaview"] and
    // deliberately looser than the 2016 launch for the same reason Mapillary's
    // is looser than 2013: the imagery is community dashcam footage and
    // contributors upload genuinely old photographs. Ties Mapillary's floor, so
    // LOOSEST_EARLIEST_PLAUSIBLE_CAPTURE is unmoved and the JS/Python
    // divergence documented above stays dormant.
    earliestPlausibleCapture: new Date(2004, 0, 1), // local midnight; see above
    attribution:
      'Image metadata © <a href="https://kartaview.org">KartaView</a>, CC BY-SA',
    // Says out loud that this link often fails, because it often does: as of
    // 2026-09-02 KartaView's own /details backend answers `osv: null` for every
    // sequence probed, INCLUDING their own documented example sequence, so the
    // page it opens renders "Ups! Sequence cannot be loaded..." (issue #312,
    // docs/experiments/kartaview-viewer-deeplink.md). The link stays because it
    // is the only URL that names the exact pano we sampled, and the format is
    // right — their own SPA writes it — but it is no longer offered first.
    viewerLabel: "Exact photo (KartaView's viewer is often broken)",
    // The ONLY entry that needs the row, and the reason viewerUrl takes one.
    // KartaView's viewer is addressed by (sequence, index within it) rather
    // than by photo id -- verified against a real photo from the API
    // (id 2627370567 lives at sequence 11616154 index 1) -- so `panoId` alone
    // cannot build this link. Both fields are in the run schema precisely
    // because the bulk sweep row already carries them.
    //
    // Returns null when either is missing, which the popup builders render as
    // no link at all. A KartaView row can legitimately lack a sequence (the
    // decoder keeps a null rather than inventing one), and a link to nowhere
    // is worse than none -- the same call the FLAT_ONLY popup already makes.
    viewerUrl: (panoId, row) => {
      const sequence = row?.sequence_id;
      const index = row?.sequence_index;
      if (!sequence || index === null || index === undefined || index === "") return null;
      return (
        `https://kartaview.org/details/${encodeURIComponent(sequence)}` +
        `/${encodeURIComponent(index)}`
      );
    },
    fallbackViewerLabel: "View location on KartaView map",
    // The link that actually works (issue #312). KartaView's map view is served
    // by their v2 stack — /2.0/sequence/tiles, /2.0/photo — which answers 200
    // for the very sequences whose /details call returns null, so a coordinate
    // deep-link survives the outage that kills the photo link above. It names a
    // place rather than a photo, hence the honest label.
    //
    // Keyed on the PANO's own position, not the grid point's: the imagery is
    // what the reader is being sent to. Every linkable row carries those two
    // columns (OK, NO_DATE and FLAT_ONLY all populate them; only ZERO_RESULTS
    // is blank, and it never gets a popup link), so this renders even for the
    // rows with a null sequence_id, which have no photo link at all.
    //
    // z19 rather than the 13z-15z of KartaView's own marketing links: their
    // coverage tiles were measured serving real content to z20, so this frames
    // the pano's own track instead of a neighbourhood-sized blur.
    fallbackViewerUrl: (row) => {
      const lat = row?.pano_lat;
      const lng = row?.pano_lon;
      if (lat === null || lat === undefined || lat === "") return null;
      if (lng === null || lng === undefined || lng === "") return null;
      return (
        `https://kartaview.org/map/@${encodeURIComponent(lat)},` +
        `${encodeURIComponent(lng)},19z`
      );
    },
    hasCopyrightFilter: false,
    // Overwhelmingly flat dashcam imagery outside the Grab fleet markets, so a
    // coverage number has to say which of the two it counts.
    hasFlatImagery: true,
  },
  panoramax: {
    label: "Panoramax",
    shortLabel: "Panoramax",
    // The third census provider: the z15 `pictures` layer enumerates every
    // picture in the tile, so the count is unbounded by the grid the way
    // Mapillary's and KartaView's are, and must not be subtracted from GSV's
    // sampled one.
    panoCountingModel: "census",
    description: "every picture, 360° and flat, crowdsourced",
    panoNoun: "Panoramax Panoramas",
    // Panoramax (IGN + OSM France) dates from 2022. The ramp anchor only:
    // imported older imagery (Paris reaches back to 2015) clamps to the dark
    // end, which getColor already does.
    launchDate: new Date("2022-01-01"),
    // 2004, mirroring analysis.EARLIEST_PLAUSIBLE_CAPTURE["panoramax"], and
    // loose for the same reason the other two census floors are: the
    // federation carries community uploads of genuinely old photographs. What
    // it actually drops is the measured 1970-01 epoch sentinel
    // (docs/experiments/panoramax-feasibility.md). Ties Mapillary and
    // KartaView, so LOOSEST_EARLIEST_PLAUSIBLE_CAPTURE and the JS/Python
    // divergence documented below stay unmoved.
    earliestPlausibleCapture: new Date(2004, 0, 1), // local midnight; see above
    // No licence named: Panoramax licences are per picture, not per
    // federation, so a single CC string here would be a claim about 119M
    // images we have not checked. The published screen artifact says the same.
    attribution:
      'Image metadata © <a href="https://panoramax.fr">Panoramax</a> contributors',
    viewerLabel: "View in Panoramax",
    // The federation's own viewer, addressed by picture id, and measured
    // rather than assumed (2026-09-10, issue #334) because the rationale this
    // replaces was wrong in exactly the way #312 warns about:
    //
    //   - `https://api.panoramax.xyz/` 307s to `/en/index`, whose body embeds
    //     `<pnx-viewer endpoint="/api" metacatalog="false">` — the official
    //     @panoramax/web-viewer bound to the meta-catalog we collect from.
    //     The earlier note that "the meta-catalog hosts no viewer, its root is
    //     a marketing page" was simply untrue.
    //   - Permalink parameters are QUERY-STRING, not hash
    //     (docs.panoramax.fr/web-viewer/03_URL_settings/): `pic=<uuid>` plus
    //     `focus=pic`. They survive the 307.
    //   - `GET /api/pictures/<uuid>` answers 200 for an Ames row, so the
    //     meta-catalog resolves a picture without being told which of the 23
    //     federated instances owns it — the objection that killed this link
    //     the first time round.
    //
    // Browser-verified on a real Ames picture before shipping (the #312 lesson
    // applied BEFORE, not after): the viewer loads the 360° image. Hence no
    // fallback below — a fallback is for a provider whose own viewer cannot be
    // trusted, and this one can.
    //
    // Null without an id, for the reason spelled out on the gsv entry:
    // Panoramax publishes flat imagery, so a FLAT_ONLY popup carrying no id is
    // the same reachable shape as Mapillary's, and `...&pic=` is a truthy
    // string that renders as a link to nowhere.
    viewerUrl: (panoId) =>
      panoId
        ? `https://api.panoramax.xyz/?focus=pic&pic=${encodeURIComponent(panoId)}`
        : null,
    fallbackViewerLabel: null,
    fallbackViewerUrl: null,
    // copyright_info is "© Panoramax contributor <uuid>" on every row: a
    // contributor id, not an official-fleet marker, so there is no subset to
    // filter to.
    hasCopyrightFilter: false,
    // Load-bearing, not cosmetic. Panoramax publishes both `equirectangular`
    // and flat, and the split is lopsided and city-dependent — Paris 355,278
    // of 1,118,155 pictures are 360°, Des Moines 548,451 of 551,060 — so a
    // registry entry omitting this would render the any-imagery number as if
    // it equalled the 360° one, which is true only for GSV.
    hasFlatImagery: true,
  },
};

/**
 * Fallback floor for a provider that is not in the registry.
 *
 * Deliberately the LOOSEST floor any provider declares, computed rather than
 * spelled as one provider's name: `?? PROVIDERS.mapillary.earliestPlausibleCapture`
 * reads as "Mapillary is special" when what is meant is "when in doubt, drop
 * as little as possible". A too-tight fallback silently deletes real imagery
 * from the map; a too-loose one shows a handful of bad dates, which is the
 * cheaper error.
 *
 * This DIVERGES from the Python side on purpose, and the divergence is worth
 * knowing about rather than papering over: analysis._DEFAULT_EARLIEST_PLAUSIBLE_CAPTURE
 * pins the same fallback to a NAMED provider (`EARLIEST_PLAUSIBLE_CAPTURE["mapillary"]`),
 * which is a min only by coincidence. Both read 2004-01-01 today, so nothing
 * observable differs. They part company the day a provider is registered with
 * a floor earlier than Mapillary's — this one would loosen automatically and
 * Python's would not, and the map would then draw a pano the published stats
 * dropped. Whoever registers that provider owns the choice: give Python the
 * same min, or tighten this to match whatever Python names.
 */
const LOOSEST_EARLIEST_PLAUSIBLE_CAPTURE = new Date(
  Math.min(...Object.values(PROVIDERS).map((p) => p.earliestPlausibleCapture.getTime()))
);

const MS_PER_YEAR = 1000 * 60 * 60 * 24 * 365.25;

/**
 * Maximum age (in years) mapped to the dark-red end of the color scale,
 * per provider. Computed once at load time so scales stay stable within
 * a session.
 */
const MAX_COLOR_AGE_BY_PROVIDER = Object.fromEntries(
  Object.entries(PROVIDERS).map(([key, p]) =>
    [key, (Date.now() - p.launchDate.getTime()) / MS_PER_YEAR])
);

/**
 * Return a CSS `rgb()` color for a given panorama age using a
 * three-stop YlOrRd interpolation (light yellow → orange → dark red),
 * scaled to the provider's imagery-age range.
 *
 * Stop 0 (age = 0):              rgb(255, 255, 178)  — light yellow
 * Stop 1 (age = max / 2):        rgb(253, 141,  60)  — orange
 * Stop 2 (age = provider max):   rgb(189,   0,  38)  — dark red
 *
 * @param {number} age - Panorama age in years (≥ 0).
 * @param {string} [provider="gsv"] - Provider key (see PROVIDERS).
 * @returns {string} CSS color string, e.g. `"rgb(253, 141, 60)"`.
 *
 * @example
 *   getColor(0);                 // "rgb(255, 255, 178)" — newest
 *   getColor(11, "mapillary");   // dark red — oldest possible Mapillary
 */
function getColor(age, provider = "gsv") {
  const maxAge = MAX_COLOR_AGE_BY_PROVIDER[provider] ?? MAX_COLOR_AGE_BY_PROVIDER.gsv;
  const ratio = Math.min(age / maxAge, 1);

  let r, g, b;
  if (ratio < 0.5) {
    const t = ratio * 2;
    r = 255 - t * (255 - 253);
    g = 255 - t * (255 - 141);
    b = 178 - t * (178 - 60);
  } else {
    const t = (ratio - 0.5) * 2;
    r = 253 - t * (253 - 189);
    g = 141 - t * 141;
    b = 60  - t * (60  - 38);
  }
  return `rgb(${Math.round(r)}, ${Math.round(g)}, ${Math.round(b)})`;
}

/**
 * Return a CSS `rgb()` color for a grid-coverage percentage using a
 * three-stop single-hue teal interpolation, dark → bright:
 *
 * Stop 0 (0% coverage):    rgb(21,  86,  97)   — dark teal (recessive)
 * Stop 1 (50% coverage):   rgb(69, 170, 176)   — mid teal
 * Stop 2 (100% coverage):  rgb(127, 244, 227)  — bright aqua
 *
 * On the dark basemap, well-covered cities glow the way imagery lines glow
 * in the detail view, while sparse cities recede (but stay ≥2:1 against the
 * basemap). Deliberately a different hue family from the YlOrRd age scale
 * (getColor) so the two "color by" modes are never confusable. Ramp
 * validated for monotone lightness and dark-surface contrast.
 *
 * @param {number} pct - Coverage percentage; clamped to [0, 100].
 * @returns {string} CSS color string, e.g. `"rgb(69, 170, 176)"`.
 *
 * @example
 *   coverageColor(0);    // "rgb(21, 86, 97)"  — no coverage
 *   coverageColor(100);  // "rgb(127, 244, 227)" — full grid coverage
 */
function coverageColor(pct) {
  const ratio = Math.min(Math.max(pct / 100, 0), 1);

  let r, g, b;
  if (ratio < 0.5) {
    const t = ratio * 2;
    r = 21 + t * (69 - 21);
    g = 86 + t * (170 - 86);
    b = 97 + t * (176 - 97);
  } else {
    const t = (ratio - 0.5) * 2;
    r = 69 + t * (127 - 69);
    g = 170 + t * (244 - 170);
    b = 176 + t * (227 - 176);
  }
  return `rgb(${Math.round(r)}, ${Math.round(g)}, ${Math.round(b)})`;
}

/**
 * "Color by" metric registry for the overview map. Each metric supplies
 * everything the UI needs to render one scalar per city consistently
 * across the map's marks, the legend's bars and the scatter plot — so adding
 * a metric (e.g. street coverage, #102) is one new entry here.
 *
 * Contract per metric:
 *   dataset        → "grid" or "walk": where its numbers come from, which decides
 *                    the plots that may be drawn beside it (PLOTS)
 *   valueOf(city)  → the adapted city record's value, or null when absent
 *                    (null renders as the no-data gray and joins the
 *                    "No data" legend entry)
 *   color(value, provider) → fill color for a value
 *   bucketOf(value) → integer legend-bucket id for a (non-null) value
 *   bucketLabel/bucketColor(bucket[, provider]) → legend text and colour
 *   legendBuckets(values) → bucket ids, low first (given the non-null values
 *                    present, for data-driven ranges)
 *   best           → "low" or "high": which values are good. The legend and the
 *                    panel's color ramp put that end at the right
 *   rangeLabel(minBucket, maxBucket) → filter-readout text for an inclusive
 *                    bucket range, e.g. "2–5 years" / "30–80%"
 *   sliderLabel    → metric noun for the range-slider thumbs' aria-labels,
 *                    e.g. "Minimum median age (years)"
 *   formatValue(value) → tooltip text, e.g. "4.2 years" / "51.2%"
 *   description    → one short sentence, always shown under the buttons: what the
 *                    value is. One line at the panel's width
 *   axisTicks      → [column, text] pairs under the legend's bars, where the
 *                    bucket ids themselves would not read well
 *   noDataLabel    → what having no value means, where it is not "No data"
 *   rampEnds(buckets) → [low, high] text at the ends of the collapsed panel's
 *                    color ramp, where the lowest and highest bucket ids are
 *
 * legendTitle and titleNoun are read only by the index.js from before the one
 * panel (#526), which a browser may keep beside this file. Without them it
 * writes "undefined". They can go a month after that deploy, when no cache
 * holds it.
 */
const METRICS = {
  age: {
    label: "Median age",
    dataset: "grid",
    legendTitle: "Median Age (years)",
    titleNoun: "Median Age",
    valueOf: (city) => city.pano_age_stats?.median_pano_age_years ?? null,
    color: (value, provider) => getColor(value, provider),
    bucketOf: (value) => Math.floor(value),
    bucketLabel: (bucket) => `${bucket} year${bucket !== 1 ? "s" : ""}`,
    bucketColor: (bucket, provider) => getColor(bucket, provider),
    best: "low",
    // 0..ceil(max median)
    legendBuckets: (values) => {
      const maxYears = Math.ceil(Math.max(0, ...values));
      return Array.from({ length: maxYears + 1 }, (_, i) => i);
    },
    rangeLabel: (min, max) => min === max
      ? `${min} year${min !== 1 ? "s" : ""}`
      : `${min}–${max} years`,
    sliderLabel: "median age (years)",
    description: "Age of the city's typical 360° image.",
    rampEnds: (buckets) => [String(Math.min(...buckets)), `${Math.max(...buckets)} yr`],
    formatValue: (v) => `${v.toFixed(1)} years`,
  },
  coverage: {
    label: "Coverage",
    dataset: "grid",
    legendTitle: "Grid Coverage (%)",
    titleNoun: "Coverage %",
    valueOf: (city) => city.coverage_rate_percent ?? null,
    // Coverage is cross-provider comparable (same frozen grid), so its
    // color scale is provider-independent — unlike the age scale, which
    // anchors to each provider's launch date.
    color: (value) => coverageColor(value),
    // Deciles: 0–10% … 90–100%; 100% folds into the top bucket (9)
    bucketOf: (value) => Math.min(Math.floor(value / 10), 9),
    bucketLabel: (bucket) => `${bucket * 10}–${bucket * 10 + 10}%`,
    bucketColor: (bucket) => coverageColor(bucket * 10 + 5),
    best: "high",
    legendBuckets: () => Array.from({ length: 10 }, (_, i) => i),
    // Decile bucket b spans [10b, 10b+10), so the upper edge is (max+1)*10
    rangeLabel: (min, max) => `${min * 10}–${(max + 1) * 10}%`,
    sliderLabel: "coverage (%)",
    description: "Share of the searched area with 360° imagery.",
    // At the edges between deciles, which is where round numbers fall. The
    // stylesheet pins the first and last to the strip's ends.
    axisTicks: [[-0.5, "0%"], [4.5, "50%"], [9.5, "100%"]],
    rampEnds: () => ["0%", "100%"],
    formatValue: (v) => `${v.toFixed(1)}%`,
  },
};

// Any-imagery coverage (issue #116): a provider's full footprint including
// flat-only points, vs the 360°-only `coverage` metric. Identical color/bucket
// machinery — only the read differs — so it's derived from `coverage` rather
// than duplicated. For a provider that publishes no flat imagery (hasFlatImagery
// false — GSV today) and for pre-v7 data the value falls back to the 360° rate,
// so the two views coincide there.
METRICS.coverage_any = {
  ...METRICS.coverage,
  label: "Any imagery",
  legendTitle: "Any-Imagery Coverage (%)",
  titleNoun: "Any-Imagery Coverage %",
  valueOf: (city) =>
    city.any_imagery_coverage_rate_percent ?? city.coverage_rate_percent ?? null,
  sliderLabel: "any-imagery coverage (%)",
  // True of Google too: it has no flat photos, so there the two are equal.
  description: "Like Coverage, but flat photos count too.",
};

// Road-walk street coverage (issue #99/#155). A DIFFERENT denominator from the
// two coverage metrics above: those are area-sampled (share of frozen grid
// points with imagery), this is the fraction of the city's OSM street network
// length actually driven. The value is not in cities.json.gz at all — it comes
// from the streetwalks.json.gz sidecar manifest and is attached to the city
// record by mergeStreetwalkStats(), so it is null for every city that has not
// been walked yet — the street channels are scheduled like the grid ones, so
// cities fill in over a collection cycle rather than all at once.
// Same decile/color machinery as `coverage` — only the read differs.
METRICS.streets = {
  ...METRICS.coverage,
  label: "Street coverage",
  dataset: "walk",
  legendTitle: "Street Coverage (% of street-km)",
  titleNoun: "Street Coverage %",
  valueOf: (city) => city.street_coverage_pct_by_length ?? null,
  sliderLabel: "street coverage (%)",
  description: "Share of street length with 360° imagery.",
  // Cities are walked over a collection cycle, so many have no value yet.
  noDataLabel: "Not measured yet",
};

// Data freshness (how recently each city was collected). The distribution is
// strongly bimodal — a large 2025-01/02 initial-collection cohort plus a small
// continuously-refreshed tail — so fixed categorical recency buckets read far
// better than linear time buckets (which would put ~everything in one bar).
const MS_PER_MONTH = MS_PER_YEAR / 12;

/** Freshness buckets, freshest first; index = bucket id (non-negative, so
 *  parseFilterParam and the legend slider work unchanged). */
const FRESHNESS_BUCKETS = [
  { label: "Last 3 months", maxMonths: 3 },
  { label: "3–6 months", maxMonths: 6 },
  { label: "6–12 months", maxMonths: 12 },
  { label: "1–1.5 years", maxMonths: 18 },
  { label: "Over 1.5 years", maxMonths: Infinity },
];

/**
 * Color for a freshness bucket: a violet sequential ramp, bright (just
 * collected — glows on the dark basemap) → dark (stale — recedes), monotone
 * in lightness, and 3:1 against the basemap even at the stale end, where the
 * ramp this replaced had 1.6:1. Deliberately a third hue family, so age (YlOrRd), coverage
 * (teal), and freshness are never confusable.
 *
 * @param {number} bucket - FRESHNESS_BUCKETS index (clamped).
 * @returns {string} CSS hex color.
 */
function recencyColor(bucket) {
  const colors = ["#ecdcff", "#c9a8f3", "#a67fe3", "#8a5fcf", "#7149b5"];
  return colors[Math.min(Math.max(bucket, 0), colors.length - 1)];
}

METRICS.freshness = {
  label: "Freshness",
  dataset: "grid",
  legendTitle: "Data Freshness (last collected)",
  titleNoun: "Data Age",
  // Months since the latest run. panoDateOrNull parses the date-only run
  // date at LOCAL midnight (the UTC-shift guard all date reads share).
  valueOf: (city) => {
    const d = panoDateOrNull(city.latest_run_date);
    return d ? (Date.now() - d.getTime()) / MS_PER_MONTH : null;
  },
  color: (value) => recencyColor(METRICS.freshness.bucketOf(value)),
  bucketOf: (months) => FRESHNESS_BUCKETS.findIndex((b) => months <= b.maxMonths),
  bucketLabel: (bucket) => FRESHNESS_BUCKETS[bucket].label,
  bucketColor: (bucket) => recencyColor(bucket),
  best: "low",
  // Fixed bucket set, unlike age's data-driven range
  legendBuckets: () => FRESHNESS_BUCKETS.map((_, i) => i),
  rangeLabel: (min, max) => min === max
    ? FRESHNESS_BUCKETS[min].label
    : `${FRESHNESS_BUCKETS[min].label} – ${FRESHNESS_BUCKETS[max].label.toLowerCase()}`,
  sliderLabel: "data age",
  description: "How recently we last checked the city.",
  axisTicks: [[0, "<3 mo"], [1, "3–6"], [2, "6–12"], [3, "12–18"], [4, ">18 mo"]],
  rampEnds: () => ["<3 mo", ">18 mo"],
  formatValue: (v) => (v < 1 ? "collected this month" : `collected ${v.toFixed(1)} months ago`),
};

/**
 * True iff `key` is a real "color by" metric key ("age"/"coverage").
 * Object.hasOwn for the same reason as isKnownProvider: a URL-supplied
 * ?metric=constructor must never pass.
 *
 * @param {*} key - Candidate metric key (e.g. from a URL parameter).
 * @returns {boolean}
 */
function isKnownMetric(key) {
  return typeof key === "string" && Object.hasOwn(METRICS, key);
}

/**
 * Parse a URL-supplied `?filter=MIN-MAX` value (inclusive bucket ids for
 * the active metric) into a validated range. Like isKnownMetric, this
 * treats the input as hostile: anything malformed, inverted, or outside
 * [minBucket, maxBucket] is rejected rather than clamped, so a stale or
 * hand-edited URL can't produce a half-applied filter.
 *
 * @param {*} str - Raw parameter value, e.g. "2-5".
 * @param {number} minBucket - Lowest valid bucket id for the metric.
 * @param {number} maxBucket - Highest valid bucket id for the metric.
 * @returns {?{min: number, max: number}} The range, or null if invalid.
 */
function parseFilterParam(str, minBucket, maxBucket) {
  if (typeof str !== "string") return null;
  const match = /^(\d+)-(\d+)$/.exec(str);
  if (!match) return null;
  const min = parseInt(match[1], 10);
  const max = parseInt(match[2], 10);
  if (min > max || min < minBucket || max > maxBucket) return null;
  return { min, max };
}

/**
 * True iff `key` is a real provider key ("gsv"/"mapillary").
 *
 * Uses Object.hasOwn rather than a truthy `PROVIDERS[key]` lookup so
 * attacker-controlled strings that name Object.prototype members
 * (?provider=constructor) can never pass as a provider.
 *
 * @param {*} key - Candidate provider key (e.g. from a URL parameter).
 * @returns {boolean}
 */
function isKnownProvider(key) {
  return typeof key === "string" && Object.hasOwn(PROVIDERS, key);
}

/**
 * The run-filename contract as one regex, and the single place both the
 * provider lookup and the `?file=` validator read it from, so the two can
 * never disagree about what a run filename is.
 *
 * Accepts every generation on disk: legacy undated, the buggy float step an
 * old bug wrote (`_step_20.0`), dated, and provider-tagged. The leading
 * `[^/\\?#\n]+` is the hostile-input stance — no path separators, no
 * traversal, no query characters — so a crafted `?file=` cannot reach outside
 * the published data directory.
 *
 * `\n` is excluded for a different reason: alignment, not safety. A negated
 * character class matches a newline, while Python's `(?P<slug>.+?)` does not
 * without DOTALL, so without it a slug carrying an embedded newline resolved
 * a provider HERE and raised ValueError in naming.parse_filename — a real
 * counterexample to the cross-language invariant below, measured with node
 * rather than reasoned about. Nothing traversal-related turns on it: `/`,
 * `\\`, `?` and `#` are already gone, so such a name merely 404s.
 *
 * It is a deliberately STRICTER subset of naming.FILENAME_RE, not a mirror of
 * it, because the two answer different questions: Python parses any name the
 * project has ever written, from any path and any extension, while this
 * validates a URL a stranger just handed the browser. Four narrowings, all
 * intended — a name Python parses that this rejects is not a bug:
 *
 *   - **`.csv.gz` only.** Python strips `.json.gz`, `.csv`, `.json`, `.html`
 *     or no extension at all; `?file=` names a run CSV or nothing.
 *   - **No path component.** Python takes the basename of `a/b/x_width_…`;
 *     here a separator is the traversal attempt itself.
 *   - **No `#`** (or `?`), which Python allows in a slug.
 *   - **Integer `_width_`/`_height_`.** Python accepts `_width_5000.0_`; no
 *     such name exists anywhere in `data/` or the catalog (swept: 0 of 2,390
 *     on disk, 0 of 1,161 in the published aggregate), and the pre-#338
 *     validator did not accept them either, so this is the status quo.
 *
 * One divergence survives and is left alone deliberately: an impossible date
 * like `_2026-13-45` is shape-valid here and raises in Python, which builds a
 * real `date`. Read it as what it is — a direct counterexample to the
 * invariant below, since this resolves `gsv` where parse_filename refuses —
 * and not as a case running the other way. It reaches nothing, because such a
 * name resolves to a file that cannot exist; the cross-language test pins it
 * explicitly so the exception stays visible.
 *
 * What MUST hold is the overlap: any name this resolves to a provider,
 * naming.parse_filename resolves to the SAME provider. That is pinned across
 * the language boundary by test_the_js_run_filename_regex_agrees_with_python
 * (tests/test_naming.py), which reads this very regex out of the source —
 * because a contract living in two languages is exactly what #338 was about.
 *
 * Capture group 1 is the OPTIONAL provider token. An ABSENT group and a token
 * this build does not know are two different things, and keeping them
 * distinguishable is the whole point (issue #338): the first is the legacy
 * "no token means gsv" contract, the second is a file we cannot render.
 */
const RUN_FILENAME_RE =
  /^[^/\\?#\n]+_width_\d+_height_\d+_step_\d+(?:\.\d+)?(?:_([a-z]+))?(?:_\d{4}-\d{2}-\d{2})?\.csv\.gz$/;

/**
 * Derive the imagery provider from a run data filename (the JS mirror of
 * naming.parse_filename: an optional alphabetic token between the step size
 * and the run date; no token means GSV).
 *
 * Three outcomes, and the middle one is why this function exists in this
 * shape (issue #338):
 *
 *   - **no token at all → "gsv"**. This has to stay: pre-2026 undated files
 *     carry no token and their published URLs must not change.
 *   - **a token in PROVIDERS → that provider.**
 *   - **anything else → null**, where "anything else" is a token this build
 *     has never heard of, or a name that is not a run filename at all.
 *
 * Until #338 the third case returned "gsv" too, which made an unregistered
 * provider's run indistinguishable from a Google one all the way down: #334's
 * Panoramax runs rendered under Google's attribution, the GSV colour ramp and
 * GSV's 2007 capture-date floor, behind a "Google only" toggle whose default
 * mode hid every marker, with popups linking `google.com/maps/...pano=<uuid>`
 * to nothing. Nothing about that page looked broken. Callers must now handle
 * null by refusing to render, the way naming.parse_filename raises ValueError
 * on an unknown token rather than substituting the default.
 *
 * @param {*} filename - e.g. "bend--or_width_5000_height_5000_step_20_mapillary_2026-07-05.csv.gz"
 * @returns {?string} Provider key, or null when the name names no provider
 *   this build can render.
 */
function getProviderFromFilename(filename) {
  const m = typeof filename === "string" ? RUN_FILENAME_RE.exec(filename) : null;
  if (!m) return null;
  // `undefined` (group did not participate) is the tokenless legacy form;
  // a string that isKnownProvider rejects is a token we cannot render.
  if (m[1] === undefined) return "gsv";
  return isKnownProvider(m[1]) ? m[1] : null;
}

/**
 * Render a marker popup's provider links: the fallback first, the provider's
 * own viewer second, each omitted when its builder returns null.
 *
 * Lives here rather than in city.js because the order is a property of the
 * REGISTRY — which provider's viewer can be trusted — and because city.js
 * builds a Leaflet map at load and so cannot be unit-tested.
 *
 * The order is the whole point of the fallback (issue #312): KartaView's own
 * `/details` backend answers `osv: null` for every sequence measured, their
 * documented example included, so the link naming the exact pano lands on an
 * error page while the map-view link beside it works. A provider whose viewer
 * works declares `fallbackViewerUrl: null` and renders one link, as before.
 *
 * Both URLs are built by the registry, which percent-encodes every value it
 * takes from a row, so no unescaped CSV content reaches the href.
 *
 * @param {Object} provider - a PROVIDERS registry entry.
 * @param {string} panoId - image key, possibly empty.
 * @param {Object} [row] - the CSV row, for providers not addressed by image id.
 * @returns {string} HTML string; empty when neither link is addressable.
 */
function viewerLinksHtml(provider, panoId, row) {
  const fallbackUrl = provider.fallbackViewerUrl ? provider.fallbackViewerUrl(row) : null;
  const links = [
    [fallbackUrl, provider.fallbackViewerLabel],
    [provider.viewerUrl(panoId, row), provider.viewerLabel],
  ];
  return links
    .filter(([url]) => url)
    .map(([url, label]) => `<a href="${url}" target="_blank" rel="noopener">${label}</a>`)
    .join("<br>");
}

/**
 * An (i) button and the definitions it shows (docs/design-guide.md). The page's
 * map-panel.js opens and closes them.
 *
 * @param {string} id - For the text, unique in the page.
 * @param {string} label - The button's name, such as "About these streets".
 * @param {Array<string|false|null|undefined|0>} definitions - HTML, one paragraph
 *   each; what is not truthy is left out.
 * @returns {{button: string, text: string}} HTML: the button goes beside the word
 *   it explains, the text below that row. Both are empty with nothing to define.
 */
function infoParts(id, label, definitions) {
  if (!definitions.some(Boolean)) return { button: "", text: "" };
  return {
    button: `<button type="button" class="info-button" aria-label="${escapeHtml(label)}"
      aria-expanded="false" aria-controls="${id}"><svg viewBox="0 0 16 16" aria-hidden="true"><circle
      cx="8" cy="8" r="6.5" /><path d="M8 7.5v3.5M8 5v.01" /></svg></button>`,
    text: `<div id="${id}" class="control-hint" hidden>${
      definitions.filter(Boolean).map((html) => `<p>${html}</p>`).join("")}</div>`,
  };
}

/**
 * HTML-escape a string for safe interpolation into an HTML template.
 *
 * Every data-derived string that enters innerHTML / bindPopup /
 * bindTooltip markup MUST pass through this: copyright/photographer
 * fields are arbitrary third-party content (Mapillary contributor names,
 * archival GSV photographer credits), and city/state/country names come
 * from publicly editable OSM/Nominatim data.
 *
 * @param {*} value - Any value; non-strings are stringified ("" for null/undefined).
 * @returns {string} The escaped string.
 */
function escapeHtml(value) {
  if (value == null) return "";
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

/**
 * Longest run of an untrusted value quoteForMessage will echo back. A real run
 * filename is ~60-90 characters, so this shows one whole and truncates nothing
 * a reader needs.
 */
const ECHOED_VALUE_MAX_CHARS = 96;

/**
 * Quote an untrusted value for an on-page message, capped in length.
 *
 * An error message that names the thing it refused is worth much more than one
 * that does not — but `?file=` is attacker-chosen: anyone can send a link
 * carrying any value at all, and the page renders the result on the lab's own
 * domain. Before the #338 refusal messages, a rejected `?file=` produced a
 * fixed string and echoed nothing; now it is quoted back, so an unbounded echo
 * would let a crafted link render hundreds of KB of arbitrary prose under
 * `makeabilitylab.cs.washington.edu`. "SECURITY ALERT: call +1-555-0100" reads
 * very differently there than in a URL bar.
 *
 * This is NOT an escaping function and does not stand in for one: the defence
 * against markup is that showLoadError writes `textContent`, so the value is
 * text and never parsed as HTML. This bounds LENGTH and marks where the echoed
 * value starts and stops, which quoting does and truncation alone does not.
 *
 * Sliced by code point rather than by `.length`, so a cap landing inside a
 * surrogate pair cannot emit a lone surrogate.
 *
 * @param {*} value - Any value; non-strings are stringified ("" for null/undefined).
 * @param {number} [maxChars=ECHOED_VALUE_MAX_CHARS] - Cap, in code points.
 * @returns {string} The value in double quotes, with an ellipsis if truncated.
 */
function quoteForMessage(value, maxChars = ECHOED_VALUE_MAX_CHARS) {
  const chars = Array.from(value == null ? "" : String(value));
  return chars.length <= maxChars
    ? `"${chars.join("")}"`
    : `"${chars.slice(0, maxChars).join("")}…"`;
}

/**
 * Validate a run-data filename from an untrusted source (the ?file= URL
 * parameter) against the filename contract (the JS mirror of naming.py).
 *
 * Accepts every run-filename generation — legacy undated, buggy float
 * step, dated, provider-tagged — and rejects anything else, in particular
 * path separators / traversal, so a crafted ?file= can never fetch
 * resources outside the published data directory or non-run artifacts.
 *
 * Defined AS the provider lookup rather than beside it (issue #338), because
 * naming.parse_filename treats an unknown provider token as exactly as
 * invalid as a malformed name — both raise ValueError — and a validator that
 * accepted a name the renderer cannot resolve would just move the silent
 * fallback one layer up. Two regexes that had to agree is how they drifted.
 *
 * @param {?string} filename - Candidate filename (no directories).
 * @returns {boolean} True iff it looks like a published run csv.gz AND names
 *   a provider in the registry.
 */
function isValidRunFilename(filename) {
  return getProviderFromFilename(filename) !== null;
}

/**
 * Build a run-diff detail filename — the JS mirror of
 * diff.generate_diff_filename (diff.py): GSV keeps the tokenless form, other
 * providers carry their token between "diff" and the date pair.
 *
 * @param {string} cityId - Canonical city_id (may contain dots, e.g. "st.-louis--mo").
 * @param {string} provider - Provider key ("gsv" emits no token).
 * @param {string} fromDate - "YYYY-MM-DD" of the earlier run.
 * @param {string} toDate - "YYYY-MM-DD" of the later run.
 * @returns {string} e.g. "bend--or_diff_2026-04-01_to_2026-07-01.csv.gz"
 */
function diffFilenameFor(cityId, provider, fromDate, toDate) {
  const token = provider === "gsv" ? "" : `${provider}_`;
  return `${cityId}_diff_${token}${fromDate}_to_${toDate}.csv.gz`;
}

/**
 * Strict validator for a diff detail filename, applied before ANY fetch —
 * whether the name came from a run's JSON (`change_from_previous_run
 * .diff_file`) or was constructed by diffFilenameFor. Mirrors
 * isValidRunFilename's hostile-input stance (no path separators/traversal/
 * query chars), and the two contracts stay disjoint: isValidRunFilename
 * continues to REJECT diff names for `?file=`, and this rejects run names —
 * a poisoned aggregate/stats payload cannot turn the page into a fetch proxy
 * beyond the published data directory.
 *
 * @param {?string} filename - Candidate filename (no directories).
 * @returns {boolean} True iff it looks like a published diff detail csv.gz.
 */
function isValidDiffFilename(filename) {
  if (typeof filename !== "string") return false;
  return /^[^/\\?#]+_diff_(?:[a-z]+_)?\d{4}-\d{2}-\d{2}_to_\d{4}-\d{2}-\d{2}\.csv\.gz$/
    .test(filename);
}

/**
 * Fetch a small `.csv.gz` file, decompress it with pako, and return the text.
 * Diff detail files hold only the churn between two runs, so the streaming
 * pipeline city.js uses for full run CSVs is unnecessary here.
 *
 * @param {string} url - Full URL to the `.csv.gz` resource.
 * @returns {Promise<string>} The decompressed text.
 * @throws {Error} On HTTP error or decompression failure.
 */
async function fetchGzippedText(url) {
  const response = await fetch(url);
  if (!response.ok) {
    throw new Error(`HTTP ${response.status} fetching ${url}`);
  }
  const compressed = await response.arrayBuffer();
  return pako.inflate(new Uint8Array(compressed), { to: "string" });
}

/**
 * Fetch a `.json.gz` file, decompress it with pako, and return the
 * parsed object.
 *
 * Note: pako is used here (rather than the native DecompressionStream)
 * because this function loads small metadata JSON files where the full
 * response is collected before parsing — the streaming pipeline in
 * city.js uses DecompressionStream for the large CSV files.
 *
 * @param {string} url - Full URL to the `.json.gz` resource.
 * @returns {Promise<Object>} The parsed JSON payload.
 * @throws {Error} On HTTP error or decompression/parse failure.
 *
 * @example
 *   const cities = await fetchGzippedJson(STREETSCAPE_DATA_BASE_URL + "cities.json.gz");
 */
async function fetchGzippedJson(url) {
  const response = await fetch(url);
  if (!response.ok) {
    throw new Error(`HTTP ${response.status} fetching ${url}`);
  }
  const compressed = await response.arrayBuffer();
  const text = pako.inflate(new Uint8Array(compressed), { to: "string" });
  return JSON.parse(text);
}

// ---------------------------------------------------------------------------
// Streetwalk manifest (issue #155).
//
// `streetwalks.json.gz` is a sidecar index of the latest road-walk coverage
// artifact per (city, provider). It is deliberately NOT part of the
// cities.json.gz v3 aggregate (folding it in is #102), because a road-walk
// artifact is not a sibling of a grid run: its `sp{N}` spacing is a free
// parameter and its run date differs, so no consumer can derive its filename.
// All three pages read it: city.js to pick the artifact to render,
// index.js to color/annotate the overview, streets.js to list the walks.
// ---------------------------------------------------------------------------

/**
 * URL of the sidecar streetwalk manifest.
 * @returns {string}
 */
function streetwalkManifestUrl() {
  return STREETSCAPE_DATA_BASE_URL + "streetwalks.json.gz";
}

/**
 * Fetch the streetwalk manifest, or null when it's absent/unreadable (the
 * feature is optional — most deployments won't have one yet).
 * @returns {Promise<?Object>}
 */
async function fetchStreetwalkManifest() {
  try {
    return await fetchGzippedJson(streetwalkManifestUrl());
  } catch (e) {
    console.info("No streetwalk manifest (skipping road-walk overlay):", e.message);
    return null;
  }
}

/**
 * The OSM network a road walk covers when none is stated. 'drive' is the
 * original and still-scheduled series (motorized public roads only); a broad
 * 'all_public' walk additionally covers alleys, footways, park paths, cycleways
 * and steps, and is a SEPARATE series with a much larger street-km denominator.
 */
const DEFAULT_STREET_NETWORK_TYPE = "drive";

/**
 * Human labels for the osmnx network types a walk can be collected on. Keyed by
 * the exact `network_type` the manifest carries, so the keys double as the set
 * of values `?network=` accepts. Labels say what the walk COVERS rather than
 * echoing the osmnx filter name, since that distinction is the whole reason two
 * rows for one city are not duplicates.
 *
 * Mirrors naming.STREETWALK_NETWORK_TOKENS on the Python side — keep in sync.
 */
const STREET_NETWORK_LABELS = {
  drive: "Roads",
  all_public: "Roads + paths",
  all: "Roads + paths (incl. private)",
  walk: "Walkable",
  bike: "Bikeable",
  drive_service: "Roads + service",
};

/**
 * Human label for an OSM network type; unknown types render as themselves.
 * @param {?string} networkType - From the manifest; absent on pre-network walks.
 * @returns {string}
 */
function streetNetworkLabel(networkType) {
  const key = networkType ?? DEFAULT_STREET_NETWORK_TYPE;
  return STREET_NETWORK_LABELS[key] ?? key;
}

/**
 * Whether a string names a network type this site knows how to select on.
 * Used to validate the untrusted `?network=` parameter before it reaches a
 * manifest lookup, the same way isKnownProvider guards `?provider=`.
 * @param {?string} networkType
 * @returns {boolean}
 */
function isKnownStreetNetworkType(networkType) {
  return (
    typeof networkType === "string" &&
    Object.prototype.hasOwnProperty.call(STREET_NETWORK_LABELS, networkType)
  );
}

/**
 * Find a city+provider+network's streetwalk entry in the manifest, or null.
 *
 * A city can have one walk per network type, so this must select on network
 * type rather than take the first match — otherwise a city with both a drive
 * and an all_public walk would render whichever the manifest happened to list
 * first, and its headline coverage % would silently switch denominators.
 * Manifest entries written before network types existed have no `network_type`
 * field; they are drive walks, hence the `?? DEFAULT` on the record side.
 *
 * @param {?Object} manifest - The parsed streetwalks.json.gz, or null.
 * @param {string} cityId
 * @param {string} provider
 * @param {string} [networkType] - Defaults to "drive".
 * @returns {?Object} The walk record (with `coverage_filename`), or null.
 */
function lookupStreetwalk(
  manifest,
  cityId,
  provider,
  networkType = DEFAULT_STREET_NETWORK_TYPE,
) {
  if (!manifest || !Array.isArray(manifest.walks)) return null;
  return (
    manifest.walks.find(
      (w) =>
        w.city_id === cityId &&
        w.provider === provider &&
        (w.network_type ?? DEFAULT_STREET_NETWORK_TYPE) === networkType,
    ) || null
  );
}

/**
 * The best-area definition's numbers that the pages put into words (issue
 * #493). No published block carries them, so they are mirrored from
 * streetscape_street_analyzer/best_area.py, and a test in
 * tests/test_best_area.py fails if either side moves alone.
 */
const BEST_AREA = {
  thresholdPct: 90,
  minSideKm: 2,
  maxSideKm: 6,
  freshYears: 2,
};

/**
 * Is this block a square the pages can show? Its status must be `found` and
 * the three figures every reader prints must be numbers; a block that fails is
 * read as not computed. The writer publishes all three with every square, so
 * this only keeps one malformed row from blanking the page for every city.
 *
 * @param {?Object} block - A walk's `best_area`.
 * @returns {boolean}
 */
function isBestAreaSquare(block) {
  return (
    block?.status === "found" &&
    [block.side_km, block.coverage_pct, block.length_km].every(Number.isFinite)
  );
}

/**
 * A walk's best area in a few words: the side of its largest square with at
 * least 90% street coverage, or which of the two reasons there is none.
 *
 * Null means NOT COMPUTED, which is a different fact from "no urban area" and
 * is left to the caller to draw as nothing or as an em dash. A status this
 * build does not know is read the same way, not as one of the two it does.
 *
 * @param {?Object} block - A walk's `best_area`, from the manifest or from the
 *   coverage artifact's metadata.
 * @returns {?string} Plain text; escape it like any other data.
 * @example
 *   bestAreaText({ status: "below_threshold" }); // "none ≥ 90%"
 */
function bestAreaText(block) {
  switch (block?.status) {
    case "found":
      if (!isBestAreaSquare(block)) return null;
      return `${block.side_km}${block.capped ? "+" : ""} km`;
    case "below_threshold":
      return `none ≥ ${BEST_AREA.thresholdPct}%`;
    case "no_urban_area":
      return "no urban area";
    default:
      return null;
  }
}

/**
 * The sentence behind `bestAreaText`: a found square's figures, or what the
 * status means. Null when not computed.
 *
 * @param {?Object} block - As for bestAreaText.
 * @returns {?string} Plain text.
 */
function bestAreaSentence(block) {
  const { thresholdPct, minSideKm, freshYears } = BEST_AREA;
  switch (block?.status) {
    case "found": {
      if (!isBestAreaSquare(block)) return null;
      const parts = [
        `${block.coverage_pct.toFixed(1)}% of ${block.length_km.toFixed(1)} km of street covered`,
      ];
      if (block.median_age_years == null) parts.push("no dated imagery");
      else if (Number.isFinite(block.median_age_years)) {
        parts.push(`median age ${block.median_age_years.toFixed(1)} yrs`);
      }
      if (Number.isFinite(block.fresh_pct) && Number.isFinite(block.median_age_years)) {
        parts.push(
          `${block.fresh_pct.toFixed(1)}% captured within ${freshYears} years of the walk`
        );
      }
      return parts.join("; ");
    }
    case "below_threshold":
      return `No square of ${minSideKm} km or more has ${thresholdPct}% of its streets covered`;
    case "no_urban_area":
      return `No square of ${minSideKm} km or more has enough streets to measure`;
    default:
      return null;
  }
}

/**
 * Every drive walk of the manifest by `provider|city_id`. The first of a
 * duplicate stays, as in `lookupStreetwalk`.
 *
 * @param {?Object} manifest - The parsed streetwalks.json.gz, or null.
 * @returns {Map<string, Object>}
 */
function walkIndex(manifest) {
  const byKey = new Map();
  if (!Array.isArray(manifest?.walks)) return byKey;
  for (const walk of manifest.walks) {
    if ((walk.network_type ?? DEFAULT_STREET_NETWORK_TYPE) !== DEFAULT_STREET_NETWORK_TYPE) {
      continue;
    }
    const key = `${walk.provider}|${walk.city_id}`;
    if (!byKey.has(key)) byKey.set(key, walk);
  }
  return byKey;
}

/**
 * Attach each city's road-walk record from the manifest, in place.
 *
 * Adapted city records carry the canonical `city_id` and `provider`, which is
 * exactly the manifest's key — so this is a straight join. Cities without a
 * walk get explicit nulls rather than missing keys, so METRICS.streets.valueOf
 * and the popup both read a defined property.
 *
 * Indexes the walks once instead of scanning them per city: street collection
 * is scheduled across the whole catalog, so both sides of this join grow to
 * ~1,150 cities × 2 providers, and it re-runs on every provider/metric toggle.
 *
 * Only DRIVE walks are joined. METRICS.streets compares cities to each other,
 * and drive vs all_public coverage are not comparable numbers — they divide by
 * different street-km denominators — so mixing them would put two scales in one
 * choropleth. A city with only a broad walk therefore reads "No data" here,
 * which is honest: its drive coverage genuinely has not been measured.
 *
 * The count is the honest denominator for "N of M cities walked" that the
 * overview banner reports, rather than silently rendering a map of grey
 * rectangles.
 *
 * @param {Object[]} cities - Adapted city records (from adaptCitiesPayload).
 * @param {?Object} manifest - The parsed streetwalks.json.gz, or null.
 * @returns {number} How many cities matched a walk.
 *
 * @example
 *   const { cities } = adaptCitiesPayload(raw, "gsv");
 *   const walked = mergeStreetwalkStats(cities, manifest);  // → 1
 */
function mergeStreetwalkStats(cities, manifest) {
  const byKey = walkIndex(manifest);
  let matched = 0;
  for (const city of cities) {
    const walk = byKey.get(`${city.provider}|${city.city_id}`) ?? null;
    city.street_walk = walk;
    city.street_coverage_pct_by_length = walk?.coverage_pct_by_length ?? null;
    if (walk) matched += 1;
  }
  return matched;
}

// ---------------------------------------------------------------------------
// The landing page's scatter plots (issue #529). What each shows, and why these:
// docs/experiments/landing-plot-pairs.md.
// ---------------------------------------------------------------------------

/**
 * OpenStreetMap's street classes as the road plots group them. `unclassified`, a
 * minor through road, is in neither. scripts/landing_plot_pairs.py has the same
 * lists and limits, and a test holds the two together.
 */
const MAIN_ROAD_CLASSES = ["motorway", "trunk", "primary", "secondary", "tertiary"];
const RESIDENTIAL_CLASSES = ["residential", "living_street"];

/** A group of streets has a value only from more than this many kilometres. */
const MIN_ROAD_KM = 1;

/** A capture year counts from this share of the city's panoramas. */
const MIN_YEAR_SHARE = 0.01;

/**
 * How many capture years a city's panoramas are from.
 *
 * @param {?Object<string, number>} counts - Panoramas by year.
 * @returns {?number} null without any.
 */
function captureYears(counts) {
  const panos = Object.values(counts ?? {});
  const total = panos.reduce((sum, n) => sum + n, 0);
  return total > 0 ? panos.filter((n) => n / total >= MIN_YEAR_SHARE).length : null;
}

/** A walk's records for some street classes, without the classes it lacks. */
function roadClasses(walk, classes) {
  return classes.map((name) => walk?.coverage_by_highway?.[name]).filter(Boolean);
}

const sumOf = (rows, key) => rows.reduce((sum, row) => sum + row[key], 0);

/**
 * Share of some street classes' length that has 360° imagery. It adds up
 * kilometres: a mean of the classes' percentages would count 1 km of motorway
 * as much as 99 km of side streets.
 *
 * @param {?Object} walk - A walk of the manifest.
 * @param {string[]} classes
 * @returns {?number} Percent; null without over MIN_ROAD_KM of such streets.
 */
function roadClassCoverage(walk, classes) {
  const rows = roadClasses(walk, classes);
  const km = sumOf(rows, "length_km");
  return km > MIN_ROAD_KM ? (100 * sumOf(rows, "length_km_covered")) / km : null;
}

/**
 * Age of the imagery on some street classes: the mean of the classes' medians,
 * by covered length. Of one class alone it is that class's median.
 *
 * @param {?Object} walk - A walk of the manifest.
 * @param {string[]} classes
 * @returns {?number} Years; null without over MIN_ROAD_KM covered.
 */
function roadClassAge(walk, classes) {
  const rows = roadClasses(walk, classes).filter((row) => row.median_covered_age_years != null);
  const km = sumOf(rows, "length_km_covered");
  if (!(km > MIN_ROAD_KM)) return null;
  return rows.reduce((sum, row) =>
    sum + row.median_covered_age_years * row.length_km_covered, 0) / km;
}

/** Least room between two numbers on an axis, in pixels. */
const AXIS_NUMBER_GAP = 4;

/**
 * The numbers that have room beside each other: on a log axis even steps close
 * up towards the top. A power of ten goes first, the rest in order.
 *
 * @param {number[]} values - In order.
 * @param {function(number): number} placeOf - Pixel of a number's middle.
 * @param {function(number): number} widthOf - Its width as written, in pixels.
 * @returns {number[]} In order.
 */
function numbersWithRoom(values, placeOf, widthOf) {
  const isPower = (v) => /^(0\.0*1|10*)$/.test(v);
  const kept = [];
  for (const v of [...values.filter(isPower), ...values.filter((v) => !isPower(v))]) {
    const apart = (k) => Math.abs(placeOf(k) - placeOf(v)) - (widthOf(k) + widthOf(v)) / 2;
    if (kept.every((k) => apart(k) >= AXIS_NUMBER_GAP)) kept.push(v);
  }
  return kept.sort((a, b) => a - b);
}

/**
 * The numbers to write on an axis: the usual ones in view or, zoomed in too far
 * for those, the roundest that leave at least three. `fit` takes out the ones
 * without room, if that can happen.
 */
function axisTicks(usual, least, min, max, fit = sameValue) {
  const shown = usual.filter((v) => v >= min && v <= max);
  if (shown.length >= least || !(max > min)) return shown;
  const power = 10 ** Math.floor(Math.log10((max - min) / 3));
  let ticks;
  for (const n of [5, 2, 1, 0.5, 0.2, 0.1]) {
    const step = n * power;
    const first = Math.ceil(min / step);
    ticks = fit(Array.from({ length: Math.floor(max / step) - first + 1 }, (_, i) =>
      Number(((first + i) * step).toPrecision(6))));
    if (ticks.length >= 3) break;
  }
  return ticks;
}

const sameValue = (v) => v;

/**
 * How an axis places its values. Ages are mostly under three years and go up to
 * twenty: a straight axis crushes the first into a corner, and a logarithm
 * spends half of itself on ages under one.
 *
 * @param {string} kind - "sqrt", "log" (Chart.js's own), "percent" or "count".
 * @returns {{to: Function, from: Function, ticks: ?function(number, number, Function=): number[]}}
 *   `to` and `from` are between a value and its place on a linear scale; `ticks`
 *   gives the numbers for a range of values, null to leave them to Chart.js. On a
 *   log axis it also takes what keeps only the numbers that have room.
 *
 * @example
 *   plotAxisScale("sqrt").ticks(1.05, 1.95); // [1.2, 1.4, 1.6, 1.8]
 */
function plotAxisScale(kind) {
  if (kind === "sqrt") {
    return {
      to: Math.sqrt,
      from: (place) => Math.max(0, place) ** 2,
      ticks: (min, max) => axisTicks([0, 1, 2, 5, 10, 15, 20], 3, min, max),
    };
  }
  // From 0.1, as a village can be under 1 km².
  const powers = Array.from({ length: 12 }, (_, i) => 10 ** (i - 1));
  const ticks = {
    log: (min, max, fit) => axisTicks(powers, 2, min, max, fit),
    percent: (min, max) => axisTicks([0, 20, 40, 60, 80, 100], 3, min, max),
  };
  return { to: sameValue, from: sameValue, ticks: ticks[kind] ?? null };
}

const formatYears = (v) => `${v.toFixed(1)} years`;
const formatArea = (v) => `${v.toFixed(1)} km²`;
const formatPercent = (v) => `${v.toFixed(1)}%`;
const formatCount = (v) => v.toLocaleString();

/** The plots' menu groups, which are also the two data sets, never on one plot. */
const PLOT_GROUPS = { grid: "City grid", walk: "Streets" };

/**
 * The landing page's scatter plots, in the order of their menu: one dot per city.
 *
 *   dataset    → a PLOT_GROUPS key; the map shows a metric of the same one
 *   name       → in the menu, which is also the plot's heading
 *   line       → draw y = x: both axes have one unit and one scale
 *   pile       → say how many cities are at (0, 0), where they look like one
 *   help(provider) → what is behind the (i), for a PROVIDERS entry
 *   x, y       → axes:
 *     title    → with its unit in brackets
 *     noun     → the same in a sentence, for a screen reader
 *     scale    → as plotAxisScale takes it
 *     valueOf(city, ctx) → of an adapted city record, or null. `ctx` is
 *                {provider, walkOf(provider, cityId)}
 *     format(value) → for the tooltip
 *     metricOf(provider) → the METRICS key this axis shows, if it is one
 */
const PLOTS = {
  spread: {
    dataset: "grid",
    name: "Median vs. oldest age",
    line: true,
    help: () => "A tenth of the panoramas are at least this old. " +
      "The higher above the line, the older the parts left behind.",
    x: {
      title: "Median age (years)", noun: "median age", scale: "sqrt", format: formatYears,
      valueOf: (city) => city.pano_age_stats?.median_pano_age_years ?? null,
      metricOf: () => "age",
    },
    y: {
      title: "Oldest tenth (years)", noun: "oldest tenth", scale: "sqrt", format: formatYears,
      valueOf: (city) => city.pano_age_stats?.age_percentiles_years?.p90 ?? null,
    },
  },
  years: {
    dataset: "grid",
    name: "Capture years",
    line: false,
    // A sample has the panorama served today at each point, a census every upload.
    help: (provider) => `How many years the panoramas ${
      provider.panoCountingModel === "sample" ? "available now " : ""
    }date from, counting years with at least 1% of them.`,
    x: {
      title: "Panoramas", noun: "panoramas", scale: "log", format: formatCount,
      valueOf: (city) => city.pano_count ?? null,
    },
    y: {
      title: "Capture years", noun: "capture years", scale: "count", format: formatCount,
      valueOf: (city) => captureYears(city.capture_year_histogram?.counts),
    },
  },
  // Kept as a null result: that it shows no pattern is the finding.
  size: {
    dataset: "grid",
    name: "City size vs. age",
    line: false,
    help: () => "City size is the area searched. " +
      "It says little about how old the panoramas are.",
    x: {
      title: "City size (km²)", noun: "city size", scale: "log", format: formatArea,
      valueOf: (city) => city.search_area_km2 ?? null,
    },
    y: {
      title: "Median age (years)", noun: "median age", scale: "sqrt", format: formatYears,
      valueOf: (city) => city.pano_age_stats?.median_pano_age_years ?? null,
      metricOf: () => "age",
    },
  },
  roads: {
    dataset: "walk",
    name: "Main vs. side: coverage",
    line: true,
    pile: true,
    help: () => "Share of street length with 360° imagery. " +
      "Main: motorway to tertiary. Residential: residential and living streets.",
    x: {
      title: "Main roads, 360° (%)", noun: "main roads", scale: "percent", format: formatPercent,
      valueOf: (city) => roadClassCoverage(city.street_walk, MAIN_ROAD_CLASSES),
    },
    y: {
      title: "Residential streets, 360° (%)", noun: "residential streets", scale: "percent",
      format: formatPercent,
      valueOf: (city) => roadClassCoverage(city.street_walk, RESIDENTIAL_CLASSES),
    },
  },
  roadAge: {
    dataset: "walk",
    name: "Main vs. side: age",
    line: true,
    help: () => "Median age where covered. Main: each class's, averaged by covered length. " +
      "Residential: without living streets.",
    x: {
      title: "Main roads, age (years)", noun: "age on main roads", scale: "sqrt",
      format: formatYears,
      valueOf: (city) => roadClassAge(city.street_walk, MAIN_ROAD_CLASSES),
    },
    y: {
      // Residential streets alone: one class's median needs no averaging.
      title: "Residential streets, age (years)", noun: "age on residential streets",
      scale: "sqrt", format: formatYears,
      valueOf: (city) => roadClassAge(city.street_walk, ["residential"]),
    },
  },
  providers: {
    dataset: "walk",
    name: "Google vs. Mapillary",
    line: true,
    help: () => "Share of street length with 360° imagery, from each provider.",
    x: {
      title: "Google 360° (%)", noun: "Google's street coverage", scale: "percent",
      format: formatPercent,
      valueOf: (city, ctx) => ctx.walkOf("gsv", city.city_id)?.coverage_pct_by_length ?? null,
      metricOf: (provider) => (provider === "gsv" ? "streets" : null),
    },
    y: {
      title: "Mapillary 360° (%)", noun: "Mapillary's street coverage", scale: "percent",
      format: formatPercent,
      valueOf: (city, ctx) => ctx.walkOf("mapillary", city.city_id)?.coverage_pct_by_length ?? null,
      metricOf: (provider) => (provider === "mapillary" ? "streets" : null),
    },
  },
};

/**
 * The cities of a plot. One without a value on either axis, or for the map's
 * metric, is left out: zero is a measurement, and a dot without a color means
 * nothing.
 *
 * @param {Object[]} cities - Adapted records, after mergeStreetwalkStats.
 * @param {Object} plot - A PLOTS entry.
 * @param {Object} metric - The METRICS entry the map is colored by.
 * @param {{provider: string, walkOf: Function}} ctx - See PLOTS.
 * @returns {{x: number, y: number, city: Object}[]} In the order given.
 */
function plotPoints(cities, plot, metric, ctx) {
  return cities
    .map((city) => ({ x: plot.x.valueOf(city, ctx), y: plot.y.valueOf(city, ctx), city }))
    .filter(({ x, y, city }) => x != null && y != null && metric.valueOf(city) != null);
}

/** "479 of 1,335 cities have a value.": those on a plot, of those on the map. */
function plotCountText(shown, all) {
  return `${formatCount(shown)} of ${formatCount(all)} ${all === 1 ? "city" : "cities"} ` +
    `${shown === 1 ? "has" : "have"} a value.`;
}

/** "842 of 854 cities at 0%" where at least a quarter of them are; else null. */
function plotPileText(plot, points) {
  const piled = points.filter((p) => p.x === 0 && p.y === 0).length;
  return plot.pile && piled > 0 && piled >= points.length / 4
    ? `${formatCount(piled)} of ${formatCount(points.length)} cities at 0%` : null;
}

/**
 * The metric the map shows once a plot is chosen: the one it has, if that is of
 * the plot's data set.
 *
 * @param {string} plot - PLOTS key.
 * @param {string} metric - METRICS key shown now.
 * @param {string} lastGridMetric - The grid metric shown last.
 * @returns {string} METRICS key.
 */
function metricForPlot(plot, metric, lastGridMetric) {
  const { dataset } = PLOTS[plot];
  if (METRICS[metric].dataset === dataset) return metric;
  return dataset === "walk" ? "streets" : lastGridMetric;
}

// ---------------------------------------------------------------------------
// Provider growth screen (issue #349).
//
// `provider_screen.json.gz` (schema v1, written weekly by `scheduler
// screen-provider`, #316) holds, per screened provider, the latest UPPER BOUND
// on each city's imagery plus a catalog-level series over screen dates. Its own
// `caveat` field is the reading rule every consumer has to carry: a ZERO is
// conclusive (the provider indexed nothing anywhere in the city's box), while a
// POSITIVE number only means a closer look is worth taking. Sorting it
// descending and reading the top as "best covered" is the misreading to design
// against — those are the cities most worth MEASURING.
// ---------------------------------------------------------------------------

/**
 * URL of the published provider screen.
 * @returns {string}
 */
function providerScreenUrl() {
  return STREETSCAPE_DATA_BASE_URL + "provider_screen.json.gz";
}

/**
 * Fetch the provider screen, or null when it is absent or unreadable.
 *
 * Never rejects: the screen is an optional enrichment of grid.html, and a
 * deployment that has not published one (or a transient fetch error) must
 * render the page exactly as it rendered before the screen had a reader.
 *
 * @returns {Promise<?Object>} The parsed document, or null.
 */
async function fetchProviderScreen() {
  try {
    return await fetchGzippedJson(providerScreenUrl());
  } catch (e) {
    console.info("No provider screen (skipping the growth-screen column):", e.message);
    return null;
  }
}

/**
 * The providers a screen document actually SCREENED, in the document's order.
 *
 * Read from the payload, never from the PROVIDERS registry (#334): a
 * registered provider is not a screened one, and a key the registry lacks is
 * still data somebody published. A provider entry with no cities screened
 * nothing and is left out, so it cannot contribute a column of em-dashes.
 *
 * @param {?Object} doc - Parsed provider_screen.json.gz, or null.
 * @returns {string[]}
 */
function screenedProviders(doc) {
  const providers = doc?.providers;
  if (!providers || typeof providers !== "object") return [];
  return Object.keys(providers).filter(
    (p) => Array.isArray(providers[p]?.cities) && providers[p].cities.length > 0
  );
}

// Per-provider city_id index, built once per provider entry: the grid pivot
// looks up every city for every screened provider, and a linear `find` over
// ~1,200 records per lookup is quadratic in the catalog.
const screenIndexes = new WeakMap();

/**
 * One city's latest screen record for a provider, or null.
 *
 * @param {?Object} doc - Parsed provider_screen.json.gz, or null.
 * @param {string} provider
 * @param {string} cityId
 * @returns {?Object} The record (`pictures_360_upper_bound`, `screen_date`, …).
 */
function lookupScreen(doc, provider, cityId) {
  const entry = doc?.providers?.[provider];
  if (!entry || !Array.isArray(entry.cities)) return null;
  let index = screenIndexes.get(entry);
  if (!index) {
    index = new Map();
    for (const record of entry.cities) {
      // First wins, the same rule the streetwalk index keeps for duplicates.
      if (record?.city_id != null && !index.has(record.city_id)) index.set(record.city_id, record);
    }
    screenIndexes.set(entry, index);
  }
  return index.get(cityId) ?? null;
}

/**
 * The reading of one screen record: "none", "flat", "hint", or null.
 *
 * Three readings, because the record carries two bounds and they answer
 * different questions:
 *   - "hint": a positive 360° bound — only a reason to measure;
 *   - "flat": a ZERO 360° bound but a positive any-imagery bound — no 360°
 *     imagery anywhere in the box, yet flat pictures that an any-imagery
 *     coverage number (#116) would count;
 *   - "none": a zero ANY-imagery bound (`pictures_upper_bound === 0`), the
 *     only zero the artifact's caveat calls conclusive about the city.
 * Folding "flat" into "none" ruled out, on the live screen, 284 cities that
 * the any-imagery reading counts as positive. A record missing either bound
 * it needs (or carrying a non-finite one) reads null rather than any of them.
 *
 * @param {?Object} record - From lookupScreen.
 * @returns {?("none"|"flat"|"hint")}
 *
 * @example
 *   screenVerdict({ pictures_upper_bound: 0, pictures_360_upper_bound: 0 });     // → "none"
 *   screenVerdict({ pictures_upper_bound: 40, pictures_360_upper_bound: 0 });    // → "flat"
 *   screenVerdict({ pictures_upper_bound: 900, pictures_360_upper_bound: 512 }); // → "hint"
 *   screenVerdict(null);                                                         // → null
 */
function screenVerdict(record) {
  const isBound = (v) => typeof v === "number" && Number.isFinite(v);
  const bound360 = record?.pictures_360_upper_bound;
  if (!isBound(bound360)) return null;
  if (bound360 > 0) return "hint";
  const boundAny = record.pictures_upper_bound;
  if (!isBound(boundAny)) return null;
  return boundAny === 0 ? "none" : "flat";
}

/**
 * Flatten one aggregate city record into the flat shape the UI consumes.
 *
 * Handles all three aggregate generations:
 *   v1: already flat — passes through (gsv only)
 *   v2: {city_id, city, latest, runs, change}       (gsv only)
 *   v3: {city_id, city, providers: {gsv: {...}, mapillary: {...}}}
 *
 * Besides the historical flat fields, the result carries normalized
 * provider-agnostic keys the UI should prefer:
 *   provider        — the provider key this record was adapted for
 *   pano_count      — unique provider panos (google subset for gsv)
 *   pano_age_stats  — age stats of those panos
 *   capture_year_histogram — their year histogram ({counts} shape)
 *   capture_history — this provider's harvested capture-history pointer
 *                     (issue #109), or null when it has none
 *
 * @param {Object} rec - One entry of cities.json.gz `cities[]`.
 * @param {string} [provider="gsv"] - Which provider's view to adapt.
 * @returns {?Object} Flat record, or null when the city has no runs for
 *   the requested provider.
 */
function adaptCityRecord(rec, provider = "gsv") {
  if (!rec.latest && !rec.providers) {
    // schema v1: flat, gsv-only. A raw v1 record has the historical flat
    // fields but NOT the normalized keys (provider/pano_count/
    // pano_age_stats/capture_year_histogram), so derive them here rather
    // than passing the record through untouched — consumers read
    // pano_age_stats.median_pano_age_years unconditionally.
    if (provider !== "gsv") return null;
    const v1Counts = rec.panorama_counts || {};
    const v1Histograms = rec.histogram_of_capture_dates_by_year || {};
    return {
      ...rec,
      provider: "gsv",
      city_id: rec.city_id ?? null,
      // Always present, so consumers read ONE shape across v1..v4. A v1 record
      // predates per-channel membership and will never gain it.
      excluded_channels: [],
      runs: rec.runs || [],
      change: rec.change || null,
      latest_run_date: rec.latest_run_date ?? null,
      // A v1 record predates #508's census window and never carries it.
      latest_observed_from: null,
      // ...and #139's coverage silhouette.
      has_silhouette: false,
      copyright_info_available: rec.copyright_info_available ?? true,
      // v1 is gsv-only; any-imagery coverage equals the 360° rate there.
      any_imagery_coverage_rate_percent: rec.coverage_rate_percent ?? null,
      num_flat_images: null,
      // v1 predates the grid-size keys and will never gain them; null so
      // consumers read one shape rather than distinguishing null from
      // undefined.
      total_search_points: null,
      grid: null,
      // v1 is gsv-only and predates Mapillary's metadata block (#321).
      mapillary_meta: null,
      quality: null,
      // v1 predates the capture-history harvest (#109) and will never gain it.
      capture_history: null,
      pano_count: v1Counts.unique_google_panos ?? v1Counts.unique_panos,
      pano_age_stats: rec.google_panos_age_stats ?? rec.all_panos_age_stats,
      capture_year_histogram: v1Histograms.google_panos ?? v1Histograms.all_panos,
    };
  }

  // v3 groups by provider; v2 is equivalent to a gsv-only providers map
  const block = rec.providers
    ? rec.providers[provider]
    : (provider === "gsv"
        ? { latest: rec.latest, runs: rec.runs, change: rec.change }
        : null);
  if (!block?.latest) return null;

  const latest = block.latest;
  // All three normalizations below ask ONE question -- does this provider
  // publish a copyright-filtered subset of its own imagery? -- so they read it
  // off the registry rather than each testing for "gsv". A third provider
  // hitting `isGsv ? ... : ...` silently inherited Mapillary's shape, which
  // happens to be right for a census provider and would be wrong for the first
  // one that isn't.
  const copyrightFiltered = PROVIDERS[provider]?.hasCopyrightFilter ?? false;
  const counts = latest.panorama_counts || {};
  const histograms = latest.histogram_of_capture_dates_by_year || {};

  return {
    provider,
    city_id: rec.city_id,
    // schema v4 (#301). The channels this city is EXPLICITLY excluded from, so
    // a page can tell "we decided not to collect this" from "not collected
    // yet" from "failing" -- three states that were indistinguishable while
    // `schedule_state.member` reached no published artifact. Always an array,
    // so a caller writes `.includes("gsv")` rather than guarding for undefined
    // on every v1/v2/v3 record.
    excluded_channels: rec.excluded_channels ?? [],
    city: rec.city.name,
    state: rec.city.state,
    country: rec.city.country,
    center: rec.city.center,
    bounds: rec.city.bounds,
    data_file: latest.data_file,
    json_file: latest.json_file,
    search_area_km2: latest.search_area_km2,
    // Grid size in sample points, and the geometry behind it. Null on records
    // published before the aggregate carried them (and on v1/v2 records, which
    // never will) — the denominator of coverage_rate_percent, so the tables can
    // show what a percentage is a percentage OF.
    //
    // `grid` is either null or fully populated, never an object of nulls: the
    // aggregate indexes the three keys rather than guarding them, so
    // `if (rec.grid)` is a sound test. It describes the LATEST RUN's grid, not
    // the city's current frozen geometry — the two diverge for cities resized
    // catalog-only by cap_oversized_grids.py (#166) until their next
    // collection, so label it as the run's grid rather than the city's.
    total_search_points: latest.total_search_points ?? null,
    grid: latest.grid ?? null,
    coverage_rate_percent: latest.coverage_rate_percent,
    // Any-imagery (360° + flat) coverage, issue #116. Missing (GSV / pre-v7
    // runs) falls back to the 360° rate so the two views coincide there.
    any_imagery_coverage_rate_percent:
      latest.any_imagery_coverage_rate_percent ?? latest.coverage_rate_percent,
    num_flat_images: latest.num_flat_images ?? null,
    // Issue #321. The per-run `mapillary_meta` block, carried into the
    // aggregate only when the run's JSON has it, and its `quality` sub-block:
    // Mapillary's quality_score DISTRIBUTION plus the on-foot counts that must
    // travel with it, since the score marks pedestrian capture down. Gated on
    // PRESENCE in the record, never on the provider name or the registry
    // (#334): a legacy run, and every other provider, reads null here.
    mapillary_meta: latest.mapillary_meta ?? null,
    quality: latest.mapillary_meta?.quality ?? null,
    // Issue #109. A pointer to this (city, provider)'s latest harvested
    // capture history -- read off the provider BLOCK, since a harvest is per
    // (city, provider) like a run series. Gated on PRESENCE in the block,
    // never on the provider name or the registry (#334): every unharvested
    // record, and every other provider's view of a harvested city, reads null.
    capture_history: block.capture_history ?? null,
    panorama_counts: counts,
    all_panos_age_stats: latest.all_panos_age_stats,
    google_panos_age_stats: latest.google_panos_age_stats,
    collection_info: latest.collection_info,
    histogram_of_capture_dates_by_year: histograms,
    latest_run_date: latest.run_date,
    // Issue #508: the UTC date a long census crawl began, present only when
    // it is earlier than the run date; null otherwise. Each runs[] entry
    // carries its own `observed_from` the same way.
    latest_observed_from: latest.observed_from ?? null,
    // Issue #139: the latest run's JSON (`json_file`) carries a coverage
    // silhouette. The aggregate omits the key otherwise; always a boolean here.
    has_silhouette: latest.has_silhouette === true,
    runs: block.runs || [],
    change: block.change || null,
    // False for archival GSV runs that never captured copyright_info
    // (their Google subset is unknown; the fallbacks below kick in)
    copyright_info_available: latest.copyright_info_available ?? true,
    // Normalized provider-agnostic fields (prefer these in UI code)
    pano_count: copyrightFiltered
      ? (counts.unique_google_panos ?? counts.unique_panos)
      : counts.unique_panos,
    pano_age_stats: copyrightFiltered
      ? (latest.google_panos_age_stats ?? latest.all_panos_age_stats)
      : latest.all_panos_age_stats,
    capture_year_histogram: copyrightFiltered
      ? (histograms.google_panos ?? histograms.all_panos)
      : histograms.all_panos,
  };
}

/**
 * Adapt a whole cities.json.gz payload (v1, v2, or v3) to the flat-record
 * shape for one provider, returning {meta, cities}. Cities with no runs
 * for the provider are omitted.
 *
 * @param {Object} data - Parsed cities.json.gz payload.
 * @param {string} [provider="gsv"] - Which provider's view to adapt.
 * @returns {{meta: Object, cities: Object[]}}
 */
function adaptCitiesPayload(data, provider = "gsv") {
  if (!data?.cities || !Array.isArray(data.cities)) {
    throw new Error("Invalid data format: missing cities array");
  }
  return {
    meta: {
      citiesCount: data.cities_count,
      generatedAt: data.generated_at || data.creation_timestamp,
      schemaVersion: data.schema_version || 1,
    },
    cities: data.cities
      .map((rec) => adaptCityRecord(rec, provider))
      .filter(Boolean),
  };
}

// ---------------------------------------------------------------------------
// Pure display/derivation helpers.
//
// These carry the numeric/date edge cases that produced the B1–B4 tooltip
// bugs (Infinity%/NaN) and the 0-pano epoch-date bug (#122/#69). They are
// deliberately DOM-free and side-effect-free so index.js/city.js can share
// them and the Node unit tests (issue #123) can exercise them directly.
// ---------------------------------------------------------------------------

/**
 * Whole-string match for official Google imagery: `© Google` (until
 * 2026-10-20) or `© <four-digit year> Google` (from 2026-10-21, when Google
 * began stamping the year). The JS mirror of analysis.GOOGLE_COPYRIGHT_RE —
 * tests/test_google_copyright_parity.py reads this regex out of the source
 * and pins it to the Python one. Never a substring or loose match:
 * contributor names contain "Google" and even a year
 * ("© MIB 2023 - Google Virtual Tours Agency", "© A Google User").
 *
 * @param {?string} copyright - A run row's copyright_info field.
 * @returns {boolean} True iff the imagery is official Google.
 * @example
 * isGoogleCopyright("© 2026 Google"); // true
 * isGoogleCopyright("© A Google User"); // false
 */
const GOOGLE_COPYRIGHT_RE = /^© (?:[0-9]{4} )?Google$/;
function isGoogleCopyright(copyright) {
  return typeof copyright === "string" && GOOGLE_COPYRIGHT_RE.test(copyright);
}

/**
 * Could this capture date actually be true? The JS mirror of
 * analysis.plausible_capture_mask (issue #213).
 *
 * Contributor photospheres reach us with corrupt EXIF — production runs carry
 * panos dated 2611-09-01 and 1970-08-01 — and the published artifacts now drop
 * those before they are summarized. The raw run CSV that city.js streams does
 * NOT: it records what the provider said, deliberately, so the check has to
 * happen here as well or a 2611 pano is drawn at age −585.
 *
 * The upper bound is today rather than the snapshot's run date: nothing can be
 * captured after we look at it, and being lenient by the age of the snapshot
 * costs nothing when the values this rejects are centuries out.
 *
 * @param {?Date} date - Parsed capture date (from panoDateOrNull).
 * @param {?string} [provider="gsv"] - Provider key (see PROVIDERS).
 * @returns {boolean} True iff the date falls in the provider's possible range.
 */
function isPlausibleCaptureDate(date, provider) {
  if (!date || isNaN(date.getTime())) return false;
  // `provider || "gsv"` rather than a default parameter: a default only fires
  // on undefined, so an explicit null or "" — an unset provider threaded in
  // from a caller — skipped it, missed PROVIDERS, and fell through the ?? to
  // Mapillary's floor, accepting a GSV pano dated 2005. An UNKNOWN provider
  // name still lands on that loose floor deliberately — the same posture as
  // analysis._DEFAULT_EARLIEST_PLAUSIBLE_CAPTURE, though computed rather than
  // named after a provider (see LOOSEST_EARLIEST_PLAUSIBLE_CAPTURE).
  const earliest = PROVIDERS[provider || "gsv"]?.earliestPlausibleCapture
    ?? LOOSEST_EARLIEST_PLAUSIBLE_CAPTURE;
  const t = date.getTime();
  return t >= earliest.getTime() && t <= Date.now();
}

/**
 * How far a GSV pano may sit from the grid point that asked for it and still
 * count as imagery AT that point, in metres (issue #367). The JS mirror of
 * analysis.GSV_QUERY_RADIUS_M, which is the source of truth; the two are
 * pinned equal by tests/test_coverage.py, which reads this line.
 *
 * Google's metadata `radius` (default 50 m, never overridden by our
 * downloader) is a search hint, not a bound: about one covered GSV point in
 * ten comes back with a pano further away, a few on other continents. The run
 * CSV that city.js streams keeps those rows verbatim, so the rule has to be
 * applied here as well as in the published stats.
 */
const GSV_QUERY_RADIUS_M = 50;

/**
 * Mean Earth radius in metres — the same constant as
 * geoutils.EARTH_RADIUS_M, so both sides measure one distance identically.
 */
const EARTH_RADIUS_M = 6371008.8;

/**
 * Great-circle distance in metres between two lat/lon points (degrees). The
 * JS mirror of geoutils.haversine_m. Any non-finite coordinate yields NaN,
 * never 0, so a missing pano position cannot read as standing on its query
 * point.
 *
 * @example
 *   haversineMeters(60, 0, 60, 1); // ≈ 55597 — 1° of longitude at 60°N
 *
 * @param {number} lat1
 * @param {number} lon1
 * @param {number} lat2
 * @param {number} lon2
 * @returns {number} Distance in metres, or NaN.
 */
function haversineMeters(lat1, lon1, lat2, lon2) {
  if (![lat1, lon1, lat2, lon2].every((v) => typeof v === "number" && Number.isFinite(v))) {
    return NaN;
  }
  const rad = Math.PI / 180;
  const phi1 = lat1 * rad;
  const phi2 = lat2 * rad;
  const dPhi = phi2 - phi1;
  const dLambda = (lon2 - lon1) * rad;
  const a = Math.sin(dPhi / 2) ** 2
    + Math.cos(phi1) * Math.cos(phi2) * Math.sin(dLambda / 2) ** 2;
  return 2 * EARTH_RADIUS_M * Math.asin(Math.sqrt(Math.min(1, Math.max(0, a))));
}

/**
 * Does this run row's pano count as imagery at its grid point? The JS mirror
 * of analysis.apply_query_radius (issue #367): false only for a GSV row whose
 * pano lies strictly further than GSV_QUERY_RADIUS_M from its query point.
 * Every other provider is always true — the census providers assign panos to
 * points from exact tile geometry — and so is a row whose distance cannot be
 * computed: unknown is not far.
 *
 * @param {Object} row - A parsed run-CSV row (query_lat/lon, pano_lat/lon).
 * @param {?string} [provider="gsv"] - Provider key (see PROVIDERS).
 * @returns {boolean}
 */
function isWithinQueryRadius(row, provider) {
  // `provider || "gsv"` for the same reason as isPlausibleCaptureDate: an
  // explicit null/"" must not skip the default.
  if ((provider || "gsv") !== "gsv") return true;
  const d = haversineMeters(row.query_lat, row.query_lon, row.pano_lat, row.pano_lon);
  return !(d > GSV_QUERY_RADIUS_M);
}

/**
 * May city.js draw this run-CSV row as a dated pano marker? The row-admission
 * half of city.js's processRows, extracted so it can be tested (city.js is a
 * browser script with no export shim): a dated, located OK row whose pano
 * counts for its grid point under isWithinQueryRadius (issue #367).
 *
 * Deliberately per ROW: processRows dedupes by pano id only AFTER this says
 * yes, so a pano reached from a far grid point and again from a near one is
 * still drawn once. The capture-date plausibility check stays in processRows,
 * because it needs the parsed date it goes on to use.
 *
 * @param {Object} row - A parsed run-CSV row.
 * @param {?string} [provider="gsv"] - Provider key (see PROVIDERS).
 * @returns {boolean}
 */
function isAdmissiblePanoRow(row, provider) {
  return (
    row.status === "OK" &&
    Boolean(row.capture_date) &&
    Boolean(row.pano_id) &&
    // == null, not falsy: 0.0 is a valid coordinate (equator/meridian)
    row.pano_lat != null &&
    row.pano_lon != null &&
    isWithinQueryRadius(row, provider)
  );
}

/**
 * Parse a pano capture date, returning null when the date is absent
 * (age_stats are all null for a 0-pano run). Guards against
 * `new Date(null)` silently rendering as the Unix epoch (12/31/1969)
 * instead of a "—"/"No data" placeholder (issue #122, #69 family).
 *
 * Date-ONLY strings are parsed as LOCAL midnight, not UTC:
 * `new Date("2023-01-01")` is UTC midnight, and reading it back with local
 * getters (toLocaleDateString, getFullYear) west of UTC shifts every date
 * back a day — and every January/year-precision capture date back a whole
 * YEAR (standardize_capture_date pins month/year precision to the 1st), so
 * US visitors saw those panos in the previous year's filter bucket and
 * color. Full timestamps (with a time component) still parse natively.
 *
 * All THREE ISO precisions are matched — "YYYY-MM-DD", "YYYY-MM", "YYYY" —
 * because city.js streams the run CSV itself and the legacy pre-2026 runs
 * carry MONTH precision, are never rewritten, and reach here verbatim (issue
 * #226). Matching only the full form sent those through `new Date("2022-09")`,
 * which is the very UTC parse the paragraph above exists to avoid, and at a
 * whole month's magnitude rather than a day's: west of UTC "2022-09" read back
 * as August and "2022-01" as 2021. Reduced precision is pinned to the 1st, the
 * same convention Python applies (standardize_capture_date, and
 * fileutils.load_city_csv_file's ISO8601 parse), so the map and the published
 * stats describe one population.
 *
 * The month and day groups are RANGE-bounded rather than `\d{2}`, and that is
 * the widening's own safety rail rather than fussiness. `new Date(y, m, d)`
 * ROLLS OVER: an unbounded month group turned "2022-13" into Jan 2023 and
 * "2022-00" into Dec 2021 — values `isPlausibleCaptureDate` then accepts, so a
 * corrupt field would have been drawn and bucketed as a real capture instead of
 * dropped, while Python's ISO8601 parse coerces both to NaT. A plausible wrong
 * date is worse than an honest null (the same rule KartaView's
 * `shot_date >= date_added` guard exists for). Bounded, they miss the regex and
 * fall through to `new Date`, which rejects them too — so JS and Python agree.
 * The day bound closes the same hole one field over, which predates the
 * widening: "2022-09-32" matched `\d{2}` and rolled to Oct 2.
 *
 * What the regex CANNOT close, stated so nobody reads it as closed: a
 * shape-valid but calendar-impossible date. "2022-02-30" is NaT in Python and
 * Mar 2 here, and the `new Date` fallback is no better (Mar 1, via the UTC
 * parse this function exists to avoid) — so there is no cheap answer, only a
 * per-row round-trip check for a value no writer in this repo can emit
 * (standardize_capture_date strptime-validates; both census decoders strftime).
 * The range bounds are free; that check would not be, and would not be
 * complete either.
 *
 * @param {?string} v - ISO date string, or null/undefined.
 * @returns {?Date} A Date (local midnight for date-only), or null when falsy.
 */
function panoDateOrNull(v) {
  if (!v) return null;
  const m = /^(\d{4})(?:-(0[1-9]|1[0-2])(?:-(0[1-9]|[12]\d|3[01]))?)?$/.exec(String(v));
  if (m) return new Date(Number(m[1]), Number(m[2] ?? 1) - 1, Number(m[3] ?? 1));
  return new Date(v);
}

/**
 * Official-Google share of all found panoramas, as a fixed-1-decimal
 * percent string. Guards the divide-by-zero on a 0-pano run that would
 * otherwise render "Infinity%" in the overview tooltip (B1–B4 audit).
 *
 * @param {number} googleCount - Unique official-Google panos.
 * @param {number} totalCount - Unique panos of all copyrights.
 * @returns {string} e.g. "37.2"; "0.0" when totalCount <= 0.
 */
function googleSharePercent(googleCount, totalCount) {
  if (!(totalCount > 0)) return "0.0";
  return ((googleCount / totalCount) * 100).toFixed(1);
}

/**
 * Build a gap-filled year→count histogram from a sparse capture-year map,
 * spanning the earliest present year through currentYear (inclusive), with
 * missing interior years zero-filled. Returns {} when there are no years,
 * avoiding the `Math.min(...[]) === Infinity` blow-up on an empty or
 * missing histogram (issue #69).
 *
 * @param {?Object<string|number, number>} rawHistogram - Sparse year→count.
 * @param {number} currentYear - Upper bound (inclusive) of the fill range.
 * @returns {Object<number, number>} Dense year→count, or {} when empty.
 */
function buildFilledHistogram(rawHistogram, currentYear) {
  const source = rawHistogram || {};
  const years = Object.keys(source).map(Number);
  const filled = {};
  if (years.length > 0) {
    const startYear = Math.min(...years);
    for (let y = startYear; y <= currentYear; y++) {
      filled[y] = source[y] || 0;
    }
  }
  return filled;
}

/**
 * Add (or replace) an alpha channel on a CSS `rgb()`/`rgba()` color.
 * Non-rgb inputs (hex, named colors) are returned unchanged.
 *
 * @param {string} color - e.g. "rgb(253, 141, 60)".
 * @param {number} alpha - 0..1.
 * @returns {string} e.g. "rgba(253, 141, 60, 0.3)".
 */
function withAlpha(color, alpha) {
  const m = /^rgba?\((\d+)\s*,\s*(\d+)\s*,\s*(\d+)/.exec(color || "");
  return m ? `rgba(${m[1]}, ${m[2]}, ${m[3]}, ${alpha})` : color;
}

/**
 * Format an age in years for display: "4.2 years", or an em dash when the
 * value is absent (null age stats on a 0-pano run).
 *
 * @param {?number} v - Age in years.
 * @returns {string}
 */
function fmtYears(v) {
  return v != null ? `${v.toFixed(1)} years` : "—";
}

/**
 * The label of one run in the city page's snapshot selector.
 *
 * A census crawl that took longer than a day is dated by the day it
 * completed, and since #508 that can be weeks after it began; the aggregate
 * then carries `observed_from`, and the label says so rather than implying a
 * one-day snapshot.
 *
 * @example
 * runOptionLabel({ run_date: "2026-12-28", observed_from: "2026-12-16" });
 * // => "2026-12-28 (observed from 2026-12-16)"
 * runOptionLabel({ run_date: "2026-01-01", is_baseline: true });
 * // => "2026-01-01 (baseline)"
 *
 * @param {{run_date: string, observed_from?: ?string, is_baseline?: boolean}} run
 * @returns {string} Plain text; the caller escapes it for HTML.
 */
function runOptionLabel(run) {
  let label = String(run.run_date);
  if (run.observed_from) label += ` (observed from ${run.observed_from})`;
  if (run.is_baseline) label += " (baseline)";
  return label;
}

/**
 * Pre-format the display strings for a change_from_previous_run block so
 * index.js (overview popup) and city.js (legend) render identical numbers
 * and only differ in markup. Returns null when there is no change block.
 *
 * @param {?Object} change - {panos_added, panos_removed,
 *   capture_date_changed, coverage_delta_pct, from/from_run_date}.
 * @returns {?{from: string, added: string, removed: string,
 *   redated: ?string, coverage: ?string}}
 */
function formatChangeSummary(change) {
  if (!change) return null;
  // Rounded before its sign is asked for: -0.004 is "+0.00", not "-0.00".
  const coverage = Math.round((change.coverage_delta_pct ?? 0) * 100) / 100;
  return {
    from: change.from ?? change.from_run_date ?? "",
    added: `+${(change.panos_added ?? 0).toLocaleString()} new`,
    removed: `−${(change.panos_removed ?? 0).toLocaleString()} removed`,
    redated: change.capture_date_changed
      ? `${change.capture_date_changed.toLocaleString()} panos re-dated`
      : null,
    coverage: change.coverage_delta_pct != null
      ? `${coverage >= 0 ? "+" : ""}${coverage.toFixed(2)} pct points`
      : null,
  };
}

/**
 * Deterministic spatial-stride subsample used by the city map's render cap
 * (issues #77/#58). Orders the points spatially (by latitude, then longitude)
 * and takes an even stride so the drawn subset stays spread across the city —
 * density and coverage gaps remain honest, unlike a random or head-of-list
 * drop that would clump in whatever order the CSV happened to arrive.
 *
 * Pure and Leaflet-free so it is node-testable (mirrors METRICS/adaptCityRecord).
 *
 * @param {Array<[number, number]>} points - [lat, lon] pairs (index-aligned to
 *   the caller's marker array).
 * @param {number} cap - Maximum indices to return.
 * @returns {number[]} Indices INTO `points`: all of them when `points.length <=
 *   cap` (or the input is empty), otherwise exactly `cap` spatially-strided
 *   indices. Returns `[]` when `cap <= 0` or is not finite.
 */
function spatialStrideSample(points, cap) {
  const n = points.length;
  if (!Number.isFinite(cap) || cap <= 0) return [];
  if (n <= cap) return points.map((_, i) => i);

  // Order indices spatially so an even stride samples across the whole extent.
  const order = points.map((_, i) => i).sort((a, b) => {
    const pa = points[a];
    const pb = points[b];
    return pa[0] - pb[0] || pa[1] - pb[1];
  });

  const stride = n / cap;
  const out = [];
  for (let k = 0; k < cap; k++) {
    out.push(order[Math.floor(k * stride)]);
  }
  return out;
}

/**
 * Diff the currently-drawn marker set against a desired target set, returning
 * exactly which markers to add and remove. Lets every map interaction touch
 * only the delta instead of re-adding/removing all N markers (the O(N)-per-click
 * churn behind the forced-reflow jank in #58). Compares by object identity, so
 * the same marker instances must be shared across the caller's caches.
 *
 * @param {Set} onMapSet - Markers currently on the map.
 * @param {Iterable} target - Desired drawn set (Set or array).
 * @returns {{toAdd: Array, toRemove: Array}}
 */
function computeVisibilityDelta(onMapSet, target) {
  const targetSet = target instanceof Set ? target : new Set(target);
  const toAdd = [];
  const toRemove = [];
  for (const m of targetSet) if (!onMapSet.has(m)) toAdd.push(m);
  for (const m of onMapSet) if (!targetSet.has(m)) toRemove.push(m);
  return { toAdd, toRemove };
}

/**
 * Leaflet circle style for a pano marker under the temporal date filter. When a
 * date is selected, matching panos are emphasized and the rest dimmed; with no
 * date, every marker gets the default style. Kept pure (returns a plain style
 * object, no Leaflet) so the date-filter styling is node-testable; the caller
 * maps date values to comparable strings (both sides use the same convention).
 *
 * @param {?string} captureDateStr - The marker's capture-date key.
 * @param {?string} selectedDateStr - The selected date key, or null/"" when no
 *   date filter is active.
 * @returns {{fillOpacity: number, radius: number}}
 */
function markerDateStyle(captureDateStr, selectedDateStr) {
  if (!selectedDateStr) return { fillOpacity: 0.8, radius: 3 };
  return captureDateStr === selectedDateStr
    ? { fillOpacity: 1, radius: 4 }
    : { fillOpacity: 0.05, radius: 3 };
}

/**
 * Build the display label for a city record: "City, ST, CC".
 *
 * Lives here rather than in table-utils.js because index.html loads only this
 * file — index.js used to carry a hand-copied duplicate of the same four lines
 * and the two were free to drift.
 *
 * **State and country render as the CODES the aggregate already publishes**,
 * falling back to the full name whenever a code is absent. `json_summarizer.py`
 * fills `state.code` from `get_state_abbreviation` and `country.code` from
 * `get_country_code` (geoutils.py), so "Dublin, Indiana, United States"
 * becomes "Dublin, IN, US" with nothing new to compute or keep in sync. The
 * country is ISO alpha-2 because that is what is stored; it is not shortened
 * to a friendlier form here, since a per-country display map is one more table
 * to go stale.
 *
 * Two things the fallback buys: a record predating the codes still renders its
 * full name rather than a blank, and a non-US state — where
 * `get_state_abbreviation` returns the name unchanged — is simply unaffected.
 *
 * The label is what the tables TRUNCATE (data-table.css caps the city cell), so
 * pair it with `cityFullLabel` for the `title` tooltip and for anything that
 * searches: abbreviating the searchable string alone would stop "Indiana"
 * matching Dublin.
 *
 * @param {Object} city - Adapted city record.
 * @returns {string}
 */
function cityDisplayLabel(city) {
  return joinCityLabel(city, true);
}

/**
 * The same label with state and country spelled out in full.
 *
 * @param {Object} city - Adapted city record.
 * @returns {string}
 */
function cityFullLabel(city) {
  return joinCityLabel(city, false);
}

/**
 * @param {Object} city - Adapted city record.
 * @param {boolean} abbreviate - Prefer `state.code` / `country.code`.
 * @returns {string}
 */
function joinCityLabel(city, abbreviate) {
  const name = city.city || city.state?.name || city.country?.name || "Unknown";
  const parts = [name];
  // The de-duplication is tested against the NAME even when the code is what
  // gets rendered, or a city-state would stop recognising itself: Singapore's
  // state name matches its city name and is dropped, but "SG" would not match
  // and the label would read "Singapore, SG, Singapore".
  if (city.state?.name && city.state.name !== name) {
    parts.push((abbreviate && city.state.code) || city.state.name);
  }
  if (city.country?.name) {
    parts.push((abbreviate && city.country.code) || city.country.name);
  }
  return parts.join(", ");
}

// Node/CommonJS export shim for the unit tests (issue #123). This is a no-op
// in the browser, where these symbols are plain globals loaded via <script>.
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    STREETSCAPE_DATA_BASE_URL,
    cityDisplayLabel,
    cityFullLabel,
    CARTO_BASEMAP_KEY,
    addBasemapLayer,
    RENDER_CAP,
    PROVIDERS,
    LOOSEST_EARLIEST_PLAUSIBLE_CAPTURE,
    METRICS,
    isKnownProvider,
    isKnownMetric,
    parseFilterParam,
    getColor,
    coverageColor,
    recencyColor,
    FRESHNESS_BUCKETS,
    escapeHtml,
    infoParts,
    viewerLinksHtml,
    isValidRunFilename,
    quoteForMessage,
    ECHOED_VALUE_MAX_CHARS,
    diffFilenameFor,
    isValidDiffFilename,
    getProviderFromFilename,
    fetchGzippedJson,
    fetchGzippedText,
    streetwalkManifestUrl,
    fetchStreetwalkManifest,
    DEFAULT_STREET_NETWORK_TYPE,
    STREET_NETWORK_LABELS,
    streetNetworkLabel,
    BEST_AREA,
    isBestAreaSquare,
    bestAreaText,
    bestAreaSentence,
    isKnownStreetNetworkType,
    lookupStreetwalk,
    mergeStreetwalkStats,
    walkIndex,
    MAIN_ROAD_CLASSES,
    RESIDENTIAL_CLASSES,
    MIN_ROAD_KM,
    MIN_YEAR_SHARE,
    captureYears,
    roadClassCoverage,
    roadClassAge,
    numbersWithRoom,
    plotAxisScale,
    PLOT_GROUPS,
    PLOTS,
    plotPoints,
    plotCountText,
    plotPileText,
    metricForPlot,
    providerScreenUrl,
    fetchProviderScreen,
    screenedProviders,
    lookupScreen,
    screenVerdict,
    adaptCityRecord,
    adaptCitiesPayload,
    isGoogleCopyright,
    isPlausibleCaptureDate,
    GSV_QUERY_RADIUS_M,
    EARTH_RADIUS_M,
    haversineMeters,
    isWithinQueryRadius,
    isAdmissiblePanoRow,
    panoDateOrNull,
    googleSharePercent,
    buildFilledHistogram,
    withAlpha,
    fmtYears,
    formatChangeSummary,
    runOptionLabel,
    spatialStrideSample,
    computeVisibilityDelta,
    markerDateStyle,
  };
}
