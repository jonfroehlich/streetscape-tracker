# CSV float parse: does the loader read coordinates as they are on disk?

**Ran:** 2026-10-05, on the DEV catalog (a laptop copy, not production) ·
**Verdict:** no — pandas' default C parser read 4.6–5.6 % of walk latitudes and 37.3–38.6 % of longitudes one ULP off their own text.
That moved 9 sample keys across six walk CSVs (Seattle 5 of 247,292, Corvallis `all_public` 2 of 83,928 per provider), and the default parser scored all 9 uncovered.
Under round-trip the two gsv walks' scores move; Corvallis mapillary `all_public`'s 2 samples cover nothing either way.
Fixed with `float_precision="round_trip"` in `fileutils.load_city_csv_file` (issue #425); no grid statistic moves.

## The question

[#425](https://github.com/jonfroehlich/streetscape-tracker/issues/425) was found by the walk recompute (#262): its frame check could not match a handful of regenerated samples to their own CSV rows by the exact 9-decimal key, although the CSV text was exactly the sample's `repr`.
Every road-walk collector reads its CSV back through `fileutils.load_city_csv_file`, and `street_coverage.compute_streetwalk_coverage` joins samples to rows on `road_sampling.quantize_coord`'s 9-decimal key.
So the question is how often the loader's parse differs from the text, and what that costs each consumer of the loaded coordinates.

## Method

Read entirely out of files already on disk; no network, no credentials, the catalog opened read-only.
`scripts/csv_float_parse_analyze.py` does three things.

- **Walk CSVs.** Every CSV `street_walks` names, its `query_lat`/`query_lon` read three ways: pandas' default parser, `float_precision="round_trip"`, and Python's correctly rounded `float()` of the text.
  The script refuses unless round-trip equals `float()` of the text on every value, since that is the reference everything else is compared to.
  Keys are built from Python floats (`.tolist()`), as the scorer's own `zip` over a Series yields them; `round()` on an `np.float64` takes numpy's path and can land a half-way value on the other side, which would miscount.
- **Walk scoring.** Each walk re-scored by `recompute_streetwalk_stats.recompute_walk` against its frozen GraphML, once through the real loader with the default parser and once with round-trip.
  Both use the current coverage definition (#257 included), so the difference is #425's alone.
- **Grid runs.** The four largest dated grid runs per provider (8 runs, 18,229,993 rows), loaded through the real loader under both parsers, compared on every `calculate_run_stats` value (tolerance 1e-9, `recompute_run_stats._equalish`'s), query-radius status, `count_grid_points`, `diff._grid_keys`, and the per-run JSON's center and bounds.

## Findings

Walk CSVs (dev catalog; every off value is exactly one ULP: 7.1e-15° for latitude, 1.42e-14° for longitude):

| Walk CSV | Rows | Lat off | Lon off | Keys shifted |
|---|---|---|---|---|
| Adrian gsv/drive 2026-07-17 | 464 | 26 (5.6 %) | 179 (38.6 %) | 0 |
| Seattle gsv/drive 2026-07-22 | 247,292 | 11,416 (4.6 %) | 92,273 (37.3 %) | 5 |
| Adrian mapillary/drive 2026-07-27 | 464 | 26 (5.6 %) | 179 (38.6 %) | 0 |
| Corvallis mapillary/drive 2026-07-27 | 25,555 | 1,178 (4.6 %) | 9,693 (37.9 %) | 0 |
| Corvallis mapillary/all_public 2026-07-27 | 83,928 | 3,892 (4.6 %) | 31,359 (37.4 %) | 2 |
| Corvallis gsv/all_public 2026-07-27 | 83,928 | 3,892 (4.6 %) | 31,359 (37.4 %) | 2 |

Across the six files the latitude share runs 4.6 % to 5.6 % (p50 4.6 %) and the longitude share 37.3 % to 38.6 % (p50 37.6 %).
The issue's "21–22 % of query coordinates" is the pooled share over both columns (0.21 here); the per-column split is the shape worth keeping.

Scoring, default → round-trip loader:

- **Seattle gsv/drive**: the 5 shifted samples were scored uncovered and are now covered; `edges_fully_covered` 32394 → 32399, `length_km_covered` 3615.349 → 3615.424, `coverage_pct_by_length` 98.4 → 98.5.
- **Corvallis gsv/all_public**: `edges_fully_covered` 24145 → 24146, `length_km_covered` 872.853 → 872.867; the published percentage does not move at one decimal.
- **Corvallis mapillary/all_public**: the same 2 samples shift, but nothing moves: a missed key scores a sample uncovered, and under round-trip their own rows carry nothing the scorer counts as covering them either.
- **The other three walks**: nothing shifts, nothing moves.
- The recompute's tolerance-only matches (`n_noise`) drop from 5, 2 and 2 to 0 on every walk.

Grid runs: across all 8, zero `calculate_run_stats` values move, zero query-radius status flips (largest `query_distance_m` change 2.5e-9 m), and `count_grid_points` and the diff's grid keys are identical.
The per-run JSON's `query_bounds` differs in the last digit in 3 runs and its center in 1, which is not a definition and changes no number anyone reads.
Loader wall-clock under round-trip is 1.15× to 1.42× the default over the 6 runs whose load took at least 0.1 s (p50 1.26); the 16,569,307-row Detroit Mapillary census went from 29.6 s to 37.1 s.
Memory is unchanged: the dtypes are the same.

## Decision

- **Fix the loader, not the scorer.**
  The text is exact, so the only wrong link is the parse; a correctly rounded read makes every 9-decimal key consumer right without a tolerant join in the scoring hot path, and it stops the loader misreporting what is on disk — the #226 rule (`capture-date-precision.md`), generalized from dates to floats.
- **The option applies to the whole `read_csv` call.**
  It reaches the `np.float64` columns only; nullable `Float64Dtype` columns (`pano_lat`, `pano_lon`) take another parse path, are unchanged, and nothing keys on them.
- **Accept the parse cost.** 1.15–1.42× wall-clock and no memory is a bounded cost on paths that already run in hours-budgeted windows.
- **The walk recompute keeps its 1e-8° frame tolerance**, so it never refuses a series over a sub-ULP difference, but a tolerance-only match is now flagged as unexpected.
- **No grid recompute and no run-diff recompute**: nothing they store moves.
- **The repair is the whole-series walk recompute** (`scripts/recompute_streetwalk_stats.py`), run once after deploy; the runbook is in `docs/operations.md`.

## Caveats

- Dev catalog only: six walk CSVs from three cities and eight dated grid runs.
  The walks are gsv and mapillary only; no kartaview or panoramax walk CSV was measured, although both walk channels run in production.
  The production re-measure is the walk recompute's dry run after deploy, which lists every walk that moves.
- pandas 3.0.1 on macOS.
  The misparse is in pandas' own C parser rather than libc, so it should not be platform-specific; the tests re-measure the premise so a pandas that fixes its parser is reported.
- **Update 2026-11-13 (#458): pandas 3.1 changed its parser.**
  Its `read_csv` documentation deprecates `float_precision` from 3.1.0: "All float precision modes now use the same converter."
  Nothing in the committed record was re-measured under 3.1; `tests/test_fileutils.py` checks on whatever pandas is installed that the #425 literal reads back exactly from 3.1 on and wrongly before it.
  The loader now passes the option only before 3.1, and this script refuses to run on 3.1 or later, where it would measure zero everywhere.
- **Update 2026-11-19 (#458): whether one given key moves is platform-dependent, on the same pandas.**
  This contradicts the "should not be platform-specific" caveat above for a single sample, though not for the parser.
  The end-to-end canary (`tests/test_recompute_streetwalk_stats.py`, the boundary-sample test) writes a walk CSV whose one boundary sample was found by search, on macOS arm64, to have its 9-decimal key moved by the default parser.
  On CI it held on the `ubuntu-24.04` image (20261025.353, CPython 3.12.15; run 40725635999, 2026-10-28) and failed on `ubuntu-26.04` (20261101.186, CPython 3.12.16; run 42259570882, 2026-11-06) with the same `requirements.lock` wheels (pandas 3.0.3): on the newer image the default parser moved no key of that CSV, on all four Python legs.
  The parser itself still misreads there: the `tests/test_fileutils.py` literal, a fixed text rather than a computed coordinate, kept passing on the same runs.
  On macOS the default parser moves that sample's key only at its exact float, not one ULP either side, so the likely cause is the sample's computed coordinate landing a ULP away under the image's maths library; that was **not confirmed** on the image, and nothing here measures how many production keys differ by platform.
  n = 1 sample on 2 images, so this bounds nothing about rates; the counts in Findings are macOS readings, and the loader fix does not depend on them.
- **Update 2026-12-01 (#473): the platform split has two halves, and the canary now searches at run time.**
  The 2026-11-19 guess above, that the sample's own float differs by platform, was reproduced on native Linux arm64 (`ubuntu:26.04` and `ubuntu:24.04` containers, `requirements.lock` wheels): the old hardcoded north end, `44.0501200169994`, puts its sample at `44.0500600085` there and at `44.050060008500004`, one ULP higher, on macOS and emulated amd64, and the default parser moves that sample's key only at the macOS float.
  Separately, the set of floats the default parser misreads splits by wheel build, macOS versus manylinux: of the canary's 600 latitudes beside half-way points, Linux keeps the same set on native arm64 (both images) and on emulated amd64, and macOS keeps a strict subset of it.
  So the "should not be platform-specific" caveat above is wrong for the parser too, not only for a single sample.
  Why CI's x86_64 image flipped between ubuntu-24.04 and ubuntu-26.04 is **still unexplained**: glibc 2.39 against 2.43 made no difference on native arm64, and emulated amd64 lacks FMA and AVX, so it reproduces the parser half but not CI's sample.
  No rate is quoted here, because none of these readings is a committed record.
  The canary (`tests/test_recompute_streetwalk_stats.py`, the boundary-sample test) no longer hardcodes its boundary: `_find_boundary_north` finds one on the running platform, and on a pandas before 3.1 the test fails rather than skips when it finds none.
  To replicate, install `requirements.lock` in `docker run --platform linux/arm64 ubuntu:26.04` and in `docker run --platform linux/amd64 python:3.12-slim`, and on macOS, then from the repo root compare two things the test module exposes.
  The sample: `_boundary_samples(44.0501200169994)` returns the boundary sample as its second item, and `_default_parse_moved([lat], [lon])` says whether its key moves.
  The parser's set: `_half_way_targets()` returns three values, the 600 latitudes, the kept ones and the fallback graph's samples (`floats, kept, _ = _half_way_targets()`); compare the kept ones' `repr`s across platforms.
- The asymmetry between columns (longitude roughly 8× latitude) is reported, not explained.
- Parse timings are single wall-clock readings on one laptop.

## Replicating

```bash
python scripts/csv_float_parse_analyze.py --data-dir data --docs-dir docs/experiments
```

The record is `csv-float-parse_metrics.json`; `tests/test_csv_float_parse_analyze.py` checks that this writeup still quotes it.
