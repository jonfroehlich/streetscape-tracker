# Discovery round 3: a US re-scan, seven new regions, and a 25-place tranche

Measured 2026-12-16 from a laptop (#503).
**Record:**
[`_us_metrics.json`](mapillary-discovery-round3_us_metrics.json) and [`_world_metrics.json`](mapillary-discovery-round3_world_metrics.json) (each scan's funnel, validation and collection, `generated_by` `scripts/mapillary_discovery_score.py`),
[`_us_ranked.csv`](mapillary-discovery-round3_us_ranked.csv) and [`_world_ranked.csv`](mapillary-discovery-round3_world_ranked.csv) (the ranked places),
[`_world_validation.csv`](mapillary-discovery-round3_world_validation.csv) (the world scan's walked catalog cities and their scores, the scorer's `validation.csv` verbatim),
[`_metrics.json`](mapillary-discovery-round3_metrics.json) (the tranche, its prediction, fixed grids and price, `generated_by` `scripts/build_mapillary_discovery_round3.py`),
[`_vet.csv`](mapillary-discovery-round3_vet.csv) (vetting),
and [`_panoramax_layer.json`](mapillary-discovery-round3_panoramax_layer.json) (`generated_by` `scripts/panoramax_world_screen_compare.py`).
Instrument: the Mapillary discovery screen of [`mapillary-discovery-screen.md`](mapillary-discovery-screen.md) and [`mapillary-europe-screen.md`](mapillary-europe-screen.md), unchanged.

## Verdict

**The screen found 128 uncatalogued places that pass every rule: 93 in the US and 35 in ten other countries.**
A 25-place tranche is drawn from them: 15 US places, which carry an advance prediction, and 10 international places, which are exploratory.
Eight rows are registered on a fixed 6 × 6 km grid rather than their vetted geometry, which brings one collection of the tranche to **635 Mapillary z14 tiles** and 3,789,683 GSV grid points.
Nothing is registered by this writeup: on 2026-12-16 registration waited on the production Mapillary tile pool, whose due backlog was growing.
Since 2026-12-31 it waits on the twice-a-year refresh instead, which empties that backlog; the steps are in [`operations.md`](../operations.md), "Deploying the twice-a-year refresh".

## The question

Earlier screens found the catalog's best open 360° cities, and their candidates are largely registered.
Two things could hold more: sweeps uploaded in the US since the 2026-10-02 scan, and regions never scanned at all.
The score had by then been tested out of sample twice, so a fresh scan could be selected on with a stated expectation.

## What ran

Before any request, Mapillary's API documentation and forum were re-read: nothing about the tile API had changed since 2026-11-25 (the documented tile limit is still 50,000 a day per app, and staff still describe an undocumented per-IP layer).
Every request used the discovery app's token from a home network, never the production host, at the collectors' unchanged pacing.

| Scan | Regions | z6 tiles | Graph lookups | Statuses |
|---|---|---|---|---|
| US re-scan | the 2026-10-02 frame (`REGIONS`) | 97 | 34 | all 200 |
| New regions | Japan, Mexico, New Zealand, south-east Australia, southern South America, Taiwan, Turkey (`ROUND3_REGIONS`) | 125 | 29 | all 200 |

The tiles decoded to 3,071,853 and 2,662,011 sequence rows.
No z6-versus-z10 recall calibration was run this round: it was measured on 16 towns in the US and Europe, and is not measured in the new regions.

## Validation against walked catalog cities

From each metrics file's `validation`:

| Scan | Walked catalog cities in the tiles | Spearman V4 vs walk coverage | At V4 ≥ 0.7: strict hits | Below 0.7: strict hits |
|---|---|---|---|---|
| US | 1,182 | 0.832 | 45 of 73 | 14 of 1,109 |
| New regions | 248 | 0.798 | 3 of 7 | 4 of 241 |

222 of the new regions' 248 walked catalog cities are US cities the Mexico box's tiles reach (`world_scan_validation_by_country`, counted from `_world_validation.csv`).
The other 26 are Chile 4, Mexico 4, Australia 3, New Zealand 3, Brazil 2, Israel 2, South Korea 2, Taiwan 2, Turkey 2, Greece 1 and Lebanon 1, and none is in Japan, so that row says little about Japan, Brazil or Israel.

## Candidates

From each `funnel`: the US scan scored 27,284 places, 472 at V4 ≥ 0.7, 95 passing every rule after thinning; the new regions scored 47,412, 186 at V4 ≥ 0.7, 49 after thinning.
The world scan's list includes 16 US places that the US scan also lists (`record.in_both_scans`), so the merged record holds 128 places (`record.merged_rows`), by country (`merged_by_country`): US 93, Brazil 7, Israel 6, Japan 6, Greece 4, Chile 3, Mexico 3, Canada 2, Taiwan 2, Bulgaria 1, Turkey 1.
Of the 93 US places, 61 were already in the 2026-11-05 re-score's list (`us_rows_listed_2026_11_05`), so 32 are new.

## The tranche

[`mapillary_discovery_cities_round3.csv`](../../mapillary_discovery_cities_round3.csv) is written by `scripts/build_mapillary_discovery_round3.py` from the two ranked records.
The record is the US scan's rows, then the world scan's rows not already listed, stably sorted by V4; a tie keeps scan order, which is why Mexia, TX (US scan) is the 15th US place and New London, WI, tied with it at 0.935, is not.
Two arms, places under 100,000 people, at most two per top uploader across both arms:

- **US (15 places, the arm the prediction covers):** Mount Vernon NY, Rancho Cordova CA, Altadena CA, Redwood City CA, Galveston TX, Conway AR, Albert Lea MN, Closter NJ, Lincoln CA, Eldorado IL, Jefferson City TN, Saint Johns MI, Concord MA, Arcata CA, Mexia TX.
  13 uploaders; 10 of the 15 belong to an uploader with a walked catalog city (`us_arm_with_an_uploader_record`).
- **International (10 places, exploratory):** Raanana and Kafr Qara (Israel), Cambui, Palmeira das Missoes, Tupancireta and Centenario do Sul (Brazil), Winkler and New Glasgow (Canada), Atarasquillo (Mexico), Anamizu (Japan).
  One has an uploader with a walked catalog city (`intl_arm_with_an_uploader_record`): Raanana's, with one walked city and no strict hit.
  An uploader's record counts only the walked catalog cities inside that scan's own tiles, so it is scan-scoped: rking reads 39 walked cities (13 strict) in the US scan and 9 (2 strict) in the world scan, and a place in both scans takes the US scan's row.
  Canada falls here because the arms split on the US, not on the frame the score was tested in.

Two names depart from GeoNames' ASCII names so no apostrophe reaches a city id: Ra'anana is `Raanana` and Kafr Qari' is `Kafr Qara`.
Eight rows are too small for `cities15000` and are joined from `data_sources/geonames_supplement.txt`.

### Advance prediction

Written before any place is registered (`advance_prediction_us_arm`).
The rate pools the two out-of-sample tests of V4 ≥ 0.7: tranche 3, 20 of 25, and the first European tranche's small arm, 17 of 20 — 37 of 45 (0.822).
At that rate 15 places give 12.3 expected strict hits, and "the screen's rate holds on a fresh US scan" is **falsified below 10 strict hits** on the US arm's first Mapillary drive walks (the largest count whose lower tail is at most 5%; the tail below 10 is 0.037).
Strict is the same bar as everywhere here: at least 50% of street-km covered by 360° imagery at a median age of at most two years.
No prediction is made for the international arm: one uploader there has a record, of one walked city that missed the strict bar, and the score is untested outside the US and Europe.

### Vetting and the fixed grids

`scripts/vet_manifest_geometry.py` geocoded every row on 2026-12-16 ([`_vet.csv`](mapillary-discovery-round3_vet.csv)).
It refused one row, gave six a grid with a side over 15 km (no other row's side exceeds 14.6 km), and matched Atarasquillo to a village 6.0 km off whose grid does not contain the GeoNames point the score measured (every other vetted grid holds its point with more than 1.2 km to spare, the six oversized ones with more than 5 km):

| Place | Vetted | Reason |
|---|---|---|
| Galveston, TX | 40 × 40 km | boundary 84.2 × 66.7 km, capped |
| Palmeira das Missoes, BR | 40 × 40 km | municipality 51.5 × 55.7 km, capped, 6.9 km off |
| Anamizu, JP | 38.0 × 15.6 km | town area, 9.1 km off |
| Atarasquillo, MX | 4.2 × 4.4 km | a village 6.0 km off; the scored point lies outside the grid on both axes (about 2.1 km south and east of its edges), about 3.0 km from the grid's nearest corner |
| Centenario do Sul, BR | 18.2 × 30.2 km | municipality around a town of 11,000 |
| Cambui, BR | 22.3 × 22.1 km | municipality around a town of 30,000 |
| Conway, AR | 18.7 × 16.3 km | city limits |
| Tupancireta, BR | refused | geocoded 19 km off the town |

Each is registered on a 6 × 6 km square centred on its GeoNames point (`fixed_grids`): the largest disc V4 scores, so the grid measures what the score predicted.
As with the first European tranche's district rows, the runbook stamps each with `scripts/resize_city.py` after the boundary audit.
One collection of the whole tranche is then 635 Mapillary z14 tiles, 3,789,683 GSV grid points, 750,592 GSV walk samples (the area proxy), 2,068 Panoramax z15 tiles and 1,652 KartaView requests (`tranche_price`): 132 tiles on the 8 squares and 503 on the 17 vetted grids kept (`price_breakdown`).
As vetted, the 24 rows vetting priced would cost 1,751 tiles and 15,980,690 points; the refused row has no vetted price.

## Panoramax: the world re-screen

The 2026-10-01 Panoramax world screen ([`panoramax-world-screen.md`](panoramax-world-screen.md)) was re-run over its identical 235-tile plan: complete, no refusal.
**Its 360° signal grew and its sparse flat cells vanished** (`_panoramax_layer.json`):

- 360° pictures in the hexagons rose from 51,980,094 to 54,906,293 (+5.6%); all pictures from 116,562,471 to 120,994,404.
- The layer returned 164,427 hexagons against 261,913: 102,330 present on 2026-10-01 are gone, 4,844 are new.
  The gone ones held 548,750 pictures (a median of 4 each) and only 391 of them any 360° picture, so they are almost all sparse, flat-only cells.
- 12 tiles that answered 200 on 2026-10-01 now answer 204 (empty): 46 empty tiles against 34.

**Flagged, unexplained:** nothing in Panoramax's documentation describes the change, and whether it is a display threshold or deleted pictures is unknown.
It matters to the weekly growth screen (#316), whose flat-imagery bounds read the same layer: a city whose only Panoramax imagery was a few flat pictures may now screen as empty.
The 360° candidates of [`panoramax-world-screen.md`](panoramax-world-screen.md), and the vetted `panoramax_360_cities.csv`, are unaffected; those 40 cities are this round's next registration batch, after this tranche.

## Caveats

- **Screening signal, never coverage.** A road walk is the only measurement.
- **The fixed grids are squares, not towns.** A 6 × 6 km square around a GeoNames point can cut a town or hold farmland; it is what the score saw, not what the municipality is.
- **The US arm repeats uploaders the score has rewarded before** (rking, marker_geo1): a hit there is partly a repeat of their record, and the prediction's rate already contains it.
- **Population 0 is GeoNames' missing value**, so a place with it joins neither arm (`rules.population_0`); the one such place in the record, Gaziemir, ranked too low to be selected either way.
- **The prod snapshot** is the catalog of 2026-12-16 (`makelab2`, commit `87d7aed`), exported read-only.

## Replicate

```bash
# raw outputs go to gitignored experiments/, never data/
E=experiments/mapillary-discovery-503
python scripts/mapillary_discovery_collect.py fetch --out-dir $E/round3 --regions japan mexico new_zealand se_australia south_south_america taiwan turkey --max-requests 130 --seed 503
python scripts/mapillary_discovery_collect.py fetch --out-dir $E/us --regions conus_scanada se_alaska anchorage_fairbanks hawaii --max-requests 100 --seed 503
# read-only catalog export, run on production and captured locally
python scripts/mapillary_discovery_collect.py catalog-snapshot --db data/streetscape_tracker.db --out /dev/stdout > $E/prod_snapshot_2026-12-16.csv
# cities500.txt is the GeoNames download of 2026-10-02, kept from #383's round
# first score: numeric uploader ids, which the next step resolves (zero requests)
python scripts/mapillary_discovery_score.py --raw-dir $E/round3 --places experiments/mapillary-discovery-383/cities500.txt --prod-snapshot $E/prod_snapshot_2026-12-16.csv --scan-date 2026-12-16 --out-dir $E/round3/score
python scripts/mapillary_discovery_score.py --raw-dir $E/us --places experiments/mapillary-discovery-383/cities500.txt --prod-snapshot $E/prod_snapshot_2026-12-16.csv --scan-date 2026-12-16 --out-dir $E/us/score
# network: Mapillary's graph API, writing each scan's creators.json
python scripts/mapillary_discovery_collect.py resolve-creators --out-dir $E/round3 --max-requests 35 --ids-from $E/round3/score/places_ranked.csv:user:49
python scripts/mapillary_discovery_collect.py resolve-creators --out-dir $E/us --max-requests 40 --ids-from $E/us/score/places_ranked.csv:user:95
# second score, with usernames: these are the runs each metrics file's _about.generated_by names
python scripts/mapillary_discovery_score.py --raw-dir $E/round3 --places experiments/mapillary-discovery-383/cities500.txt --prod-snapshot $E/prod_snapshot_2026-12-16.csv --scan-date 2026-12-16 --creators $E/round3/creators.json --out-dir $E/round3/score
python scripts/mapillary_discovery_score.py --raw-dir $E/us --places experiments/mapillary-discovery-383/cities500.txt --prod-snapshot $E/prod_snapshot_2026-12-16.csv --scan-date 2026-12-16 --creators $E/us/creators.json --out-dir $E/us/score
# the committed records are byte-identical copies of the second score's outputs
cp $E/us/score/places_ranked.csv docs/experiments/mapillary-discovery-round3_us_ranked.csv
cp $E/us/score/metrics.json docs/experiments/mapillary-discovery-round3_us_metrics.json
cp $E/round3/score/places_ranked.csv docs/experiments/mapillary-discovery-round3_world_ranked.csv
cp $E/round3/score/metrics.json docs/experiments/mapillary-discovery-round3_world_metrics.json
cp $E/round3/score/validation.csv docs/experiments/mapillary-discovery-round3_world_validation.csv
# vetting reads the manifest and the full build reads vetting, so the manifest comes first
python scripts/build_mapillary_discovery_round3.py --first-pass
# network: Nominatim, laptop only
python scripts/vet_manifest_geometry.py --manifest mapillary_discovery_cities_round3.csv --max-center-km 10 --csv docs/experiments/mapillary-discovery-round3_vet.csv
python scripts/build_mapillary_discovery_round3.py
python scripts/panoramax_world_screen_collect.py --raw-dir $E/panoramax-world-2026-12-16 --execute
python scripts/panoramax_world_screen_compare.py --before experiments/candidate-360-cities-2026-10-01 --after $E/panoramax-world-2026-12-16 --out docs/experiments/mapillary-discovery-round3_panoramax_layer.json
```

Related: `mapillary-discovery-screen.md` (the instrument and tranches 1–3), `mapillary-europe-screen.md` (the first European tranche and its outcome), `panoramax-world-screen.md`.
