# Census grid and walk clocks on different dates (issue #496)

Every number in "Results" is read from [`walk-grid-unpairing_metrics.json`](walk-grid-unpairing_metrics.json) beside this file, written by `scripts/walk_pairing_report.py` (its `generated_by` field) at the commit recorded in "What was run".

## The question

A census provider's grid run and road walk read the same census of the same frozen bbox, so when both run on one night the second reuses the first's census from `census_cache/` for 0 requests (#290).
Once the two channels' clocks drift apart, each falls due on its own night about 80 days after its own success, long after the other's 7-day cache entry has gone, and each pays a census of its own.

How many enabled cities have their two clocks on different dates, per census pair; how far apart; what does the duplicate census cost per cycle; and how many of them would the walk pull-in (#496) move off their GSV date?
This is the baseline the pull-in is measured against, and the same script is the read after one cycle (about 90 days after deploy).

## Prior figures, superseded

The issue reported, from an uncommitted ad hoc query on 2026-12-08, 324 of 1,332 enabled cities with both Mapillary clocks set on different UTC dates and about 13,800 duplicated requests per 90-day cycle.
Those figures were read from `schedule_state` and priced from each city's latest run whatever it reused; the committed script reads the dated series and prices from the run that paid, so they were not expected to agree exactly.
The committed run gives 321 of 1,335 and 13,781 requests, two weeks later and priced only at gaps of 7 days or more.
The earlier figures are quoted only as reported in #496, superseded by the JSON.

## Method

- **Population.** Enabled cities (`cities.enabled = 1`) with both clocks set for the pair, for every census pair in the scheduler's `CENSUS_WALK_OF`: `mapillary`/`mapillary_streets`, `kartaview`/`kartaview_streets`, `panoramax`/`panoramax_streets`.
- **A clock** is the channel's newest dated collection on or before `--as-of`: the grid's newest `runs.run_date` (excluding `is_baseline` legacy imports, which are not collections), the walk's newest `street_walks.run_date` at `network_type = 'drive'` (the scheduled series).
  Reading the dated series rather than `schedule_state.last_success_at` is what keeps a past date's reading stable after later nights land; `schedule_state` holds only the newest stamp.
  When `--as-of` is today, the dates are cross-checked against `schedule_state` and the disagreements counted.
- **Un-paired** means the two clocks are on different dates; split by which is newer and bucketed by gap: 1–6, 7–29, 30–59 and ≥ 60 days.
- **GSV alignment.** Of the un-paired, how many have the grid on the city's latest gsv run date, and how many have the walk on the city's latest gsv walk date.
  The pull-in moves the walk to the grid's date, so the second count is the GSV walk alignment it can cost.
  Those walks are pulled all the same (decided 2026-12-21), so the count is a record of the cost, not a gate.
- **Duplicate price.** For the un-paired with a gap of 7 days or more (a smaller gap is probably re-paired next cycle by the cache window), each city's latest grid run on or before `--as-of` that fetched its census itself.
  A paying run names its OWN channel in `census_fetched_by` (each provider's fetch returns `checkpoint_channel` there, and `cli.py` writes it); a run that reused a sibling's census records 0 requests and names the sibling, and pricing from it would make the duplicate look free.
  **A NULL with a request count also prices, by choice**: the column arrived with the cache in v14, and before v14 no run could reuse a census, so such a row paid for itself.
  `api_requests IS NOT NULL` is what keeps out the legacy importers' rows (baseline, no count); the one other way a NULL with a count reaches the catalog is `import-bundle` copying a pre-v14 row from an older laptop catalog, the same case.
  How many prices rest on that choice is reported as `priced_from_unmeasured`.
  For KartaView `api_requests` holds the sweep's cumulative total, which is the census price.
  Reported as n, total, mean, median, p90 and the min/p25/.../max distribution (`scripts/experiment_stats.py`).

## What was run

The script ran unmodified at commit `d8045d0`, as of 2026-12-22 (the default, the run's UTC date), in 1.7 s.
**It read a copy of the live production catalog, not the catalog on its host.**
The copy was made on 2026-12-22 UTC with no `run-due` in flight and an empty WAL, at schema v23, and its sha256 matched the live file (`7ec2ba6f313153c0009744ba76665ca81853faf81782d31be88f9a858517337d`).

```bash
python scripts/walk_pairing_report.py --config config/scheduler.makelab1.toml \
    --db-path <copy> --json <out>
```

The script opens the catalog read-only and refuses any schema version but its own; it makes no provider request and never lists `data/`.

## Results

| Pair | Cities with both | Un-paired | Of which walk not a member now | Grid newer / walk newer | 1–6 / 7–29 / 30–59 / ≥ 60 d | Grid on gsv date | Walk on gsv walk date |
|---|---|---|---|---|---|---|---|
| mapillary | 1,335 | 321 | 0 | 188 / 133 | 74 / 84 / 106 / 57 | 169 | 62 |
| kartaview | 880 | 46 | 0 | 8 / 38 | 19 / 23 / 0 / 4 | 28 | 44 |
| panoramax | 472 | 118 | 0 | 98 / 20 | 117 / 0 / 0 / 1 | 19 | 22 |

| Pair | Priced n (gap ≥ 7 d) | Of which pre-v14 rows | Total | Mean | Median | p90 | No paid run |
|---|---|---|---|---|---|---|---|
| mapillary | 247 | 0 | 13,781 | 55.8 | 18.0 | 180.8 | 0 |
| kartaview | 27 | 0 | 156 | 5.8 | 6.0 | 8.0 | 0 |
| panoramax | 1 | 0 | 1,505 | 1,505.0 | 1,505.0 | 1,505.0 | 0 |

Distribution of the duplicate price, in requests per city:

| Pair | n | min | p25 | p50 | p75 | p90 | p95 | max |
|---|---|---|---|---|---|---|---|---|
| mapillary | 247 | 1.0 | 4.0 | 18.0 | 63.5 | 180.8 | 272.1 | 575.0 |
| kartaview | 27 | 3.0 | 4.0 | 6.0 | 6.0 | 8.0 | 8.7 | 13.0 |
| panoramax | 1 | 1,505.0 | 1,505.0 | 1,505.0 | 1,505.0 | 1,505.0 | 1,505.0 | 1,505.0 |

- **Mapillary carries the cost**: 321 of 1,335 cities (24.0%) are un-paired, and the 247 with a gap of 7 days or more price at 13,781 requests.
  The price is skewed: the median city costs 18 and the largest 575.
- **KartaView's duplicates are cheap** (156 requests over 27 cities), and most of its un-paired cities have the walk newer (38 of 46).
- **Panoramax is almost all short gaps**: 117 of 118 are 1–6 days; the one priced city costs 1,505.

`schedule_state` cross-check: 2 of 2,670 dates disagree for Mapillary, 0 of 1,760 for KartaView and 0 of 944 for Panoramax.
Both disagreements are Spokane, WA (read from the same catalog copy; the JSON holds only the count): `last_success_at` is 2026-09-13 for the grid and 2026-09-14 for the walk, while the newest run and walk in the dated series are both 2026-09-23.
The cause is not known.

## Decision

The walk pull-in (#496) re-pairs a not-due census walk with its grid run on the grid's night, at 0 requests, when the grid's census was promoted and began after the walk last succeeded; the other direction is not built (`docs/scheduler.md`, "Walk pull-in").
On 2026-12-22, 62 Mapillary, 44 KartaView and 22 Panoramax un-paired walks sat on their gsv walk date: these are the most a pull could move off it.
They are pulled all the same (decided 2026-12-21).

## Caveats

- **A gap is not a duplicate.** A city whose two clocks sit 1–6 days apart probably re-pairs on its next cycle through the 7-day cache window, so it is not priced; a gap of 7 days or more probably pays twice, but a deferral can still land both on one night.
- **Many un-paired cities already share one census, and re-pairing them saves no request.** 74 of Mapillary's 321, 21 of KartaView's 46 and 117 of Panoramax's 118 have a latest grid run and latest walk with the same `census_fetched_at`: one paid and the other reused it within the cache window.
  In 105 of them (98 Panoramax, 7 Mapillary) the walk paid, and the pull-in leaves those un-paired for as long as the grid keeps reusing the walk's census (`docs/scheduler.md`, "Walk pull-in").
  Three of the KartaView ones sit exactly 7 days apart, so they are in its priced 27 although their last cycle paid once.
  These figures come from a one-off query on the same catalog copy; the JSON does not hold them.
- **The price is the last census paid, not the next one.** A city's imagery, grid and pacing can change by its next cycle.
- **The price undercounts a city that never paid**: one whose every grid run reused its walk's census has no paid run and is counted under "No paid run", not priced.
- **Per cycle, not per night.** A duplicate is paid once per cycle per city, when the later clock falls due.
- **Membership does not filter the counts.** A city counts when both clocks exist, so an opt-in walk never enrolled is absent, while one enrolled once and removed since still counts, though the pull-in will never pull it.
  Those are reported beside the count as `unpaired_walk_not_member_now`, never subtracted: membership is current state with no dated series, so filtering on it would move a past reading.

## Re-running it

```bash
python scripts/walk_pairing_report.py --config config/scheduler.makelab1.toml \
    --as-of <date> --json docs/experiments/walk-grid-unpairing_metrics.json
```

Read the population first, as after any deploy: the after-one-cycle read should show the Mapillary un-paired count falling while the night report's served requests stay at the pool.
