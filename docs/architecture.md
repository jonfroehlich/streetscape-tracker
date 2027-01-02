# Core data model, pipeline and naming

The temporal model, the provider model, the catalog schema, the per-run pipeline, and the filename contract.
Read before touching `db.py`, `naming.py`, `cli.py`, or any code that constructs, parses, or globs an artifact filename.

Moved out of `CLAUDE.md` (2026-08-25); the router keeps this topic's short rules and points here for the detail.
An edit that changes a rule belongs in both files.

## Temporal model

Every run of a city is an immutable dated file `{city_id}_width_W_height_H_step_S[_PROVIDER]_YYYY-MM-DD.csv.gz` plus a sibling `.json.gz` summary (schema v2; carries a `provider` field).
**No provider token means gsv** — all pre-provider filenames and published URLs are unchanged.
The CSV is never rewritten: a run file records what the provider said on that date, and every later correction happens in readers or in the catalog (see [`capture-dates.md`](capture-dates.md) for the canonical example).

Each city's grid geometry is **frozen at registration** — future runs never re-geocode, so grids align exactly and diffs are meaningful; geometry is shared by all providers.

A new city's center is chosen in exactly one place, `city_registration.choose_center`, which both the real registration and `--check-boundary` call (#186).
Explicit `--lat/--lng` always win.
An auto-sized grid is centered on the OSM bbox midpoint, because its dimensions are derived from that same bbox, so the rectangle covers the boundary (#91) — unless the 40 km cap clamped them, in which case the midpoint still centers the sampled window.
Explicit `--width/--height` without a center take the **geocoder's reported point** instead: the midpoint's justification is gone once the caller sized the grid, and it centered Goiânia's downtown-sized grid 4.3 km off downtown on a ~42 km municipality.
The geocoder's point is not verified to be downtown either — a better source is #185 — which is why `assess-city` still refuses size without a center.
A query that misses the catalog but geocodes to a city already registered under another spelling is not new: `register_city`'s `INSERT OR IGNORE` keeps the existing row, so both paths ask `registered_city_for_identity` before using a chosen center and treat that city as registered — frozen geometry, overrides ignored with a warning — and the real registration also aliases the new spelling and returns `newly_registered` False (the preview registers nothing, aliases included).
`--check-boundary` prints the center it previews and its source (or `frozen catalog geometry`), with the grid in the same `Grid: WxH, step S, centered at LAT, LON` form a real run prints — integer dimensions, because `register_city` stores `int()` of each — and registration logs the same source.
Nothing already registered moves; the rule applies only at registration.

Legacy pre-2026 undated files are registered as `is_baseline=1` runs by `scripts/migrate_to_db.py` and are never renamed, so published URLs stay stable.

## The catalog

The SQLite catalog `data/streetscape_tracker.db` (`streetscape_metadata_tracker/db.py`, stdlib sqlite3/WAL, no ORM; schema v24, auto-migrated on connect) is the operational source of truth.
It is **local-only and never rsynced** — it lives in exactly one place, which is why the dated backups in [`catalog-backups.md`](catalog-backups.md) exist.

| Table | Key / uniqueness | Holds |
|---|---|---|
| `cities` | `city_id` PK | Canonical identity + **frozen grid geometry** (center, width, height, step), `enabled` flag (a NEW city registers `0` on every ad-hoc path since #431 — `assess-city`, the collector CLI, the archival import — as `register_frame.py` always has; `import-bundle --enable` and `migrate_to_db.py` still register enabled; `scheduler enable-city` flips it) |
| `city_aliases` | `alias_slug` PK | Legacy slugs (e.g. `albany--ny`) → `city_id`, so the same query never re-geocodes |
| `runs` | UNIQUE(city_id, provider, run_date) | Per-run stats incl. the #213 capture-date columns and the v14 census provenance; `unique_google_panos` is NULL for non-gsv runs; `total_points` and `status_*` are **ROW** counts and `total_grid_points` (v20) is the grid size — see "Row counts are not grid points" below |
| `run_diffs` | UNIQUE(from_run_id, to_run_id) | Run-to-run change counters + detail filename |
| `api_usage` | PK(usage_date, provider) | Daily request-budget ledger; **additive** (`add_api_usage`); streets channels metered under their own strings (#99) |
| `host_usage` | index(host, recorded_at) | Timestamped per-HOST spend (#385, v16), one row per `add_api_usage` on a channel in `CHANNEL_METERED_HOST`; read over a rolling 24 h by the `[hosts.*]` budget gate, pruned after 30 days |
| `schedule_state` | PK(city_id, provider) | Stagger day, last attempt/success, `consecutive_failures` (reset by a success or `reset-failures`), `member` (per-channel membership, #248), `quarantine_alerted_at` (when the night emailed this failure streak or hold, #424, v21), `stalled_pauses` (consecutive exit-83 pauses that committed no new unit, #508, v23) and `crawl_hold` (NULL = not held, else `stalled` or `superseded`, #508, v23) |
| `host_refusals` | index(host, verdict, recorded_at) | Every verdict this machine has had from a per-IP host (#444, v22): a `refused` row wherever the scheduler classifies a child exit as a host refusal (75/76/81/84) or `probe-host` is refused, a `cleared` row only from `probe-host`; `requests_before` is the host's ledger over the prior 24 h. The cross-night refusal cooldown keys on the newest `refused` row only |
| `history_harvests` | UNIQUE(city_id, provider, harvest_date) | Out-of-band GSV capture-history harvests (#2; since #442 derived from the per-sample crawl under `experiments/` by `scripts/import_gsv_history.py`); its summary JSON is the CSV's sibling (#109) |
| `street_networks` | UNIQUE(city_id, network_type) | Frozen OSM networks (#103); GraphML lives unpublished under `data/osm_cache/` |
| `street_walks` | UNIQUE(city_id, provider, network_type, run_date) | Road-walk collection runs (#99) — a second modality with its own unit of observation |
| `street_walk_diffs` | UNIQUE(from_walk_id, to_walk_id) | Walk-to-walk street-coverage diffs (#101) |
| `early_refreshes` | PK(city_id, channel, run_date) | Collections `run-due` took before the channel's cycle wall (#404, v18): the fill's, and since #496 a census walk the due phase re-paired with its grid run (`floor_days` 1); `channel` is a SCHEDULER channel (`gsv_streets`, not `gsv`), `network_type` is set for a walk only, with the prior success and the floor admitted under |
| `fill_attempts` | PK(city_id, run_date) | The nights the fill ATTEMPTED a city (#404, v18), written at admission: what finds an orphaned fill checkpoint whatever the city's channels then did |
| `driving_plan_snapshots` | UNIQUE(fetch_date) | One row per fetch of Google's driving-plan feed (#176); the only family not city-keyed |
| `driving_plan_entries` | FK → snapshot | The feed's rows, exploded per (record, district), stored verbatim |
| `provider_screen` | PK(provider, city_id, screen_date) | Dated whole-catalog growth screen (#316) — **upper bounds**, never counts; a zero is conclusive, a positive number means "look closer" |
| `provider_screen_cells` | index(provider, screen_date) | The H3 resolution of every hexagon id one screen pass read, as a histogram (#406, v19); NULL resolution counts ids that are not H3 cells, a lone (NULL, 0) row means measured with no hexagons decoded, and a date with no rows predates the measurement |

Schema-version history that still matters when reading old rows:
v11 added `street_walks.coverage_by_highway` (#101, backfilled by `scripts/backfill_streetwalk_coverage.py`);
v12 added the `street_walks` absolute-length columns (`length_km`, `length_km_covered`, `length_km_covered_any`) **and `median_covered_age_years`** — an age, not a length, stored because a median cannot be recovered from per-bucket medians (backfilled by `scripts/backfill_streetwalk_length.py`).
For all of those, NULL means "not measured", never zero and never a copy of a sibling column.

v13 added `schedule_state.member` (#248), and it is the **one deliberate exception** to the rule above: here NULL means "fall back to this channel's default membership", not "not measured".
The table of defaults is `scheduler.CHANNEL_DEFAULT_MEMBERSHIP`, deliberately code-side rather than config, so adding a provider token cannot silently enrol the whole catalog — a missing entry is a `KeyError`, not a permissive default.
Every channel scheduled today defaults to member, so the `ALTER TABLE`'s all-NULL fill leaves dueness byte-identical; `kartaview` defaults to non-member, which is what makes it a legal but inert channel until an operator runs `scheduler enroll-city`.
The column is **not** named `enabled` for a mechanical reason: `cities.enabled` already exists, and `get_due_cities` reads `SELECT c.*` through `sqlite3.Row`, where two columns of one name collapse to one key holding the wrong value.

v14 added `census_fetched_by` / `census_fetched_at` to **both** `runs` and `street_walks` (#290), and they are back under the ordinary rule: NULL means "not measured".
They record which channel's credential and ledger actually paid for a shared census and when the provider was observed, which is what makes an `api_requests` of **0** on a fully collected city explicable rather than alarming — see the census-cache section of [`census.md`](census.md).
Every gsv run and walk, every legacy import, and every row salvaged by `_reconcile_orphaned_run`/`_reconcile_orphaned_walk` (which read artifacts off disk and cannot know) keep NULL.
`RunRow` gains the two fields as well, and that is not optional: `_row_to_run` builds `RunRow(**dict(row))` from a `SELECT *`, so a column without a matching field is a `TypeError` on every `get_latest_run` against a migrated catalog rather than a missing feature.

v16 added the `host_usage` table (#385): one row per `db.add_api_usage` call on a channel in `download_common.CHANNEL_METERED_HOST`, stamped `_utc_iso(clock.utc_now())` (always UTC with a `+00:00` offset, so lexical order is chronological), so the `[hosts.*]` budget can sum a host's spend over a rolling 24 h across every channel on it.
Its rows are **stamped when a child finishes**, not when each request was made, and the migration's backfill rows (the last two UTC dates of metered `api_usage`) are stamped at the **latest instant their spend can have happened** — 23:59:59 UTC of a past date, the migration's own clock for today — so read `recorded_at` as "charged at", never as a request time.
Rows older than 30 days are pruned by the nightly tail; `import-bundle` writes none (`meter_host=False`).

v17 added `runs.status_out_of_radius` and `runs.query_radius_m` (#367, see "GSV query radius" below), under the ordinary rule: NULL means "computed before the rule existed", until `scripts/recompute_run_stats.py` re-derives the row.
`query_radius_m` records the tolerance a row's stats were computed under (50.0 for gsv), and stays NULL for census providers, which the rule does not apply to.
The migration is named by content (`_migrate_add_query_radius_columns`) rather than by number and is idempotent per column.
It runs on the v16 → v17 rung, so a v15 catalog takes #385's v16 backfill first and then this step, and it is also called unconditionally at the end of `init_schema`: both changes stamped v16 while in flight, so a catalog touched by either branch alone can read v16 or later without the columns and still gains them.

v18 added the `early_refreshes` table (#404): one row per (city, channel, run date) that `run-due`'s fill phase collected before the channel's cycle wall, with the channel's prior success and the `fill_min_days` it was admitted under.
Since #496 the due phase's walk pull-in writes rows to it too, for a census walk re-paired with its grid run, with `floor_days` = 1 (`WALK_PULL_IN_MIN_AGE_DAYS`); no schema change, so a row's floor, not its table, says which path took it.
Its column is `channel`, not `provider`, because it holds scheduler channel names — everywhere else in the catalog `provider` names an imagery provider — and it carries the walk's `network_type` (NULL for a grid channel), so a later join onto `street_walks` on (city, provider, network type, run date) needs no migration.
It is purely additive (no migration function), so pre-#404 code reads a v18 catalog once `user_version` is set back to 17, ignoring the table.
The aggregate surfaces it as `"early_refresh": true` on a GRID run's `runs[]` entry only, **present only when true**, so every other record is byte-identical and `cities.json.gz` stays schema v4; walk channels are recorded in the table but not yet published.
`scripts/purge_tainted_runs.py` and `scripts/import_archival_scrapes.py` delete a run's mark with the run (`db.delete_early_refresh_for_run`).
v19 added the `provider_screen_cells` table (#406; v18 is #411's `early_refreshes`): per screen date, how many distinct hexagons that pass read at each H3 resolution decoded from their ids, so the published screen describes its cells from a measurement rather than a constant.
A NULL `cell_resolution` with a positive count is ids that are not H3 cells at all — counted, never dropped; a lone `(NULL, 0)` row is a pass that was measured and decoded no hexagon; and a screen date with no rows predates the table, meaning "not measured", never "no hexagons".
Both v18 and v19 are `CREATE TABLE IF NOT EXISTS` with no migration function, and `init_schema` runs the whole `_SCHEMA` on every connect, so a catalog gains both tables whichever branch's build touched it first; the v19 rung is keyed on 17 and 18 so it is correct on a tree with or without the v18 rung.
It is purely additive (no migration function, the `CREATE TABLE IF NOT EXISTS` builds it on any catalog), and `record_provider_screen` replaces a date's rows wholesale on a same-day re-run, which is why it has no primary key.

v20 added `runs.total_grid_points` ([#289](https://github.com/jonfroehlich/streetscape-tracker/issues/289)), under the ordinary rule: NULL means "not measured", until `scripts/recompute_run_stats.py` re-derives the row from its CSV — never a copy of `total_points`, which for a census run is the wrong number.
Like the v17 pair, the step is named by content (`_migrate_add_total_grid_points_column`), idempotent, and run on its v19 → v20 rung **and** on every connect, so a catalog another in-flight branch stamped v20 still gains the column.

v21 added `schedule_state.quarantine_alerted_at` ([#424](https://github.com/jonfroehlich/streetscape-tracker/issues/424)): the UTC instant at which `run-due` claimed the right to email this pair's current failure streak.
NULL means "this streak has not been emailed" — an event that has not happened, the same shape as `last_success_at` NULL meaning "never succeeded" — so it is **not** a second exception of the v13 `member` kind.
Two writers clear it, exactly the two that zero `consecutive_failures`: a recorded success (`record_attempt`) and `reset_consecutive_failures`; a failure and a membership change never do.
One writer sets it: `claim_quarantine_alerts`, a compare-and-set `UPDATE ... WHERE quarantine_alerted_at IS NULL` whose rowcount is the decision to email (see [`scheduler.md`](scheduler.md), "The failure quarantine, made visible").
The step is named by content (`_migrate_add_quarantine_alerted_at_column`) and runs on its v20 → v21 rung **and** on every connect, through `_add_missing_columns` (the generalized `_add_missing_run_columns`, which now takes the table).
The migration backfills nothing, so the first night after the deploy emails every standing quarantined pair once.

v22 added the `host_refusals` table ([#444](https://github.com/jonfroehlich/streetscape-tracker/issues/444)), purely additive like v2 → v3: no migration function, and the `CREATE TABLE IF NOT EXISTS` builds it on any older catalog.
It backfills nothing, so every refusal before the deploy is in the logs only, and the first cooldown a v22 night can see is one recorded after it — a probe-host refusal included.

v23 added `schedule_state.stalled_pauses` (`INTEGER NOT NULL DEFAULT 0`) and `schedule_state.crawl_hold` (`TEXT`, nullable) ([#508](https://github.com/jonfroehlich/streetscape-tracker/issues/508)), which replaced the 7-day checkpoint age wall with launch-counted crawl holds (see [`scheduler.md`](scheduler.md), "Held crawls").
`crawl_hold` follows `last_success_at`'s convention: NULL is an event that has not happened (the pair is not held), never "not measured".
The step (`_migrate_add_crawl_hold_columns`) runs on its v22 → v23 rung **and** on every connect, through `_add_missing_columns`, so a catalog another branch stamped v23 without the columns still gains them.
It backfills nothing: no existing pair starts held or with a stall count.

v24 added ten `street_walks.best_area_*` columns ([#493](https://github.com/jonfroehlich/streetscape-tracker/issues/493)): `status`, `side_km`, `capped`, `coverage_pct`, `length_km`, `center_lat`, `center_lon`, `median_age_years`, `fresh_pct`, `dated_pct` — the walk's largest at least 90%-covered square ([`street-coverage.md`](street-coverage.md)).
`best_area_status` is `found`, `below_threshold` or `no_urban_area`, and NULL means **not computed**.
On the last two statuses the other nine are NULL because there is no square, so the status is the only column that says whether a walk was computed.
The step (`_migrate_add_best_area_columns`) runs on its v23 → v24 rung **and** on every connect, like v23's.
It backfills nothing: `scripts/backfill_streetwalk_best_area.py` fills the walks collected before it ([`operations.md`](operations.md), "Backfilling the best area").
The square's `bounds` and the `definition` stay in the coverage artifact only.
`db.BEST_AREA_DEFINITION` and `db.BEST_AREA_STATUSES` mirror `best_area.py`, which this package never imports, and a test pins them equal.

### Row counts are not grid points (#289)

**`runs.total_points` and every `runs.status_*` column are ROW counts**: they partition the run CSV's rows exactly, which is why they always sum to `total_points` and why nothing looks wrong from inside the row.
For an ordinary gsv run a row is a grid point, so they are point counts too.
Not for every gsv run: a legacy `is_baseline=1` run that was resumed can hold several rows for one grid point (seen on a development catalog in the PR #422 review), so **never assume `total_points == total_grid_points` for gsv** — read `total_grid_points` whenever the question is the grid.
For a census provider (`checkpointing.CENSUS_PROVIDERS`: kartaview, mapillary, panoramax) a run writes one row per **image** plus one row per empty point, so `status_ok`/`status_no_date` count images and `total_points` is a mixture of images and empty points.
Measured in the issue, `(status_ok + status_no_date) / total_points` overstates a census run's real coverage 3–5×, in the direction that flatters it.

- **The grid size is `total_grid_points`**: the distinct `(query_lat, query_lon)` count, from `analysis.count_grid_points`.
  That one function is also the `coverage_rate_pct` denominator (`calculate_coverage_stats`) and the published `search_grid.total_search_points` (`json_summarizer`), so the three can never disagree.
  It is never larger than `total_points`: equal for an ordinary gsv run, smaller for a census and for a resumed legacy gsv run.
- `coverage_rate_pct` and `any_imagery_coverage_rate_pct` were always computed on grid points and are unaffected.
- The row counts keep their meaning on purpose (option 2 of the issue): making the buckets point-based would change every stored value across Mapillary's whole history.
  A ratio of two of them is a row ratio; a ratio of a bucket to `total_grid_points` mixes images with points for a census, so it is at best a bound — see `scripts/undated_imagery_share_analyze.py`, the one consumer that had divided by `total_points`.

## Provider model

Each provider is an independent run series on the same frozen grid.

GSV issues one metadata request per grid point (nearest pano — a grid *sample*).
Mapillary (`download_mapillary.py`) reads z14 vector tiles (~10–100 requests/city, `mapbox-vector-tile` dep) and keeps **every** `is_pano` image assigned to its nearest grid point (a *census*), one CSV row per pano; bogus contributor timestamps become NO_DATE.
KartaView (`download_kartaview.py`) is the second census provider, a paginated radius sweep (#225/#239), and keeps exactly the same thing — `is_pano` is `projection == "SPHERE"`, and a flat photo never gets a row of its own.
Neither census writes a row per flat image: a grid point covered *only* by flat imagery gets one `FLAT_ONLY` marker instead of ZERO_RESULTS (#116), which is what makes the second, wider **any-imagery** coverage number reportable beside the GSV-comparable 360° one — the two are never conflated, and GSV emits no `FLAT_ONLY` rows at all.
The census pipeline itself — record → rows → grid assignment → written CSV — lives once in `census.py`; see [`census.md`](census.md) for its contracts, and [`capture-dates.md`](capture-dates.md) for the date seam every statistic reads through.

Every provider writes the identical 9-column **core** (`config.METADATA_DTYPES`) and appends its own extras — Mapillary 16 columns in total, KartaView 18, all built by the one `census.build_image_rows`.
So coverage rates are cross-provider comparable, but raw pano counts are census-vs-sample and are not.
`runs.unique_google_panos` is NULL for non-gsv runs.
Official-Google classification is a whole-string match on `© Google` or `© YYYY Google` (`analysis.is_google_copyright` / `GOOGLE_COPYRIGHT_RE`, shared by stats/JSON/vis and mirrored in `streetscape-utils.js`; Google added the year on 2026-10-21) — never a substring, since photographer names can contain "Google".

### GSV query radius (#367)

**For GSV, "covered" means a present pano within `analysis.GSV_QUERY_RADIUS_M` (50 m) of the grid point that asked for it.**
The downloader sends no `radius`, so Google applies its documented default of 50 m; but Google treats `radius` as a search hint, not a bound.
Measured over 60 archived cities in [#367](https://github.com/jonfroehlich/streetscape-tracker/issues/367): 10.4% of rows with a pano sat more than 50 m from their query point, 2.2% more than 100 m and 0.04% more than 1 km, a few on other continents, at Null Island, or with `pano_lat == pano_lon`.
It is not even monotone: in Teaneck `radius=25` returned a pano 77 m away where `radius=50` returned one at 45.8 m.
The writeup is [`experiments/gsv-query-radius.md`](experiments/gsv-query-radius.md).

The rule is **read-side**, because the CSV records what the provider said and is never rewritten:

- `analysis.apply_query_radius` is the one place it lives.
  For gsv it returns a copy with a `query_distance_m` column (haversine, `geoutils.haversine_m`) and a present (OK or NO_DATE) row beyond the radius re-statused `OUT_OF_RADIUS`; strictly greater than, and a NaN distance never reclassifies.
  Any other provider comes back unchanged.
- `fileutils.load_city_csv_file` calls it for every file whose own name parses as a **gsv grid run**, reusing the resolution that picks the file's dtype schema, so every stat, diff, summary and map downstream of the loader sees the same frame.
  Both sides of a diff come through it (the collector's returned frame is a loader reload), so a far pano is absent on both and makes no phantom churn.
- `raw=True` returns the file as written.
  Its one production caller is the grid-attribution street analyzer (`streetscape_street_analyzer/analyze.py`), which judges a pano by its distance to a street, bounded by its own `match_dist`, so a pano on a street but far from the grid point is real coverage there.
- `OUT_OF_RADIUS` is an absence by definition (in neither `PRESENT_STATUSES` nor `ANY_IMAGERY_STATUSES`) and a real answer rather than an error, so it is counted in its own bucket (`status_out_of_radius`, `num_points_out_of_radius`), the way `FLAT_ONLY` was split out of `status_other`.
- The pano-distance stats read `query_distance_m` rather than recompute it; the planar `* 111000` formula they used before ignored cos(latitude) and overstated east-west distance (2x at 60 degrees north).

The census providers are untouched: they assign panos to grid points from exact tile or bbox geometry, so there is no radius to overshoot.
So is the road walk, which bounds sample-to-pano distance itself (`street_coverage.DEFAULT_MATCH_DIST_M`, 25 m).

`www/js/city.js` streams the raw CSV, so the rule is mirrored there: `GSV_QUERY_RADIUS_M`, `haversineMeters`, `isWithinQueryRadius` and the row-admission predicate `isAdmissiblePanoRow` in `streetscape-utils.js`, with `processRows` asking the predicate before it records the pano id.
`tests/test_coverage.py` reads the JS source and pins both constants (the radius and the Earth radius) to the Python ones.

**The repair handle is `scripts/recompute_run_stats.py`**, which reads through the loader and so inherits the rule with no copy of its own; its report line names each run's reclassified count (`analysis.out_of_radius_count`), and `--regenerate-json` rebuilds any run that holds a far pano whose JSON does not already carry `coverage.query_radius_m`, so a second pass rebuilds nothing.
**Running it is a REQUIRED deploy step, before the next 02:00 timer**: `recompute_run_stats.py --provider gsv` dry, then with `--execute --regenerate-json`, then `scheduler regenerate-aggregate --publish`.
The exact commands are in [`operations.md`](operations.md), "Deploying a stats-definition change".
Without it, runs collected after the deploy are cataloged under 50 m while older rows keep the unfiltered `coverage_rate_pct`, and the aggregate and driving page read that stored column, so every re-collected city shows a phantom drop of about 10% (the share of covered points the rule flips in the sample).
Historical `run_diffs` rows and diff detail CSVs stay under the old definition even after the stats repair, until the GSV series is re-diffed with `scripts/recompute_run_diffs.py` — a pending deploy step (issue #394), not yet run or scheduled, whose commands are in [`operations.md`](operations.md); diffs computed after the deploy are correct.

## Pipeline per run

`streetscape_metadata_tracker/cli.py` is the policy layer; `--provider` threads through everything.
The steps below are per (city, provider, run_date):

1. `db.resolve_city()` — known cities reuse frozen geometry (zero geocoding);
   unknown cities geocode once via `geoutils.py` (rate-limited Nominatim) and register, with the user's query slug saved as an alias so the same query never re-geocodes.
   `--check-boundary` uses the same resolution, so preview filenames and geometry match what a real run would produce.
2. Skip policy per (city, provider): `--min-days-since-last-run` (default 80) unless `--force`.
3. Downloader dispatch — `download_gsv.py` (gsv; resumes via a `.downloading` sibling) or the two census providers, `download_mapillary.py` (#256) and `download_kartaview.py` (#239), which **both resume via a `checkpoints/` directory**:
   the caller supplies that path — keyed on the CHANNEL, and for a walk on its `--network-type` too, since a road walk crawls the same frozen bbox and would otherwise resume the grid run's crawl into the wrong ledger (or the other walk's, into the wrong row) — and discards it once the artifact is durable.
   The caller also supplies a `census_cache/` path (#290), keyed the opposite way — on the PROVIDER, city and bbox, with no channel, variant or date — into which a COMPLETED crawl is promoted so the next consumer of that observation reads it for zero requests.
   Provider-agnostic grid/date/error helpers (`generate_grid_points`, `standardize_capture_date`, `DownloadError`) live in `download_common.py`, and the shared checkpoint plumbing in `checkpointing.py`, so no provider imports from another's module.
   Caller supplies the output path;
   all three return `api_requests` for the per-provider budget ledger, and both census providers add `api_requests_total`
   — the sweep's cumulative spend across resumes, which is for the `runs` row and the operator and must **not** reach the additive daily ledger.
4. Guard: a run ≥95% REQUEST_DENIED/OVER_QUERY_LIMIT (`analysis.detect_systemic_failure`) is rejected before cataloging
   — csv renamed `*.rejected` (excluded from the publish glob), nonzero exit so the scheduler counts a failure.
   Otherwise `analysis.calculate_run_stats()` + `db.register_run()`.
5. `diff.compute_run_diff()` vs the previous run of the same provider → `run_diffs` row + published detail file (`{city_id}_diff_[PROVIDER_]{FROM}_to_{TO}.csv.gz`; gsv keeps the tokenless form).
   **A pair whose two runs sampled different rectangles is not diffed** (#185): no row, no detail file, no change block, and diffs resume once two runs share a window.
   The filenames' width, height and step must match (`naming.same_grid_geometry`), and so must the bounds of the two CSVs' query points (`diff.window_moved`), because a city re-centered at unchanged size keeps its filenames and nothing else records a past run's center.
   The CSV is exact evidence, since every provider writes its whole lattice, empty and failed points included.
   The tolerance is 20 m plus width² · tan(latitude) / 24R, because a migrated baseline's frozen center is the mean of its query points, which is not exactly the center its lattice was drawn from:
   an odd step count puts it half a step off (covered by the 20 m at the 20 m and the 30 m step alike), and lattice rows sag toward the equator, which puts it 10 m south on a 40 km side at 45° and 18 m at 60°.
   So a real move of up to 30 m (45°) or 38 m (60°) on a 40 km grid is not noticed, and is diffed: an edge strip of at most two rows or columns out of 2,000.
   The allowance grows with width², so a grid wider than the 40 km cap gets more: about 150 m on a 105 km wide one at 61°.
   Longitudes are compared as plain numbers, so a window that straddles ±180° is not guarded at all: its width reads as nearly the whole globe, so the allowance hides a move in any direction.
   `grid_aligned` is not this test, for that same reason.
   `recompute_run_diffs.py` skips such a stored row, names its shift and leaves it as it is; the ad-hoc `streetscape_compare_data.py` warns and continues.
   **A diff detail file is a function of the diff result, and the row's pointer is what gets removed** (#265): written (overwriting) when the diff has changes, removed when it has none, and for road walks also removed by the cleared row's own `detail_filename` before any re-diff decides anything (`db.delete_walk_diff_for_walk` returns those names).
   Both families go through one remover, `fileutils.remove_stale_diff_detail`, which tolerates a missing file and logs rather than raises on any other `OSError`, because it runs after a paid-for crawl is cataloged.
   Before #265 the file was only ever written, so a re-diff that came out with no changes, or a skipped walk re-diff, left it in `data/` with nothing pointing at it;
   `scripts/sweep_orphan_diff_details.py` finds those, and a local removal does not reach the web server, since the publish rsync never passes `--delete`.
   **Both collectors write the file BEFORE committing the row that names it, on purpose**: the per-run JSON, the aggregate and the streetwalk manifest all copy a row's `detail_filename` into a published `diff_file` link, so a row naming a file not yet written is the worse state, a dead link, while a briefly unreferenced file is linked from nowhere.
   The cost lands on the sweep, which must not mistake a diff being written for an orphan.
   It therefore lists the directory before reading the catalog, never deletes a file younger than `--min-age-hours` (24 by default), re-checks each name against both tables just before unlinking it, and refuses `--execute` while a `run-due` is in flight.
   It opens the catalog read-only (`mode=rw` plus `PRAGMA query_only`, never `db.connect`, which would migrate it; `mode=ro` was measured to leave `-wal`/`-shm` sidecars behind on a WAL catalog).
   It refuses a catalog of another schema version or one with no runs or walks, and it refuses `--execute` against a catalog that looks older than the disk, i.e. an unreferenced diff dated after its newest run or walk.
   An existing diff is re-derived under the current reader and definitions by `scripts/recompute_run_diffs.py` (#245), which updates the row in place so its `diff_id` — and with it which comparison the published change blocks treat as current — never moves; `recompute_run_stats.py` does not touch diffs.
6. `json_summarizer.generate_city_metadata_summary_as_json()` — per-run JSON v2, ages pinned to `run_date` (deterministic); gsv runs include the `google_panos` block, other providers only `all_panos`.
   Then `generate_aggregate_v2()` builds `cities.json.gz` (schema v4) from the DB: per city `{city_id, city, providers: {gsv: {latest, runs, change}, mapillary: {...}}}`, with per-provider global histograms.

## The filename contract

`streetscape_metadata_tracker/naming.py` is the single source of truth for generating and parsing artifact filenames; nothing else may construct one.
Four filename generations exist on disk and its regex must accept all of them:

| Generation | Example |
|---|---|
| Legacy undated | `seattle--wa_width_1000_height_1000_step_20.csv.gz` |
| Legacy buggy float step | `seattle--wa_width_1000_height_1000_step_20.0.csv.gz` |
| Dated (gsv, current) | `seattle--washington--united-states_width_1000_height_1000_step_20_2026-07-02.csv.gz` |
| Dated + provider token | `seattle--washington--united-states_width_1000_height_1000_step_20_mapillary_2026-07-02.csv.gz` |

`sanitize_city_query_str` behavior must never change — canonical `city_id`s and all legacy file slugs depend on it (note: interior periods are preserved, e.g. `st.-louis`).

**Every artifact family puts the provider token in the same place** — right after `_step_{S}`, with gsv emitting none so pre-provider names stay byte-identical: run files (`generate_run_filename`) and road-walk files (`generate_streetwalk_filename`) both.
A per-(city, provider) artifact that omits the token silently collides the moment two providers are collected on one run date, which is exactly how the streetwalk artifacts were broken: the second channel's collection then skips as a successful no-op.
So never construct one of these names by hand — tests and fixtures included; `tests/e2e/build_fixture.py` calls the generator for this reason.

## Published artifact schema versions

Every published JSON artifact carries a `schema_version`; the frontend's `adaptCityRecord` normalizes across aggregate versions (see [`frontend.md`](frontend.md)).

| Artifact | File | Version |
|---|---|---|
| Per-run summary | `{base}.json.gz` | 2 |
| Aggregate | `cities.json.gz` | 4 |
| Capture-history summary (#109) | `{history_base}.json.gz` | 1 |
| Streetwalk manifest | `streetwalks.json.gz` | 1 |
| Driving-plan summary | `driving_plan.json.gz` | 1 |
| Provider screen (read by `grid.html`, #349) | `provider_screen.json.gz` | 1 |

The per-run summary stays at 2 across #367's additions to its `coverage` block (`num_points_out_of_radius`, and `query_radius_m`, which is null for census providers): both are additive, and no existing key changed shape.
A summary written before #367 simply lacks them, and its coverage figures are the old definition until the run's JSON is rebuilt.

Both stay put across #321 too, which publishes Mapillary's `quality_score` as a distribution.
The per-run summary's `mapillary_meta` gains a `quality` block (`n_scored`, `p10`…`p90`, `pct_ge_good`, `pct_lt_poor`, `n_sequences`, `seq_p25`/`seq_p50`/`seq_p75`, `p50_on_foot`, `p50_vehicle`, `n_on_foot`, `n_foot_known`; definitions in [`census.md`](census.md)), **absent** — never zeros or nulls — when the CSV has no `quality_score` column (every Mapillary run before 2026-07-24) or no pano is scored.
The aggregate's per-provider `latest` block gains `mapillary_meta`, copied whole from the latest run's JSON and **absent** when that JSON has none, so every GSV, KartaView and Panoramax block, and every legacy Mapillary one, is byte-identical to its pre-#321 form.
Key presence therefore means "measured": a run summarized before #321 deployed lacks the block until `scripts/recompute_run_stats.py --provider mapillary --regenerate-json-mapillary-meta` splices it in ([`operations.md`](operations.md)).

The aggregate stays at 4 across #109 too.
A provider block gains `capture_history` — `harvest_date`, `data_file`, `json_file` and the summary's post-guard scalars — **absent** unless that (city, provider) has a `history_harvests` row AND a readable summary JSON, so an unharvested catalog publishes records byte-identical to before.
The scalars are copied from the summary's `panos` block, never from the catalog row, so the site and the JSON it links cannot disagree.
The aggregate reads the summary and never builds it (the nightly tail opens no harvest CSV); a row whose summary is missing is skipped with a warning that names `scripts/backfill_history_json.py` and, for an imported crawl, `scripts/import_gsv_history.py`.
There is no new catalog column: the summary's name is derived from `history_harvests.csv_filename` by one helper (`json_summarizer._history_json_filename`) that the writer and the reader share.

The capture-history summary stays at 1 across #442's addition of an optional `coverage` block: what an imported crawl searched (`unit`, `walk_csv_filename`, `network_type`, `spacing_m`, `pass`, `pass_keys`, `answers`, `sample_points_in_walk`, `street_segments_in_walk`, `street_segments_searched`, `complete`, `first_answer_at`, `last_answer_at`) and the sentence the page shows, `note`.
It is **absent** on a grid-point harvest, whose summary is unchanged; when present, `source` names the route that answered and carries the partial harvest's own caveat.
The aggregate does not copy it.
A harvested city with no run at all is still not an aggregate record.

All three stay put across #508, which publishes a long census crawl's window.
A resumable crawl is dated by the UTC day it COMPLETES, and since #508 no checkpoint is discarded for its age, so the window can span weeks; `json_summarizer.observation_window_start` turns `census_fetched_at` (the crawl's first commit) into `observed_from`, a `YYYY-MM-DD` UTC date, **present only when it is earlier than the run date**.
It is carried by the per-run summary's `run` block, the aggregate's `latest` and each `runs[]` entry (read from the catalog, so a run whose JSON predates the field still gets it in the aggregate), and each streetwalk manifest entry; a gsv run never carries it.
Existing rows gain it at the first `regenerate-aggregate` after the deploy wherever their census began on an earlier UTC date (gaps of about one to three days, never over seven, under the old wall); the per-run JSONs gain it only when rebuilt.
The city page's snapshot selector labels such a run `YYYY-MM-DD (observed from YYYY-MM-DD)` (`runOptionLabel`, [`frontend.md`](frontend.md)).

Both stay put across #139, which publishes where a run's coverage is.
The per-run summary gains an optional `silhouette` block (`streetscape_metadata_tracker/silhouette.py`): a raster of the run's grid, at most 64 pixels a side, holding per pixel the share of its grid points with a panorama (`pano`), with flat imagery only (`flat_only`) and with no answer (`no_answer`).

- **Each channel is a string of `width` × `height` characters**, row 0 north and column 0 west: `0`–`f` for 16 levels, `.` for a pixel that holds no grid point.
  `0` means exactly none and `f` exactly all; everything between rounds up, so a road one point wide never disappears.
  `flat_only` and `no_answer` are **absent when all zero**.
- **A grid point takes the best of its rows**: a pano (`PRESENT_STATUSES`), then flat-only, then a real "nothing here" (`ZERO_RESULTS`, or a GSV pano beyond the 50 m rule), then no answer.
  The integer counts behind the levels equal `calculate_coverage_stats`, except its error count on three legacy GSV files whose rows for one point disagree ([measured](experiments/overview-silhouette-artifact.md)).
- **`bounds` are the pixels' own**, not the query points': half a grid step wider, and out to the last whole pixel, or an image stretched over them would be shifted.
  `block` is the grid points per pixel side, `step_m` the run's step, `query_radius_m` 50 for GSV and null for a census.
  The geometry is the run's own filename's, never the city's current grid.
- **It can never fail a run**: any error building it is logged and the key is omitted.
- The aggregate's `latest` carries `has_silhouette: true` when that run's JSON has the block and **no key at all otherwise**, so a catalog without rasters publishes the same bytes as before; the raster itself stays out of the aggregate, which every page load fetches.

Runs summarized before it lack the block until the backfill in [`operations.md`](operations.md); sizes and costs are in [`experiments/overview-silhouette-artifact.md`](experiments/overview-silhouette-artifact.md).

The provider screen stays at 1 across #406's measured cell (v19's `provider_screen_cells`).
`instrument.cell` is still a string — its value is now derived from the latest pass's decoded hexagon ids instead of the literal "H3 resolution 6 (~36 km²)", which the ids contradicted (resolution 7) — and every other change is a new key: `instrument.cell_resolutions` (null for a screen that predates the measurement), `instrument.cell_area_source`, the absent-unless-unexpected `instrument.cell_warning`, and a per-date `cell_resolutions` on each `series` point.
The `caveat` text changed meaning but not shape.
`grid.html` has read this artifact since #349, and shows `caveat` verbatim, so a change to its wording now reaches the site with the next weekly screen ([`frontend.md`](frontend.md)).

The streetwalk manifest's version deliberately stayed 1 across the v12 catalog additions: every one of them is additive, and no existing key changed shape or meaning.
The four scalar v12 keys (`length_km`, `length_km_covered`, `length_km_covered_any`, `median_covered_age_years`) are written unconditionally, so on a walk cataloged before v12 they are **present carrying `null`**, not absent; only the optional `coverage_by_highway` and `change` blocks are omitted when they have nothing to say.
So key presence is never a version probe, and a null length means "this walk has no length cataloged" — never "this manifest predates lengths".
One v1 manifest legitimately holds both, since a pre-v12 walk reads NULL until `scripts/backfill_streetwalk_length.py` runs.

It stays at 1 across #493 too: a walk entry gains `best_area`, **absent** when the walk's status is NULL.
The block is `status` plus, for a `found` walk only, `side_km`, `capped`, `coverage_pct`, `length_km`, `center_lat`, `center_lon`, `median_age_years`, `fresh_pct` and `dated_pct`.
So here key presence does mean "computed", and an absent block is never "no urban area", which is a status of its own.
