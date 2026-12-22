# Census grid and walk clocks on different dates (issue #496)

> **PLACEHOLDER — pre-merge gate.**
> Every number in "Results" below is a marked placeholder (`TODO(prod-run)`).
> They are filled from `walk-grid-unpairing_metrics.json` beside this file, which one read-only production run of `scripts/walk_pairing_report.py` writes before #496's PR merges.
> The implementer had no production access; nothing below is a measurement until that file is committed.

Every number here will be read from [`walk-grid-unpairing_metrics.json`](walk-grid-unpairing_metrics.json) beside this file, written by `scripts/walk_pairing_report.py` (its `generated_by` field) at the commit recorded in "What was run".

## The question

A census provider's grid run and road walk read the same census of the same frozen bbox, so when both run on one night the second reuses the first's census from `census_cache/` for 0 requests (#290).
Once the two channels' clocks drift apart, each falls due on its own night about 80 days after its own success, long after the other's 7-day cache entry has gone, and each pays a census of its own.

How many enabled cities have their two clocks on different dates, per census pair; how far apart; what does the duplicate census cost per cycle; and how many of them would the walk pull-in (#496) move off their GSV date?
This is the baseline the pull-in is measured against, and the same script is the read after one cycle (about 90 days after deploy).

## Prior figures, superseded

The issue reported, from an uncommitted ad hoc query on 2026-12-08, 324 of 1,332 enabled cities with both Mapillary clocks set on different UTC dates and about 13,800 duplicated requests per 90-day cycle.
Those figures were read from `schedule_state` and priced from each city's latest run whatever it reused; the committed script reads the dated series and prices from the run that paid, so they are not expected to agree exactly.
They are quoted only as reported in #496, superseded by the JSON.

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

`TODO(prod-run)`: the catalog (live, read-only, or a dated backup), the as-of date, the commit, the command line and the wall time.
The script opens the catalog read-only and refuses any schema version but its own; it makes no provider request and never lists `data/`.

## Results

| Pair | Cities with both | Un-paired | Of which walk not a member now | Grid newer / walk newer | 1–6 / 7–29 / 30–59 / ≥ 60 d | Grid on gsv date | Walk on gsv walk date |
|---|---|---|---|---|---|---|---|
| mapillary | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` |
| kartaview | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` |
| panoramax | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` |

| Pair | Priced n (gap ≥ 7 d) | Of which pre-v14 rows | Total | Mean | Median | p90 | No paid run |
|---|---|---|---|---|---|---|---|
| mapillary | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` |
| kartaview | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` |
| panoramax | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` | `TODO(prod-run)` |

`schedule_state` cross-check: `TODO(prod-run)` (only if `--as-of` was the run's UTC date).

## Decision

The walk pull-in (#496) re-pairs a not-due census walk with its grid run on the grid's night, at 0 requests, when the grid's census was promoted; the other direction is not built (`docs/scheduler.md`, "Walk pull-in").
`TODO(prod-run)`: how many walks leave their gsv walk date, read from the table above.
They are pulled all the same (decided 2026-12-21).

## Caveats

- **A gap is not a duplicate.** A city whose two clocks sit 1–6 days apart probably re-pairs on its next cycle through the 7-day cache window, so it is not priced; a gap of 7 days or more probably pays twice, but a deferral can still land both on one night.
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
