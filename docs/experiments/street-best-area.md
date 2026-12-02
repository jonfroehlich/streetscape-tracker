# The largest ≥ 90%-covered square of a road walk (issue #493)

Every number here is read from [`street-best-area_metrics.json`](street-best-area_metrics.json) or [`street-best-area_walks.csv`](street-best-area_walks.csv) beside this file.
Both were written by `scripts/street_best_area_analyze.py` at commit `d7cdc163a745f72c9d0f658d3a50186269d7b115` (the file's `_about.code_commit`), whose `generated_by` line is in the metrics file.
The definition itself is `streetscape_street_analyzer/best_area.py`, described in [`docs/street-coverage.md`](../street-coverage.md#the-largest--90-covered-square-of-a-walk-issue-493).

## The question

Whole-city street coverage hides a city whose imagery covers a compact, deployment-sized area almost completely while the rest of the city is thin.
Uploaders drive cores, corridors and their own neighbourhoods, so a city at 35% street-km coverage can contain a 3 × 3 km area at 99%.
The statistic asks, per walk: **what is the largest square, stepped 2, 3, 4, 5 and 6 km, that holds at least 10 km of non-motorway street per km² and is at least 90% covered by street-km-weighted 360° coverage — and how old is its imagery?**
6 km is a cap, read as "6+ km".
Freshness is reported beside the square, not used to choose it.

This writeup answers whether the definition, as frozen, gives a usable distribution on production, how sensitive it is to its three parameters, and how it compares with the issue's pilot.
It is the parameter read the issue requires before the statistic is cataloged (#493's later PRs); nothing here is stored or published.

## What was run

- **Population.** The latest `drive` walk of every (city, provider) in the production catalog: 3,978 walks, one row per pair (no city appears twice for a provider).
  `all_public` walks were not read; the density floor was calibrated on `drive`.
- **Catalog.** The dated backup `streetscape_tracker.db.2026-12-02.backup` (schema `user_version` 22), opened `mode=ro&immutable=1`, never the live catalog.
  The backup's header is in WAL mode, which is why the script refuses such a file without `--immutable`: a plain `mode=ro` reader would create `-wal`/`-shm` beside it.
- **Artifacts.** Each walk's `_coverage.json.gz` and its snapshot CSV, read from `data/` on the catalog host, read only.
- **Code.** An exported copy of the branch at the commit above, run with the production interpreter, `nice -n 19`, `ionice -c3`, one process, started outside the nightly batch with no `run-due` or prefreeze pass running.
- **Wall time.** 8,089.5 s (2 h 15 min) for the walk loop (`_about.elapsed_s`), finishing at 2026-12-02 20:42:48 UTC.
  That includes the sensitivity grid, the pilot re-derivation (499.9 s) and the diagnostics, not only the definition.
- **Frame check.** Every walk was verified with `verify_frame="all"` before any status was counted, so no status below comes from an artifact the check would reject.

## Results

### Status and side, per provider

| Provider | Walks | Refused | Verified | found | below_threshold | no_urban_area | 2 km | 3 km | 4 km | 5 km | 6+ km |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| GSV | 1,324 | 0 | 1,324 | 541 | 36 | 747 | 164 | 93 | 66 | 44 | 174 |
| Mapillary | 1,313 | 41 | 1,272 | 90 | 437 | 745 | 32 | 24 | 12 | 5 | 17 |
| KartaView | 877 | 0 | 877 | 1 | 210 | 666 | 0 | 1 | 0 | 0 | 0 |
| Panoramax | 464 | 9 | 455 | 3 | 349 | 103 | 1 | 1 | 1 | 0 | 0 |
| All | 3,978 | 50 | 3,928 | 635 | 1,032 | 2,261 | 197 | 119 | 79 | 49 | 191 |

Three readings.

- **`below_threshold` is a large population, so the third status is needed.** 1,032 verified walks hold a dense window at some ladder side and no window that is both dense and ≥ 90% covered — 437 of Mapillary's 1,272 and 349 of Panoramax's 455.
  Rendered as "no urban area", as a single NULL would be, every one of them would be mislabelled.
- **GSV's sides are bimodal**: 164 squares at 2 km and 174 at the 6 km cap (32% of its 541 found), with 203 between.
  The cap binds for a third of GSV's found walks, so "6+ km" is a common answer, not an edge case.
- **KartaView and Panoramax are too sparse to describe.** One KartaView walk is found (Krabi, 3 km at 95.1%) and three Panoramax walks (Amsterdam 4 km, Paris 3 km, Plaisance-du-Touch 2 km).
  Their rows below are listed for completeness; no percentile of n = 3 means anything.

### Distributions over found squares

Percentiles are over found walks only; n is in each row.

**Coverage of the square (%)**

| Provider | n | min | p25 | p50 | p75 | p90 | p95 | max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| GSV | 541 | 90.1 | 96.8 | 98.5 | 99.3 | 99.7 | 99.8 | 100.0 |
| Mapillary | 90 | 90.2 | 93.9 | 95.8 | 98.2 | 99.0 | 99.8 | 100.0 |
| Panoramax | 3 | 90.4 | 91.5 | 92.5 | 93.7 | 94.4 | 94.7 | 94.9 |
| KartaView | 1 | 95.1 | 95.1 | 95.1 | 95.1 | 95.1 | 95.1 | 95.1 |

**Street-km inside the square**

| Provider | n | min | p25 | p50 | p75 | p90 | p95 | max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| GSV | 541 | 40.018 | 44.853 | 160.645 | 365.394 | 419.854 | 471.292 | 1025.44 |
| Mapillary | 90 | 40.157 | 46.574 | 94.02 | 178.602 | 393.921 | 453.086 | 717.083 |
| Panoramax | 3 | 49.028 | 79.191 | 109.353 | 208.892 | 268.616 | 288.524 | 308.432 |
| KartaView | 1 | 95.174 | 95.174 | 95.174 | 95.174 | 95.174 | 95.174 | 95.174 |

The floor of every row is just above 40 km, the 2 km square's density floor (10 km/km² × 4 km²).
A quarter of GSV's found squares hold under 44.9 km (its p25), and anything under the 3 km floor of 90 km is a 2 km square, so those are 2 km squares within 12% of the floor.

**Median capture age of the square's covered street (years)**

| Provider | n | min | p25 | p50 | p75 | p90 | p95 | max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| GSV | 541 | 0.16 | 1.03 | 1.59 | 2.26 | 3.27 | 4.2 | 12.95 |
| Mapillary | 90 | 0.13 | 0.96 | 1.96 | 4.09 | 7.01 | 9.4 | 11.81 |
| Panoramax | 3 | 0.23 | 0.74 | 1.26 | 1.3 | 1.32 | 1.33 | 1.34 |
| KartaView | 1 | 3.69 | 3.69 | 3.69 | 3.69 | 3.69 | 3.69 | 3.69 |

**Share of the square's covered street captured within 2 years of the walk (%)**

| Provider | n | min | p25 | p50 | p75 | p90 | p95 | max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| GSV | 541 | 0.0 | 16.6 | 68.5 | 84.0 | 89.4 | 91.9 | 100.0 |
| Mapillary | 90 | 0.0 | 1.6 | 51.5 | 100.0 | 100.0 | 100.0 | 100.0 |
| Panoramax | 3 | 68.1 | 71.2 | 74.4 | 87.2 | 94.9 | 97.4 | 100.0 |
| KartaView | 1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |

Age has to stay visible, as the issue argued: a found Mapillary square is as likely to be almost entirely old (p25 1.6% fresh) as entirely fresh (p75 100%), and the median of 51.5% describes few squares.
New York's Mapillary square is the extreme: 2 km at 97.5% inside a walk 5.3% covered city-wide, with a median age of 6.17 years and 0.0% fresh.

**Dated share of the square's covered street (%).**
Every found square is 100% dated except two Mapillary walks: Denver at 19.4% and Galesburg, Illinois, at 70.6%.
Denver is the undated batch [`undated-imagery-share.md`](undated-imagery-share.md) found; its age figures describe a fifth of its covered street.

**Whole-walk coverage of the walks with a found square (%)**

| Provider | n | min | p25 | p50 | p75 | p90 | p95 | max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| GSV | 541 | 25.4 | 87.6 | 93.0 | 96.2 | 98.0 | 98.4 | 100.0 |
| Mapillary | 90 | 5.3 | 37.7 | 62.6 | 78.1 | 90.4 | 96.4 | 99.8 |
| Panoramax | 3 | 36.5 | 39.8 | 43.0 | 50.6 | 55.2 | 56.7 | 58.2 |
| KartaView | 1 | 85.4 | 85.4 | 85.4 | 85.4 | 85.4 | 85.4 | 85.4 |

This is the issue's motivating case, measured: **32 of Mapillary's 90 found walks are under 50% covered city-wide** (`under_50pct_city_wide`), as are 2 of Panoramax's 3 and 3 of GSV's 541.
A whole-city bar scores every one of those 37 as a miss, while each holds a square of at least 2 km at ≥ 90%.

### Sensitivity

`find_best_square` with the parameters passed through, over the same verified walks (3,928).
Each cell is found / below_threshold / no_urban_area.

| Threshold | Density (km/km²) | Ladder (km) | GSV | Mapillary | Panoramax | KartaView |
|---:|---:|---|---|---|---|---|
| 80% | 5 | 2, 3, 4, 5, 6 | 870 / 41 / 413 | 153 / 706 / 413 | 9 / 413 / 33 | 1 / 490 / 386 |
| 80% | 10 | 2, 3, 4, 5, 6 | 551 / 26 / 747 | 109 / 418 / 745 | 7 / 345 / 103 | 1 / 210 / 666 |
| 80% | 15 | 2, 3, 4, 5, 6 | 212 / 18 / 1094 | 37 / 164 / 1071 | 2 / 177 / 276 | 0 / 36 / 841 |
| 85% | 5 | 2, 3, 4, 5, 6 | 856 / 55 / 413 | 143 / 716 / 413 | 9 / 413 / 33 | 1 / 490 / 386 |
| 85% | 10 | 2, 3, 4, 5, 6 | 546 / 31 / 747 | 102 / 425 / 745 | 5 / 347 / 103 | 1 / 210 / 666 |
| 85% | 15 | 2, 3, 4, 5, 6 | 210 / 20 / 1094 | 33 / 168 / 1071 | 2 / 177 / 276 | 0 / 36 / 841 |
| 90% | 5 | 2, 3, 4, 5, 6 | 828 / 83 / 413 | 122 / 737 / 413 | 8 / 414 / 33 | 1 / 490 / 386 |
| **90%** | **10** | **2, 3, 4, 5, 6** | **541 / 36 / 747** | **90 / 437 / 745** | **3 / 349 / 103** | **1 / 210 / 666** |
| 90% | 15 | 2, 3, 4, 5, 6 | 206 / 24 / 1094 | 29 / 172 / 1071 | 2 / 177 / 276 | 0 / 36 / 841 |
| 95% | 5 | 2, 3, 4, 5, 6 | 766 / 145 / 413 | 108 / 751 / 413 | 6 / 416 / 33 | 1 / 490 / 386 |
| 95% | 10 | 2, 3, 4, 5, 6 | 513 / 64 / 747 | 78 / 449 / 745 | 2 / 350 / 103 | 1 / 210 / 666 |
| 95% | 15 | 2, 3, 4, 5, 6 | 195 / 35 / 1094 | 25 / 176 / 1071 | 1 / 178 / 276 | 0 / 36 / 841 |
| 90% | 10 | 1, 2, 3, 4, 5, 6 | 828 / 60 / 436 | 159 / 677 / 436 | 9 / 414 / 32 | 3 / 471 / 403 |
| 90% | 10 | 2, 4, 6 | 541 / 36 / 747 | 90 / 437 / 745 | 3 / 349 / 103 | 1 / 210 / 666 |

The committed configuration is in bold.

- **The density floor is the dominant knob.** At 90%, moving it from 5 to 10 to 15 km/km² takes GSV's found count from 828 to 541 to 206 and Mapillary's from 122 to 90 to 29.
  It moves `no_urban_area` from 413 to 747 to 1,094 walks for GSV, so the floor decides which walks are called urban at all.
  10 is the value the issue chose (40 km in a 2 km square); the table records what the neighbours would have given, and the floor stays.
- **The threshold is a second-order knob.** At density 10, 80/85/90/95% give GSV 551/546/541/513 and Mapillary 109/102/90/78.
  Moving 90 to 85 adds 5 GSV and 12 Mapillary walks; moving it to 95 drops 28 and 12.
  Side counts move more than found counts (GSV 6 km: 186 at 80%, 174 at 90%, 160 at 95%), because a lower bar lets a found walk climb the ladder.
- **The ladder (2, 4, 6) changes the reported side and nothing else here**: the found / below / none counts are identical to the full ladder on every provider, so on this catalog every walk with a qualifying 3 or 5 km square also has a qualifying square on the coarser ladder.
  The full ladder stays because it reports the side at 1 km resolution (GSV: 257 squares at 2 km on the coarse ladder against 164 + 93 at 2 and 3 km).

### Why 1 km is excluded

Adding a 1 km rung (the ladder 1–6 above) adds **287 GSV, 69 Mapillary, 6 Panoramax and 2 KartaView walks** whose only qualifying square is 1 km (`one_km.n_gained_by_1km_only`).
Those squares hold a median of **11.0 km of street for GSV and 11.4 km for Mapillary** (p90 13.9 and 14.3 km; `length_km_of_1km_only_squares`), barely over the 1 km square's 10 km floor.
That is a few dozen blocks: below the scale at which an area is a useful deployment, which is the issue's reason for the exclusion, and it would also reclassify 311 GSV walks out of `no_urban_area` (747 → 436), because a single dense square kilometre would then make a walk "urban".
The 2 km rung's floor is 40 km, four times as much street.

### The best square is often not the densest one

For each found walk, the densest window of the same side (the most street-km, ties south then west; `densest_window` in the script, a diagnostic only):

| Provider | Found | Best is the densest window | Densest window also qualifies | Densest window coverage p25 / p50 (%) | Centre offset p50 / p90 (km) |
|---|---:|---:|---:|---|---|
| GSV | 541 | 56 | 484 | 94.9 / 97.4 | 0.791 / 5.274 |
| Mapillary | 90 | 3 | 45 | 64.7 / 89.9 | 1.01 / 8.619 |

For GSV the densest window usually qualifies too (484 of 541) and the chosen square differs from it mostly by a tie-break among several qualifying windows (median offset 0.79 km).
For Mapillary the densest window fails the bar in half the found walks (45 of 90 qualify; one is at 0.0%), and the best square sits a median 1.0 km and a p90 8.6 km away from it.
"Is downtown covered?" is the wrong question for Mapillary, as the issue's pilot found; "where is the covered area?" is the one the statistic answers.

### Frame-check refusals

**50 walks were refused, all for `covered count mismatch`: 41 Mapillary and 9 Panoramax, none GSV or KartaView** (`refused` per provider).
They carry no status and no figure in the CSV — their `status` is empty and `refusal` says why, so an empty status is never read as "not computed" or as a NULL result: every empty `status` row in the CSV has a reason, and every reason row has an empty status (50 and 50).

What the reason means: the samples regenerated from the artifact's geometry matched the CSV key for key and the per-edge sample counts matched (no `missing sample key` and no `sample count mismatch` anywhere), but for at least one edge the number of samples scored covered differs from the artifact's `covered_samples`.
The geometry and the sampling therefore reproduce exactly; what differs is the covered test's result over the same CSV.

**The refusals are confined to walks collected on or before 2026-10-14.**
Of the census-provider walks (Mapillary and Panoramax) in the population, 50 of the 1,007 collected through 2026-10-14 are refused and **0 of the 770 collected after it** are.
A defect in the seam's regeneration or scoring would not respect a collection date, while an artifact written under an older covered rule or CSV reader and never recomputed would.
The cause is therefore the artifacts' vintage, and the candidates in that window are the definition and reader changes that `scripts/recompute_streetwalk_stats.py` exists to repair (#257's `NO_DATE` rule, merged 2026-08-25 in #261; #425's round-trip coordinate reader, merged 2026-10-08 in #437 — the refusals run six days past that merge, and when it reached production is not recorded here).
**Which change, and whether a recompute pass would clear all 50, was not measured**: the run read the catalog host's files only once, and the recompute's dry run is the instrument that would answer it.
Why GSV and KartaView have no refusals at all was not measured either.

The refusals are not a random 3% of Mapillary.
They include Seattle, Budapest and Phoenix, which the issue's pilot names as cities with a ≥ 90% window, and other large Mapillary cities (Auckland, Chicago, Copenhagen, Munich, San Francisco, San Diego, Salt Lake City, Taipei).
So the committed Mapillary counts **understate** the population by an unknown number of found walks, at most 41, and the next walk of each refused city (or a recompute pass) heals it.

### Cost

From `cost` (seconds per verified walk):

| | n | p50 | p90 | p95 | max | total |
|---|---:|---:|---:|---:|---:|---:|
| `find_best_square` | 3,928 | 0.0094 | 0.2505 | 0.669 | 6.3264 | — |
| `compute_best_area`, `verify_frame="all"` | 3,928 | 0.3338 | 3.1337 | 6.8706 | 46.8731 | 5,470.8 |
| the same, verifying found walks only | | | | | | 2,241.3 |

The search alone is milliseconds; the cost is regenerating and scoring the samples.
Verifying every walk costs 2.4× verifying only found ones (5,470.8 s against 2,241.3 s, about 91 against 37 minutes, on the catalog host at idle priority), which is within an afternoon window, so the plan's whole-catalog verification for the backfill does not need its found-only fallback.
The slowest walk took 46.9 s.

## Against the issue's pilot

The pilot read the latest Mapillary `drive` walk of 1,307 cities on 2026-12-02 with exploratory code.
The committed re-derivation (`pilot` in the metrics; the same table, Mapillary, verified walks only) is:

| Unit | Street floor | Pilot: ≥ 90% | Committed: ≥ 90% | Pilot: and ≥ 50% fresh | Committed | Pilot: densest ≥ 90% | Committed |
|---|---:|---:|---:|---:|---:|---:|---:|
| Whole city | — | 13 | 15 | — | — | — | — |
| 1 km | 10 km | 185 | 159 | 87 | 78 | 85 | 75 |
| 2 km | 40 km | 114 | 90 | 51 | 44 | 67 | 55 |
| 3 km | 90 km | 78 | 58 | 38 | 30 | 51 | 38 |

and the pilot's "49 of the 114 are under 50% covered city-wide" is **32 of 90** here.
Every windowed count is lower, by 20 to 26 found walks and 10 to 13 densest-window walks, and the whole-city count is higher by 2.
What the committed data can and cannot attribute:

- **The population is the same selection, and differs by size.** Both read the latest `drive` walk per city (one row per city here, checked), not every walk.
  The committed run read 1,313 Mapillary walks to the pilot's 1,307 and **verified 1,272: the 41 refusals above are excluded from every committed count**.
  The windowed gaps (24 at 2 km) are smaller than the 41 refused walks, and the refusals are concentrated in exactly the large Mapillary cities the pilot's hits came from (Budapest is a named pilot 2 km hit at 100%; Seattle and Phoenix are named pilot hits), so the refusals alone **could** account for all of each gap.
  This run cannot say how much of it they do, because a refused walk gets no figure.
- **The definition differs from the pilot's in two ways that can move a count**, and their share is **unmeasured**: the pilot binned an edge by its middle vertex where the committed code uses the true along-line midpoint, and the pilot compared floats where the committed code compares exact integers (which can only matter for a window within rounding of 90% or of the floor).
  A third difference cannot move a count: for a walk narrower than the window, the pilot clamped the window to the extent and centred it, while the committed code keeps the full window and centres the reported square; both judge density over the full s², so only the reported centre differs.
  The run did not execute the pilot's code, so it cannot separate the binning effect from the population effect; a binning change can move a walk either way, and nothing here shows it moving the counts systematically.
- **The whole-city row went the other way, 13 → 15, which no refusal can do**, since excluding walks only removes hits.
  Whole-city coverage depends on neither binning nor windows, so the +2 is a population or denominator difference: walks collected between the pilot's read and the backup, or a different whole-city sum (the committed figure is over the non-motorway edges the lattice holds; the issue does not record whether the pilot's included motorways).
  **It is unexplained, not resolved.**

The pilot's qualitative findings all survive: a ≥ 90% 2 km area is far commoner than a ≥ 90% city (90 against 15), a third of those cities are under 50% city-wide, about half the squares are mostly fresh (44 of 90 at 2 km), and the densest window is the wrong place to look in half the found walks.

## Caveats

- **Refusals bias Mapillary and Panoramax low**, as above; GSV and KartaView are complete.
- **GSV capture dates are month-precision** and read as the first of the month, so a GSV sample reads up to a month older than it is against the 2-year cutoff; `fresh_pct` is slightly low for GSV.
- **The density floor was calibrated on `drive` only.** The same floor is easier to reach on `all_public`, so its statuses are not comparable to these; this writeup reads `drive` alone.
- **The fresh cutoff is two calendar years, inclusive** (`pd.DateOffset(years=2)`), while `median_age_years` counts 365.25-day years, so a fresh sample can display an age of 2.00.
- **KartaView and Panoramax have 1 and 3 found walks**, so this writeup draws no distributional conclusion for either.

## Decision

Freeze the definition as committed (`best_area.DEFINITION` 1: 250 m cells, sides 2–6 km with the 6 km cap, ≥ 90%, ≥ 10 km/km², motorways excluded, three statuses), and catalog it in #493's next PR.
The sensitivity grid shows the threshold moving the found count by a few percent per 5 points; the density floor moves it strongly, and stays at the issue's 10 km/km² because it is a definition of "urban", not a value tuned to a count.
Before the backfill, a recompute dry run on the catalog host should establish whether the 50 refused walks are stale-definition artifacts it would repair.

## Replicate

```bash
python scripts/street_best_area_analyze.py --db-path <a dated catalog backup> --data-dir <data dir> \
  --out-dir <somewhere outside data/> --network-type drive --immutable --catalog-label <backup file name>
```

Read only: the catalog is opened through a raw `mode=ro` URI (never `db.connect`, which migrates), an `--out-dir` inside `--data-dir` is refused, and a WAL-mode file needs `--immutable`.
Run it on a backup copy, outside the nightly batch, at idle priority; it takes about two and a quarter hours over the whole catalog.
