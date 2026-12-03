# The largest ≥ 90%-covered square of a road walk (issue #493)

Every number here is read from [`street-best-area_metrics.json`](street-best-area_metrics.json) or [`street-best-area_walks.csv`](street-best-area_walks.csv) beside this file.
Both were written by `scripts/street_best_area_analyze.py` at commit `d7cdc163a745f72c9d0f658d3a50186269d7b115` (the file's `_about.code_commit`), whose `generated_by` line is in the metrics file.
The seam and the script were hardened after that run, in #493's review rounds (path escaping, input validation, exact comparison of decimal parameters and of the under-50% and densest-window counts, refusal of a walk too long for int64), so re-running today's script is not re-running the code that produced these files.
None of those changes moves a committed number, by argument and by the committed data: every parameter the run used is an integer, for which the exact comparison is the old one; the record holds no unreadable artifact or error; its longest walk, 26,936 km of street, is far inside the int64 bound; no found walk's rounded city coverage is exactly 50.0 or rounded densest-window coverage exactly 90.0; and the pilot's n equals the verified Mapillary count.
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
Every coverage figure in this writeup, the square's and the whole walk's (`city_coverage_pct`), is over **non-motorway** street, the edges the lattice holds.
The catalog's own walk coverage counts every edge of the walk, motorways included, so the two are not interchangeable.

**Coverage of the square (%, non-motorway street)**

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

**Whole-walk coverage of the walks with a found square (%, non-motorway street, `city_coverage_pct`)**

| Provider | n | min | p25 | p50 | p75 | p90 | p95 | max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| GSV | 541 | 25.4 | 87.6 | 93.0 | 96.2 | 98.0 | 98.4 | 100.0 |
| Mapillary | 90 | 5.3 | 37.7 | 62.6 | 78.1 | 90.4 | 96.4 | 99.8 |
| Panoramax | 3 | 36.5 | 39.8 | 43.0 | 50.6 | 55.2 | 56.7 | 58.2 |
| KartaView | 1 | 85.4 | 85.4 | 85.4 | 85.4 | 85.4 | 85.4 | 85.4 |

This is the issue's motivating case, measured: **32 of Mapillary's 90 found walks are under 50% of their non-motorway street covered city-wide** (`under_50pct_city_wide`), as are 2 of Panoramax's 3 and 3 of GSV's 541.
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
So the geometry and the sampling reproduce exactly; what differs is the covered test's result over the same CSV.

**The refusals are confined to walks collected on or before 2026-10-14.**
Of the Mapillary and Panoramax walks in the population, 50 of the 1,007 collected through 2026-10-14 are refused and **0 of the 770 collected after it** are.
KartaView, also a census walk, has 877 walks (464 through 2026-10-14) and no refusal; GSV has 1,324 (737) and none.
A defect in the seam's regeneration or scoring would not respect a collection date, while an artifact written under an older covered rule or CSV reader and never recomputed would.

**The refusals rise with the size of the city.**
Binning Mapillary's 935 walks through 2026-10-14 by the same city's street-km (the GSV walk's `city_length_km`, available for all 935):

| City street-km (GSV walk) | Mapillary walks through 2026-10-14 | Refused |
|---|---:|---:|
| under 100 | 459 | 0 |
| 100–300 | 169 | 3 |
| 300–1,000 | 156 | 5 |
| 1,000–2,000 | 56 | 10 |
| 2,000–4,000 | 45 | 10 |
| 4,000 and over | 50 | 13 |

The 41 refused Mapillary cities have a median of 2,513 street-km against 93 for the 894 verified ones from the same period, and 40 of the 41 have a GSV `found` square.
The 9 refused Panoramax cities hold 402 to 9,394 street-km.

A refusal rate that rises with the amount of street is what a rare per-sample event produces, and the repository documents one with this signature.
Before #425 (merged 2026-10-08 in #437), the walk loader's default float parser read some sample coordinates one ULP off their own text, and those samples scored uncovered: Seattle 5 of 247,292 samples, measured on the dev catalog ([`csv-float-parse.md`](csv-float-parse.md)).
The repair is the walk recompute in the operations runbook ([the #425 runbook](../operations.md#the-walk-recompute-after-a-walk-definition-change-issues-257-262-425)), a deploy step whose dry run lists every walk it would change; that dry run is the instrument that would confirm or reject this reading.
#257's `NO_DATE` rule (merged 2026-08-25 in #261) can explain at most 2 of the 50, because the other 48 were collected after that merge.

**The cause was not measured.** The reading above is an inference from collection dates and city sizes in the committed files.
The run read the catalog host's files once and did not run the recompute's dry run, so whether #425 is the cause, and whether a recompute pass would clear all 50, are open.
Two observations the #425 reading does not explain on its own: GSV has 124 walks of 1,000 street-km or more through 2026-10-14 and none refused, against 33 of Mapillary's 151, although the dev measurement moved keys in GSV walks too; and the refusals run six days past #437's merge, while when that merge reached production is not recorded here.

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
Verifying every walk costs 2.4× verifying only found ones (5,470.8 s against 2,241.3 s, about 91 against 37 minutes, on the catalog host at idle priority).
The slowest walk took 46.9 s.

What the timers cover, and what they leave out:

- **The timer starts after the files are read.** `t_block_s` times `compute_best_area` from the loaded artifact and CSV, so neither total includes reading each walk's `_coverage.json.gz` and snapshot CSV.
  Found-only verification would also skip most CSV reads (only a found walk needs the CSV), so the true all-against-found-only ratio is **above** 2.4×.
- **About 1,650 s of the loop is not attributed.** The loop's 8,089.5 s less `compute_best_area` (5,470.8 s), `find_best_square` (469.1 s) and the pilot re-derivation (499.9 s) leaves 1,649.7 s for reading files, the sensitivity grid and the other diagnostics, which the record does not separate.
- **The backfill reads more walks than this run.** It covers every walk, about 5,400 rows on production by issue #493's own count (not measured here), against the 3,928 verified here.
  At this run's mean of 1.39 s per walk for `compute_best_area` alone that is about 2.1 hours; at the whole loop's 2.03 s per walk, which includes the file reads and diagnostics a backfill would not run, about 3.1 hours.
  The scaling assumes, without measuring it, that older walks of the same cities are about the size of their latest ones; `all_public` walks are larger than `drive` ones, so the estimate is a floor for those.

So whole-catalog verification is a few hours at idle priority, run outside the nightly batch, and the plan's found-only fallback is not needed on cost grounds; the scaling is an estimate, not a measurement.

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
- **How much of the gap the refusals account for is unresolved.** For the 41 refused walks alone to close the 24-walk gap at 2 km, 24 of them (59%) would need a ≥ 90% 2 km square.
  Among verified Mapillary walks in the same street-km bins (the table above), the found rate is 10.5% to 23.9% in the bins the refused cities fall in, and weighting those rates by where the refused cities fall gives **about 8 of 41**.
  That estimate is biased low if #425 is the cause, because a misread key changes the covered count only where a sample has imagery, so such a refusal also selects for walks with more covered street.
  So the refusals account for an estimated 8 or so, and up to all 24, of the 2 km gap; the estimate is not a lower bound, and the rest, if any, is the definition's.
  An artifact-only figure for the 50 refused walks, explicitly unverified (`find_best_square` needs only the artifact), would apportion the gap; it needs a new read of the production files, so it is left as an open decision rather than run here.
- **The definition differs from the pilot's in two ways that can move a count**, and their share is **unmeasured**: the pilot binned an edge by its middle vertex where the committed code uses the true along-line midpoint, and the pilot compared floats where the committed code compares exact integers (which can only matter for a window within rounding of 90% or of the floor).
  A third difference cannot move a count: for a walk narrower than the window, the pilot clamped the window to the extent and centred it, while the committed code keeps the full window and centres the reported square; both judge density over the full s², so only the reported centre differs.
  The run did not execute the pilot's code, so it cannot separate the binning effect from the population effect; a binning change can move a walk either way, and nothing here shows it moving the counts systematically.
  Two definitions in the committed table differ quietly from a reading of the pilot's: its fresh column is the share of the **tie-broken best** window at that side, not of any qualifying window, and every comparison (whole city, windows, densest) is exact, never on the rounded percentage.
- **The whole-city row went the other way, 13 → 15, which no refusal can do**, since excluding walks only removes hits.
  Whole-city coverage depends on neither binning nor windows, and the issue's own city-wide figures show the pilot summed it differently.
  For the same cities' latest walks, the issue quotes Milan 35%, Boston 26%, Orlando 46% and Los Angeles 21%, where the committed `city_coverage_pct` is 37.0, 22.9, 48.9 and 21.2: differences of up to 3 points in both directions, too large for whole-percent rounding.
  The committed figure is over non-motorway edges; the issue does not record whether the pilot's included motorways, which is one likely reason, not a measured one.
  So the denominators differ, which could produce the +2, as could walks collected between the pilot's read and the backup; neither is shown to, and **the +2 is unexplained.**

The pilot's qualitative findings all survive: a ≥ 90% 2 km area is far commoner than a ≥ 90% city (90 against 15), a third of those cities are under 50% city-wide, about half the squares are mostly fresh (44 of 90 at 2 km), and the densest window is the wrong place to look in half the found walks.

## Caveats

- **Refusals bias Mapillary and Panoramax low**, as above, by an amount that is unresolved; GSV and KartaView are complete.
- **Coverage is over non-motorway street throughout**, the square's and the whole walk's, so `city_coverage_pct` is not the catalog's walk coverage.
- **The cost figures exclude reading the files** and are scaled, not measured, to the backfill's walk count.
- **GSV capture dates are month-precision** and read as the first of the month, so a GSV sample reads up to a month older than it is against the 2-year cutoff; `fresh_pct` is slightly low for GSV.
- **The density floor was calibrated on `drive` only.** The same floor is easier to reach on `all_public`, so its statuses are not comparable to these; this writeup reads `drive` alone.
- **The fresh cutoff is two calendar years, inclusive** (`pd.DateOffset(years=2)`), while `median_age_years` counts 365.25-day years, so a fresh sample can display an age of 2.00.
- **KartaView and Panoramax have 1 and 3 found walks**, so this writeup draws no distributional conclusion for either.

## Decision

Freeze the definition as committed (`best_area.DEFINITION` 1: 250 m cells, sides 2–6 km with the 6 km cap, ≥ 90%, ≥ 10 km/km², motorways excluded, three statuses), and catalog it in #493's next PR.
The sensitivity grid shows the threshold moving the found count by a few percent per 5 points; the density floor moves it strongly, and stays at the issue's 10 km/km² because it is a definition of "urban", not a value tuned to a count.
Before the backfill, a recompute dry run on the catalog host should establish whether the 50 refused walks are stale-definition artifacts it would repair (the #425 runbook's step 1).
Whether to also report an artifact-only, unverified figure for the refused walks, which would apportion the pilot gap, is an open decision.

## Replicate

```bash
python scripts/street_best_area_analyze.py --db-path <a dated catalog backup> --data-dir <data dir> \
  --out-dir <somewhere outside data/> --network-type drive --immutable --catalog-label <backup file name>
```

Read only: the catalog is opened through a raw `mode=ro` URI (never `db.connect`, which migrates), an `--out-dir` inside `--data-dir` is refused, and a WAL-mode file needs `--immutable`.
Run it on a backup copy, outside the nightly batch, at idle priority; it takes about two and a quarter hours over the whole catalog.
