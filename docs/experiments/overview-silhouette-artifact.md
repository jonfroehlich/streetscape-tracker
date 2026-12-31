# Overview silhouettes: what a coverage shape per run costs, and what it shows

**Ran:** 2026-12-30, on the DEV catalog (a laptop copy, not production) ·
**Verdict:** cheap enough to publish for every run, and it shows where coverage is, never how much.
A 64 px, 16-level raster adds a mean 761 B to a GSV run's own summary JSON (p90 1,527), and the busiest overview screen measured asks for 41 of them.

## The question

[#139](https://github.com/jonfroehlich/streetscape-tracker/issues/139) replaces the overview map's flat city rectangles with the shape of each city's coverage.
That needs a small raster per run, so: how large is it, where should it live, does it agree with the published statistics, and how many would a page load fetch?

## Method

`scripts/overview_silhouette_analyze.py` reads files already on disk; no network, no credentials, the catalog opened read-only.
It takes the latest run of every (city, provider): 1,144 GSV runs and 4 census runs (three Mapillary, one Panoramax), 725,078,334 rows.
Each is loaded through `load_city_csv_file` and rastered by the builder the pipeline uses.
Bytes are gzip level 9 of the block as JSON; the PNG holds the same three channels at 8 bits; the year variant adds a median capture year per pixel, one byte each.
Percentiles are over runs, one value per run.

## Findings

### Size

| Bytes per run | Metric | n | p10 | p50 | p90 | max | mean |
|---|---|---|---|---|---|---|---|
| GSV, 32 px | `summary.gsv.bytes.32` | 1,144 | 235.0 | 387.5 | 590.7 | 767.0 | 400.44 |
| GSV, 64 px (shipped) | `summary.gsv.bytes.64` | 1,144 | 260.3 | 690.0 | 1,538.1 | 2,691.0 | 810.52 |
| GSV, 128 px | `summary.gsv.bytes.128` | 1,144 | 273.3 | 1,081.5 | 4,382.0 | 9,735.0 | 1,753.89 |
| GSV, 64 px as a PNG | `summary.gsv.png_bytes` | 1,144 | 269.3 | 984.5 | 2,149.0 | 3,427.0 | 1,106.76 |
| GSV, 64 px with a year per pixel | `summary.gsv.with_year_bytes` | 1,144 | 378.3 | 1,114.5 | 2,671.4 | 4,310.0 | 1,337.7 |
| GSV, the run JSON without it | `summary.gsv.json_bytes` | 1,144 | 959.0 | 1,245.5 | 2,066.4 | 3,212.0 | 1,396.65 |
| GSV, what embedding adds | `summary.gsv.json_delta_bytes` | 1,144 | 187.3 | 627.5 | 1,527.4 | 2,729.0 | 761.1 |
| Census, 64 px | `summary.census.bytes.64` | 4 | 179.1 | 430.0 | 1,438.3 | 1,777.0 | 700.5 |

- 128 px costs 2.2× the mean of 64, and a capture year 1.65×.
- A PNG is 1.37× the string, so the text form costs nothing.
- All GSV rasters together are 927,233 B, which is why they stay out of the aggregate that every page load fetches.

### Agreement

- The backfill's narrow read gives the same block as a full load on all 1,148 runs.
- Grid points and covered points equal `calculate_coverage_stats` on every run.
- **The failed-request count differs on 3 runs, and there the statistic is wrong, not the raster.**
  These legacy GSV files hold two rows for one point that disagree (an `OK` and a `ZERO_RESULTS`, say).
  `num_points_with_errors` is a remainder, so it subtracts such a point once per answer, and comes out at 6, -54, -36 where the raster counts 8, 1, 0.
  Left alone here: it changes a published statistic's definition, not this raster.

### What it shows

| Percent | Metric | n | p10 | p50 | p90 | max | mean |
|---|---|---|---|---|---|---|---|
| GSV, grid points covered | `summary.gsv.coverage_pct` | 1,144 | 9.12 | 28.52 | 62.24 | 100.0 | 32.68 |
| GSV, pixels lit | `summary.gsv.lit_pct` | 1,144 | 17.71 | 43.06 | 82.94 | 100.0 | 46.21 |
| GSV under 10% covered, pixels lit | `summary.gsv.lit_pct_of_cities_under_10pct_coverage` | 118 | 6.32 | 15.84 | 42.33 | 73.56 | 19.57 |
| GSV, covered points out of census reach | `summary.gsv.covered_beyond_census_reach_pct` | 1,133 | 58.57 | 65.77 | 70.87 | 91.38 | 64.97 |

- **A lit pixel overstates a sparse city**, since one covered point lights it: the median city covers 29% of its points and lights 43% of its pixels.
  So the share of pixels lit is not a figure to publish; it also changes with the raster's size.
- 26 of 1,144 GSV runs light over 95% of their pixels and gain nothing over a rectangle.
- **Shapes are not comparable between providers.**
  A census assigns an image to its nearest grid point, at most half a cell's diagonal away (14.1 m at a 20 m step); for the median GSV run, 66% of covered points have their panorama farther than that.
- 139 GSV runs hold a failed request, but only 44 have a pixel where nothing was found and something failed; the worst is Liberia, Costa Rica, with 1,474 of 3,969.

### Requests per screen

A 1440×900 view padded by a quarter on each side, centred on each GSV city in turn, counting cities of at least 40 px:

| Zoom | Cities that big anywhere | Requests p50 | p90 | max | Most drawn |
|---|---|---|---|---|---|
| 5 | 4 | 2.0 | 4.0 | 4.0 | 4 |
| 6 | 12 | 5.0 | 8.0 | 10.0 | 10 |
| 7 | 62 | 14.0 | 24.0 | 32.0 | 32 |
| 8 | 157 | 12.0 | 17.0 | 20.0 | 20 |
| 9 | 363 | 7.0 | 18.0 | 41.0 | 41 |
| 10 | 589 | 4.0 | 13.0 | 29.0 | 29 |
| 11 | 850 | 2.0 | 8.0 | 23.0 | 23 |
| 12 | 1072 | 2.0 | 4.0 | 14.0 | 13 |
| 13 | 1130 | 1.0 | 3.0 | 10.0 | 9 |
| 14 | 1135 | 1.0 | 2.0 | 7.0 | 5 |

### Cost

The largest run of each group, one step per process, on a laptop that was busy with other work, so the times are upper bounds.

| Run | Step | Read, s | Step, s | Peak GB |
|---|---|---|---|---|
| Mapillary, 16.6M rows | narrow read | 21.11 | – | 0.94 |
| Mapillary, 16.6M rows | narrow read + raster | 21.16 | 1.23 | 1.95 |
| Mapillary, 16.6M rows | full read | 40.44 | – | 5.46 |
| Mapillary, 16.6M rows | full read + coverage statistics | 40.98 | 9.23 | 8.94 |
| GSV, 39.3M rows | narrow read | 52.87 | – | 10.32 |
| GSV, 39.3M rows | narrow read + raster | 54.1 | 15.36 | 10.23 |
| GSV, 39.3M rows | full read | 72.48 | – | 12.57 |
| GSV, 39.3M rows | full read + coverage statistics | 73.02 | 23.62 | 12.42 |

- The raster is cheaper than the coverage statistics the pipeline already computes on the same frame.
- **The backfill's narrow read saves little memory on a GSV run**, because the 50 m rule needs both coordinate pairs: 10.32 GB against 12.57 GB.
  A census needs three columns: its read drops from 5.46 GB to 0.94 GB, and building the raster takes the backfill's own peak to 1.95 GB.

## Decision

- 64 px and 16 levels, embedded in the per-run JSON, with one flag in the aggregate.
- No capture year in this slice: it gives the age ramp a second meaning, and can be added later.
- One opacity for every lit pixel, and the popup's percentage as the only "how much".

## Not measured

Production's catalog and any KartaView run; the development copy has none.
