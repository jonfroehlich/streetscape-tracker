# Street coverage and road walks

The second collection modality: walking OSM edges instead of a lattice. Read before touching
`streetscape_street_analyzer/`, `walk_diff.py`, or any streetwalk artifact or manifest.

Split out of `CLAUDE.md` (2026-08-22); the router keeps this topic's short rules and points here for the evidence and detail.
An edit that changes a rule belongs in both files; anything written since the split is under its own heading and says so.

## OSM street coverage (`streetscape_street_analyzer/`, issues #24/#95–#103)

**OSM street coverage (`streetscape_street_analyzer/`, issues #24/#95–#103).** A standalone enrichment layer over existing runs, kept as its own top-level package so the heavy geo stack (osmnx, geopandas, shapely) never enters the core pipeline's import graph
— and as the extraction seam should street work ever split out (#99's packaging decision: in-repo modality, isolated credentials, extraction deferred
— note the scheduler now shells out to this package, so an extraction would need that seam).
`analyze` overlays the city's **frozen OSM street network** on a run's panos and writes a published `{run_stem}_streets.json.gz` GeoJSON (name from `naming.streets_filename_for_run`; `parse_filename` rejects it, like history files): per-edge covered/uncovered at a metre threshold (deliberately liberal
— ≥1 pano within ~25 m; tightening tracked in #95–#98) plus a by-highway-type summary.
The network is a provider-agnostic city asset like frozen grid geometry (#103): fetched once for the frozen grid bbox, cached as unpublished GraphML under `data/osm_cache/`, registered in `street_networks`, replaced on `--refresh`.
The package is read-only against core tables (cities/runs); it writes only `street_networks`.
`www/js/street-coverage.js` renders the optional overlay, its legend section, a top-left layer control and the street-type chart panel on the city page (issue #104; silent no-op when the artifact is absent).
Roadmap: attribution quality #95/#96/#97 → pipeline `--streets` flag #100 → DB persistence #101 (**done** — see "Walk-to-walk diffs" below) + aggregate/overview surfacing #102 → HMM map-matching #98.

## Road-walk collection (`collect.py`, issue #99)

**Road-walk collection (`streetscape_street_analyzer/collect.py`, issue #99).** A SECOND, active collection modality alongside the grid (like Mapillary was added as census-vs-sample) — not a refactor.
Instead of attributing grid panos to streets after the fact, it **walks each frozen OSM edge**, samples on-street points every `--spacing` m (~15) along the centerline (`road_sampling.generate_samples`, deterministic from the frozen GraphML so run-to-run diffs stay comparable
— no separate frozen-points store; stable `edge_id` = unordered OSM node pair), and queries GSV for the nearest pano at each.
Association is **by construction** and coverage is **fractional per edge** (covered samples ÷ total, a sample covered iff its pano is PRESENT
— `OK` **or** `NO_DATE`, see "NO_DATE counts as road-walk coverage" below
— plus official `© Google` and within `--match-dist` m; the distance guard rejects a pano that snapped to a parallel road).
It **reuses the grid downloader's hardened request engine** — `download_gsv.collect_points_async` (extracted so `download_gsv_metadata_async` is now a thin grid wrapper over it): same `AsyncRateLimiter`, OVER_QUERY_LIMIT/quota-window retry, failed-point finalize guard, `.downloading` resume, `detect_systemic_failure` reject.
Budget is **isolated**: the `GMAPS_STREETS_API_KEY` key, metered in `api_usage` under `gsv_streets`, paced by its own `[providers.gsv_streets]` block
— a first-class scheduled channel (see "Street channels are scheduled like grid providers" below), not a manual-only CLI.
Writes two dated artifacts: a raw sample snapshot `{city}_..._streetwalk_sp{N}_{DATE}.csv.gz` (METADATA schema, one row per sampled location) and a per-edge `..._coverage.json.gz` GeoJSON (`naming.generate_streetwalk_filename` / `streetwalk_coverage_filename`; `parse_filename` rejects both, like history/streets), cataloged in `street_walks` (UNIQUE(city_id, provider, network_type, run_date)).
The default `run_date` is the UTC date (`clock.snapshot_date_today()`), the same clock the grid CLI and the scheduler use, so a hand-run grid+walk pair in a Pacific evening lands on one date and the walk reuses the grid run's census (#347).
Streetwalk names carry a **provider token on the run-filename convention** (after `_step_{S}`, gsv tokenless)
— both providers walk the same sample points and the scheduler collects them the same night under one run date, so without it the second collection would find the first's snapshot on disk and skip as a silent no-op;
`scripts/repair_streetwalk_names.py` renames pre-token artifacts.
Deferred: bearing check (#97/#98).
Run-to-run streetwalk diffs shipped in #101 (below).

## Which streets get walked: `--network-type`, a parallel walk series

**Which streets get walked: `--network-type`, a parallel walk series.** The default `drive` is osmnx's motorized-public-roads filter, which by name excludes `footway|path|pedestrian|cycleway|steps|track|bridleway` **and all of `highway=service`**
— so alleys, sidewalks and park trails were absent from every walk before this.
`all_public` is a strict superset admitting all of them (it filters only `service=private`, so public driveways and parking aisles come through too).
Each network type is its **own series**, not a replacement: the artifacts carry a **network token beside the spacing** (`_streetwalk_allpublic_sp15_`, `drive` tokenless
— `naming.STREETWALK_NETWORK_TOKENS`, underscores stripped since `_` is the field separator) and `street_walks` keys on `network_type` (**schema v9**, a table rebuild widening the v8 key).
Both tokens exist for the same reason: one bbox yields a small drive network and a much larger all_public one, both walkable the same night, and a shared filename means the second collection skips as a silent success.
`coverage_pct_by_length` is NOT comparable across network types — different street-km denominator
— which is why the frontend selects on network type rather than falling back (`lookupStreetwalk(..., networkType = "drive")`
— driven by `city.html?network=`, which `streets.html` sets per row and `switchRun` carries across snapshots; `mergeStreetwalkStats` joins drive walks only so `METRICS.streets` keeps one scale).
The manifest lists network types **descending** (`get_latest_street_walks_all`) so `drive` precedes `all_public`: `data/` and `www/` publish separately, so a browser on a cached pre-network-type `streetscape-utils.js` takes the first (city, provider) match and must land on the scheduled series, not silently switch denominators.
Buckets: `street_coverage._HIGHWAY_BUCKETS` is now motorized + non-motorized + service subtypes (membership only
— `_BUCKET_DISPLAY_ORDER` is the separate *published* key order of `coverage_by_highway`, roads → service family → non-motorized, mirrored by `streetTypeOrder` in `street-coverage.js` so the artifact and the legend show one hierarchy), with `normalize_highway(highway, service)` splitting `alley`/`driveway`/`parking_aisle` off generic `service`
— which needs `graph_to_edges` to retain the `service` column (already in `ox.settings.useful_tags_way`; absent on drive GraphML cached earlier, hence the membership guard).
Scheduler stays on `drive`;
`[providers.*].network_type` exists and `estimate_street_samples` filters every precedence step by it (a drive walk's sample count would badly under-budget a broad night) with a 2.5x multiplier on the area fallback.
**Caveat:** `--match-dist` is plain proximity with no bearing check (#97/#98), so a sidewalk mapped a few metres from its road scores as covered by that road's pano — **footway coverage reads high**;
park trails, typically well beyond 25 m from any road, are much less affected.
Deferred: `leisure=park` polygon attribution (the honest way to ask "park coverage"), and a city-page selector for the broad artifact.

## Road-walk: four providers, all four scheduled

**Road-walk: four providers, all four scheduled.** `collect.py` takes `--provider {gsv,kartaview,mapillary,panoramax}`;
all four walk the SAME deterministic sample points from the same frozen network, so their coverage percentages are directly comparable — but they reach imagery very differently.
`panoramax_streets` is the newest (#335) and is **opt-in**, enrolled separately from `panoramax` itself: "we want this city's street coverage" is a different question from "we want its grid coverage", and a channel that read its sibling's enrolment would give `schedule_state.member`'s NULL a third meaning.
Enrol both and the walk is free on a paired night (it ranks immediately after the grid channel, so the census is already in the #290 cache); enrol only the walk and it pays a full z15 census.
GSV issues one metadata request per sample location (Seattle: 247k).
**Mapillary has no per-point endpoint at all**: `collect_mapillary.py` reads the z14 tile census once (`download_mapillary.fetch_city_images_async`, extracted so both the grid run and the road walk share the identical fetch/decode) and joins it onto the sample points locally via `gpd.sjoin_nearest` on `estimate_utm_crs()`
— the same idiom the grid-attribution path uses, so **no new dependency** (there is no scipy).
Consequence: a Mapillary walk's cost is the tile census — *independent of sample spacing* (Corvallis: 25,555 sample points scored for 42 requests, and a test pins equal `api_requests` across spacing 15 vs 30) but **not independent of city size**, since tile count scales with bbox area: median 12, mean 57.8, max 870 over the catalog (the distribution measured in `docs/provider-access.md`).
Only the spacing half of that is a real invariant — an earlier version of this documentation claimed both, which would price Moscow like a village.
Either way it is orders of magnitude below GSV's one-request-per-sample-point, which is why it can run everywhere GSV can't; `collect --estimate` prints the actual figure for a city before spending.
Each provider meters against its own `api_usage` channel (`gsv_streets` / `kartaview_streets` / `mapillary_streets` / `panoramax_streets`), so a road walk can never exhaust a grid collector's quota.
Two of the four also isolate the **credential**: `gsv_streets` and `mapillary_streets` require their own key, because a walk and a grid run of those providers can be in flight at once and would otherwise burn one quota in parallel.
`kartaview_streets` deliberately does not — it falls back to `KARTAVIEW_ACCESS_TOKEN` when `KARTAVIEW_STREETS_ACCESS_TOKEN` is unset, because one machine-wide `host_lock(HOST_KARTAVIEW)` serializes every KartaView request in the repo, so there is no parallel burn to isolate; on a paired night the walk reuses the grid run's census and spends nothing at all.
`panoramax_streets` has **no credential at all** — Panoramax reads are unauthenticated — so its row in `config.CHANNEL_ENV_VARS` is an empty tuple exactly like `panoramax`'s, which is what puts it in `CREDENTIAL_FREE_CHANNELS` and makes `load_config` return `{"access_token": None}` rather than raising.
Dropping the row would not merely under-document the channel; `load_config` would fall through to its final `raise` and the one walk needing no credential would be the one walk that cannot start.
The ledger half of the isolation still does real work there: it is what keeps a walk's tiles off the grid channel's daily budget.
It is a **scheduled, opt-in** channel as of #258, enrolled separately from `kartaview` (`enroll-city CITY --channel kartaview_streets`) and ranked immediately after it so the grid sweep is the one that pays.
**KartaView's walk is priced like Mapillary's, not GSV's**: a radius sweep of the frozen bbox, independent of spacing.
The first one measured it — Krabi, 2026-08-31, 18,851 samples over 2,144 edges scored from **87 sweep requests**, against 18,851 for the same walk on `gsv_streets`, for slightly HIGHER coverage (85.4% of street-km vs GSV's 82.9%).
**Panoramax's walk is priced the same way and reads the same instrument as its grid run: the v1 `pictures` layer at z15.**
Note the zoom rather than assuming Mapillary's — the layer does not exist below z15, so the same bbox costs **up to** roughly 4x the tiles (`estimate_tile_count` measured p50 414 / p90 2,400 / max 3,132 over the 20 richest cities phase 1 found).
Four is one zoom level's asymptote, not the ratio a real grid shows: measured against the Mapillary estimator over square grids from 0.2 to 40 km it runs 2.0x-3.9x, and the catalog medians below (35 against 12) put it at 2.9x.
Its default pace is the **lowest tile rate in the repo** (30/min, `--panoramax-max-requests-per-minute`, jittered on the same #292 shape): Panoramax documents no rate limit and returns no `X-RateLimit-*`/`Retry-After` header, so there is no ceiling to pace against and the conservative figure is the honest one.
Production runs both Panoramax channels at 60/min as stage 1 of a staged raise (#405), gated and reverted as [`provider-access.md`](provider-access.md) records.
It is half the `download_mapillary` module's exported 60 — but do not quote that as the safety margin, because both Mapillary channels are CONFIGURED to 40 (#292), so the real gap to the host that does document a limit is 25%, not 50%.
The San Luis Obispo sizing that motivated #331 — 2,539 edges, 25,002 samples at 15 m spacing — cost GSV 25,002 requests against Mapillary's ~36 and KartaView's ~64.
Those four figures are the sizing quoted on the issue, not a committed measurement in this repo: treat them as the order-of-magnitude argument they were, and re-derive from `--estimate` before budgeting anything.
Panoramax's figure for that bbox is not quoted because nothing here measured it; scaling the z14 count by the ratio above puts it near 100-140 z15 tiles — the census order of magnitude, not GSV's.

**`--connection-limit` defaults per provider, not to one number — and a SCHEDULED walk is never handed more than that default.**
It is a single flag over four arms whose hosts are not alike: gsv keeps 50, while mapillary and panoramax take 5 — what each one's own grid run already uses, since `cli.py` passes no `connection_limit` for either — and kartaview has no entry at all, because its sweep is serial and `collect_kartaview_street_samples_async` takes no such argument.
The table is `download_common.WALK_CONNECTION_LIMITS` (with `SERIAL_WALK_PROVIDERS` naming the omission), and it lives there rather than beside the collector because the scheduler has to honour the same ceilings when it builds the child's argv and must not import `streetscape_street_analyzer.collect` to learn them — that pulls osmnx and geopandas into the long-lived parent process.
`scheduler._street_collect_cmd` sends **`min(its lane share, the provider's ceiling)`**: the share is a host budget (`[download].connection_limit` divided across lanes, lowered again by the resource guard) and the ceiling is a per-host politeness bound, so both have to hold and neither replaces the other.
Sending the share unconditionally is how this broke: the child resolves `args.connection_limit or <this provider's default>`, so a value from the scheduler made the whole table dead code on every nightly run, and `panoramax_streets` walked at production's 50 from #335 until 2026-09-21 — ten times its own number, against a volunteer-run instance that publishes no rate limit and returns no `Retry-After`.
The rate limiter bounds throughput either way; what the smaller number bounds is sockets held open while that instance is slow, on the one provider that has no credential to identify us by.
An explicit `--connection-limit` still wins in both directions — the operator typing it is the one input that knows something this table does not — but a value over the provider's ceiling is now logged rather than silent.
Mapillary's walk held 50 until #361, on a rationale — that prod configures 50 for the Mapillary GRID channel over the same CDN — that `cli.py` never made true: the grid always ran at `download_mapillary`'s own default of 5.
Both channels now read one constant, `download_common.MAPILLARY_TILE_CONNECTION_LIMIT` (5), as the downloader's default and the walk's ceiling at once; the provider reading behind that decision is in [`docs/provider-access.md`](provider-access.md), "Socket concurrency (#361)".
The Mapillary arm emits #116's status vocabulary at sample level
— `OK`/`NO_DATE` for a 360° pano in range, `FLAT_ONLY` (null capture_date) when only flat imagery is, `ZERO_RESULTS` when the sample was measured and nothing is in range, and `REQUEST_FAILED` when it was never measured at all (below)
— which `compute_streetwalk_coverage` turns into **two numbers per edge**: `coverage_fraction` (360°) and `coverage_fraction_any`, summarized as `coverage_pct_by_length[_any]`.
GSV emits no FLAT_ONLY, so its any-value equals its 360° value by construction; `street_walks.coverage_pct_by_length_any` (**schema v8**) is NULL on pre-v8 walks — "not measured", never a copy.

### An unswept sample is not an empty one

**A census walk's samples under a tile or cell the fetch never got back publish `REQUEST_FAILED`, not `ZERO_RESULTS`.**
Publishing an unswept sample as `ZERO_RESULTS` records an absence nobody observed into an immutable dated snapshot, and no later reader can tell it from a measured one.
What this buys is a **legible row**, and deliberately nothing more — see the two consequences below before reading it as a coverage fix.
The seam is `census_walk.build_streetwalk_rows`' `unmeasured_mask` hook, and each provider passes the SAME helper its own grid run masks with — KartaView's `_points_in_cells` over `failed_cells` (#258), Mapillary's `_points_in_tiles` over `failed_tiles` (#259), Panoramax's `_points_in_tiles` over its own `failed_tiles` (#331) — so a city's walk and its grid run cannot disagree about the same unswept ground.
Panoramax makes the distinction sharper than either sibling: **an empty tile there answers 204, an answer and not a failure**, so a tile genuinely holding no imagery never enters `failed_tiles`, while a 404 — an unrouted URL on a host that never 404s a tile route — does (#407); everything in that list is ground the fetch really did not see.
The mask applies only to samples that matched **nothing**: one that found imagery within `--match-dist` was measured by construction, whatever cell it sits in, so a matched sample inside a failed tile stays matched.
GSV needs no hook at all, because it queries each sample directly and a failed sample already carries its own `REQUEST_FAILED`.

A degraded walk **says so in its per-attempt log** — `N walk samples in <desc> matched no imagery; written as REQUEST_FAILED rather than empty`, the grid tail's wording and its rule that the warning fires on damage rather than on a failure (a failed tile over water covers no sample and must not claim one).
`N` is the count actually **relabelled** — the samples that matched nothing — not every sample under the failed tiles, since one that matched a neighbour's imagery was measured and keeps its row.
That log is the only record there is: neither `street_walks` nor the coverage GeoJSON carries a hole count, and on a #290 reuse night the walk inherits the crawl's failed tiles for zero requests, so the fetch-side "N/M tiles failed" warning never fires for it at all.
`unmeasured_desc` is therefore required whenever `unmeasured_mask` is given, exactly as in `census.write_census_grid_run`.

**That per-attempt log is also where the line stops, and an operator has to go looking for it.**
A tolerated hole is a SUCCESSFUL collection — the fetch stayed under `MAX_FAILED_TILE_FRACTION`, so the child exits 0 — and `_run_collection` copies a child's log tail into the scheduler log only for a child that FAILED, while the `[alerts]` mail quotes `_recent_log_tail`, i.e. the scheduler log and nothing else.
So a degraded walk sends no mail and raises no counter; the evidence is `logs/collect_{city_id}_{channel}_{date}.log` on the collecting host.
That is the argument for warning on damage rather than on failure, too: a spurious line pages nobody, it just buries the real one in the one place anybody reads it.

Two consequences are worth stating, because neither is visible in the row itself.
`REQUEST_FAILED` is **not** in `analysis.PRESENT_STATUSES`, so it lands in exactly the denominator `ZERO_RESULTS` did: this changes what a snapshot SAYS, not any coverage percentage and not any walk-diff count.
`coverage_pct_by_length` still counts every unmeasured sample as uncovered, so the published understatement is unchanged, and a recovered tile still reads as `gained_coverage` in the next walk diff rather than as the measurement catching up.
Making the unmeasured samples vanish from the denominator instead would be a much larger change that the grid path does not make either (`diff.py` filters on `PRESENT_STATUSES` the same way), and doing it on one side alone would have grid and street coverage disagree about the same hole.
`REQUEST_FAILED` **is** in `analysis.SYSTEMIC_FAILURE_STATUSES`, so the change can only push a run's denied fraction up — it can newly trip `detect_systemic_failure`'s ≥95% guard, never newly clear it.
Tripping is the intended outcome rather than a regression: a walk that measured almost nothing carries no information about the city and must not become its series' diff baseline, and failing loudly beats publishing the same night as a confident "no imagery anywhere".
It stays rare in practice, but **not** because of the 2% unmeasured tolerances: `MAX_FAILED_TILE_FRACTION` is a share of the bbox LATTICE and `MAX_FAILED_AREA_FRACTION` a share of bbox AREA, while the guard is a share of STREET SAMPLES — three different denominators, and neither tolerance bounds the third (the repo's own rule about not reasoning across denominators).
The argument that does hold for Mapillary is tile arithmetic: at 2%, a city needs **≥50 tiles before even one failed tile is tolerated at all** (below that the fetch refuses to finalize, so there is no partial artifact for the guard to see), the catalog median is 12 tiles, and a ≥50-tile bbox is roughly 13 × 13 km — so tripping the guard would take a road network confined to a single ~1.8 km tile inside a metro-sized frozen grid, which is not a shape the catalog holds.
KartaView's area tolerance carries no equivalent implication, so there the guard is the only backstop.
Either way, a walk that does trip it is a broken credential or a dead host, which is what the guard is for.

## A Mapillary walk on a paired night costs zero requests (issue #290)

**A Mapillary road walk reads the same z14 census over the same frozen bbox its city's grid run reads, so on a paired night it reuses that census for zero requests instead of buying a second copy.**
That identity was always true and was previously only a hazard: it is why the two channels need separate CHECKPOINTS (a shared one would let them resume each other's spend into the wrong ledger under the wrong credential), and the ledger showed byte-identical daily totals for `mapillary` and `mapillary_streets` as a result (#287).
`--network-type all_public`, previously a THIRD identical census, is free for the same reason — the cache key carries neither the channel nor the network type, only the provider, the city and the bbox.

Consequences for reading a walk's row: `street_walks.api_requests` is legitimately **0** on a fully walked city, and schema v14's `census_fetched_by`/`census_fetched_at` are what make that legible — which channel's credential and ledger paid, and when Mapillary was actually observed (the crawl's first commit, which on a paired night is minutes earlier, on a budget-deferred one can be the previous night, and since #508 can be weeks earlier for a long crawl, published as `observed_from`).
Every row's `query_timestamp` carries that observation instant rather than this process's clock, for the same reason.
`--estimate` and the `--daily-budget` pre-flight both report a cached census as 0 requests; without that the cheapest possible walk is exactly the one a nearly-spent street budget refuses.
`--force` is cache-transparent — it is about this run date's artifacts — and `--refetch-census` is the opt-out that takes the observation afresh.
All of this is provider-agnostic: `crawl_store_for` derives the pair for every member of `checkpointing.CENSUS_PROVIDERS`, so the KartaView (#258) and Panoramax (#331) walks inherit the identical arithmetic rather than re-implementing it — a paired Panoramax night prices its walk at 0 for the same reason and through the same code.
Mechanism: [`docs/census.md`](census.md).

## Street channels are scheduled like grid providers

**Street channels are scheduled like grid providers.** `gsv_streets`/`mapillary_streets` are no longer skipped by the scheduler's config loader — they are first-class channels in `[providers.*]`, both `enabled = true`.
This needed **no schema change**: `schedule_state.provider` is free-form TEXT and `get_due_cities` derives dueness purely from `schedule_state.last_success_at` (never from `runs`), so each channel carries its own cadence, stagger, failure counting and budget ledger.
`assign_schedule` hashes `day_of_cycle` from `city_id` alone, so a city's street walks land the **same night** as its grid runs (paired snapshots).
`run-due` dispatches street channels to `python -m streetscape_street_analyzer.collect` instead of `streetscape_tracker.py` (`_street_collect_cmd`), passing the remaining isolated budget as `--daily-budget`.
Budget planning uses `estimate_street_samples`, which must never shell out to `collect --estimate` (that fetches OSM): it prefers a prior walk's `sample_points` rescaled by spacing → the frozen network's `edge_count` → grid area × 7.45 street-km/km² (Seattle-calibrated, deliberately over-estimating so the guard defers rather than overruns), every step filtered by `network_type`.
`city_timeout_seconds` scales `gsv_streets` like `gsv`; both Mapillary channels keep the flat floor.
Street failures skip `_reconcile_orphaned_run` (they write `street_walks`, not `runs`) and get `_reconcile_orphaned_walk` instead
— a *stronger* need: a grid run commits `register_run` before its diff/JSON tail, so only the tail can be lost, but a road walk catalogs **nothing** until the single `register_street_walk` at the end of `collect.py`, so any post-crawl failure (a DB write racing a schema migration, an OOM kill, a timeout landing in the tail) discards a complete, fully-paid-for crawl.
The salvage rebuilds the row from the coverage artifact, which is self-describing — the same per-edge totals that were about to be cataloged
— plus `sample_points` counted from the snapshot's rows (the artifact doesn't carry it, and `estimate_street_samples` prefers it);
`network_type` comes from the channel's config, never the artifact, since pre-#162 artifacts carry no such key.
`api_requests` stays NULL for Mapillary: its cost is a tile census, not one request per sample.
`scheduler reconcile-walks [--date] [--dry-run]` is the operator handle for orphans `run-due` can't catch (a manual-CLI walk, or a scheduler process that itself died).
It checks **enabled cities only**, so since #431 an orphan on a city the collector CLI or `assess-city` registered (DISABLED) is not reconcilable until `enable-city`; enable the city, then re-run it with the walk's `--date`.
Relatedly, `deploy_makelab1.sh` now **refuses to `git pull` while the service is active** (`--force-during-run` overrides, `--skip-pull` is always allowed): a mid-crawl fast-forward on 2026-07-28 migrated the catalog v8→v9 under a running v8 collector and cost a finished 611k-request Berlin walk its catalog row.

## Streetwalk discovery + rendering (issue #155)

**Streetwalk discovery + rendering (issue #155).** The coverage artifact is NOT a sibling of the grid run (its `sp{N}` spacing is a free parameter and its run-date differs), so the city page cannot derive its URL the way it derives `_streets.json.gz`.
A **sidecar manifest** `streetwalks.json.gz` (`json_summarizer.generate_streetwalk_manifest`, schema v1, built from `street_walks` via `db.get_latest_street_walks_all`) advertises the latest artifact filename + headline stats per (city, provider, network_type).
Deliberately separate from the aggregate so the `cities.json.gz` v3 contract stays untouched — #102 folds these stats in later.
**Schema v12 adds absolute street length to every entry** (`length_km`, `length_km_covered`, `length_km_covered_any`, `median_covered_age_years`) plus an **absent-not-null `coverage_by_highway`** block: percentages are shares, and a share cannot be turned back into kilometres without its denominator
— "74.5% of Corvallis" is 873 km while the same 74.5% of a village is 5 km, and the deployment estimates this data feeds are quoted in km.
The per-class block is `_trim_coverage_by_highway`'d to the seven fields the frontend renders (the catalog keeps the full one), because this file is fetched by every visitor to `streets.html`;
at 283 walks that lands around 37 KB gzipped against a 10.5 KB pre-v12 baseline.
`median_covered_age_years` is stored rather than derived precisely because a median of the per-bucket medians is **not** the median.
It is regenerated wherever the aggregate is (cli.py, scheduler `run-due`/`regenerate-aggregate`) **and by `collect.py` itself**, since the collector is a manual CLI outside the scheduler and an unadvertised artifact is invisible.
Frontend: `street-coverage.js` is source-agnostic — `normalizeStreetArtifact(fc, kind)` aliases the streetwalk keys (`median_covered_age_years`→`nearest_pano_age_years`, `totals.edges`/`edges_any_coverage`→`segments`/`covered`) so the grid path is byte-identical, and a fractional **coverage ramp** (`fractionColor`, pale→full green) graduates edges by `coverage_fraction`;
the road-walk artifact opens on that mode, the binary grid artifact still opens on age.
`city.js` fetches the manifest and prefers a streetwalk artifact over the grid one for the active city+provider.
Since issue #104 there is no street panel: `renderStreetCoverage` resolves a controller that `city.js` drives from the legend's Color-by and Highlight-gaps controls, and reports its state back so the legend section is rebuilt with the rest of the legend (`docs/frontend.md`).

## The window a frozen network was fetched for (issue #185)

`fetch_graph` writes the bbox it fetched into the GraphML as the graph attribute `streetscape_window`, so the window travels with the file, through `import-bundle` included.
It cannot be read off the nodes: osmnx keeps edges that cross the box, and an edge over water leaves no node.

- **A cached network recorded for another window is refused** (more than 1 m off the city's current `grid_bbox`), with a `DownloadError` naming `--refresh` and no Overpass request.
  A nightly walk that meets one fails as an ordinary city failure until an operator refreshes on purpose.
  This also catches a city moved while a prefreeze pass or a walk held its older row: the network it then freezes is refused by the next load.
- **A network frozen before #185 records no window.** It loads as before, with one log line saying so, and whether it still covers its city is not checked.
- **The walk artifact's metadata carries the network's recorded window as `network_window`**, and omits the key when the network has none.
  It is never the city row's window, which would vouch for a network nobody checked.
  The collector reads it off the edge frame (`edges.attrs`), and `recompute_streetwalk_stats.py` carries the stored key forward rather than reading the network again.
- **A walk pair is diffed when its edge sets are equal, or when they differ and both recorded windows agree** (`walk_diff.walk_ground_moved`).
  Otherwise nothing is recorded: the window moved, or at least one is unknown.
  So the first `--refresh` of a network frozen before #185 loses that one interval's comparison if the refresh changed the edges; every later one diffs.
- **A geometry change is refused while the city holds a `street_networks` row** (`db.update_city_geometry`).
  The geometry scripts also refuse on a frozen file that has no row, which the next walk would adopt.
  Retiring the network is explicit, and only `resize_city.py --retire-networks` does it ([`operations.md`](operations.md), "Moving a city that has a frozen street network").

## Walk-to-walk diffs (`walk_diff.py`, issue #101)

**Walk-to-walk diffs (`walk_diff.py`, issue #101).** The street analogue of `diff.py`, and the temporal payoff of the road-walk modality: "the imagery was refreshed, but did coverage actually *improve*?"
Compares two coverage GeoJSONs of the same (city, provider, network_type) series per `edge_id` — the stable unordered OSM node pair, playing the role `pano_id` plays in grid diffs.
It lives in the tracker package, **not** `streetscape_street_analyzer`, because the scheduler's salvage path needs it and the dependency direction is strictly analyzer → tracker;
it is pure json/pandas so the geo stack stays out of the core import graph.
Three invariants: (1) sample points are deterministic from the frozen GraphML, so two walks at the same spacing observe the identical sample frame
— a **changed `--spacing`/`--match-dist` skips the pair entirely** (the `same_grid_geometry` gate semantics), since nothing survives a reframed comparison;
(2) a `--refresh`'d network shrinks the shared edge set instead of invalidating it
— the diff runs over the intersection and one-sided edges count as added/removed but **never as coverage gained/lost**, because network churn is not imagery churn.
That holds only on the same ground, so a changed edge set is diffed only when both artifacts record the same `network_window` (#185, below);
(3) headline counters **overlap by design** (an edge can both gain coverage and change its nearest-pano date, so each counter answers its own question) — only the detail CSV collapses to one row per changed edge.
Exact `!=` on fractions is deliberate, not sloppy: under an identical frame each fraction is covered/total of the same integers, so any difference is real, not float noise.
`compute_and_record_walk_diff` is the shared orchestrator called by both `collect.py` (after `register_street_walk`, before the manifest refresh, failure-guarded so a diff bug never sinks a paid-for crawl) and `_reconcile_orphaned_walk` (where the collect-side diff was exactly what got lost).
A `street_walk_diffs` row is written even when nothing changed
— "diffed, no changes" and "never diffed" are different facts
— while the published detail file `{city_id}_streetwalkdiff_[PROVIDER_][NETWORK_]{FROM}_to_{TO}.csv.gz` (`naming.generate_streetwalk_diff_filename`; **both** tokens required, since one city can have gsv+mapillary × drive+all_public diffs over the same date pair) exists only when the recorded diff has changes.
A same-day re-collection replaces the walk row in place (the register upsert keeps `walk_id`), so the orchestrator first clears any diff previously recorded into that walk
— a skipped re-diff (e.g. a changed `--spacing`) must not leave the manifest advertising a change block computed from the replaced artifact.
**The detail file is a function of the diff result, and the row's pointer is what gets removed** (#265, the rule the grid diff shares, see [`architecture.md`](architecture.md)):
`db.delete_walk_diff_for_walk` returns the `detail_filename`s of the rows it cleared and the orchestrator removes exactly those files, which covers every early return (including "no previous walk", where no from-date exists to build a name from) and stays right when a backfilled walk has since become the predecessor, where a name re-derived from today's predecessor would miss the old file.
A diff that still has changes overwrites the file; one that has none also removes the deterministic name, which heals a file stranded with no row before the fix.
Files stranded before #265 are found by `scripts/sweep_orphan_diff_details.py`.
Schema v11 also adds `street_walks.coverage_by_highway` — the artifact's per-bucket breakdown stored verbatim so "how did residential coverage change?" is answerable via `json_extract` without reading artifacts off disk;
NULL means not captured, backfillable from artifacts already on disk via `scripts/backfill_streetwalk_coverage.py`.
Surfaced as an **absent-not-null** `change` block per manifest entry (most walks are still first walks) and a "Δ coverage" column on `streets.html`.
**Schema v12** adds the four absolute-length columns beside it (`length_km`, `length_km_covered`, `length_km_covered_any`, `median_covered_age_years`), written from the artifact's `totals` by both `collect.py` and the salvage path
— indexed directly in `collect.py`, which just built that artifact with the current `summarize_streetwalk_coverage` (it emits all four unconditionally, synthesizing the any-imagery fraction from the 360° one when a pre-#116 frame lacks the column), but `.get()`-guarded in the salvage and backfill paths, which read whatever artifact is on disk
— including ones written between #99 (which added `length_km`) and the any-imagery split (which added `length_km_covered_any`), the one vintage that genuinely carries the former without the latter.
`length_km`/`length_km_covered` are required together everywhere, since they have never been emitted apart — and backfilled by `scripts/backfill_streetwalk_length.py`.
Only `length_km` gates backfill candidacy: the other three are legitimately NULL on rows that have a length (a pre-#116 artifact measured no flat imagery; a walk that covered nothing has no age to take a median of), so keying on them would make those rows permanent candidates.
The backfill cross-checks each artifact's lengths against the row's already-cataloged `coverage_pct_by_length` and refuses a row that disagrees by more than a rounding tolerance
— a filename-keyed backfill's one real failure mode is matching the wrong artifact, and the lengths and percentages are published side by side.

## NO_DATE counts as road-walk coverage (issue #257)

**Written after the split.**
A road-walk sample is covered when its collected row is PRESENT — `OK` **or** `NO_DATE` — official, and within `--match-dist` m: the same presence vocabulary the grid coverage rate has always used (`analysis.PRESENT_STATUSES`).
Until 2026-08-24 `compute_streetwalk_coverage` filtered on `status == "OK"` alone, so a 360° pano standing on the street with a capture date the provider's guard had nulled counted as **neither** `covered` nor `covered_any`.
The grid-attribution half of this same package (`select_pano_points`) had already been corrected in 611bd53 (PR #251, review finding 9); this is the road-walk half catching up, and the two halves now read one definition rather than two.
Note the doc was ahead of the code here — "Road-walk: four providers, three of them scheduled" above has described the sample vocabulary as `OK`/`NO_DATE` since #116, which is the definition that was intended all along.
(That heading read "both providers, and scheduled" when this sentence was written; it is quoted by its current wording so the pointer survives the next provider too.)

A `NO_DATE` sample covers and **ages nothing**: its `capture_date` is NaT, so it never reaches `nearest_pano_date` or `median_covered_age_years`, exactly as in the grid stats.
The GSV official-imagery gate is untouched and still applies — an undated third-party pano is still third-party, and the whole-string `© [YYYY ]Google` match is the only thing standing between the two.

### Coverage and age now have different denominators, so the artifact records both

Splitting the two apart means `median_covered_age_years` is no longer an age over "the covered imagery" but over the **dated subset** of it, and nothing recorded how large that subset was.
So the walk artifact now carries it: `dated_covered_samples` per edge, and `covered_samples`/`covered_samples_dated`/`dated_pct_of_covered` in every `summarize_streetwalk_coverage` block (`totals` and each highway bucket, which reach the catalog verbatim through `street_walks.coverage_by_highway`).
An age over 100% of an edge's coverage and an age over 3% of it are different measurements and must not read alike.
Frames predating the column summarize as **100% dated**, which is what those numbers meant when they were written: before #257 only an `OK` sample could be covered, and an `OK` sample always carries a date.

**Read a low `dated_pct_of_covered` as an age biased OLD, not merely as a smaller sample.**
For KartaView the undated population is not a random slice of the imagery — every violating sequence in the audit is one 2025-11-19 bulk ingest, so it is the provider's **newest** imagery, and excluding it can only drag the median older.
A KartaView city could refresh substantially and have its published median age move the wrong way.

### How large the undated population actually is → [`docs/experiments/undated-imagery-share.md`](experiments/undated-imagery-share.md)

The claim that this population is "large by construction for KartaView, small but real for Mapillary, empty in practice for GSV" was three prose assertions until it was measured against the **production** catalog.
All three hold, but the pooled rates are the wrong summary: **undated imagery arrives in batches, so the per-run MAXIMUM is what a decision has to survive.**
GSV pools to **0.0092%** of present panos and Mapillary to **0.109%** (about 12× GSV), yet GSV reads zero through the 90th percentile of runs and Mapillary through the 95th — and Mapillary's worst single run is **23.3%** undated against GSV's worst **0.34%**.
98.1% of Mapillary's undated corpus is four adjacent Denver-metro runs, which for a census provider whose grids overlap most likely means one contributor's upload batch counted four times; the next-largest, Jefferson City, Missouri, is a second batch of its own.
KartaView is **9.56%** of audited photos, all one 2025-11-19 ingest.
Those are GRID runs standing in for walks, because no walk recorded an undated count until this change added one — an estimate of the right order, not the walk's value.
**Measure this on makelab2, never on a dev catalog**: a laptop holding three Mapillary runs against production's 1,201 (1,959 by 2026-10) produced the opposite conclusion, that Mapillary emits no undated imagery at all.

### It changes recorded numbers for the existing GSV and Mapillary walk series, and `scripts/recompute_streetwalk_stats.py` recomputes them (#262)

Walk coverage is computed at collection time into `street_walks` rows and `*_coverage.json.gz` artifacts.
So every walk collected before 2026-08-24 undercounts by its own `NO_DATE` population, and each city's **next walk diff will show a one-time phantom positive coverage delta** — walk diffs compare recorded coverage numbers, so a definition change reads as imagery churn.
Do not read that first delta as a real improvement; it is the fix landing, not Google or Mapillary driving.
**Until the recompute has run on production**, that is; it is the handle that removes the phantom rather than explaining it.

**The recompute (#262) is the walk twin of `recompute_run_stats.py`.**
It goes back to the two inputs `collect.py` had — the snapshot CSV, through the same `fileutils.load_city_csv_file` the collectors read it back with, and the frozen GraphML — and calls the collector's own `generate_samples`, `compute_streetwalk_coverage` and `build_streetwalk_geojson`, so it cannot drift from the collector (a test compares it against a fresh collection of the same responses).
Three rules are load-bearing:

- **It never fetches Overpass.** The network is read with `ox.load_graphml` from `naming.network_cache_path` and nowhere else; a missing GraphML refuses the walk, because `fetch_graph` falls through to a live fetch on a miss.
- **It validates the sample frame instead of trusting the network.** `street_networks` is UNIQUE per (city, network type), so a `--refresh` overwrote the graph a walk was collected on; `street_walks.sample_points` is the cheap pre-check, then every regenerated sample must lie within `COORD_TOLERANCE_DEG` (1e-8°, ~1 mm) of exactly one of the CSV's unique query locations, and every location must be hit.
  Coordinates are not identity, so the regenerated edges' `edge_id`s must also be exactly the stored artifact's: a refresh can renumber OSM nodes over identical geometry, and the walk diff keys on `edge_id`.
- **Whole series or none.** One refused walk skips its (city, provider, network type) series, reported by name and counted per reason (missing GraphML, sample count, sample key, edge id, NULL column, missing CSV, error) with exit 1, so a history never mixes two definitions.
  A series that spans a network refresh is therefore refused whole, even though its post-refresh walks alone could be repaired.

**The frame CHECK is tolerant and the scoring is exact, and since #425 the two agree on every CSV the collectors write (revised 2026-10).**
The CSV text is exact: it is `repr` of the sample float, and Python's correctly rounded `float()` of it reproduces every regenerated sample bit for bit.
Until #425 the noise was the loader's: `fileutils.load_city_csv_file` read with pandas' default C float parser, which is not correctly rounded (dev catalog, six walk CSVs: 4.6–5.6 % of latitudes and 37.3–38.6 % of longitudes one ULP off, never more).
A few samples per large walk sit within one ULP of `quantize_coord`'s 9-decimal half-way point, so the loaded value landed across it and `compute_streetwalk_coverage`'s key join scored the sample UNCOVERED, in the collector and in the recompute alike (Seattle gsv/drive on the dev catalog: 5 of 247,292 samples; Corvallis `all_public`: 2 of 83,928).
The loader now reads `float_precision="round_trip"` (omitted on pandas 3.1 and later, whose default parser is already exact, #458), so a loaded coordinate equals its text and the key join hits every sample.
The frame check keeps its 1e-8° tolerance so it can never refuse a series over a sub-ULP difference with a message that reads like a refreshed network; a match that needs the tolerance is still accepted and counted, and the report now flags it as unexpected, because it should be zero.
The recompute still scores the samples it regenerated against the loader's frame rather than moving them onto the CSV's coordinates.
An earlier version substituted them and disagreed with the collector (Seattle's dev walk 98.4 → 98.5 from the substitution alone, before the loader was fixed); that same 98.4 → 98.5 is now the CORRECT answer, reached by collector and recompute alike through the fixed loader, and applied to the whole series by this tool.
Numbers: [`experiments/csv-float-parse.md`](experiments/csv-float-parse.md).
The keys are taken from Python floats, as the scorer's own `zip` over a Series yields them; `round()` on an `np.float64` takes numpy's path, which can land a half-way value on the other side.
Duplicate CSV rows are accepted and counted, exactly as the scorer's `drop_duplicates(keep="first")` accepts them.

**What it cannot repair.** For a census walk (Mapillary, KartaView, Panoramax) the CSV is itself a derived join, already reduced to one row per sample with the provider's date rule applied, so a future change to a census-side date or status rule needs the census, which is not kept; this tool re-applies only what `compute_streetwalk_coverage` does.

Dry run by default; `--execute` rewrites each stale coverage artifact (temp name, then `os.replace`), moves the rows (one transaction per series), and re-diffs every walk diff that disagrees with a diff of the recomputed artifacts through `compute_and_record_walk_diff` — including a MISSING row where a same-frame predecessor exists, which is also what heals a re-diff that failed between the orchestrator's committed delete and its write.
`--catalog-only` moves the rows alone, and the report says what that costs: the site is left mixed, and each series' next nightly walk diffs against the OLD artifact and re-creates the phantom.
The manifest is regenerated on every `--execute` pass, not only one that wrote, so a re-run heals a manifest an interrupted pass never reached — except after a `run-due` is found mid-pass, when it is left to the batch: both write it through the same fixed `.tmp` name, and the batch's tail rebuilds it from the catalog this pass updated.
A detail file removed here is listed for removal from the web server whether a row pointed at it or it was an orphan at the deterministic name.
`--execute` re-checks for an in-flight `run-due` before each series' writes and re-selects the series' walk ids, abandoning a series that changed; neither sees a manual `collect` or `assess-city`.
A diff's `diff_id` changes on a re-diff (the orchestrator deletes and re-inserts), which nothing reads: the manifest looks a diff up by its `to_walk_id`.
The walk diff detail file is now written to a `.tmp` name and renamed in (`walk_diff.write_walk_diff_detail`), for the collector too, so a crash never leaves a truncated published file.

**That phantom is publicly visible, and it outlives the walk that produced it.**
It is not confined to the diff table: the delta reaches `street_walk_diffs`, from there the streetwalk manifest's `change` block, and from there the **"Δ coverage" column on `streets.html`** — a published number a reader has no way to distinguish from imagery churn.
And unlike the coverage numbers themselves it does not wash out on the following walk: a `street_walk_diffs` row is an immutable record of one date pair, so recomputing `street_walks` and the artifacts does not by itself repair a diff already written.
The #262 recompute handles that — it re-diffs affected diff rows through `walk_diff.compute_and_record_walk_diff` and regenerates the manifest, rather than stopping at coverage.
**The edge it had to handle was the published detail file, and #265 closed it locally.**
`{city_id}_streetwalkdiff_...csv.gz` used to be written **only when a diff had changes** and never deleted, so a pair whose only change was the phantom delta recomputed to "no changes" and left the old, wrong file sitting in `data/`.
The orchestrator now removes it (the row's pointer up front, the deterministic name on no changes), so re-diffing through `compute_and_record_walk_diff` is sufficient for `data/`.
It is still not sufficient for the public server: the publish rsync never passes `--delete`, so a copy already published stays there until it is removed from the docroot by hand.
Note also that the artifact cannot repair itself — its per-edge aggregates were already computed under the old definition, so the dropped `NO_DATE` samples are simply not in it, which rules out the cheap artifact-reading design `backfill_streetwalk_coverage.py` and `backfill_streetwalk_length.py` both use.
Until `recompute_streetwalk_stats.py --execute` runs on production, the affected deltas are the FIRST walk diff of each series after 2026-08-24.
The same pass applies #425's loader fix, so one `--execute` after that deploy lands both definitions; the production runbook is in [`operations.md`](operations.md#the-walk-recompute-after-a-walk-definition-change-issues-257-262-425).
Most will be exactly 0.0 — only 149 of 2,429 GSV runs and 19 of 1,959 Mapillary runs hold any undated imagery at all — but the tail can render.
These are **upper bounds** on the shift, never the shift, for a different reason per provider (see the writeup's correction).
For Mapillary the figure is undated images over grid points, where several images can share a point that may also hold a dated one.
A GSV row is one point, so GSV's bound comes only from the 13 of its 2,429 runs that hold more rows than grid points, where a repeated undated row counts twice.
Production's worst GSV run (East Hollywood, 2026-08-09) bounds at **0.32** percentage points and its worst Mapillary run (Commerce City, Colorado, 2026-07-31) at **3.00**, both above the 0.05 that rounds away, so a visible delta is possible there and not established.
The 2.7-point Mapillary figure that stood here divided undated images by a ROW count and is withdrawn ([#289](https://github.com/jonfroehlich/streetscape-tracker/issues/289)); the 3.00 replaces it, measured after the `runs.total_grid_points` backfill on production.

## The largest ≥ 90%-covered square of a walk (issue #493)

**Written after the split.**
Whole-city street coverage hides a city whose imagery covers a compact, deployment-sized area almost completely while the rest of the city is thin: uploaders drive cores, corridors and their own neighbourhoods, so a city at 35% street-km coverage can contain a 3 × 3 km area at 99%.
The best-area statistic answers "where is the covered area, and how big is it?" per walk, for every provider and network type.
The writeup, with the production distribution and the sensitivity check that froze the parameters, is [`docs/experiments/street-best-area.md`](experiments/street-best-area.md).

**One seam: `streetscape_street_analyzer/best_area.py`.**
Every caller goes through it, never a second copy: the collector, the recompute, the backfill and the writeup script `scripts/street_best_area_analyze.py`.
`find_best_square(features)` is pure numpy over the artifact's per-edge features (no geo stack, no CSV); `compute_best_area(features, collected, ...)` adds the age figures from the snapshot CSV and returns the artifact block.

**The definition, frozen by the module's constants** (changing any is a whole-series recompute and bumps `best_area.DEFINITION`):

- **Edges.** `LineString` features whose `highway` bucket is not `motorway` — the artifact's bucket is already normalized, so `motorway_link` is excluded by the same name.
  A walk with no such edge (empty, or motorways only) is `no_urban_area`, never an error.
- **Lattice.** A local equirectangular projection over the bounding box of those edges' vertices (origin at its south-west corner, `x = Δlon · 111,320 · cos(lat_mid)`, `y = Δlat · 110,540`), cut into **250 m** cells.
  The lattice is a function of the network alone, so it is stable within a series until a `--refresh`.
- **Binning.** Each edge counts wholly in the cell holding the point at **half its along-line length** in that projection — not its middle vertex, which for a two-vertex edge is an end node (the pilot's rule).
- **Exact sums.** Per cell, street length in decimetres and covered length as `L_edge · coverage_fraction · 10⁴`, both integers because the artifact pre-rounds both inputs (0.1 m, 4 dp); every comparison is exact, in summed-area tables, and a non-integer density or threshold is compared as the decimal it prints as (at most 4 places, so 5.7 is 57/10, never the binary float nearest it); a walk long enough to leave int64 in those products, about 9.2 million km, is refused rather than wrapped.
- **Windows.** Sides **2, 3, 4, 5, 6 km**, stepped at the cell lattice, never overhanging the walked extent — except when the lattice is narrower than the window on an axis: then the window holds that whole axis and the reported square is centred on the lattice's cells there, so it is drawn over the town rather than off its edge.
  The density floor is always over the full s².
- **Qualification.** Dense: at least **10 km of street per km²** of window (40 km in a 2 km square, 360 km in a 6 km one).
  Covered: street-km-weighted 360° coverage (`coverage_fraction`, the quantity `coverage_pct_by_length` sums, never `coverage_fraction_any`) of at least **90%**, inclusive.
- **Selection.** Largest side first; within it the highest exact coverage, then more street, then the southernmost, then the westernmost window.
  6 km is the cap, flagged `capped` and read as "6+ km".
- **Status.** `found`; `below_threshold` (some window at some ladder side is dense, none is dense and covered — a dense city with no ≥ 90% area, which "no urban area" would mislabel); `no_urban_area` (no window at any ladder side is dense).
  The non-found statuses carry no figures, and nothing is ever stored as 0 to mean "none".

**The age figures** (freshness is not part of the definition; there is no agreed cutoff yet).
They are computed from the walk CSV's **per-sample** capture dates, not from per-edge medians, so a later "largest fresh area" variant (`best_fresh_area_*`, reserved and not built) needs no re-collection.
Each covered sample of the square's edges stands for `length_m / total_samples` of its edge's street.

- `fresh_pct`: the share of the square's covered street captured on or after the run date minus **2 calendar years**, inclusive (`pd.DateOffset(years=2)`).
  An undated covered sample stays in the denominator and is never fresh.
  This is a calendar-year rule while `age_years` uses 365.25-day years, so a sample can be fresh at a displayed age of 2.00.
- `median_age_years`: the **lower** weighted median of the scorer's `age_years` over the covered dated samples (the smallest age whose cumulative weight reaches half); NULL when none is dated.
  It is a different estimator from the walk-level `median_covered_age_years`, which is pandas' interpolated median of per-edge medians.
- `dated_pct`: the dated share of the covered street — the age figures' denominator, as `dated_pct_of_covered` is for the whole walk.
- GSV dates are month-precision and read as the first of the month, so they read up to a month old against the cutoff.

**The samples are regenerated from the artifact's own geometry, the whole walk.**
`regenerate_samples` passes every feature, motorways included, to `generate_samples`, because its UTM zone comes from the centre of the frame it is given and at collection that frame was every edge; a subset can land in another zone near a zone boundary and move every sample off its collected key.
They are scored by `street_coverage.score_walk_samples`, which `compute_streetwalk_coverage` itself calls, so there is no second copy of the covered test.

**The frame check.** Every regenerated sample's key must be a row of the CSV, and every edge's regenerated total and covered sample counts must equal the feature's `total_samples` and `covered_samples`; otherwise `BestAreaFrameError` with a reason.
`verify_frame="found"` (the default, for a caller that built the artifact from this frame moments earlier) checks only when the age figures need the samples; `verify_frame="all"` (the writeup script and the backfill, which read artifacts of unknown vintage) checks for every status, so no `below_threshold` or `no_urban_area` is computed from an artifact that would fail it.
An artifact written under an older coverage definition and never recomputed fails the check (#262's runbook recomputes those first).

**Where it is computed, and what repairs it.**
`best_area.attach_best_area` puts the block in the artifact's `properties.metadata.best_area`, and the catalog row and the manifest carry it without `definition` and `bounds` ([`architecture.md`](architecture.md), schema v24).
Every (provider, network type) walk gets one.

- **The collector** attaches it before the artifact is written.
  A defect in it is logged and leaves the walk without the figure; it never costs the walk, whose requests are already spent.
- **The night** counts the walks dated today that have an artifact and no figure, names the count on the `Done:` line and alerts ([`scheduler.md`](scheduler.md)), since nothing else would show a collector that had stopped computing it.
- **The salvage** of an orphaned walk and `import-bundle` carry the block they find.
  A bundle whose artifact and row disagree, or whose block has another `definition`, is refused.
- **The recompute** treats it as one more walk statistic: a missing block is stale, listed under its own heading ("Walks that lack only the best-area figure") apart from walks whose stats moved, and a frame error refuses the whole series.
- **The backfill** (`scripts/backfill_streetwalk_best_area.py`) fills the walks cataloged before schema v24, one walk at a time; the runbook is in [`operations.md`](operations.md).

A change to the definition is the recompute's job, over the whole series, never the backfill's, which only looks at walks with no status.

**Caveat.** The 10 km/km² floor was calibrated on `drive` walks; on `all_public` the same floor is easier to reach, so its values are not comparable to `drive`'s.

The pages that show it are described in [`frontend.md`](frontend.md), "The best area on streets.html and city.html".

## Overpass is on the critical path of every first road walk (issue #209)

**Written after the split.** The frozen OSM network behind every walk comes from Overpass, which is
a **per-IP volunteer service** and the one that got makelab2 banned. It is not an edge case:
1,134 of 1,144 enabled cities have no cached GraphML, so a first walk always goes to the network.
The hardening, the typed host-vs-city failure split, and the osmnx behaviours that made the ban
possible — `ox.settings.timeout` never having done anything, HTTP 406 to the stock `requests`
User-Agent, and a 429/504 handler that recursed without a depth limit — are in
[`provider-access.md`](provider-access.md), under "Overpass is a per-IP volunteer service, and the
fetch is hardened accordingly". Read it before changing anything about how
`download_street_network.py` fetches, per this repo's READ THIS FIRST rule.
