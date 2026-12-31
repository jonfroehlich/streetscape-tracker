# Finding fresh 360° Mapillary towns outside the catalog (#383)

Measured 2026-10-02 from a laptop, for issue #383.
The question: **where in North America is there recent, systematic 360° Mapillary capture that a Project Sidewalk test deployment could use — whether or not we already track the place?**
The reference is Laurens, IA: its Mapillary road walk measured **91.6% of street-km covered by 360° imagery at a 0.81-year median age**, from one uploader's single sweep.
Road walks can only evaluate cities already in the catalog, and by 2026-10-01 the catalog had no uncollected Mapillary pool left, so finding new places is the constraint, not walking them.

Every number below traces to [`mapillary-discovery-screen_metrics.json`](mapillary-discovery-screen_metrics.json), produced by committed code named in its `generated_by`.
Ranked candidates are in [`mapillary-discovery-screen_candidates.csv`](mapillary-discovery-screen_candidates.csv), the per-city validation rows in [`mapillary-discovery-screen_validation.csv`](mapillary-discovery-screen_validation.csv), and the first registration tranche in [`mapillary_discovery_cities.csv`](../../mapillary_discovery_cities.csv).

## Decision

- **The coarsest sequence-layer zoom (z6) is a sufficient discovery instrument.** 97 tiles cover the contiguous US, southern Canada, Hawaii and two Alaskan regions, and the score they produce predicts measured street coverage (below).
- **Score places, not clusters.** Each GeoNames place gets the recent-360° sequence length within 2 km of its point, per km² of that disc.
- **25 uncatalogued towns were registered on production the same day, and enabled that afternoon** (see "What was done on production").
- **The screen runs on a schedule, from a desktop and never from production** (decided 2026-12-30, #383's second acceptance item).
  A scheduled `screen-provider mapillary` had been recommended against, in favour of on-demand laptop scans ("Should the screen run on a schedule?", below).

## The instrument

Mapillary's coverage vector tiles, `https://tiles.mapillary.com/maps/vtp/mly1_computed_public/2/{z}/{x}/{y}`, layer `sequence`.
The [API documentation](https://www.mapillary.com/developer/api-documentation) lists the layer at z6–14 as one LineString per capture sequence.
Measured properties on every feature: `id`, `captured_at` (epoch ms), `creator_id`, `is_pano`, `foot`, `image_id`, and `quality_score` on nearly all; `organization_id` on **20.8%** of the 3,030,733 unique sequences.
`image_id` is what makes uploader names resolvable: one Graph API call, `GET /{image_id}?fields=creator`, returns `{id, username}`.

A dense z6 tile is 5–10 MB and holds up to ~190,000 sequences.
The scan's wall clock (~25 min for 97 tiles) was protobuf decoding in Python, not the network.

## Requests, pacing and the per-IP question

Per CLAUDE.md, the docs and forum were read first.
The documented tile limit is 50,000/day per app; a staff reply in the [forum thread on that limit's scope](https://forum.mapillary.com/t/50-000-requests-day-rate-limit-scope/10644) adds that a "sudden spike" from one IP can be blocked earlier, which is the per-IP layer behind our four production blocks (see `docs/provider-access.md`).
So the collector runs serially at the production channels' jittered 40/min under the Mapillary tile host lock, caches every tile, and stops at the first response that is not 200/204.

**All 195 requests returned 200**: 106 tile requests (97 z6 tiles for the scan, 8 z10 tiles for calibration and one exploratory z8 tile) and 89 Graph API lookups 3 s apart.
They came from a laptop, never from makelab2, so none of it counts against production's per-IP sum.
**The committed collector did not make them.**
Exploratory scripts that preceded it (uncommitted, in the gitignored raw directory) made every request, with the same jittered 40/min pacing and the same stop-at-first-refusal rule but without the host lock; their log entries are the ones without a `host` key.
The committed `collect scan` and `collect calibrate` were then run over the cached tiles and made zero requests (`scan_manifest.json`: 0 requests, 97 cache hits), which is also how the committed numbers are regenerated.
The committed fetcher's stop rules — a 302, a non-200, or an HTML or JSON body stops the run, is logged and is never cached, and `--max-requests` is never exceeded — are pinned by fake-session tests rather than by this run.

## Zoom calibration: does z6 keep a one-town sweep?

Coarse zooms are simplified, and the risk was that a small town's sequences would be thinned away.
For each of eight catalog towns, the sequences touching a 3 km disc around its centre were counted at z6 and z10 (`calibration_zoom_recall`):

| Town | Sequences z6 / z10 | 360° z6 / z10 | Newest 360° (both zooms) |
|---|---|---|---|
| Grand Marais, MN | 21 / 14 | 15 / 10 | 2026-07-05 |
| Laurens, IA | 20 / 20 | 20 / 20 | 2025-11-04 |
| Meridian, ID | 943 / 917 | 239 / 231 | 2026-09-07 / 2026-08-25 |
| Richmond, VA | 144 / 203 | 128 / 138 | 2026-08-06 |
| Trotwood, OH | 117 / 126 | 117 / 126 | 2026-03-05 |
| Wasta, SD | 24 / 24 | 18 / 18 | 2021-09-15 |
| Waterbury, CT | 1,261 / 1,403 | 421 / 456 | 2026-08-31 |
| Waterville, ME | 165 / 174 | 51 / 56 | 2026-06-18 |

360° recall at z6 is 91–100% of z10 in six towns, and above 100% in Grand Marais and Meridian, where simplified z6 geometry reaches into the disc from slightly outside it.
The top recent uploader agrees at both zooms everywhere except Grand Marais, which has two uploaders close in size.
Wasta is the useful control: z6 reports its 360° imagery as entirely pre-2022, and its walk measured a 6.49-year median age.

## Clusters were tried first, and failed

The first analysis *(exploratory, uncommitted: its numbers below trace to no committed JSON)* grouped ~1 km cells holding recent 360° sequence length into connected clusters.
It recovered every reference town, but **one statewide sweep merged most of Connecticut into a single 10,687 km cluster** (uploader `ctroadway360`), swallowing Waterbury.
Any sweep that runs road-to-road between towns does this, so clusters cannot rank towns.
The committed analysis scores each place from its own point instead.

## The score, and its validation against measured walks

For each place, recent-360° sequence length (captured on or after 2024-10-02, two years before the scan) within **2 km** of its point, divided by the disc's 12.57 km².
Sequences are cut into pieces no longer than 0.5 km so length lands where it was driven.

The validation population is every production catalog city with a Mapillary drive walk whose centre lies inside a scanned z6 tile: **n = 1,111**.
Membership is decided by the tiles, not by a bounding box: ten walked cities inside the box sit in no scanned tile (Kodiak, Mexico City and Punta Cana among them), and kept, they would enter the validation as a score of 0 that nothing measured.
The score is taken at the catalog centre while the walk covers the whole frozen grid, so this understates how well the score works for a town-sized disc.
"Good" means walk coverage ≥ 50% of street-km **and** a median covered age ≤ 2 years.

**Spearman ρ between score and walk coverage: 0.666.**

| Score (km/km²) | Walked cities | Median walk coverage | Good (≥ 50%, ≤ 2 yr) |
|---|---|---|---|
| [0, 0.5) | 964 | 0.0% | 2 (0.2%) |
| [0.5, 1.5) | 71 | 17.0% | 0 |
| [1.5, 3) | 36 | 25.4% | 1 (2.8%) |
| [3, 6) | 19 | 45.3% | 4 (21.1%) |
| [6, ∞) | 21 | 58.3% | 7 (33.3%) |

At the candidate threshold of 3 km/km², **40 cities hold 11 of the 14 good ones** (79% recall).
The base rate over all 1,111 is 1.26%, so the threshold concentrates good cities about 22-fold (27.5% vs 1.26%).

Reference towns, score vs walk:

| City | Score | Walk coverage | Median age (yr) |
|---|---|---|---|
| Meridian, ID | 8.05 | 51.0% | 0.11 |
| Honolulu, HI | 6.71 | 69.7% | 1.00 |
| Trotwood, OH | 4.73 | 68.5% | 0.54 |
| Waterbury, CT | 4.11 | 36.3% | 5.36 |
| Laurens, IA | 3.75 | 91.6% | 0.81 |
| Waterville, ME | 1.53 | 30.3% | 0.30 |
| Grand Marais, MN | 1.24 | 45.7% | 0.57 |
| Juneau, AK | 0.54 | 84.2% | 2.36 |
| Richmond, VA | 0.12 | 36.3% | 2.05 |
| Wasta, SD | 0.00 | 56.3% | 6.49 |

Two failure shapes are visible.
**Small towns under-score**: Grand Marais's streets fill much less than the 2 km disc, so its sweep is divided by area it does not have; Laurens is the same shape, and only barely clears 3.
**A city whose centre is quiet under-scores**: Richmond's and Juneau's recent sweeps are away from the catalog centre.
Waterbury is the opposite case: a dense recent sweep (score 4.11) over a walk whose covered imagery is mostly old, because the old imagery still covers more streets.
The score is for ranking what to walk; the walk is the measurement.

## Uploaders are the unit that generalizes

Recent 360° capture in this region comes from **477 uploaders**, and the dense, town-scale sweeps come from a handful.
Top uploaders by recent 360° length (`top_creators_by_recent_pano_km`), with the number of candidate places each dominates:

| Uploader | Recent 360° km | Candidate places | Newest |
|---|---|---|---|
| `marker_geo1` | 40,535 | 31 | 2026-09-16 |
| `rking` | 17,478 | 30 | 2026-08-13 |
| `codgis` | 15,108 | 1 | 2026-09-25 |
| `quickness805` | 13,789 | 1 | 2026-07-05 |
| `ctroadway360` | 9,717 | 5 | 2026-09-29 |
| `mapillary01730` | 9,276 | 7 | 2026-09-24 |
| `Lanka6359` | 7,112 | 8 | 2026-08-10 |
| `hmhtb` | 6,681 | 11 | 2026-06-20 |

`marker_geo1` is Meridian's uploader and `rking` is Trotwood's; between them they dominate 61 of the 161 candidates.
`codgis` (Detroit's city capture, per #406's research) and `quickness805` are large in length but dominate one candidate each, so length alone does not find towns.
Laurens' uploader `GIS_ISG` has a sibling account, `UAS_ISG`; three of their towns are candidates — Fergus Falls, MN (5.38, 2026-04), Delavan Lake, WI (4.08, 2026-08) and Como, WI (3.94, 2025-12) — and none reached the first tranche, which is ranked by score.
The practical consequence: **once one town from an uploader walks well, that uploader's other towns are the next candidates**, which `scripts/mapillary_user_activity.py` (see `mapillary-user-activity.md`) can enumerate exactly.

## Candidates

2,713 GeoNames places (cities500, ≥ 500 people) hold at least 5 km of recent 360° length within 2 km; their score distribution is p10 0.51, p25 0.67, p50 1.23, p75 2.83, p90 6.51 km/km².
A candidate (`candidate_rules`) scores ≥ 3, has a median capture date on or after 2025-01-01, is ≥ 60% one uploader, is more than 10 km from every catalog centre, and is **not inside any catalog city's frozen grid rectangle** — places within 5 km of a stronger candidate are dropped.
That leaves **161**.

The grid-membership test matters: distance to a centre is not membership, since a frozen grid can be 40 km across.
Without it, the thinned list holds 193 places, **37** of them inside a catalog grid, e.g. Lower Pearl City inside Honolulu's grid and Dedham inside a neighbour's (`grid_rule_effect`).
Removing those 37 readmits 5 places that thinning had dropped in their favour, so the list shrinks by only 32 (193 − 37 + 5 = 161); 32 is the net change, not the count removed.
A readmitted place can in turn thin away one of the 156 survivors, so `grid_rule_effect` counts both by place id rather than by subtraction; here none was (`cascade_dropped_once_those_are_removed`: 0), so 5 is exact.
Those places are tracked on the grid, though not walked as towns of their own.

## What was done on production

The first tranche (`tranche_rules`: score ≥ 3.5, median capture ≥ 2025-03-01, ≥ 75% one uploader, ≤ 60,000 people, < 50% on foot, ≥ 8 km apart, at most three towns per uploader, top 25) was written as `mapillary_discovery_cities.csv` in `register_frame.py`'s manifest format.

**Each grid was computed before registering**, with the same four calls `register_frame_city` makes, and the offset to the GeoNames point read.
Two needed fixes, both now recorded in the analysis code:

- **Fond du Lac, WI matched Fond du Lac County** (58.5 × 44.0 km, clamped to 40 × 40 km = 4,000,000 GSV points, 7.7 km off).
  The override `Fond du Lac, Fond du Lac County, Wisconsin, United States` gives 10.6 × 10.0 km, 1.3 km off.
- **`Waipi'o Acres` does not geocode** with its apostrophe; apostrophes and ʻokina are dropped from manifest names (they would also reach `city_id`s and filenames).

The other 23 geocoded 0.0–4.6 km from their GeoNames point.
On 2026-10-02 the tranche was registered on makelab2 (`--overlap-km 5 --notes-label "mapillary discovery screen 2026-10-02"`): **25 new, 0 reused, 0 failed**, all **disabled**, every grid identical to the pre-computation to the metre.
Together they are **3,959,917 GSV grid points** (1,588 km²; largest Apex, NC at 474,512), summed from the registered dimensions in the registration log on makelab2 (`logs/register_mapillary_discovery_2026-10-02.log`).
**All 25 were enabled on 2026-10-02 at 15:20 PDT** with `scheduler enable-city`, 0 failures, which put them on every default channel from that night and enrolled them on the opt-in channels whose screen found imagery: both KartaView channels for all 25, both Panoramax channels for 12.
That is recorded from the project's operating notes for that day, not from a query of the production catalog made for this writeup.

## Tranche 3 (2026-11-05, #441): a re-score, an advance prediction, and street-fitted grids

Offline only: zero Mapillary requests, from the 2026-10-02 z6 scan's cached sequences and a read-only production snapshot exported on 2026-11-05.
Every number in this section traces to [`mapillary-discovery-screen_tranche3_metrics.json`](mapillary-discovery-screen_tranche3_metrics.json) (`generated_by`: `scripts/mapillary_discovery_rescore/`), to the grid record [`mapillary-discovery-screen_tranche3_grids.json`](mapillary-discovery-screen_tranche3_grids.json), or to the registration-geometry record [`mapillary-discovery-screen_tranche3_overlaps.json`](mapillary-discovery-screen_tranche3_overlaps.json), each naming its script in `_about.generated_by` or `generated_by`.
The re-score scripts are committed as re-run on 2026-11-06, with a scoped lint exemption in `pyproject.toml`.
Between the 11-05 run and the commit they gained JSON exports of the numbers they print, `overlaps.py` was added, and one bug was fixed in `tier3.py`'s bootstrap (below); re-running them reproduced the 11-05 ranked record and grid fit byte for byte.

### The re-score

By 2026-11-05, 39 discovery-tranche towns and 1,111 other catalog cities inside the scanned tiles had a Mapillary drive walk.
Five scores were compared against those walks, with "strict" meaning ≥ 50% street-km covered at a median age ≤ 2 years; three of them (`evaluation.by_target`, n = 1,111 non-tranche cities, 14 strict positives):

| Score | Spearman ρ vs walk coverage | Average precision (strict) |
|---|---|---|
| V0, the committed score (recent length in 2 km) | 0.670 | 0.265 |
| V4, age-weighted occupied 250 m cells, best of 1/2/3 km discs | 0.801 | 0.292 |
| V5, V4 × the top uploader's shrunk leave-one-out walk record | 0.796 | 0.469 |

V4 orders cities by coverage better (ρ 0.67 → 0.80), but on the strict bar its precision is unchanged within noise: AP(V4) − AP(V0) = +0.027, and resampling uploaders gives a 95% CI of [−0.129, +0.163] (`ap_diff_vs_V0_uploader_clustered`).
The uploader record is what moves precision, and only suggestively: AP(V5) − AP(V0) = +0.204, but resampling uploaders rather than cities gives a 95% CI of [−0.113, +0.561], which crosses zero.
The 11-05 run of that bootstrap removed only one copy of a resampled city's own outcome from its uploader record, so the other copies leaked into its score and the CI read [−0.045, +0.656]; the committed `record()` removes every copy.
A city-level bootstrap gives a CI that excludes zero, and it is the wrong one to quote: towns from one uploader share their outcome.
V4 is not a fraction and can exceed 1.

**How many towns an uploader has does not predict how they walk** (`uploader_scorecard`, uploaders who dominate ≥ 3 walked cities): `quickness805` 0 strict hits of 31, `ctroadway360` 0 of 21, `nthp_gis` 0 of 19, against `rking` 10 of 34, `marker_geo1` 7 of 15 and `hmhtb` 3 of 4.

### Selection

The ranked record [`mapillary-discovery-screen_tranche3_ranked.csv`](mapillary-discovery-screen_tranche3_ranked.csv) holds the uncatalogued cities500 places with V4 ≥ 0.7, top-uploader share ≥ 0.6, on-foot share < 0.5, median age ≤ 2 years, population ≤ 60,000, in the US or Canada, outside every catalog grid and more than 5 km from its centre, and at least 5 km from every higher-ranked place: 468 places had V4 ≥ 0.7, 189 of them outside the catalog, 120 passed every rule and 105 survived the 5 km thinning (`funnel`).
The tranche is the first 25 in V5 order with **at most 5 per uploader** (marker_geo1 has 35 open towns and rking 28), written as [`mapillary_discovery_cities_tranche3.csv`](../../mapillary_discovery_cities_tranche3.csv) by `scripts/build_mapillary_discovery_tranche3.py`.
Fourteen of the 25 are cities500-only; their GeoNames lines were added verbatim to `data_sources/geonames_supplement.txt`.
Every row was vetted with `vet_manifest_geometry.py` on 2026-11-05 ([`_tranche3_vet.csv`](mapillary-discovery-screen_tranche3_vet.csv)); Live Oak (matched Sutter County's Live Oak, 257 km off) and Elko (the county centroid, 32 km off) needed county-qualified queries, re-vetted the same day ([`_tranche3_vet_retry.csv`](mapillary-discovery-screen_tranche3_vet_retry.csv)), and all 25 then landed 0.0–6.6 km from their GeoNames point.

### Advance prediction, recorded before any tranche-3 town is walked

**The V4 ≥ 0.7 threshold is post hoc.**
It was read off the same 39 screened tranche towns it is now used to predict: among them, V4 ≥ 0.7 gave 20 of 23 strict hits and 23 of 23 at ≥ 50% coverage, against 5 of 16 strict hits below it (`v4_threshold`).
Tranche 3 is its first real test, and every one of its 25 towns is at V4 ≥ 0.7.

At the observed rate (0.870), the expectation is **21.7 strict hits of 25**.
**The threshold is falsified as a selector if fewer than **19** of the 25 meet the strict bar on their first Mapillary drive walk**; at the observed rate that outcome has probability 0.036 (`advance_prediction_tranche3`).
Two reasons it may come in low, stated now rather than after:
the screened tranches were already selected on V0 ≥ 3, while tranche 3 was selected on V4 and V5, so the populations differ;
and among *catalog* cities the same threshold gave only 9 strict hits of 30.
The three re-gridded towns are scored on their fitted grids, since those are what will be walked.

**Note added 2026-12-30: the 20 of 23 was not scored where the screen scores.**
`v4_threshold` took V4 at each town's frozen grid centre, which is known only after geocoding; the screen ranks a place at its GeoNames point, and tranche 3 was selected there.
At the GeoNames points, from the same scan, the same 39 towns give **24 strict hits of 34 at V4 ≥ 0.7, and 27 of 34 at ≥ 50% coverage** (`point_scores.tranches_1_and_2` in [`mapillary-discovery-screen_yield.json`](mapillary-discovery-screen_yield.json)), so the threshold never had the clean 23 of 23 on coverage that the paragraph above suggests.
The prediction and its record are left as written.
The outcome below stands on either basis: the point-scored rate is lower, so it could only have lowered the floor.

### Outcome (2026-11-25): the prediction held, 20 of 25

Every number here traces to [`mapillary-discovery-screen_tranche3_outcome.json`](mapillary-discovery-screen_tranche3_outcome.json) (`generated_by`: `scripts/mapillary_discovery_tranche3_outcome.py`, over a read-only production snapshot labelled `makelab2-prod-9cd70ec-2026-11-25`).
All 25 towns were walked between 2026-11-07 and 2026-11-12, and each had exactly one Mapillary drive walk when the snapshot was taken, so its latest walk is its first (a count read on the catalog host and passed to the script; the snapshot itself holds only the latest walk).

**20 of the 25** met the strict bar, against a falsification line of fewer than 19 and an expectation of 21.7; 22 of the 25 reached 50% coverage.
The five misses, by reason:

- **Coverage under 50%** (`missed_on_coverage`): Delavan, WI (37.8% at 0.94 yr), Longwood, FL (47.3% at 1.99 yr) and Colton, CA (49.6% at 0.29 yr).
- **Age over two years, coverage met** (`missed_on_age_only`): North Tustin, CA (56.3% at 2.03 yr) and Worland, WY (61.9% at 2.06 yr).

The five highest coverages (`towns`): east-palo-alto 95.7%, rio-linda 95.4%, belmont 94.9%, stanford 94.6%, evansdale 92.1%.

What this does and does not show:
the threshold survived the one test it was given, on towns chosen by it;
it says nothing about places BELOW 0.7, since none was walked, so the selector's recall is as unmeasured as before;
and one clean tranche at 20 of 25 does not separate the observed 0.87 rate from, say, 0.75.
Delavan is the caution for anything picked by uploader alone: the ranked record names its top uploader as `GIS_ISG`, the account whose Laurens sweep is this screen's reference, and it walked at 37.8%.

### Grids fitted to the streets

Registration sizes a grid from the geocoded boundary.
Three of the vetted boundaries are mostly empty ground, so their grids were refitted from the streets inside them (the map: [`mapillary-discovery-screen_tranche3_grids.png`](mapillary-discovery-screen_tranche3_grids.png)):

| Town | Vetted grid | Fitted grid | Town's local streets inside | GSV points | Mapillary tiles |
|---|---|---|---|---|---|
| Kuna, ID | 16.9 × 14.7 km | 4.9 × 5.7 km | 67% | 622,420 → 69,825 | 99 → 16 |
| Magna, UT | 16.7 × 14.6 km | 4.5 × 4.1 km | 96% | 608,052 → 46,124 | 80 → 12 |
| Carmel-by-the-Sea, CA | 9.6 × 4.0 km | 2.1 × 2.9 km | 100% | 96,264 → 15,224 | 18 → 6 |

The rule: take the municipal polygon (Nominatim), rasterize the Census TIGER 2024 local streets (MTFCC S1400) inside it onto 200 m cells, keep the cells holding at least 0.3 km of street, join them into clusters allowing a one-cell gap, keep the **largest** cluster by street length, and draw its bounding rectangle plus 250 m.
The uploader's recent sweep is drawn on the map as a check and was **not** an input, so the fitted grids do not inflate the coverage these towns will be scored on.

- **The rule changed after a look.**
  The first version also kept any cluster holding at least 2% of the town's streets.
  Under it Kuna came out 16,500 × 9,300 m (three clusters); the rule was changed to the largest cluster only after looking at a map that also showed the imagery.
  Magna and Carmel came out the same under both versions.
  The variable `KEEP` in `fit_grids.py` is the first version's threshold and is now unused; the first-version sizes are re-derivable by keeping every cluster at or above it, and were re-derived that way in the PR #457 review rather than recorded on 11-05.
- **Kuna leaves out a third of its streets**: its eastern annexed land holds about a third of the municipal street length, thinly spread across farmland; including it returns the grid to near the vetted, mostly empty rectangle.
- **Magna and Carmel** were mostly lake flats and ocean.
- **TIGER, not OpenStreetMap.**
  Overpass (`overpass.kumi.systems`, from a laptop) failed three times that day, so the streets are TIGER's.
  The road walks will use OSM; for drawing a rectangle around a town the two should agree closely, but they were not compared.

The table's GSV figures are the fit record's area count (W × H / 400 m²), which runs under the scheduler's lattice count, (W/20 + 1)(H/20 + 1), by 0.2–0.3% on the vetted grids and 0.8–1.6% on the small fitted ones.
In lattice counts (`overlaps.json`, `gsv_lattice_points`), with the fits the tranche is 1,951,348 GSV grid points and 368 Mapillary z14 tiles, down from 3,147,831 and 531 on the vetted grids; the runbook in `docs/operations.md` has the per-night split.

### Overlaps with grids already tracked

Measured on the registration grids (fitted for the three above) against the 2026-11-05 catalog snapshot (`catalog_overlaps`): Magna's fitted grid lies 69% inside West Valley City's and 39% inside Salt Lake City's, Rio Linda's 47% inside Sacramento's, White City's 17% inside Cottonwood Heights', and four more overlap a neighbour by 1–7% (Fair Oaks with Orangevale, Royal Kunia with Honolulu, Delavan with tranche 2's Delavan Lake, Belmont with Foster City).
Overlap is allowed, but each grid is its own census: none of these shares its neighbour's Mapillary tile downloads, because the census cache keys on geometry.

## Tranche 4 (2026-11-19): six places from one uploader's sweep, unscreened

A curated batch, not a ranked one, and the least-evidenced tranche so far.
Tranche 2 admitted three of `GIS_ISG`'s towns by operator exception (Fergus Falls, Delavan Lake, Como) and tranche 3 ranked two more (Delavan, Pell Lake).
On 2026-11-19 a finer time-windowed sweep of that one account's uploads was read for places where a whole town, not a corridor, had been driven.
Six of the places it named were not in the catalog, and all six are in `mapillary_discovery_cities_tranche4.csv`:

| Place | Capture window, as the sweep reported it | Why it is here |
|---|---|---|
| Beaver Dam, WI | 2026-08-20 | whole town, one day |
| Lake Geneva, Williams Bay, Genoa City, Walworth, WI | 2025-12-02 to 12-03 | the Walworth County drive that also covered Delavan |
| Duluth, MN | 2025-10-20 to 10-31 | **parts only**; included by the owner's decision, not on the sweep's evidence |

**What is NOT established, and why this section quotes no image counts.**
The capture windows above are the sweep's own report and have no committed record either; they are kept because they are why each place was picked, and are not a measurement of this writeup's.
The sweep's raw output and its script are not committed and were not re-run for this batch, so its per-place image counts (lower bounds: some time windows hit the API's 2,000-image page limit) are deliberately left out rather than quoted without a committed record.
None of the six has had a two-way-pass check, a street-coverage estimate or a capture-gap check.
Whether these were driven in both directions is unknown, and Laurens' walk result is no guide to it.
Unlike tranche 3 there is no score, so no advance prediction is recorded; each town's first Mapillary road walk is the measurement, and a low one is an expected outcome for Duluth in particular.

### Geometry and price

Vetted on 2026-11-19 with `scripts/vet_manifest_geometry.py` (Nominatim only): [`mapillary-discovery-screen_tranche4_vet.csv`](mapillary-discovery-screen_tranche4_vet.csv), and [`mapillary-discovery-screen_tranche4_vet_retry.csv`](mapillary-discovery-screen_tranche4_vet_retry.csv) for Walworth.
Its bare query resolved 16 km from the GeoNames point, a second try, "Village of Walworth, Wisconsin, United States", resolved 20 km off (the retry file's failed row, whose query the tool does not record), and the county-qualified query resolved 1.0 km off.
All six resolved on an administrative boundary, 0.4–2.1 km from their GeoNames points, none flagged.
One collection of all six is 2,238,953 GSV grid points and 388 Mapillary z14 tiles, of which Duluth's 29.1 x 25.7 km grid is 1,873,872 points and 306 tiles: 84% and 79% of the batch.
Duluth's grid is the bounding rectangle of its municipal boundary; it was not street-fitted, because where the driven parts lie is exactly what is unknown.
That rectangle spans latitude 46.65 to 46.88 and longitude -92.30 to -91.92, so it contains Superior, Wisconsin (GeoNames 46.72077, -92.10408, population 26,579), a separate city in another state.
Duluth's grid coverage and its walk's street-km denominator will therefore both include Superior, and a low Mapillary figure for "Duluth" may be Superior's streets.

### Overlaps with grids already tracked

From [`mapillary-discovery-screen_tranche4_overlaps.json`](mapillary-discovery-screen_tranche4_overlaps.json) (`generated_by`: `scripts/mapillary_discovery_rescore/overlaps_tranche4.py`), against the 2026-11-05 catalog snapshot plus tranche 3's registration grids as vetted (that snapshot predates tranche 3, so Pell Lake's grid here is its vetted one, not read back from production):
5.7% of Lake Geneva's grid lies inside Como's and 11.3% of Genoa City's inside Pell Lake's; the other four overlap nothing.
The nearest catalog centre to any row is Como's, 4.61 km from Lake Geneva's GeoNames point, which is why the runbook registers at `--overlap-km 3`.
That catalog omits the two cities registered between 2026-11-05 and 2026-11-19 outside tranche 3 (neither in Wisconsin or Minnesota), so the production dry run is the authoritative reuse check.

## Yield by tranche (2026-12-30, #441)

What each discovery tranche's first Mapillary drive walk found.
Strict is the bar used throughout: at least 50% of street-km covered by 360° imagery, at a median age of at most two years.

| Tranche | Selected | Walked | ≥ 50% covered | Strict |
|---|---|---|---|---|
| 1 | 2026-10-02 | 25 | 21 | 21 |
| 2 | 2026-10-04 and 10-05 | 14 | 7 | 4 |
| 3 | 2026-11-05 | 25 | 22 | 20 |
| 4 | 2026-11-19, curated, unscored | 6 | 0 | 0 |
| Europe 1, small places | 2026-11-25 | 20 | 19 | 17 |
| Europe 1, large places | 2026-11-25 | 5 | 2 | 2 |
| All |  | 95 | 71 | 64 |

Tranches 1, 2 and 4, and every number in this section without another link, are in or counted from [`mapillary-discovery-screen_yield.json`](mapillary-discovery-screen_yield.json) (`generated_by`: `scripts/mapillary_discovery_tranche3_outcome.py --yield-record`, over read-only production snapshots of 2026-10-02 and 2026-12-16; zero requests).
Tranche 3 is from [its outcome record](mapillary-discovery-screen_tranche3_outcome.json) and Europe 1 from [its own](mapillary-europe-screen_tranche1_outcome.json).

**"First walk" is counted for tranche 3 and Europe 1 and inferred for the other three.**
A snapshot holds only each city's latest walk.
For tranches 1, 2 and 4 nobody counted walks on the catalog host; each town was unwalked in one snapshot and its latest walk is dated within a week of it (`first_walk_basis`).
The script refuses a snapshot whose walks fall outside those dates.

**#441's table gives tranche 2 as 8 of 13; it is 7 of 14.**
The issue's count appears to be a slip: the re-score's own pooled count of tranches 1 and 2 (`v4_threshold`: 39 towns, 28 at ≥ 50%, 25 strict), made from an earlier snapshot, leaves tranche 2 the same 14, 7 and 4.

### Against walking the cities already tracked

#441 starts from the claim that walking cities already in the catalog has stopped producing sites.
Between the two snapshots, leaving out every discovery town (`catalog_outside_discovery`):

- **695 of the 1,223 cities already walked were walked again, and none became strict.**
  One stopped being strict (Montpelier, VT) and one newly reached 50% (San Francisco).
- **17 cities got a first walk**, having been added for other reasons: 4 reached 50% and 1 is strict (Waterloo, IA).
- The stock of strict cities was 15 on both dates, but not the same 15.
- An earlier hand-made list, `mapillary_360_cities.csv`, has 3 of its 14 cities at ≥ 50% and none strict at their latest walk; it overlaps the 17.

On 2026-12-16, 64 of the catalog's 79 strict cities were discovery towns (the 64 above and the stock of 15).
That says where the strict cities came from, and is not a comparison of rates: the screen leaves out places inside catalog grids, catalog cities are read at their latest walk and can age out, and discovery towns are read at their first.
#441's row for the 09-26 to 09-30 backlog walks is not carried over, because the snapshots cannot separate its first walks from its re-walks.

### Tranche 2's misses

**Nothing known before registration separates tranche 2's hits from its misses, and 14 towns are too few to establish that anything does.**
Seven towns missed on coverage (8.8% to 34.3%): Atwater, Buffalo, Fergus Falls, Keene, Phoenixville, Reno and Toms River.
Three met coverage and missed on age alone: Woodland (2.03 years), Galesburg (2.39) and Payson (4.18).
Why those three read old after a recent sweep is unknown.
From the [tranche-2 record](mapillary-discovery-screen_tranche2.csv)'s scores, uploaders and populations:

- **Score.** Reno missed at 10.3 km/km², the second-highest score in the tranche, and Como hit at 3.9, the second-lowest.
  V4 would not have avoided the misses either: 11 of the 14 are at V4 ≥ 0.7 at their GeoNames points, and of those 6 reached 50% and 3 are strict (`point_scores.tranche2`).
- **Uploader.** The eight towns from uploaders with more than one town in the tranche (`marker_geo1`, `rking`, and `GIS_ISG` with its sibling `UAS_ISG`) reached 50% in 6 cases, the six from single-town uploaders in 1.
  That grouping was made after the walks, and towns that share an uploader are not independent.
- **Place size.** Of the four places over 60,000 people, Tracy and Perris hit both bars, and Reno and Toms River missed on coverage.

Tranche 2 differs from tranche 1 in several ways at once, which these data cannot separate: lower scores (3.5 to 13.3, against 7.4 to 17.4 for the 24 tranche-1 towns in the candidate record), four places above tranche 1's population cap, and three rows admitted by operator exception.

**The scorer is close to untested on large places.**
Europe 1's large arm, 100,000 people or more, is 2 of 5, and tranche 2's four places over 60,000 are 2 of 4.
Tranches 1 and 3 were capped at 60,000, and tranche 4's one larger place, Duluth, was not scored.

## Should the screen run on a schedule? Recommended no; decided yes (2026-12-30, #383, #441)

**Decision: yes.**
The maintainer chose scheduled scans over the recommendation below.
What was built is a job on a Windows desktop (moved from a laptop on 2026-12-31, before it had run), not a `screen-provider mapillary`: `scripts/mapillary_discovery_scheduled.py`, run daily in WSL by Task Scheduler ([`deploy/windows/`](../../deploy/windows/README.md)), scans the US and Europe frames when each one's newest list is 28 days old, compares the new list with every earlier one, opens a report, and can store each round in a private repository.
It makes no request from the production address, and it registers, enables and collects nothing.
Why not production is in [`docs/provider-access.md`](../provider-access.md), "The scheduled discovery scan runs from a desktop".
Reason 1 below still holds: the scan was never the expensive step, and everything after it stays manual.

**What had been recommended: no, not now.**
The recommendation was to keep the committed collector and scorer as an on-demand laptop scan, and to scan again before building a tranche's manifest if the last scan was more than about 90 days old.
The 90 days was a judgment, not a measurement, and it no longer applies: the job's own cadence replaces it for the US and Europe.

The reasons given, most durable first:

1. **The scan is the cheap step.**
   One US pass is 97 z6 tiles (325.6 MB) plus 34 to 89 uploader lookups ([`_round3_us_metrics.json`](mapillary-discovery-round3_us_metrics.json), and "Requests, pacing and the per-IP question" above); Europe is 104 tiles.
   Fetching took 3.8 minutes for the US frame and 4.2 for round 3's 125 tiles, decoding a frame for the first time 80 s (US, 2026-12-16) and 113 s (Europe, 2026-11-25), and re-scoring from the decoded samples 15 to 44 s (from those scans' logs and re-scores; this replaces an earlier figure of about 25 minutes, which had not been re-measured).
   Selecting, vetting, fixing grids and enabling stay manual whether or not a timer runs the scan.
2. **Ranked places are already waiting.**
   [Round 3](mapillary-discovery-round3.md) lists 128 places that pass every rule and draws 25 of them; none was in the catalog on 2026-12-16.
3. **The list grew slowly over the one interval measured.**
   The US re-scan 75 days after the first listed 32 places the 2026-11-05 list did not have, but only **19 had newly reached V4 ≥ 0.7**: about 1.8 a week, or 20% of the re-scan's 93 US places.
   The other 13 were already there in the first scan, and 8 of those are over 60,000 people, which the earlier list's population cap excluded (`point_scores.round3_us_places_not_listed_2026_11_05`).
   Tranches 1 to 4 drew 70 places in the first seven weeks of that interval; one interval cannot show whether either rate is typical.
4. **A laptop run gives the same list without adding load to the production address.**
   All 678 requests of the four scans so far returned 200 (195 here, 198 for Europe, 131 and 154 in round 3), none of them from the production host.
   On production, one US pass would be 97 of the tile pool's 1,200 requests a night (8%), or 1.3% of its six-night week; under the 1,500 that #495 proposes, 6.5% and 1.1%.
   What Mapillary's undocumented per-IP limit counts is unknown (#444).

The recommendation added that a scheduled screen would also need a vendored cities500, a second host for the lookups, a published artifact with a reader, and a timer clear of the nightly batch, the tile CDN's rest day and the Panoramax screen.
That list described a screen on production; the desktop job needs none of it.

As of 2026-12-30, registering round 3 was itself waiting on #495.
The recommendation does not depend on that: if #495 is deployed the pool cost falls, and once round 3 is registered 103 of the 128 ranked places still wait.

## Caveats

- **Screening signal, never coverage.** z6 geometry is simplified, so lengths are approximate, and length says nothing about which streets were driven. A walk is the only measurement.
- **The validation is not a random sample.** The catalog over-represents places already suspected of good Mapillary coverage (Project Sidewalk cities, two earlier 360° searches), which flatters the precision figures and understates the base rate.
- **The 2 km disc fits a town, not a city.** Large places are scored on their core only, small ones are penalized for area they do not have.
- **"Recent" is a fixed cutoff** (2024-10-02); a re-run later must move it, or old sweeps age into the score.
- **cities500 was downloaded on the day**, not vendored; `data_sources/` holds only cities15000, which omits towns like Laurens.
  The scheduled scan reads a local copy too, which it never downloads and git never holds.
- **The validation's walk table is a production snapshot**, label `makelab2-prod-f1885f5`, exported read-only.
- **Uploader identities are what the Graph API returns** for one sample image each; nothing here establishes who an account belongs to.

## Replicate

```bash
# raw outputs go to gitignored experiments/, never data/
curl -sSO https://download.geonames.org/export/dump/cities500.zip && unzip cities500.zip -d experiments/mapillary-discovery-383
python scripts/mapillary_discovery_collect.py scan --out-dir experiments/mapillary-discovery-383
python scripts/mapillary_discovery_collect.py calibrate --out-dir experiments/mapillary-discovery-383 --zooms 6,10 \
    --town laurens--iowa=42.8468,-94.8515 --town grand-marais--minnesota=47.7588,-90.3401 \
    --town waterville--maine=44.5433,-69.6628 --town trotwood--ohio=39.7972,-84.3113 \
    --town meridian--idaho=43.6085,-116.3923 --town waterbury--connecticut=41.5538,-73.044 \
    --town wasta--south-dakota=44.0694,-102.4459 --town richmond--virginia=37.5248,-77.4933
# read-only catalog export, run on production (every city's centre and grid, and its latest Mapillary drive walk)
python scripts/mapillary_discovery_collect.py catalog-snapshot --db data/streetscape_tracker.db --out prod_snapshot.csv
#   copied to experiments/mapillary-discovery-383/prod/prod_snapshot.csv
#   (the 2026-10-02 export ran these same two queries by hand, before the subcommand existed)
python scripts/mapillary_discovery_analyze.py ...   # exact arguments: metrics _about.generated_by
python scripts/mapillary_discovery_collect.py resolve-creators --out-dir experiments/mapillary-discovery-383 \
    --ids-from docs/experiments/mapillary-discovery-screen_candidates.csv:top_creator:200
python scripts/mapillary_discovery_analyze.py ...   # again, to attach usernames
python scripts/mapillary_discovery_tranche3_outcome.py --yield-record ...   # the yield section; exact arguments: _yield.json _about.generated_by
```

`tests/test_mapillary_discovery.py` pins the sampling frame (97 tiles), the y-up tile-coordinate mapping, length conservation through sample splitting, the disc membership and weighted median of the score, grid-rectangle membership, the manifest's name and geocode overrides, every candidate and tranche rule where `apply_rules` applies it, the validation population's tile membership (tile edges, zero-sample cities, walked cities only, and the "good" thresholds), `grid_rule_effect`'s counts under a thinning cascade, the analyzer's refusal of a scan that stopped early and `collect scan` recording that stop, strict JSON with NaN as null, and the fetcher's stop rules and request cap.

Related: #383 (this screen), #406 (the 2026-10-01 web-research pass that preceded it), `mapillary-user-activity.md` (per-uploader enumeration), `mapillary-image-quality.md` (why `quality_score` ranks against on-foot imagery, and so is not used here).
