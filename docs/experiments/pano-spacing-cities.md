# 360° pano spacing over many cities: Mapillary in 317, GSV and Mapillary on 20 matched tiles

**Ran:** 2026-11-13; record regenerated offline 2026-12-10, adding the convergence check, sweep accounting and duplicate-collapsed rows, with every earlier figure unchanged ·
**Verdict:** GSV places official panos about 10 m apart in 18 of 20 tiles (the 20 tiles are in 13 countries).
Mapillary places 360° panos 3.5–5 m apart within one drive, depending on the unit, and 1.4 m apart (typical pano; 1.7 m once a contributor's same-day copies at one position are collapsed) or 2.9 m (typical city) once every contributor is pooled.
Three quarters of Mapillary-imaged ground was still covered by a single pass.

## The question

[`pano-spacing.md`](pano-spacing.md) measured Mapillary 360° spacing in three cities and reused a three-area GSV measurement from [`grid-density.md`](grid-density.md).
Two things were left open.
Three cities, chosen as the largest collections of their day, cannot say what is typical.
And the earlier study published the pooled spacing only as an error to avoid, while for anyone who wants as many views of a scene as possible the pooled figure is the relevant one.

So: over every city where we hold a substantial Mapillary 360° census,

1. how far apart are consecutive 360° panos **within one capture sequence**,
2. how far apart are they **with all sequences pooled**, and how many independent passes cover a location,
3. and what does GSV look like **on the same ground, with the same estimators**?

## Method

### Mapillary: a census of a frame, not a sample

The frame is every catalog city whose latest Mapillary run on or after 2026-07-23 holds at least 10,000 360° panos: **317 cities in 46 countries, 74,884,095 distinct panos**.
Nothing was hand-picked; `scripts/pano_spacing_cities_select.py` applies the rule and pins each run filename in `pano-spacing-cities_manifest.csv`.
247 of the 317 cities are in the US.
A Mapillary run is a census of the city's bbox, so the collection grid's 20 m step plays no part in these distances.

The published CSV carries capture dates to the day, so panos in a sequence cannot be time-ordered.
"Consecutive" is therefore geometric, two ways:

- **Nearest neighbour (NN):** distance to the closest other pano. On a straight track this is the smaller of the gap before and the gap after, a mild underestimate.
- **Two-sided gap:** for a pano whose two nearest neighbours lie on opposite sides (more than 120° apart), the mean of the two distances. Closer to the along-track gap, but undefined at endpoints and loops.

Three units, one per question:

- **Within one sequence**, the unit is the sequence (at least 10 panos, deduplicated by `sequence_id` across overlapping city boxes). Confidence intervals resample whole contributors, because one contributor's sequences share a rig.
- **Pooled spacing**, the unit is the pano: a seeded 20,000-pano sample per city, searched against every 360° pano in the city, then weighted by city size.
- **Passes**, the unit is the location, an occupied 10 m cell. A pass is one contributor on one capture date.

22 cities that lie mostly inside a larger city's box (Hamtramck inside Detroit) are excluded from the all-pano sums, leaving 295 cities.

### GSV: a dedicated 5 m sweep on matched tiles

A GSV grid run asks for the nearest pano at each point of a 20 m lattice, so it is a sample of the panos and cannot measure their spacing.
`grid-density.md` measured that a 5 m lattice finds almost nothing a 10 m one missed, on imagery captured about 10 m apart, so a 5 m sweep is taken as a census.
The sweep checks that on itself, against its own 10 m sub-lattice (every other node): in 17 tiles 0.7–5.0% of the official panos were found only by the extra 5 m nodes, but in the three dense tiles 8.5% (Zurich), 11.2% (Sydney) and 19.4% (Amsterdam) were, so there the lattice has not converged (finding 5).

`scripts/pano_spacing_cities_tiles.py` drew 20 cities at a fixed seed (8 US, and 12 from distinct other countries, since the frame is 78% US) and one 1 km × 1 km tile in each.
A tile is a random draw among the 1 km cells where **both** providers have imagery: at least 500 Mapillary 360° panos and at least 25% of 20 m grid points covered by GSV.
Random rather than densest, because the densest cell is a downtown block, which is where GSV shows its sub-5 m mode.

Each tile was swept on a 5 m lattice (201 × 201 = 40,401 documented Street View metadata requests) on 2026-11-13: 808,054 requests (808,020 lattice points plus retries) in 36.6 minutes on the isolated streets key at 24,000/min, after the pre-run checklist showed the night's batch had ended.
11 lattice points in the Mexico City tile failed after all retries (0.027% of that tile).
No tile was rejected.
The sweep's accounting is `gsv_sweep` in `_tiles_metrics.json`, from the per-tile `_gsv_sweeps.csv`.

Both providers then get the same estimators:

- **Pooled:** every pano of the provider in the tile.
- **One pass:** Mapillary's `sequence_id`; GSV publishes no drive identifier, so its stand-in is the capture month, the finest thing the metadata endpoint returns.

Only panos at least 60 m inside the tile are measured, while panos outside stay candidate neighbours, so the tile edge cuts no distance.
Only official Google panos are counted.
The endpoint answers with the nearest pano of any owner and third-party panos are dropped afterwards, so an official pano with a closer third-party one in front of it can go unseen.
Third-party answers are a median 5.35% of a tile's present answers, but 45.2% in Zurich, 39.6% in State College, 30.8% in Amsterdam and 21.0% in Montreal.

## Findings

### 1. Mapillary within one sequence: 3.5–5 m

312,679 sequences from 985 contributors, each counted once by its median.

| Sequences | n (NN / gap) | NN, median (IQR) | Two-sided gap, median (IQR) |
|---|---|---|---|
| **All** | 312,679 / 310,749 | **4.17 m** (2.98–5.18) | **4.94 m** (3.30–6.13) |
| Vehicle | 297,252 / 295,789 | 4.58 m (3.06–5.28) | 4.96 m (3.44–6.24) |
| On foot | 15,427 / 14,960 | 2.82 m (2.42–3.27) | 3.16 m (2.77–4.39) |
| US | 210,995 / 209,725 | 4.09 m (3.17–4.93) | 4.46 m (3.58–5.13) |
| Non-US | 101,684 / 101,024 | 4.88 m (2.95–9.01) | 5.04 m (3.12–9.90) |
| Captured 2014–2019 | 66,650 / 66,293 | 4.77 m (3.79–5.83) | 4.94 m (4.05–6.13) |
| Captured 2020–2022 | 68,554 / 67,830 | 3.79 m (1.87–4.94) | 4.09 m (2.23–6.05) |
| Captured 2023–2026 | 175,675 / 174,897 | 4.12 m (2.97–5.15) | 5.01 m (3.23–6.15) |

The gap column counts only sequences with at least 5 defined gaps.

The contributor-clustered 95% interval on the overall median is 3.51–4.87 m (NN) and 3.96–5.07 m (gap).
Weighted by pano count the medians are 3.77 m and 4.07 m.
Across cities, the median city's within-sequence NN is 3.54 m (IQR 3.09–4.07, p90 6.02, n = 317); weighting each country equally gives 3.67 m.

Contribution is concentrated: of the panos in measured sequences (at least 10 panos), the top contributor holds 21.06%, the top 10 hold 53.62% and the top 50 hold 80.0%; in the median city one contributor supplies 86.76% of all its 360° panos.
That is why the unit is the sequence and the interval is clustered by contributor.

### 2. Mapillary with all sequences pooled: 1.4–1.7 m for the typical pano, 2.9 m for the typical city

Over all panos (295 cities):

| Panos | n | NN, median (IQR) | Two-sided gap, median (IQR) |
|---|---|---|---|
| **All** | 75,181,055 | **1.39 m** (0.44–3.15) | **3.13 m** (1.78–3.94) |
| US | 50,359,353 | 1.16 m (0.40–3.21) | 3.26 m (1.68–3.99) |
| Non-US | 24,821,702 | 1.81 m (0.68–3.04) | 2.95 m (1.91–3.56) |
| Captured 2023 or later | 49,637,911 | 1.79 m (0.65–3.22) | 3.16 m (1.94–3.85) |
| All, same-pass duplicates collapsed | 71,002,305 | 1.69 m (0.66–3.28) | 3.11 m (1.75–3.93) |

The rows sum each of the 295 cities in full, and their boxes can still overlap partly (up to 48.53% for one city, `in_larger_city_pct`), so 413,803 of these panos are also held by a larger city.
That is why 75,181,055 exceeds the frame's 74,884,095 distinct panos; the 18,243,030 cells in section 3 share this.
The collapsed row keeps one pano per (contributor, capture date, exact position): a later copy is a re-upload or a stationary capture, not another view.

Over cities (each city's median counted once):

| Cities | n | Pooled NN, median city (IQR) | Within one sequence, same cities |
|---|---|---|---|
| **All** | 317 | **2.85 m** (1.42–3.23) | 3.54 m (3.09–4.07) |
| US | 247 | 2.90 m | 3.54 m |
| Non-US | 70 | 2.12 m | 3.54 m |
| At least 100,000 panos | 118 | 1.75 m | 3.59 m |
| Each country weighted equally | 46 | 2.15 m | 3.67 m |

![Each city's median 360° spacing, within one sequence and pooled](figures/pano-spacing-cities-across_cities.png)

The two summaries differ because heavily re-driven cities, and cities with many same-day copies, hold a large share of all panos.
Pooling cuts spacing to about a third for the typical pano (1.39 m against 3.77 m; 1.69 m, under half, with same-pass duplicates collapsed) and only trims it in the typical city (2.85 m against 3.54 m).
With same-pass duplicates collapsed the median city is 2.96 m (IQR 2.24–3.51), and 1 city has a pooled median of 0 m instead of 13.
The pooled-city histogram is bimodal: a group of re-driven cities near 1 m, and a larger group near 3 m where one pass is most of the imagery.

Three things qualify the pooled distances:

- **16.38% of panos share an exact position with another pano** (an exact count over all panos, `all_sources_pooled.exact_positions`; the 20,000-pano samples put the 0 m nearest-neighbour share at 16.43%).
  Positions come from map tiles and are quantized to roughly 0.45 m (median city; 5th–95th percentile 0.38–0.57 m, `frame.position_quantization_m`), so repeat drives snap onto the same points, and the lower quartile (0.44 m) sits at that floor.
  Much of it is one contributor on one day: 5.56% of all panos are a later copy of a pano at the same position in the same pass, and collapsing them halves the sampled 0 m share to 7.93%.
- **The two-sided gap is defined for only 43.24% of panos**, so it is secondary here.
- **1.93% of panos have no other 360° pano within 10 m.**

In the median city a pano has 6 other 360° panos within 10 m (IQR 5–12).
The earlier three-city pooled figures (0.62–1.80 m) sit at the dense end of this distribution.

### 3. Passes per location: three quarters of imaged ground was covered once

18,243,030 occupied 10 m cells over 295 cities.

| Passes covering a 10 m cell | All years | Captured 2023 or later |
|---|---|---|
| Exactly 1 | 75.41% | 78.28% |
| 2 or more | 24.59% | 21.72% |
| 3 or more | 10.81% | 9.28% |
| 5 or more | 4.96% | 4.0% |
| 10 or more | 2.01% | 0.59% |

An occupied cell holds 4.121 panos on average.
So most of the extra views of a place come from consecutive frames of one pass, not from repeat passes.

### 4. What thinning keeps

Keeping one pano per cell:

| Cell | Mapillary, all panos | Mapillary, median city (IQR) | GSV, median tile (IQR) |
|---|---|---|---|
| 5 m | 44.55% | 59.86% (48.12–70.95) | 99.65% (99.32–99.80) |
| 10 m | 24.27% | 32.77% (25.99–41.68) | 92.9% (91.03–94.85) |

A 5 m cell is close to Mapillary's single-pass spacing, so 5 m thinning removes mostly near-duplicates and repeat passes.
GSV is already at about one pano per 10 m cell (median 1.08 panos per occupied cell).

### 5. GSV on 20 matched tiles: 10 m, with a sub-5 m mode concentrated in a few tiles

23,406 official panos measured (31,602 found, the rest inside the 60 m border).

| | Median tile (IQR across 20 tiles) | Range | All panos pooled |
|---|---|---|---|
| NN, all panos | **9.86 m** (9.72–9.99) | 2.97–10.08 | 9.81 m (IQR 8.64–10.19, n = 23,406) |
| Two-sided gap, all panos | **10.11 m** (10.02–10.22) | 3.13–10.31 | 10.09 m (IQR 9.56–10.47, n = 19,463) |
| NN, same capture month | 10.02 m (9.93–10.07) | 3.03–10.21 | 10.00 m (IQR 9.50–10.37, n = 23,274) |
| Share of panos 9–11 m from their neighbour | 73.25% (60.05–81.0) | 19.5–90.4 | 65.5% |
| Share under 5 m | 1.5% (1.08–2.97) | 0.0–59.1 | 7.2% |

The 8 US tiles and the 12 others agree: median tile 9.83 m and 9.86 m.

![GSV and Mapillary median spacing on each tile](figures/pano-spacing-cities-matched_tiles.png)

**The sub-5 m mode that `grid-density.md` found in Seattle ([#223](https://github.com/jonfroehlich/streetscape-tracker/issues/223)) is real, official, and local.**
17 of 20 tiles have under 10% of panos closer than 5 m.
Three do not: Sydney (59.1%, median 2.97 m), Amsterdam (31.8%, median 8.09 m) and Zurich (20.5%, median 9.58 m).
Restricting neighbours to the same capture month barely moves them (55.6%, 30.8%, 19.7%), so this is not two drives overlapping; it is imagery captured about 3 m apart or closer.
Sydney's two-sided gap median is 3.13 m too, and that estimator needs neighbours on opposite sides, so the 3 m is spacing along one track rather than a parallel lane.

**In these three tiles the sub-5 m shares are lower bounds and the medians upper bounds.**
They are the tiles where the 5 m lattice had not converged (see Method): measured on the panos the 10 m sub-lattice alone found, the shares are 52.2% (Sydney), 14.3% (Amsterdam) and 13.3% (Zurich), and the medians 4.44 m, 9.34 m and 9.63 m.
The one halving measured, 10 m to 5 m, moved all three toward closer spacing, so a finer sweep would most likely strengthen the finding; that is an inference, and how far is not measured.
Third-party answers can hide official panos as well (45.2% of Zurich's answers, 30.8% of Amsterdam's), which pushes the same way.
In the other 17 tiles the 10 m sub-lattice gives a median at most 0.10 m above the 5 m one (Pittsburgh, 9.34 against 9.24 m, is the largest; `sublattice_10m` per tile).
Sydney's tile has a median capture year of 2016, against 2022–2026 in the other tiles.
In each tile 95–97% of these panos come from one capture month, and 81–90% have their two nearest panos of their own month on opposite sides ([`grid-density.md`](grid-density.md), #223).
In Amsterdam and Zurich that month is a separate program, as in Seattle: 30.8% and 20.4% of the tile's panos, and none of its 9–11 m ones.
In Sydney it is 72.8% of all the tile's panos and 38.2% of the 9–11 m ones, so there the month share says little about the mode.
What carried the camera is not attributed; a non-car rig is the obvious candidate and is untested.

Same-month restriction does tighten the ordinary tiles: the 9–11 m share rises from a median 73.25% to 79.35%, and Pittsburgh's sub-5 m share falls from 9.6% to 0.7%, which is adjacent drives being removed.

### 6. Mapillary on the same tiles

| | Median tile (IQR) | Range |
|---|---|---|
| NN within one sequence | 3.17 m (2.94–3.94) | 1.19–15.08 |
| NN, all sequences pooled | 2.11 m (1.40–2.97) | 0.0–3.93 |
| Panos per occupied 10 m cell | 3.5 (2.52–4.88) | 1.75–17.65 |
| Mean passes per occupied cell | 1.18 (1.01–1.50) | 1.0–5.91 |
| 360° panos relative to GSV, same area | 1.25× (0.83–2.68) | 0.19–7.68 |

The tile figures agree with the city-wide ones (3.17 m against 3.54 m within a sequence; 2.11 m against 2.85 m pooled).
Where a tile has one pass, pooled and within-sequence coincide (Pittsburgh, Los Angeles, Mexico City, Bogotá, Mechelen).
Where it has many, they separate widely: Vancouver, WA has 346 sequences in the tile, 15.08 m within a sequence and 0.42 m pooled.

**The pano-count ratio is conditional on selection.**
Tiles were required to hold at least 500 Mapillary 360° panos, so "1.25× GSV" describes ground Mapillary has imaged well, never Mapillary's coverage in general.
Cleveland's pooled median is 0.0 m with 1.03 passes per cell: 91.4% of its panos share an exact position with another pano, and 58.5% are later copies of a pano at the same position in the same pass (one contributor, one day), which looks like a re-upload and is not extra views.

## What this decides

- **A 5 m thinning cell for Mapillary 360° imagery matches its native single-pass spacing** (3.5–5 m), and a 10 m cell matches GSV's.
- **GSV needs no thinning at 10 m or below.**
- **"Mapillary is denser than GSV" is two different claims.**
  Per pass it is about 2–3× (3.5–5 m against 10 m).
  Pooled it is 3–7× for the typical city or pano (3–6× with same-pass duplicates collapsed), but the extra views are mostly neighbouring frames of the same pass: only 24.59% of imaged cells saw a second pass.
- **The earlier three-city figures stand for within-sequence spacing and overstated pooled density.**

## Caveats

- **The frame is not a random sample of cities.** It is catalog cities with abundant Mapillary 360° imagery: US-heavy, weighted toward places added because coverage was known to be good, and shaped by a few prolific contributors. The country-balanced rows show how far that moves the medians.
- **Positions carry error.** Mapillary positions are quantized (about 0.45 m) and carry consumer-GPS error of several metres, which is why the location cell is 10 m. Sub-metre pooled distances are at the measurement floor.
- **A pass is (contributor, capture date).** Driving both directions of a street in one day is one pass, though it gives views from both sides; the same contributor on two days is two.
- **Same-day copies are in the headline pooled numbers.** Deduplication is by image id, so a re-uploaded drive counts twice; the collapsed row in section 2 is the measure without them, and it collapses only exact positions, so a re-upload whose positions moved is still counted.
- **Pooled views can be years apart.** The 2023-or-later rows restrict to recent imagery.
- **GSV's "one pass" is a capture month**, which cannot separate two drives in one month.
- **GSV is what the documented API returns:** one current pano per location. Older captures of the same place are not in these numbers.
- **20 tiles is 20 km².** The GSV figure is consistent across them, but the three anomalous tiles show that a single tile can be far from 10 m.
- **The 5 m lattice is a census only where GSV is about 10 m.** In the three dense tiles it had not converged, and third-party answers can hide official panos, so their sub-5 m shares are lower bounds (finding 5).
- **Single-pass cells are probably overcounted.** GPS error of several metres against a 10 m cell can put two passes along one street into neighbouring cells, so "75.41% of cells saw one pass" leans high. The direction is reasoned, not measured.
- **The all-pano pooled percentiles are interpolated** inside 0.25 m histogram bins, so their second decimal is not a measurement; a per-city 10.0 m is the censoring value (nothing within 10 m), not a distance.
- **One catalog row spells its country `TURKEY`** where the others carry two-letter codes; it is the only city in that country, so the country count is unaffected.

## Replicating

Every step is a committed script reading a committed input list.

```bash
# 1. Frame: pin each city's run files (read-only catalog query, stdlib only, on the catalog host).
ssh HOST 'python3 - --db-path /path/to/streetscape_tracker.db' \
    < scripts/pano_spacing_cities_select.py > docs/experiments/pano-spacing-cities_manifest.csv

# 2. Download the pinned Mapillary runs in ONE rsync (about 10 GB), into the gitignored tree.
python scripts/pano_spacing_cities_select.py \
    --emit-files-from docs/experiments/pano-spacing-cities_manifest.csv > experiments/pano-spacing-cities/files_from.txt
rsync -a --files-from=experiments/pano-spacing-cities/files_from.txt HOST:/path/to/data/ experiments/pano-spacing-cities/

# 3. Mapillary analysis. The second form is the only writer of the committed record.
python scripts/pano_spacing_cities_analyze.py
python scripts/pano_spacing_cities_analyze.py --docs-dir docs/experiments

# 4. Tiles: candidate cities, their pinned GSV grid runs (one more rsync), then one tile each.
python scripts/pano_spacing_cities_tiles.py --pick-cities > experiments/pano-spacing-cities/gsv_candidates.txt
python scripts/pano_spacing_cities_select.py --emit-files-from docs/experiments/pano-spacing-cities_manifest.csv \
    --gsv-cities experiments/pano-spacing-cities/gsv_candidates.txt > experiments/pano-spacing-cities/gsv_files_from.txt
rsync -a --files-from=experiments/pano-spacing-cities/gsv_files_from.txt HOST:/path/to/data/ experiments/pano-spacing-cities/
python scripts/pano_spacing_cities_tiles.py --place --out docs/experiments/pano-spacing-cities_tiles.csv

# 5. GSV sweep. SPENDS REQUESTS on the streets key: run the checklist in docs/operations.md first.
python scripts/pano_spacing_cities_collect.py --estimate
python scripts/pano_spacing_cities_collect.py --confirm-checklist --limit-tiles 1   # canary
python scripts/pano_spacing_cities_collect.py --confirm-checklist

# 6. Matched-tile analysis and figures. --derive reads the raw sweeps; --gsv-only needs only git.
python scripts/pano_spacing_cities_gsv_analyze.py --derive
python scripts/pano_spacing_cities_gsv_analyze.py --docs-dir docs/experiments
python scripts/pano_spacing_cities_gsv_analyze.py --gsv-only --in-dir /tmp/gsv-only   # a working copy
python scripts/pano_spacing_cities_figures.py
```

What re-runs exactly, and what does not:

- **Steps 3 and 6 are offline and deterministic** given the manifest's files: the samples are seeded, and the committed JSON regenerates from them.
- **Step 1 is not meant to reproduce.** The catalog gains runs nightly, so a later selection is a newer, larger frame; that is how to refresh the study. To reproduce this one, start from the committed manifest at step 2.
- **Step 5 cannot be repeated**, because imagery changes. Its reduction is committed as `pano-spacing-cities_gsv_panos.csv.gz` (position, capture month and sweep date of each official pano, and whether the 10 m sub-lattice found it, without pano ids, which Google asks not be persisted) and `pano-spacing-cities_gsv_sweeps.csv` (each tile's requests, timing, failed points and third-party answers).
  So the GSV half of step 6 re-runs from git alone with `--gsv-only`, which skips the Mapillary half and writes a working copy; `tests/test_pano_spacing_cities.py` checks that it reproduces every committed GSV figure.
  The full `--docs-dir` record also needs the Mapillary run files from step 2.
- **The raw sweeps are archived** on the catalog host, in `archive/pano-spacing-cities/` of its checkout (29 files, about 17 MB, with a `SHA256SUMS`).
  They are the only input here that is neither in git nor repeatable, and `--derive` needs them: copy that folder's contents back to `experiments/pano-spacing-cities/`.
  The 317 Mapillary and 32 GSV run files are not duplicated there, because step 2 and step 4 fetch them from the same host's `data/`; on 2027-01-01 all 349 matched the copies this study used, by SHA-256.
- **The collector reads `.env` from the working directory**, opens no catalog, and writes its spend to `collect_log.json` beside the raw sweeps. It refuses to send anything without `--confirm-checklist`, since it shares a key with the nightly batch and nothing enforces their combined rate.
- **Figures** are byte-reproducible only under the same matplotlib and freetype build; verify a change by the JSON.

Committed beside this file: `pano-spacing-cities_manifest.csv`, `_metrics.json`, `_cities.csv`, `_tiles.csv`, `_tiles_metrics.json`, `_tiles_summary.csv`, `_gsv_panos.csv.gz`, `_gsv_sweeps.csv`.
Raw run CSVs and tile sweeps stay in the gitignored `experiments/pano-spacing-cities/`.
The estimators are pinned by `tests/test_pano_spacing_cities.py`.

## Open

- **What carried the camera for GSV's 3 m imagery** (Sydney, Amsterdam, Zurich here; Seattle in `grid-density.md`). Nearly all of it comes from one capture month per place (#223), and Seattle's is off the drive network; whether these three are is untested.
  The committed pano table has the positions; checking them against pedestrian-only ways and water in OSM would test the non-car-rig explanation.
- **Ordered along-track gaps** for Mapillary need millisecond capture times, which the published CSV does not carry.
