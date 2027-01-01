# GSV query radius: how far from its grid point is the pano Google returns?

**Ran:** first measured in [#367](https://github.com/jonfroehlich/streetscape-tracker/issues/367) on 60 of 1,171 archived GSV city files (seed 0); re-measured 2026-09-29 by `scripts/gsv_query_radius_audit.py --sample 60 --seed 0` on 60 of the 1,157 cataloged GSV runs in a local `data/` copy, no API calls; rows beyond 1 km split by copyright, and one grid point re-queried with one request, 2027-01-01 ([#395](https://github.com/jonfroehlich/streetscape-tracker/issues/395)) ·
**Verdict:** Google's metadata `radius` is a hint, not a bound.
10.4% (issue) and 11.2% (re-measure) of rows with a pano sit more than 50 m from their query point, so a GSV pano now counts for its grid point only within `analysis.GSV_QUERY_RADIUS_M` (50 m).
Far does not mean third-party: 17 of the 1,017 rows beyond 1 km are official Google imagery, and Google still answers a Newark, NJ point with one of those panos, in northern India.

**Provenance.** The re-measure's numbers trace to [`gsv-query-radius_metrics.json`](gsv-query-radius_metrics.json), `generated_by` `scripts/gsv_query_radius_audit.py --sample 60 --seed 0`.
The issue's numbers are the original measurement, kept beside them; its sampling script lived in the issue, not the repo, so they trace to nothing committed.
The re-queried point traces to [`gsv-query-radius_requery.json`](gsv-query-radius_requery.json), `generated_by` `scripts/gsv_requery_point.py`.
The 2027-01-01 re-run measured the same 60 files as 2026-09-29, which the metrics now record as `sample_files_sha256`.
Every count, share and distance came back identical; ten worst-case query coordinates moved by at most 1.4e-14 degrees, because the loader has since read coordinates exactly (#425), and the new digits are the ones in the CSVs.
The two samples are different files: same size and seed, but the issue sampled a 1,171-file corpus and the script samples the catalog's 1,157 runs, so seed 0 draws a different 60.
The local `data/` is a laptop copy, not production's catalog, so neither is a statement about production's current series.

## The question

`download_gsv.py` queries the Street View metadata endpoint with no `radius`, so Google applies its documented default of 50 m.
It stores `pano_lat`/`pano_lon`, but nothing ever checked how far the returned pano is from the query point.
Every row with a pano counted as a covered grid point, however far away the pano was.

## Method

A seeded random sample of 60 GSV run files.
For every row with a pano (status OK or NO_DATE, both pano coordinates present), the haversine distance from `(query_lat, query_lon)` to `(pano_lat, pano_lon)` (`geoutils.haversine_m`, the function the rule itself uses).
The script reads each file through the loader with `raw=True`, i.e. as Google answered it, and takes its file list from the catalog's `runs.csv_filename`, never from a glob of `data/`.

## Results

| | issue #367 | re-measure |
|---|---|---|
| files | 60 of 1,171 | 60 of 1,157 |
| rows with a pano | 8,652,929 | 4,619,715 |
| pano > 50 m from its query point | 901,700 (**10.4%**) | 518,660 (**11.2%**) |
| pano > 100 m | 187,035 (2.2%) | 124,515 (2.7%) |
| pano > 1 km | 3,068 (0.04%) | 1,017 (0.02%) |
| files with any row > 50 m | 57 of 60 | 60 of 60 |
| files with any row > 1 km | 21 of 60 | 22 of 60 |
| > 50 m rows with a non-Google `copyright_info` | 26,592 (2.9%) | 6,671 (1.3%) |

The re-measure also has the per-file distribution, which the issue did not quote.
The share of a file's pano rows beyond 50 m is p10 5.9%, p25 9.9%, **p50 12.5%**, p75 16.7% and p90 19.9% (n = 60, min 1.5%, max 27.4%).
So the pooled figure is close to the typical file, not a few bad cities averaged in.
Either way the bulk of the overshoot is Google's own panos at 50–100 m.

### Whose panos are beyond 1 km

Of the re-measure's 1,017 rows beyond 1 km, 1,000 (98.3%) carry a non-Google copyright, **17 (1.7%) are official Google imagery**, and none lacks a copyright.
Official means the whole string is `© Google` or `© YYYY Google` (`analysis.is_google_copyright`).
The 17 rows are in 2 of the 60 files and come from only 3 panos, so the list below is the whole distribution; percentiles of it would say less.

| file | pano | rows | distance | capture date |
|---|---|---|---|---|
| Newark, NJ | `QH6cQO3HkezSmQY8xumenA` at (27.5181, 82.0492) | 11 | 12,043.8–12,043.9 km | 2014-02 |
| Newark, NJ | `YnN-ZxcIQlMls0ImHQVv0Q` at (40.6456, -74.0133) | 1 | 14.6 km | none |
| Santa Fe, NM | `vQucymSH33SlHEu3OhGApg` at (35.7258, -105.9012) | 5 | 2.39–2.43 km | 2015-08 |

So a far pano is usually third-party but not always, and `© Google` does not vouch for a pano's location.
The 50 m rule needs no change for these rows, because it goes by distance and never asks whose pano it is.

### Worst cases

Issue #367 sample, described as the issue described it (nothing committed can re-check its "user photosphere"):

| city | worst distance | what came back |
|---|---|---|
| Anchorage, AK | 11,185 km | pano at (9.50, 76.34), Kerala, India; `© D R` |
| Holyoke, MA | 8,586 km | `pano_lat == pano_lon` (42.2176, 42.2176), a malformed location |
| Lisbon | 4,404 km | pano at (3.6e-08, 3.6e-08), i.e. Null Island |
| Da Nang | 649 km | Mekong Delta; user photosphere |
| Ouray, CO | 631 km | southern New Mexico; user photosphere |
| St. Louis, MO | 385 km | Kansas City; user photosphere |

Re-measure (every file's worst is in the metrics JSON):

| city | worst distance | what came back |
|---|---|---|
| Vernon, AL | 12,704 km | pano at (23.16, 57.27), Oman; `© Tharaka Abesinghe` |
| Newark, NJ | 12,044 km | pano at (27.52, 82.05), northern India; **`© Google`** (see "The Newark point, re-queried") |
| Istanbul | 1,138 km | pano at (37.23, 41.33), southeastern Turkey; `© haLit Aslan` |
| Clay, WV | 45.9 km | third-party (non-Google copyright) |
| Wichita, KS | 30.4 km | third-party (non-Google copyright) |

The re-measure's sample holds no `lat == lon` or Null Island pano, so those malformed shapes are real (the issue found them) but rare.

### The Newark point, re-queried

One metadata request was sent for the worst Newark row on 2027-01-01 at 22:01:55 UTC, in the collector's own form (`location` only, no `radius` or `source`).

| | stored 2025-02-01 | answered 2027-01-01 |
|---|---|---|
| query point | (40.68360722624388, -74.16337647097963) | the same |
| pano | `QH6cQO3HkezSmQY8xumenA` | the same |
| pano location | (27.51808131353313, 82.04920811206296) | the same |
| capture month | 2014-02 | 2014-02 |
| copyright | `© Google` | `© 2027 Google` |
| status | `OK` | `OK` |

**The fault is live and reproducible**: 23 months later Google returned the same pano at the same place, 12,044 km from the point asked about.
It is not a storage error of ours: the coordinates Google sends are the ones in the CSV, digit for digit.
What one request cannot say is whether the lookup matched the wrong pano or a Newark pano carries the wrong coordinates.
The place is at least a plausible one for a real pano: it is 0.2 km from the coordinates Wikipedia gives for Shravasti, a historic town in Uttar Pradesh, which hints at the lookup rather than the coordinates.
It was not asked whether the other ten Newark rows, or the other two far official panos, still come back.

**Correction:** this writeup and #395 first put the pano in Nepal.
It is in India: in the vendored GeoNames data (`data_sources/cities15000.txt`) the nearest city is Balrampur, India, 17 km away, the Indian town of Bhinga lies farther north than the pano, and the nearest Nepali city is 73 km away.

The copyright year is the year of asking, not of capture: a 2014 pano answered on New Year's Day 2027 says 2027.
That is one answer, but it agrees with the official-Google test accepting any four-digit year.

Google's pages were read on the day, before the request (each last updated 2026-12-16).
The [metadata page](https://developers.google.com/maps/documentation/streetview/metadata) says metadata requests "are available at no charge" and consume no quota.
The [usage and billing page](https://developers.google.com/maps/documentation/streetview/usage-and-billing) does not say so itself; it lists a metadata SKU, whose free monthly cap is "Unlimited" in the [price list](https://developers.google.com/maps/billing-and-pricing/pricing).

### The radius is not even monotone

In ProjectSidewalk/SidewalkWebpage#5114, a `radius=25` query in Teaneck returned a pano 77 m away where `radius=50` returned a closer one, 45.8 m.
And in ProjectSidewalk/SidewalkWebpage#5091, a `radius=25` query for a Seattle street returned a photosphere in Syracuse, NY, 3,498 km away.

**Flagged, per this directory's rule:** these numbers contradict what the vendor documentation implies.
Google documents `radius` (default 50) as the distance within which to search for a panorama; it does not say a pano outside that radius may come back.
The metadata page also says "the panorama imagery is accurate to 50 meters", without saying what that measures; no reading of it covers the Newark answer.

## Decision

- **Tolerance 50 m**, because it is what the collection always intended (the documented default the downloader never overrides).
  A tighter value would bring grid coverage closer to "a pano near this spot", but it would also be a definition this data never asked for.
- **A read-side rule, never a rewrite.**
  The CSV records what Google said.
  `analysis.apply_query_radius` reclassifies a far pano as status `OUT_OF_RADIUS` at the loader seam, and `city.js` mirrors it.
- **GSV only.**
  The census providers assign panos to grid points from exact tile or bbox geometry, and the road walk bounds sample-to-pano distance itself (25 m), so neither has this overshoot.

The architecture is in [`docs/architecture.md`](../architecture.md), under "GSV query radius".

## Caveats

- The share is over **rows with a pano**, and GSV holds one row per grid point.
  So 10.4–11.2% is also the share of covered grid points that flip to uncovered at 50 m.
  That is a large move for a published coverage number, which is why the repair is a REQUIRED deploy step, run over the whole series in one pass before the next nightly run (`docs/operations.md`, "Deploying a stats-definition change").
- 60 files is a sample.
  `scripts/gsv_query_radius_audit.py --sample 0` measures every cataloged GSV run on disk, and the first full pass of `scripts/recompute_run_stats.py` reports the per-run count on every line.
- Sending an explicit `radius` in the request would make the intent visible, but it cannot be the bound (see the Teaneck case).
  It also changes what we ask the provider, which falls under CLAUDE.md's READ THIS FIRST, so it is not part of this change.

## Replicate

`python scripts/gsv_query_radius_audit.py --data-dir <data dir> --sample 60 --seed 0` rewrites the metrics JSON; it opens the catalog read-only and makes no API calls.
It exits 2, writing nothing, if the same arguments now draw different files than the record names (a catalog that has gained runs), unless `--allow-new-sample` is given.
`python scripts/gsv_requery_point.py --dry-run` shows the re-query without sending it; a real run sends one request on the streets key and refuses an `--out` that already exists.
`scripts/recompute_run_stats.py --provider gsv` as a dry run names the reclassified row count for each run it would change.
