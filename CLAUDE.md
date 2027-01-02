# CLAUDE.md

This file guides Claude Code (claude.ai/code) when working in this repository.
It is a **router**: each section carries the short, mistake-preventing rules and points at a `docs/` file for the evidence, incident history and mechanism detail.
**New detail belongs in the topic doc, not here** — this file is loaded into every session and has a hard size limit; a rule that prevents a mistake earns its place, the forensics that justify it do not (enforced by `tests/test_claude_md_router.py`).

## What this project is

Streetscape Tracker analyzes street-level imagery coverage and temporal patterns in cities **over time**.
Four providers are collectable — Google Street View (GSV, the default), Mapillary (360° panos only), KartaView, and Panoramax.
Panoramax is the newest and the only credential-free one.
GSV and Mapillary run nightly over every enabled city **that has not been excluded from the channel** (`enroll-city --channel gsv --remove`, #301).
KartaView and Panoramax are scheduled too but **opt-in** (**both KartaView channels were PAUSED on production 2026-10-23..11-09**: the endpoint moved and the host that still answers reports no total, `docs/experiments/kartaview-endpoint-move.md`; #452 repointed the collector, and a config PR resumed them at the anonymous 1.5/min), collecting only the cities an operator enrolled with `scheduler enroll-city` — KartaView because one whole-catalog pass prices at ~205,000 requests ≈ 215 h at 16/min, and ten times that at the anonymous 1.5/min configured since #452 (#248), Panoramax because 730 of 1,144 enabled cities were MEASURED to hold no Panoramax imagery at all (#316/#335).
The tool samples a geographic grid around a city center, queries each provider's metadata API, and produces immutable dated snapshots per (city, provider), run-to-run change summaries (panos added/removed, capture-date changes, coverage deltas), and interactive map visualizations.

## READ THIS FIRST: provider API access is the single point of failure

**This project is about acquiring data: if we cannot reach the provider APIs, nothing else functions**, and a missed month is a permanent hole in the temporal series that no later run can backfill.

**Before writing or deploying ANYTHING that changes how, how often, how fast, or from where we call a provider — new collectors, pacing, retry/backoff, concurrency, bulk catch-ups, host or IP migrations — you MUST first read that provider's official API docs AND its developer/community forums.** Before, not after a failure.

| Provider | Official docs | Community |
|---|---|---|
| GSV | [Street View Static API usage & billing](https://developers.google.com/maps/documentation/streetview/usage-and-billing) + the API's own docs | Google Maps Platform issue tracker; Stack Overflow `google-street-view` tag |
| KartaView | No developer portal: the single documented figure (100/h anonymous, 1,000/h authenticated) sits in a JS-SPA FAQ, restated by [Bellingcat's toolkit](https://bellingcat.gitbook.io/toolkit/more/all-tools/kartaview) | **None exists** — the `kartaview/openstreetcam.org` tracker is unstaffed, so for this provider there is no early warning at all; pace on the documented number and stage volume changes (the API host moved to `api.kartaview.org` on 2026-10-22 with no announcement — the empty room, measured) |
| Mapillary | [API documentation](https://www.mapillary.com/developer/api-documentation), incl. its rate-limits section | [forum.mapillary.com](https://forum.mapillary.com) — **not optional**: Mapillary's real operational limits are undocumented and described only there |
| Panoramax | [API docs](https://panoramax.fr) and the OpenAPI spec at `api.panoramax.xyz/openapi.json` — **neither documents any rate limit**, and no `X-RateLimit-*`/`Retry-After` header comes back | [forum.geocommuns.fr](https://forum.geocommuns.fr) and the [OSM community forum](https://community.openstreetmap.org/), both staffed by core developers — so unlike KartaView the pacing question CAN be asked; it has not been, deliberately (#316, #405). The collector default is 30/min; production runs **60/min, 8,000/day per channel** as stage 1 of #405's staged raise (no limiter exists in the meta-catalog's source, and the maintainer's complaints are about 150–200 req/s bursts), and stage 2 (90/min, 12,000) waits on seven clean nights — a 403/429/redirect reverts a stage |

**The documented limit is not necessarily the binding one, and the forum is where you learn that.**
The 2026-08-12 case study: an undocumented per-IP throttle (302 → login) blocked both our Mapillary apps at ~21% of the documented per-app daily cap, and a forum thread had already described that exact failure, its per-IP scope, and its retry hazard before we sustained 370 req/min into it.
The full record — what is measured vs reported vs guessed, and every pacing and budget decision it forced — is in [`docs/provider-access.md`](docs/provider-access.md), whose opening section is the authoritative telling of this rule; an edit to either belongs in both.

Corollary: **treat any behavior you cannot find documented as unknown rather than unlimited**, pace conservatively by default, and never resolve "is this too fast?" by experiment against production credentials on the production host.

## Commands

```bash
source .venv/bin/activate          # standard venv, deps in requirements.txt
pytest                             # fast, no real network

# Collect dated snapshots — gsv,mapillary by default; per-provider skip if a run <80 days old exists
python streetscape_tracker.py "Seattle, WA"
python streetscape_tracker.py "Seattle, WA" --provider mapillary
python streetscape_tracker.py "Seattle, WA" --force --run-date 2026-07-02
python streetscape_tracker.py "Seattle, WA" --provider mapillary --refetch-census  # ignore the shared census cache (#290)
python streetscape_tracker.py "Des Moines, Iowa" --provider panoramax   # no credential; z15 tile census (#316)
python streetscape_tracker.py "Seattle, WA" --check-boundary        # preview search area only
python run_cities.py cities.txt --continue-on-error                 # batch

# Street coverage: analysis of an existing run, and road-walk collection (#99)
python -m streetscape_street_analyzer.analyze "Seattle, WA" --provider gsv
python -m streetscape_street_analyzer.collect "Seattle, WA" --estimate      # cost preview, no key used
python -m streetscape_street_analyzer.collect "Seattle, WA" --spacing 15
python -m streetscape_street_analyzer.collect "Seattle, WA" --provider mapillary
python -m streetscape_street_analyzer.collect "Seattle, WA" --provider kartaview   # free on a paired night (#290 cache)
python -m streetscape_street_analyzer.collect "Paris, Ile-de-France, France" --provider panoramax  # no credential; z15 tile census (#331)
python -m streetscape_street_analyzer.collect "Seattle, WA" --network-type all_public   # a SEPARATE walk series, not a replacement

# Worldwide sampling frame (docs/worldwide_sampling.md)
python scripts/build_worldwide_frame.py
python scripts/register_frame.py   # dry-run preview; --execute stays disabled until boundary-vetted
python scripts/register_frame.py --manifest mapillary_360_cities.csv --overlap-km 5 --max-center-km 10 --center-from-geonames --notes-label "mapillary 360 leaders"
python scripts/vet_manifest_geometry.py --manifest panoramax_360_cities.csv   # BEFORE registering: the geometry --execute would freeze + its price; Nominatim only, laptop only

# Publish data/ to the UW Makeability Lab web server (rsync over SSH)
./sync_data_to_server.sh --dry-run
```

### Scheduler (`python -m streetscape_metadata_tracker.scheduler <cmd>`)

| Subcommand | Purpose |
|---|---|
| `status` | Per-city schedule and budget status |
| `assign` | (Re)compute stagger assignments (writes `day_of_cycle` only, so it never un-enrolls a member) |
| `enable-city CITY [--dry-run] [--no-opt-in] [--enroll-kartaview]` | Enable a registered-but-disabled city (the `register_frame.py` path and, since #431, every ad-hoc registration — `assess-city`, the collector CLI, the archival import) and enrol it on the opt-in channels first (#374); an unknown or already-enabled city exits 64 |
| `enroll-city CITY --channel C` | Set one city's membership on a channel (#248); `--remove`/`--clear` work on ANY channel, bare enrol only on an **opt-in** one; `--list [--excluded]`; `--all [--limit N] --execute` bulk-enrols cheapest-first, opt-in channels only (#282) |
| `reset-failures CITY --channel C [--execute]` | Lift a quarantine (#421) or a crawl hold (#508): zero `consecutive_failures`, the hold, the stall count and the alert stamp (#424), DRY-RUN until `--execute` (preview: count, hold, checkpoints); unknown channel or city, or nothing to reset, exits 64 |
| `run-due [--dry-run]` | The nightly batch: collect stalest-due cities per channel, then the tail (aggregate, manifests, backup, publish) |
| `run-due --provider mapillary --limit 5` | On-demand single-channel catch-up (#214) — the ONLY supported bulk path; Mapillary catch-ups resumed 2026-09-09 and resume **staged**, so the exemplar is a small N (`--limit` overrides `max_cities_per_day`, so nothing caps it but judgement) (see provider access below) |
| `assess-city "Newport, Kentucky" --estimate` | Same-day answer for a partner inquiry about an untracked city (#215); `--estimate` stops after the boundary and cost report, `--yes` runs it; a NEW city registers **disabled** (#431) and the command prints the `enable-city` line |
| `screen-provider panoramax` | The weekly whole-catalog growth screen (#316): 113 requests answer all 1,144 cities. Writes UPPER BOUNDS, never counts; `--dry-run` prices it, `--measure --limit N` measures the richest exactly and writes nothing |
| `probe-host mapillary_tiles [--force]` | Send ONE request to a per-IP host and record the verdict in `host_refusals` (#444); refuses while `run-due` is in flight, and on the host's UTC rest day or inside its refusal cooldown unless `--force` |
| `regenerate-aggregate [--publish]` | Rebuild `cities.json.gz` from the catalog (no collection), optionally rsync |
| `reconcile-walks [--dry-run]` | Catalog road walks that finished but were never registered |
| `import-bundle DIR [--execute] [--enable]` | Land a laptop investigation's artifacts here (#330): a laptop `data/` dir, read-only, DRY-RUN by default; refuses the bundle WHOLE on a geometry, filename, collision, schema, append-order, network-bytes or in-flight-batch problem |
| `fetch-driving-plan [--force]` | Snapshot Google's published driving plan out of band; `--from-file`/`--date` backfills a hand-saved snapshot |
| `backup-status [--alert]` | Catalog-backup health; nonzero when the newest backup is missing, >48 h old, or the last attempt failed, or (prod) the #369 watchdog's heartbeat is stale; `--alert` emails when unhealthy (#193 daily timer) |
| `timer-status [--rearm] [--alert] [--wait-s N]` | The user timers' health (#369); `--rearm` daemon-reloads and starts enabled-but-inactive ones, a DISABLED timer is a deliberate pause and is left alone; run by a user **crontab** (`deploy/cron/`), not a timer, at `@reboot` and daily |
| `restore-backup FILE --to PATH` | Restore a dated backup; refuses an existing destination or orphaned `-wal`/`-shm` |
| `notify-failure` | Email the recent log (the systemd `OnFailure=` hook) |

`run-due` notes: `--limit` (≥1) overrides `[schedule].max_cities_per_day`; an unknown/disabled channel or a bad `--limit` exits 64, not 2; a filtered run advances only the named channels' clocks, **un-pairing those cities' snapshots**.
A HAND run that would collect a GSV key another `run-due` on this host is collecting exits 64 (#412; `--force` overrides, `--dry-run` and keyless runs are never checked); **the nightly is never refused** — it proceeds and alerts. Per-host and `run-due`-only, so the checklist still governs direct-CLI runs.
`--city CITY` (repeatable) is the targeted retry: it narrows the DUE list and never forces, so a named city that is not due is warned about and skipped, and an unknown name exits 64.
The named list is the run's city cap unless `--limit` is given, in which case the named cities past it are listed by name, and it is what the STRANDED alert prints (#362).
`assess-city` notes: a bad `--provider` or an unpaired `--width`/`--height` exits 64; answer from **street coverage, never grid coverage** (see operations below).
`enroll-city` notes: **the two directions are scoped differently, because each guard was scoped to where it is a no-op.**
Bare enrol needs an opt-in channel and an enabled city (every enabled city is already a gsv member; a disabled city can never be due), so either exits 64 writing no row.
**`--remove`/`--clear` work on ANY channel and on a still-DISABLED city** — that is what makes a city collectable on one channel and not another, and pre-setting the exclusion before enabling is the only order that doesn't race the 02:00 timer for a whole city's collection.
`--all` stays refused on a default-membership channel in every direction (its blast radius is the catalog).
An unknown or unresolvable target still exits 64; enrolling BEFORE the channel is configured is supported on purpose (it prints a note), or the rollout order is impossible.
`--clear` on a pair that has no stored value exits 64 rather than writing a row and printing `unset -> unset` — the one silent no-op the relaxation opened, and the new error text routes operators straight at it.
`status` prints `excluded` only for an ENABLED city; a disabled one prints `no` on every channel, so a pre-set exclusion shows up in the membership footer's count rather than its own row.
**A newly enabled city is enrolled on the opt-in pairs through ONE function, `enroll_opt_in_channels`, on all three enable paths** (`assess-city` for a city never attempted, run or walked on an opt-in channel — keyed on those channels, since `enable-city` may run between `--estimate` and `--yes` and a night can then attempt it on gsv first — `import-bundle --enable`, `enable-city`; #374): Panoramax only on a nonzero one-city screen (a failed screen enrols neither), KartaView only at an estimate <= 1,000 or with `--enroll-kartaview`, which `--yes` never implies.
A pair moves together in one transaction, `--no-opt-in` skips it all, an explicitly set membership on either half is never overwritten, and the one-city screen writes NO `provider_screen` row (it is a whole-catalog series) (`docs/operations.md`).
**`assess-city` skips a channel this city is excluded from** and says so — collecting one would spend its key and then stamp `last_success_at` on a `member = 0` row, a state only `import-bundle` otherwise produces (a KartaView bundle landed before `enroll-city`, where the stamp is the point).
**`--all` is DRY-RUN until `--execute`** (its blast radius is the whole catalog, and it is one keystroke from `--all --remove`), selects only cities the setting would CHANGE (so `--limit N` means N *new* members, never N rows re-touched), orders cheapest-first because a city that finishes its sweep in one night never writes a checkpoint, and prints its total as a **floor**; `--limit`/`--execute` without `--all`, `--all` with `--list`, and `--all` with a CITY all exit 64.

### One-time and repair scripts (`scripts/`)

Every script in this table is catalog/disk-only (no API calls), dry-run by default, and takes `--execute`, except as follows.
`mapillary_night_report.py`, `pool_carryover_replay.py` and `walk_pairing_report.py` write nothing but their optional `--json`, so they have no `--execute`.
`prefreeze_street_networks.py` queries Overpass on purpose.
`spot_check_gsv_history.py` makes DOCUMENTED Street View metadata requests on the streets key from the catalog host (never from the credential-free crawler host) and spends by default (`--dry-run` samples only).
`harvest_gsv_history.py` is the #442 crawler itself, which queries the UNDOCUMENTED endpoint and runs ONLY on the dedicated host.
`build_gsv_history_worklist.py`, `reparse_gsv_history_raw.py` and `gsv_history_pilot_analyze.py` write by default, every output being a function of their inputs (reparse has `--force`, not `--execute`).
`scripts/` also holds provider probes and operator tools that are NOT in it and DO call APIs (e.g. `mapillary_user_activity.py`, `docs/operations.md`).

| Script | Purpose |
|---|---|
| `mapillary_night_report.py --config config/scheduler.makelab1.toml --since DATE [--json OUT]` | The #444 Stage 1 read-out, one row per UTC night: served (`api_usage`, per process — never the `runs` row, which holds a census crawl's CUMULATIVE total), runs and walks, the `Done:` line's pool deferrals, holds, refusals and presence, summed child-log tile statuses (`n/a`, never 0, with no status line), the fill's tile-CDN room, #375's deadline and wind-down counts, the Mapillary-only-due population and whether Stage 1's clock has started; on the catalog host, catalog opened read-only and refused at any other schema version, never lists `data/` |
| `pool_carryover_replay.py --config config/scheduler.makelab1.toml --since DATE [--json OUT]` (or `--from-json RAW --metrics OUT`) | The #497 Step A replay: per UTC night, what a late pass over the tile CDN's pool deferrals would have served at a wait of 0, 60, 120 and 240 min, and the presence it adds, from the scheduler log's `: deferred — ` lines and `host_usage`; the loop's and the #380 retry's ends are UPPER BOUNDS from the next log line, never stamps, so every figure is given at both ends; on the catalog host, catalog opened read-only and refused at any other schema version, never lists `data/` |
| `walk_pairing_report.py --config config/scheduler.makelab1.toml [--as-of DATE] [--json OUT]` | Per census pair, how many enabled cities' grid run and road walk last ran on different dates, the gap buckets, GSV alignment and the duplicate census price from the run that paid (#496); reads the DATED series as of the date, never `schedule_state`; catalog opened read-only and refused at any other schema version, never lists `data/` |
| `migrate_to_db.py` | One-time migration of legacy undated data files into the catalog |
| `resize_city.py "City" --width W --height H` | Manually resize one city's frozen grid (escape hatch for what #91's bulk pass can't fix); refuses a city with real runs unless `--force` |
| `cap_oversized_grids.py [--include-collected]` | Cap every oversized frozen grid at once (#166); including collected cities breaks their diff continuity (no files are deleted) |
| `repair_streetwalk_names.py` | One-time rename of road-walk artifacts collected before streetwalk filenames carried a provider token |
| `backfill_streetwalk_coverage.py` | Backfill `street_walks.coverage_by_highway` (schema v11, #101) from artifacts on disk |
| `backfill_streetwalk_length.py` | Backfill the schema v12 `street_walks` columns; exits nonzero if an artifact's lengths contradict the row's cataloged coverage (wrong artifact matched) |
| `backfill_streetwalk_best_area.py [--limit N]` | Fill the schema v24 `best_area_*` columns and the artifact block (#493) on walks whose `best_area_status` is NULL; each refusal is counted by reason and left NULL; rewrites thousands of published artifacts, so follow the runbook in `docs/operations.md` |
| `backfill_history_json.py` | Write the capture-history summary JSON beside every harvested `_gsv_history_` CSV (#109); then `regenerate-aggregate --publish` |
| `import_gsv_history.py --results-dir R --worklist-dir W (--city C \| --all)` | Import finished #442 pass-1 crawls into `_gsv_history_` CSVs, summaries and `history_harvests` rows; **`--execute` is the publish step** (the next nightly tail ships what it writes), refused while `run-due` is in flight; every refusal rule is in `docs/capture-dates.md` |
| `prefreeze_street_networks.py --config config/scheduler.makelab1.toml [--nights N \| --all-enabled] [--limit N]` | Freeze tonight's walk cities' OSM networks after the night's tail (#341), serially and paced, through the same host lock and probe a walk uses — a walk on a frozen network never contacts Overpass, so a mid-night refusal then strands nothing; refuses while `run-due` is in flight; `--all-enabled` drains the whole catalog's cold backlog stalest-first, 20 per pass (#381). **Makes Overpass requests** (moved earlier, never added); chained from the collection unit's `OnSuccess=`/`OnFailure=` (#355, #389), so it tracks the night's end at any `max_batch_hours`, starts no fetch later than 1 h 15 min before the next fire, normally 00:45 Pacific (so a late night's pass cannot reach the next one), and asks a fail-closed Overpass probe before its first fetch |
| `build_gsv_history_worklist.py --city C \| --all [--limit N]` | Write a city's #442 work list from its latest GSV walk on the catalog host: samples re-derived from the FROZEN network (a missing GraphML is refused, never fetched; a network refreshed since the walk is refused by the same three checks `recompute_streetwalk_stats.py` makes), anchors under the walk's own `match_dist_m` rule; opens the catalog read-only, never migrates it |
| `harvest_gsv_history.py --worklist W --pass N --out-dir R [--max-requests N] [--latch-dir L]` | The #442 crawler, on the dedicated host ONLY: one request in flight at a paced 60/min; the first 429/403, the first HTML page served with a 200, 8 consecutive failed requests (a 200 that is not an answer counts as one) or failures above a quarter of the last 50 writes a per-HOST latch (`--latch-dir`, default the out-dir's parent) that refuses a restart for 24 h; `crawl.lock` beside it allows ONE crawl per host; exit 83 to resume, 86 refused, 88 another crawl holds the lock, 2 bad arguments, work list, or an out-dir written under another column set; run through `deploy/crawler/` (the queue runner rides past 0 and 83 and stops on anything else) |
| `spot_check_gsv_history.py --history H --limit 200 --out J [--db-path DB]` | Check a sample of harvested capture months against the documented `pano=` metadata request (#442's pilot check); `--dry-run` samples only; `--db-path` is opened validated (exit 2 on another schema version, never migrated) BEFORE the first request |
| `reparse_gsv_history_raw.py --raw R --worklist W --out-dir D [--force]` | Rebuild a #442 history crawl's parsed files from its raw store under the current parser — zero requests, byte-identical once decompressed, a cut final member left out and reported; the raw body is the irreplaceable copy and the parsed CSVs are a view of it |
| `gsv_history_pilot_analyze.py --results-dir R --worklist W [--spot-check J] --out M` | Summarize a #442 crawl for its `docs/experiments/` writeup: per-pass and per-edge figures over the parsed files read through `load_sample_history` (one answer per key), the spot check's totals and per-year split copied in |
| `recompute_run_stats.py --provider gsv --regenerate-json` | Re-derive every run's stored stats from its CSV under the current analysis definitions — the repair handle whenever a stats definition moves (#213); a definition change is applied to the WHOLE series in one pass |
| `recompute_run_stats.py --regenerate-json-silhouette` | A separate mode: splice the coverage raster (#139) into the latest run's JSON per (city, provider) that lacks it; reads the catalog read-only, refuses `--execute` while `run-due` is in flight |
| `recompute_streetwalk_stats.py` | Re-derive every walk's `street_walks` stats, coverage artifact and diffs from its CSV + frozen GraphML under the current definition (#262); whole series or none, refuses a series on a missing GraphML (**never fetches Overpass**) or a sample-frame mismatch; `--catalog-only` leaves the site mixed |
| `recompute_run_diffs.py --provider gsv --city C --regenerate-json` | Re-derive existing `run_diffs` rows and their detail files from both CSVs under the current reader (#245; #394's re-diff); updates in place so `diff_id` never moves, deletes only a diff-shaped file no other row names, heals stale per-run JSON on a re-run, refuses `--execute` while `run-due` is in flight |
| `sweep_orphan_diff_details.py [--min-age-hours 24]` | List (and with `--execute` remove) diff detail files no `run_diffs`/`street_walk_diffs` row points at (#265); reads the catalog read-only, never deletes a file younger than the window, refuses `--execute` while `run-due` is in flight or against a catalog older than the disk; a local removal does not reach the web server, since the publish never passes `--delete` |

The boundary-audit workflow (does a frozen grid actually fit its city?) is a four-script chain, each with a pinning test: `audit_city_boundaries.py` → `reregister_boundaries.py` dry run (writes the CSVs the review page renders; skip it and the page is empty) then `--execute` (the page silently drops an auto-resize city whose geometry is unchanged) → `build_boundary_review.py` → `apply_decisions.py`.

### Credentials and config

Credentials live in `.env`, loaded per channel by `streetscape_metadata_tracker/config.py`:

| Channel | Env var | Notes |
|---|---|---|
| `gsv` | `GMAPS_API_KEY` | Street View Static API enabled |
| `mapillary` | `MAPILLARY_ACCESS_TOKEN` | Free client token |
| `kartaview` | `KARTAVIEW_ACCESS_TOKEN` | **Required and still sent**, but unverifiable since 2026-10-22: no host that serves the API validates it (#452), so the channel paces at the anonymous tier (`max_requests_per_minute`, prod 1.5/min = 90/h) until a probe shows a bogus token refused. Scheduled but **opt-in** (#248) |
| `gsv_streets` | `GMAPS_STREETS_API_KEY` | Isolated street-collection key (#99) with its own `api_usage` string, so street experiments can't exhaust production quotas; **live** |
| `kartaview_streets` | `KARTAVIEW_STREETS_ACCESS_TOKEN` | The one street channel that **falls back to `KARTAVIEW_ACCESS_TOKEN`** rather than requiring its own: one machine-wide `host_lock(HOST_KARTAVIEW)` serializes every KartaView request, so there is no parallel burn to isolate. Scheduled and **opt-in**, enrolled SEPARATELY from `kartaview` (#258) |
| `mapillary_streets` | `MAPILLARY_STREETS_ACCESS_TOKEN` | Same isolation; **dormant** |
| `panoramax` | none — unauthenticated read | Credential-free (#316); scheduled and **opt-in** since #335: `CHANNEL_ENV_VARS["panoramax"]` is an **empty tuple**, not a missing row, and `load_config` returns `{"access_token": None}` rather than raising — a channel that raised for a key it does not have would take down every other provider in the same `--provider all` invocation |
| `panoramax_streets` | none — unauthenticated read | The road walk (#331), credential-free for the same reason and an empty tuple for the same one. Its two siblings isolate a QUOTA; here there is no token to isolate, so what the channel buys is the LEDGER row alone — which is still what keeps a walk's tiles off the grid channel's daily budget. Scheduled and **opt-in** since #335, enrolled SEPARATELY from `panoramax` |

A run requires EVERY named provider's key up-front, `--provider all` included (fail-fast so the series can't drift); a single-provider run needs only its own key.
A credential-free channel is the one exception and is declared rather than special-cased (`config.CREDENTIAL_FREE_CHANNELS`, derived from the table above).

Three `--provider` flags exist with **different vocabularies** — never conflate them:

| Surface | Accepts | Shape |
|---|---|---|
| `streetscape_tracker.py --provider` | `gsv`, `mapillary`, `kartaview`, `panoramax`, `all`; the retired `both` still works, with a notice (#247) | Comma-separated list; default `gsv,mapillary` |
| `scheduler run-due --provider` | The eight scheduled channels — every `CHANNEL_HOSTS` key, which is where `--help` derives the list from rather than spelling it | Repeatable or comma-separated; no `all` or `both` |
| `scheduler assess-city --provider` | `gsv_streets`, `mapillary`, `mapillary_streets` — the GSV grid run is never part of it, and neither is any **opt-in** channel (its default path collects every listed channel, so one would be paid for on every assessment and would stamp `last_success_at` on a `member = 0` row) | Repeatable or comma-separated |

`--provider` is always a channel LIST, never a keyword whose meaning drifts with the provider count (#247).

Scheduler config is TOML (stdlib `tomllib`, Python ≥3.11): `config/scheduler.toml` is the repo default, and **production reads `config/scheduler.makelab1.toml`**, which diverges materially (budgets, paths, publishing) — editing the repo default alone changes nothing in production.

## Architecture

Each area below states its rules here and keeps its evidence in a `docs/` file.

**Data model, pipeline and naming → [`docs/architecture.md`](docs/architecture.md).**
Every run is an immutable dated snapshot on the city's **frozen grid geometry** (never re-geocoded, shared by all providers, so diffs are meaningful); **no filename provider token means gsv**, so all pre-provider names and published URLs are unchanged.
The SQLite catalog `data/streetscape_tracker.db` (schema v24, auto-migrated on connect) is the operational source of truth and is **local-only, never rsynced**.
`schedule_state.member` (v13, #248) is the one column where **NULL does not mean "not measured"** — it means "use `scheduler.CHANNEL_DEFAULT_MEMBERSHIP[channel]`", which is code-side so a new provider token cannot silently enrol the catalog (a missing entry is a `KeyError`, never a permissive default).
Each provider is an independent run series on the same grid: GSV is a *sample* (nearest pano per grid point), Mapillary and KartaView are *censuses* — so coverage rates are cross-provider comparable and raw pano counts are not.
**Two runs or walks on different ground are never diffed, and a frozen network recorded for another window is never walked (#185)**, so a city holding a network moves only through `resize_city.py --retire-networks` ([`docs/operations.md`](docs/operations.md)).
**GSV "covered" means a present pano within `analysis.GSV_QUERY_RADIUS_M` (50 m — Google's `radius` is a hint, not a bound, #367)**, applied at the loader seam (`fileutils.load_city_csv_file`) and mirrored in `city.js`; the CSV keeps the far pano, and `scripts/recompute_run_stats.py` is the repair handle.
Official-Google classification is a WHOLE-STRING match on `© Google` or `© YYYY Google` (`analysis.GOOGLE_COPYRIGHT_RE`, mirrored in `streetscape-utils.js` and pinned by `tests/test_google_copyright_parity.py`), never a substring, since photographer names contain "Google" and even a year — Google began stamping the year on 2026-10-21, and the old exact match silently zeroed every official GSV statistic for three weeks.
`streetscape_metadata_tracker/naming.py` is the single source of truth for filenames; `sanitize_city_query_str` must never change (canonical `city_id`s and legacy slugs depend on it).
**Every per-(city, provider) artifact puts the provider token right after `_step_{S}`** (gsv emits none): a name that omits it silently collides the moment two providers share a run date, and the second collection then skips as a successful no-op — so **never hand-build these names**, tests and fixtures included (`tests/e2e/build_fixture.py` calls the generators).
A run ≥95% REQUEST_DENIED/OVER_QUERY_LIMIT is rejected before cataloging (renamed `*.rejected`, excluded from publishing, nonzero exit).

**Capture dates → [`docs/capture-dates.md`](docs/capture-dates.md).**
`analysis.dated_unique_panos` is the single seam every date-derived statistic reads; it drops dates that cannot be true (a per-provider floor, the observation date as an inclusive ceiling) and, for gsv, third-party imagery.
The CSV is never rewritten — a run file records what the provider said — so the guard repeats at every reader, and each reader must be **at least as permissive as the data on disk**: `fileutils.load_city_csv_file` pins `format="ISO8601"` because legacy runs carry month precision, and a strict or inferred format silently nulls whole series (#226); `city.js` and `vis.py` carry the same widening.
The repair handle is `scripts/recompute_run_stats.py` over the **whole series in one pass** (a city's history must not mix two definitions), with `--regenerate-json` because repairing the catalog does not repair the site — and a repair tool that reads through the loader inherits the loader's blind spot (#226).
The out-of-band GSV capture-history harvester (#2, reworked in #442) is documented there too — and its published summary and city-page section (#109).
**It queries an undocumented, IP-identified endpoint, so it runs ONLY from a dedicated address no lab service shares (never makelab1 or makelab2), catalog-free, ONE crawl per host (a lock beside the latch), one request in flight at a paced 1/s, and stops on the FIRST 429/403, the first HTML page, 8 consecutive failed requests or failures above a quarter of the last 50, behind a 24 h per-host latch**; its unit is the road-walk sample point from a work list built offline on the catalog host, and its raw responses are kept verbatim because the endpoint may outgrow the parser.
**A 200 whose body is not an answer (the retired route's "decommissioned" body — a code 5 is "no images" only WITH its message — an empty or non-JSON body) is never "no imagery"**: it is unanswered, its key is re-queried, and a run of them is a refusal that latches; every reader of the crawl's files goes through `load_sample_history`, `load_queries_ledger` and the streaming complete-members reader, never `pd.read_csv`.
**An out-dir whose files were written under another column set is refused before the first request** (an append writes no header; a pilot-era ledger took 900 shifted rows and read unanswered keys as done), and the resume reader refuses a row of another shape rather than mapping it through the first header.

**The census seam and the census providers → [`docs/census.md`](docs/census.md).**
The census pipeline — record → rows → grid assignment → written CSV — lives **once** in `census.py`, parameterized per provider; never copy it into a provider module, because the contracts it enforces are invisible in a review of the second copy.
It is columnar (a memory contract, #157), pinned byte-identical by a golden fixture (a formatting drift reads as phantom imagery churn in every diff), and the `image_columns` contract is enforced rather than documented.
`is_pano` is read through `census.census_is_pano`, never as a raw array; imagery-type stratification (#116) yields **two** coverage numbers — 360° and any-imagery — which are never conflated.
**Mapillary's `quality_score` penalises on-foot capture (lower than vehicle imagery in 84.5% of paired cities), so it is published as a distribution (`mapillary_meta.quality`, #321) with the on-foot share beside it and never ranks a city alone.**
Three Panoramax rules that must survive without a read (#316):

- **The census is the v1 `pictures` layer at z15, never `/api/search`** — search does not paginate, reports no `numberMatched` and SILENTLY IGNORES its own `datetime` filter (measured: 5,045 pictures that the requested windows should have excluded all came back), so an incremental fetch built on it would re-read the whole history and report it as new.
  z15 is the coarsest zoom that serves the layer at all, so a bbox costs up to ~4x Mapillary's tiles (the asymptote; 2.9x at the catalog median); the shared `tiles_for_bbox` therefore takes zoom as a REQUIRED argument and each provider re-exposes it with its own default.
  The standing growth screen (#316) reads a DIFFERENT instrument — the v2 `grid` layer at z6, H3 hexagons counted WHOLE wherever they overlap a city's bbox — so its numbers are upper bounds and never coverage; `hexes_from_tile` takes zoom as a required argument for the same reason, and the hexagons' resolution is MEASURED from their ids every pass, never written down (#406).
- **A 403 or 429 is a per-IP refusal, a 204 is the EMPTY TILE, and a 404 is NOT one (#407)** — there is no credential, so 403 cannot mean a rejected token; the host answers a tile holding nothing with 204 and never 404s a tile route, so a 404 is an unrouted URL and its ground was never read.
  A lone 404 is a failed tile (REQUEST_FAILED, uncommitted); a WHOLE lattice of 404s is refused by name as a moved endpoint, exit 90 since #452 (never a resume's remainder — the tolerance prices that, and types it as moved only when at least `ENDPOINT_MOVED_MIN_TILES` asked tonight all 404ed); a lattice of 204s publishes as an empty city, unless the series' previous run held imagery, which refuses it (exit 1) until `--allow-panoramax-collapse`.
- **`type` is two-state and `is_pano` is non-nullable** — the search response's absent field-of-view is an EXIF artifact, not a third imagery state; the raw `type` is published as `image_type` anyway, so a value Panoramax has never served would appear in the data rather than being folded into flat.

Five KartaView rules that must survive without a read:

- **BOTH KartaView channels are scheduler channels (#248, #258), and they are the OPT-IN ones** — declaring `[providers.kartaview]` or `[providers.kartaview_streets]` enrolls nobody; each nightly queue is exactly the cities an operator ran `enroll-city` on for THAT channel, because a whole-catalog pass is ~205,000 requests ≈ 2,290 h at the anonymous 1.5/min (#452; 215 h at the old 16/min), and both channels share ONE host lock, so that rate is their combined ceiling, never each.
  **Each KartaView launch is held to `[providers.kartaview*].max_city_minutes` (default 60, #452 review)**, because the city loop is sequential: sized to the night's remainder, one city at 1.5/min held every later city's Mapillary and GSV lanes for ~6 h; a bigger city pauses (exit 83) and resumes.
  A FRESH crawl over the ceiling's window (one cadence, 173 × ~37 = 6,401 on prod, #508) is **skipped at its first launch, not failed** — logged, still due, no reserved slot — and the fill **leaves** a fresh KartaView crawl over one launch's cap, or a KartaView channel a due backlog holds or whose host refused or is held tonight, to its due schedule while refreshing the city's other channels (#456 review, Jon 2026-10-28).
  An unfinishable due pair never holds the fill, and the ceiling is **KartaView-only** (`_CEILING_CHANNELS`, the loader refuses `max_city_minutes` elsewhere), because the skip and the exception come with it.
  The walk is enrolled **separately** rather than following the grid channel: street coverage is a different question from grid coverage, and a channel reading another channel's membership would give `schedule_state.member`'s NULL a third meaning.
  Enrol both for a city and the pair is nearly free — `kartaview_streets` ranks immediately after `kartaview`, so the grid sweep lands in the census cache and the walk prices at 0 (#290); enrol only the walk and it pays a full sweep.
  `_collect_due` hoists a city due *only* on an opt-in channel to the head of the slate (`all`, not `any`) — without which the channel would be scoped but never reached, since the union is gsv-ordered and the city cap truncates from the tail.
  The hoist is **bounded** by `[schedule].opt_in_cities_per_day` (#282; unset = a quarter of the city cap, floored at 1, resolved only in `_opt_in_reservation`), because unbounded it starves every default-membership channel once the enrolled set is wide — so that key is the RATE any widening proceeds at, not a safety margin.
  With `kartaview_streets` (#258) they are the fifth and sixth channels; the Panoramax pair (#335) are the seventh and eighth, opt-in for a different reason (measured emptiness, not cost) and enrolled separately from each other for the same reason.
  The effective `max_concurrent_channels` ceiling is **5 of 8**: the largest host-disjoint set is gsv (no per-IP host) + gsv_streets + mapillary + kartaview + panoramax.
  That figure is a property of the channel set's host graph, never a constant — re-derive it when a channel is added rather than quoting the last number written down, and note the numerator does not always move: every walk added brings one more Overpass user, and Overpass admits exactly one talker.
  Its cost arms ARE wired (#238): the estimate is the swept-circle lattice × the measured **1.80×**, never the GSV grid formula, and the previous run's observed `runs.api_requests` outranks that geometry as the **larger** of the two, never on its own.
- **`api_requests` is this process's spend and `api_requests_total` is the sweep's** — `db.add_api_usage` is additive and keyed by (date, provider), so a resumed night reporting the whole sweep would charge last night against tonight's budget gate.
- **HTTP 400 is backpressure here, not a malformed request** — typed permanent it would never be retried or subdivided, and every dense city would collect nothing.
- The capture-date rule is **`shot_date >= date_added` → NULL — `>=`, not `>`**.
- **`totalFilteredItems` is no longer trusted to size paging (#452)**: a total smaller than the page it arrived with is UNKNOWN (measured `['0']` on full pages, 2026-10-22) and the circle is paged blind to a short page under `MAX_PAGES_PER_CELL`, whose subdivide/unmeasured branches still bound it; a 404 at every calibration probe, or at the first `ENDPOINT_NOT_FOUND_STRIKES` requests of a resume with nothing answered, is a MOVED ENDPOINT (exit 89), never the city.

**All six checkpointing channels stop at a request cap and resume rather than being skipped (#318, #335)** — both KartaView's, both Mapillary's and both Panoramax's — so neither budget gate applies to them and a city that does not fit the night's remainder is launched capped at it instead of rolled to tomorrow.
Since #344 they also stop at a wall-clock budget forwarded as `timeout_s − 600 s` (`--*-max-seconds`), whichever comes first — but the clock is checked only when a unit is admitted, so the SIGKILL stays reachable by a non-resumable channel, a crawl that overruns in its FINALIZE tail after finishing inside budget, and a launch whose timeout is at or under the 600 s margin (no clock at all); see `docs/scheduler.md`.
The cap is checked inside the semaphore beside the #205 abort and is a SEPARATE flag from it (`fatal` means every remaining tile would fail identically; a cap means the opposite), and the pause is raised **before the settle loop** — past that line a tile skipped at the cap is indistinguishable from a tile the provider answered with no imagery, and would publish absence nobody observed.
**A cap is a SOFT ceiling and a capped night can end over budget** — so never write "the budget is never exceeded": a tile gates on `api_requests + reserved` (without the reservation every task the semaphore admits clears a stale check and the cap is overshot by `connection_limit − 1` *every* capped night), and what is deliberately left is retries by tiles already in flight, at most `connection_limit × (TILE_MAX_TRIES − 1)`.
That residue is **20 on every tile census**, grid or walk: `cli.py` forwards `--connection-limit` only on its `gsv` arm, so a Mapillary or Panoramax grid runs at the downloader's own default of 5, and each walk is clamped to that same 5 (`WALK_CONNECTION_LIMITS`; Mapillary's since #361, when it was 50 and the walk's residue 200).
**A provider's two channels flip together**: `_sweep_launch_plan`'s sibling arm is asked only of a resumable street channel, so flipping the grid alone would have the walk re-crawl the identical lattice against the same per-IP host every night the grid paused.
Panoramax was `False` for one release **because nothing forwarded a cap to it**, not because it could not stop — and its WALK had no `max_requests` parameter at all until #335, which is the shape to check before marking any channel resumable.
The launch floor and the pace a cap is sized against are **per provider, in one row each** (`_CRAWL_PRICING`) — sizing a tile census's cap from the radius sweep's constants under-prices it (1.6× at prod's configured rate, 6× with no `[providers.*]` block), and a cap under the floor skips the city rather than slowing it.

A COMPLETED crawl is promoted out of `checkpoints/` into `census_cache/<provider>/<city>_<bbox>`, and every later consumer of that (provider, city, bbox) observation reuses it for **0 requests** (#290) — the paired road walk, a second `--network-type`, KartaView's #258 walk.
**The cache keys on GEOMETRY and *records* who paid, never keys it** (a channel-keyed entry would reuse nothing, silently); the marker travels INSIDE the directory and the single rename is the commit, so no entry ever exists unstamped — which is what makes the lock-free tail prune safe.
An in-flight checkpoint is never a cache entry: completeness is the extra check, and promotion is refused for a degraded, interrupted or lagging store.
A hit is reconciled with the consumer's own checkpoint (`reconcile_cache_hit`): a newer checkpoint is resumed, an older one discarded, and **the crawl's own entry with failed work is handed back so the resume re-probes it** — a channel never inherits its own holes.
The lifecycle (loader, marker, reuse accounting, `crawl_store_for`) lives once in `checkpointing.py`; never copy it per provider — the first copies disagreed about what "the same crawl" meant.
`--refetch-census` opts out; **`--force` stays cache-transparent** (a walk whose tail died must re-finalize for 0, not re-pay the census); a backdated `--run-date` refuses an entry observed after it.
**A consumer's `run_date` and the marker's `completed_at` are both UTC calendar dates (`clock.snapshot_date_today()`, #347)** — the walk collector's default was the local `date.today()`, so west of UTC an evening walk was refused the entry and re-paid the census; never date a snapshot from a local clock, and `tests/test_clock.py` refuses one on the collection path.

**Provider access, per-IP limits and blocks → [`docs/provider-access.md`](docs/provider-access.md).**
This is what READ THIS FIRST points at; read it before changing any pacing, retry, concurrency, volume or host decision.

- **Mapillary `--limit` catch-ups resumed 2026-09-09**, after #292's eleven-night jitter window ran clean, and resume **staged**: that window's highest COMBINED night was 2,260 (its 1,736 is the grid column alone), so filling the budget at once is a volume step nothing has measured.
  **A catch-up draws from the same rolling-24h tile-CDN budget as the night** (`[hosts.mapillary_tiles]`, #385), so it defers rather than stacks.
  Size a step in **cities** — `--limit` is a city count, and per-city cost is median 9 / p90 81 / max 870 over runs actually collected, a distribution biased LOW because the budget gate skips the expensive cities — and quote the **per-IP figure**: 1,500 per rolling 24 h through the host pool is what binds (#444's volume step 1), and 3,500 is only the two daily budgets' sum.
  Never-collected cities are the EXPENSIVE tail (728.6 km² mean grid vs 131.6), not the cheap start.
  #241's rolling 2–3 day window is dead — **block 3 retired that and every other volume window (#286)** — so never quote its bands as live.
- **Mapillary tile pacing is jittered, never metronomic** (`jitter` in `[providers.mapillary*]`, `--mapillary-jitter`, #292): the third block (2026-08-28) at 1,938/day — after 3,190 and 3,292 ran clean on 08-23/24 — falsified rate AND daily volume as the trigger (#286), so request regularity was the axis under test. **The test passed** — eleven clean nights, 2026-08-30..09-09, against the six-active-night interval that preceded blocks 2 and 3 (n=2 at best — two of block 2's six nights fell inside block 1, #444; block 1 came from a burst) — so keep 40/min at CV 0.6 and do not tune the rate back up.
- **`jitter` is a coefficient of variation, not a ± range**: each gap is `mean × ((1 − jitter) + jitter × Exponential(1))`, so the mean rate (and every budget and timeout derived from it) is unchanged, the floor is `(1 − jitter) × mean`, and there is no ceiling — the ceiling is the artifact being removed, since Poisson arrivals sit at CV 1.0 and a hard-bounded wobble is invisible to a scorer reading gap statistics.
- The only supported catch-up path is `scheduler run-due --provider mapillary --limit N`, **never a detached script** — the bespoke one with none of the scheduler's guards got makelab2 banned by Mapillary and Overpass in one night.
- **Before ANY hand run or catch-up on prod, run the pre-run checklist in [`docs/operations.md`](docs/operations.md)** ("Before any hand run or catch-up"): since #304 each GSV process actually reaches its configured pace (48,000/min nightly, 24,000 at the CLI default), so one on the same GSV key as a collecting nightly lane, or one still running when the 02:00 timer fires, oversubscribes that project's 60,000/min quota, and only a start-time, per-host `run-due`/`assess-city` guard refuses it (#412; no lock by decision).
- Three third parties meter by **IP, not credential** — Mapillary's tile CDN, `overpass-api.de`, `api.kartaview.org` — so a per-process limiter cannot honour them alone; `host_lock.py` serializes them across processes.
- **An Overpass fetch rides out a refusal for the `[overpass]` retry window before it exits 76** (#357; 30/60/120/240 s waits, ~7.5 min, inside the 900 s deadline): widen HOW LONG, never WHAT is retried or by errno, and the 30 s floor between attempts is the usage policy's, enforced rather than defaulted.
  The window is **shortened per child to fit the timeout it will be SIGKILLed at** (`policy_for_child_timeout`), because the deadline clamp floors a late city at 300 s and a SIGKILL records no exit code for the breaker while still counting a failure — so any change to either number has to be made against the other.
- Exit-code families, **none of which records a scheduler failure** (`get_due_cities` filters on `consecutive_failures`, and nothing but a success resets it):

| Family | Codes | Meaning |
|---|---|---|
| Blocked | 75 / 76 / 81 / 84 | The third party refused this IP — trips the night-level breaker. **Only Overpass (76) is re-checked** (#341): one fail-CLOSED `/api/interpreter` query (`download_common.overpass_serving`: the tiniest query, sent as osmnx sends it, 200 + its random nonce echoed or it stays latched — never `/status`, which said serving twice on 2026-09-21 while the next real query was refused (#356); the 2026-08-14 ban presented as *connection refused*, so "unreachable" must never read as "clear") on a 45-min cooldown, at most 4 a night; the other hosts latch all night by design (`HOST_RECHECKS`). A walk whose GraphML is already frozen is never skipped *for Overpass's sake* (it never contacts it, and spends no re-check) — its census host still gates it |
| Busy | 79 / 80 / 82 / 85 | Another local process holds the host lock |
| Crawl incomplete | 83 | A checkpointed partial crawl — the budget or deadline ran out, not a host condition; amnestied beside the host conditions (#238), while a SIGKILL still counts one (kill-and-resume: five nights); no age discards a checkpoint, three no-progress pauses HOLD it (#508). Raised by the KartaView sweep (#239) and, since #318, by either tile census — **with no usable checkpoint the same stop is a plain `DownloadError`**, because "re-run to resume" with nothing to resume from is an instruction that loops forever |
| Throttled | 87 | Mapillary's tile CDN answered 429/503 until the crawl stopped (#444) — latches the host for the night like Blocked, but amnestied (checkpoint kept, no `consecutive_failure`) and **writes no `host_refusals` row and arms no cooldown**: a 429 is inconclusive, never a refusal |
| Endpoint moved | 89 / 90 | The route answered HTTP 404 everywhere it was asked (#452: KartaView's calibration ladder or a resume's first strikes, Panoramax's whole lattice per #407) — latches the host for the night like Blocked, amnestied like Throttled (no `consecutive_failure`, and a city due only on that host takes no cap slot), **writes no `host_refusals` row and arms no cooldown**; nothing holds the channels tomorrow, so the operator pauses them and re-probes from a laptop |
| Census not cached | 91 | A walk launched with `--require-cached-census` (the #496 pull-in) found no usable cached census and asked the provider NOTHING — no attempt, no `consecutive_failure`, the walk keeps its clock; the marker is a hint and only the child's loader knows |
| Argv rejected | 2 | Our own CLI refused the argv the scheduler built (#359) — argparse's number, inherited not allocated; a config/CLI contradiction, never the city's. Classified by the LAUNCHER so every child parser is covered; no `consecutive_failure`, the city stays due; alerts unconditionally, naming each rejection's city, argv, parser `error:` line and child log. Nothing else in `cli.py`/`collect.py` may exit 2 |

- A blocked, throttled, endpoint-moved, busy or argv-rejected night still publishes, alerts unconditionally, and exits nonzero — a refusal that recovered on re-check too, because it still cost launches.
- **A refused, throttled (#444), moved (#452) OR locally busy host, or an argv our own CLI rejected (#359), STRANDS a city** when its grid run succeeded and its walk did not (#341): not gsv-due for ~173 days, reachable only through the bounded opt-in reservation.
  The same night ends with an end-of-night pass that retries the stranded walks through the same breaker and deadline, with at most one wait for the breaker's next re-check, on tonight's `--run-date` (#380; a failure keeps its original entry, never re-derived) — except an argv-rejected walk, which is deterministic and never retried.
  The `Done:` line counts what is still stranded and the alert names them and prints the pasteable `run-due --provider <walks> --city <id> ...` (one per exact channel set, `--config` included, #362) that walks EXACTLY them — a bare `--limit N` walks the stalest-due queue instead (Austin's ~640k-request walk led it on 2026-09-22); started the same UTC day, the walks keep the grid runs' date; `scripts/prefreeze_street_networks.py` is the prevention.
- makelab1 is **not** an escape hatch: Project Sidewalk serves Mapillary data off it, and that trade is never the right one.
- **Standing host holds (#444)**: `[hosts.<token>].rest_weekdays` (prod: tile CDN on Sun, UTC snapshot date; Wed too before #444's step 3) and `refusal_cooldown_h` (prod: 36 h after the newest `host_refusals` refusal) hold a host's channels on every SCHEDULER path, `--limit` catch-ups included (a direct `streetscape_tracker.py`/`collect --provider mapillary` ignores them: check `scheduler status` first); a hold is **not** a refusal (no alert, breaker trip or failure, cities stay due), and a bad key fails CLOSED. Detail in `docs/scheduler.md`.
  `[hosts.kartaview].max_night_minutes` (#464, unset on prod) holds only FRESH KartaView crawls once spent, resumes counted toward it (#477, no reserve); never a live checkpoint or cached census, and never in the HELD clause.
- **The late pool pass (#497, `[hosts.mapillary_tiles].late_pass_max_wait_minutes`, unset on prod)** offers the night's pool-deferred launches once more after the #380 retry, with at most ONE wait; its end reason goes in the `Done:` clause and never in `stop_reason`, which would switch the fill off.
  Enabling it adds Mapillary presence, so it is its own staged step under #444.

**Scheduler → [`docs/scheduler.md`](docs/scheduler.md).**
`run-due` collects the stalest-due cities per enabled channel under per-channel daily budgets, then runs a tail — aggregate, streetwalk manifest, driving-plan summary, catalog backup, publish.
**`get_due_cities`' `NULLS FIRST` put every never-collected city ahead of every refresh, so `[schedule].refresh_slots` reserves a share of the night's cap for cities that gain a SECOND dated interval (#308)** — unset it derives `max_cities_per_day // 4`, `0` is the identity permutation, and it can never refresh early because everything it promotes already cleared the `cycle_days - grace_days` (prod 173 day) wall.
The BOUNDED hoist (#248, #282) is applied first and the reserve second, into what the hoist did not take: reserve-first put its promotions at the end of the window and the hoist displaced the window's last cities, so the two reservations cancelled rather than composed.
The reserve now **leads** the slate after the hoist rather than ending the window, because the end of the window is where a deadline-stopped night cuts.
The hoist's reservation round-robins across strandedness kinds AND, inside the opt-in-only kind, across opt-in channels keyed by each city's leading due channel, starting at the run date's ordinal (#348) — union order alone hands every slot to KartaView — so, while the stranded channel set is unchanged and that kind gets at least 1 slot a night beyond its live-checkpoint resumers (#393 bounds them per channel sub-queue to keep it), every stranded channel is reached within (number of channels) nights, and no sooner is promised.
**The hoist's key is "STRANDED", meaning not due on the union's rank-0 channel (`providers[0]`, normally gsv) — the mechanism, never the cause (#301).**
The union is ordered by FIRST APPEARANCE, so a city's position is set by the earliest channel it is due on and anything not due on rank 0 is appended behind the whole gsv block and truncated by the cap.
Keyed on `all(p in opt_in ...)` instead, a city EXCLUDED from gsv was never rescued — `mapillary` is a default-membership channel — and `refresh_slots` cannot reach it either, since that needs a non-NULL `last_success_at`: measured, ten such cities behind 45 gsv-due ones collected **0 of 10 at prod's 40-city cap, permanently**, with `consecutive_failures` at 0 and no alert.
The key is the UNION of "not due on rank 0" **or** "due only on opt-in channels", because a filtered widening (`run-due --provider kartaview`) makes rank 0 the opt-in channel itself and strands nobody, while its live-checkpoint preference still has to hold.
A night's cap is therefore split three ways — `opt_in_cities_per_day`, then `refresh_slots` of the remainder, then stalest-first — and it is the SUM of the two that bounds how much of a night the plain queue still governs (30 reserved slots lead a prod night, 20 hoisted + 10 refreshes; the deadline ends it).
**The FILL (#404, `[schedule].fill_min_days`, set on prod, unset = off) is a fourth tier BEHIND all three, never a reservation**: only after a due loop that ended on its own, it refreshes not-yet-due cities early, stalest-first and misaligned-first, on **every channel each is a member of, opt-in enrolments included**, on one UTC date (Jon: the same cities across all providers), a city the due phase partly ran first; a late opt-in enrolment is caught up by the due phase and finished by the fill.
It admits a city **whole or not at all** (one exception: a KartaView channel whose fresh crawl is over one launch's ceiling cap, or that a due backlog or its own host holds, is left to its due schedule and the rest of the city still fills, #456 review) — each channel within its daily budget and launch plan, each host's SUMMED price within `[hosts.*]`, the fixed `fill_host_ceilings` (prod 600 since #444 stage 1, 750 since its volume step 1) AND that cap less tomorrow's projected due demand (it never borrows tomorrow's rolling room; its launch caps are sized to that room too), the summed time need within the deadline.
A due channel left unattempted holds that channel; it never runs a `--provider`/`--city`/`--limit` run or a walk whose network is not frozen (no Overpass traffic); `cycle_days` stays the guarantee, early runs land in `early_refreshes` (v18, keyed by CHANNEL; only GRID runs marked in the aggregate), and a paused fill crawl is resumed first by the next fill.
**A tile CDN that is latched, held (rest night, cooldown) or out of fill room ends the fill for every Mapillary-member city — alignment over clock (#443), and the due phase is deliberately NOT symmetric (it runs the city's other channels un-paired)**; the `Done:` fill clause names the host and the window hours and city slots it left, and a GSV-only fill is a recorded decision in `docs/scheduler.md`, not a mechanism.
`max_cities_per_day` is 80 (2026-09-25, the first step of a STAGED raise from #304's 40 — Mapillary per-IP volume must step up in stages) with both reservations SET (`opt_in_cities_per_day` 20 by #455 (10-28), so the Mapillary-only-due backlog #444's rest nights and pool deferrals strand drains inside the pool; `refresh_slots` 10), and `max_batch_hours` 12: the deadline is the governor; its bracket is pinned in `tests/test_night_window.py`, and a nightly its installed unit cannot hold is shortened and alerts (#389).
**A non-resumable channel (`gsv`, `gsv_streets`) whose derived need (`city_timeout_estimate_seconds` — the estimate, never the 180-min floor) exceeds the night's remainder is never launched (#373)**: nothing is recorded; a deferred first channel defers its whole city (pairing), and a walk deferred after its grid landed is STRANDED, its recovery command logged (it does not alert alone).
**The walk pull-in (#496)**: when a census grid channel succeeds in the due phase, its not-due walk (a member, not run today, not failing or held, frozen network) is launched right after it in required-cache mode for 0 requests, if the census BEGAN after the walk last succeeded — never stranded, no city slot, `early_refreshes` with `floor_days` 1; `assess-city`, the stranded retry and the fill never pull (`docs/scheduler.md`).
Channels run back-to-back, or concurrently in host-disjoint lanes when `[schedule].max_concurrent_channels` > 1 (code default 1, **prod 2 since 2026-09-21**; channels sharing a per-IP host never overlap, so the effective ceiling is 5 of 8 — but 3 is the most a city due on only the four default channels can use, and `[download].connection_limit` is DIVIDED across lanes, so it moves with the knob or GSV gets slower).
**A pair at `max_consecutive_failures` is never attempted again, so it can never alert again (#421)**: each failure streak's quarantine alerts once (`N QUARANTINED`), the `Done:` line counts the standing set while it is nonempty, and `reset-failures` clears one; the amnestied exit families must never be able to trip it.
The alert is claimed from the persisted `schedule_state.quarantine_alerted_at` (#424) — every quarantined pair with a NULL stamp is emailed once and stamped in the same UPDATE, so a pair that crossed the cap BETWEEN nights (a lowered cap, a re-enabled city, an enrolment) is emailed the next night and two overlapping `run-due`s cannot both email it; a success or `reset-failures` clears the stamp, a failure or a membership change never does.
**The tail is what makes a night visible, and it only runs if the city loop returns** — every way of ending the loop (deadline, SIGTERM wind-down, unexpected exception) returns counters instead of propagating, and each tail artifact reports a crash rather than raising.
**Publishing happens only at the end**, so a stale public site usually means the batch died or overran, not that the publisher broke.
Drive manual batches into a file (`>> logs/x.log 2>&1`), never a pipe.
`systemctl stop` is a real wind-down, not a kill (and a bare `systemctl kill` is ignored in the nightly's tail, #389, so the emergency stop is `kill -s SIGKILL`); the unit's `TimeoutStopSec` must stay above the tail's measured components and below `max_batch_hours`.
**The weekly growth screen (`screen-provider`, #316) is scheduled but is NOT part of a night** — its own weekly timer (Mon 23:00 Pacific), pinned after the night's latest end and ≥ 1 h clear of the next 02:00 because both take the same Panoramax host lock, and it publishes its own artifact (the nightly tail does not rebuild it, since nothing else changes its inputs).
Deployment lives in `deploy/` (8 systemd units + its README); the #442 crawler's deployment — a system unit, its queue runner and a README — is `deploy/crawler/`, and **names no host** (`tests/test_deploy_crawler.py` refuses a provider, region, instance type or id, or address there and in the harvester's docs).
The Mapillary discovery scan (#383) is scheduled from a Windows DESKTOP (`deploy/windows/`, every 28 days per frame), **never from a collection host**: it registers nothing, and after a tile refusal its `STOPPED` file is removed only by a person.
**A makelab2 reboot brought every user timer back enabled but INACTIVE (#369)** — most likely the user manager scanned `~/.config/systemd/user/` before the NFS home was mounted — so the re-arm lives in a user crontab on local disk (`deploy/cron/`, `timer-status --rearm --alert`), `backup-status` gates on its heartbeat, and a timer is paused with `disable --now`, never `stop`, or the watchdog re-arms it within a day.

**Operator commands and publishing → [`docs/operations.md`](docs/operations.md).**
`assess-city` answers a partner inquiry about an untracked city the same day (register **disabled** + both road walks + the cheap Mapillary grid run + publish).
**Answer from street coverage, never grid coverage** — grid points land on water, rail, parkland and rooftops, badly understating a deployment (Highland Heights: 55.6% of grid points vs 92.8% of street-km); a rectangle is not a city, and the pre-flight says so before anything is spent.
Publishing is declared in config (`[publish].local`), never inherited from the environment, so a hand-run publish and the nightly one take the identical path.
`import-bundle` lands a laptop investigation here instead of re-collecting it (#330), and three things about it are load-bearing: **it is the only place a filename's geometry is checked against the frozen `cities` row** (every `same_grid_geometry` call compares filename to filename), it copies **only files a catalog row names** — a bundle's `data/` holds one-city aggregates that a directory sync would publish over the real index — and it writes `record_attempt` per imported channel, which is what stops the next night re-paying for the crawl.
Grid stats are RECOMPUTED from the CSV and walk stats are CARRIED and cross-checked, deliberately; spend reaches `api_usage` only for credentials this host shares (`gsv*`, `kartaview*`), never the per-IP ones.
A series is **append-only** (a run or walk at or before this host's newest is refused) and an import that extends one is **diffed here** — the bundle's catalog knew only the laptop's runs; a frozen network this host already holds is **kept**, byte-compared, never replaced.

**Catalog backups → [`docs/catalog-backups.md`](docs/catalog-backups.md).**
The catalog lives in exactly one place, and lab storage being backed up is something to **verify, not assume**.
Dated copies go through SQLite's online backup API to a per-writer staging file, are verified with `PRAGMA integrity_check`, and only then `os.replace`d — a snapshot cannot catch a half-written file, and a bad copy cannot overwrite a good one.
`-wal`/`-shm` sidecars must never outlive their database file.
`scheduler backup-status` needs a caller other than the scheduler itself — that is the separate daily timer.

**Street coverage and road walks → [`docs/street-coverage.md`](docs/street-coverage.md).**
The second active collection modality beside the grid: walk each frozen OSM edge, sample every `--spacing` m, query the provider per sample — association by construction, coverage fractional per edge.
**A sample counts as covered when its status is PRESENT — `OK` *or* `NO_DATE`, never `OK` alone** (`analysis.PRESENT_STATUSES`, the grid's vocabulary): an undated pano still covers, it just ages nothing — and undated imagery arrives in batches, so the per-run MAX is the number that matters, not the pooled share (#251, #257).
**Grid coverage and street coverage are different denominators and never substitute for each other** (Seattle: 54.3% grid vs 98.4% street), and each `--network-type` is its own series with its own denominator, never a replacement for another.
**Every census provider — Mapillary, KartaView, Panoramax — walks the same deterministic sample points via ONE census joined locally**, so its cost tracks bbox **area**, not sample count or spacing, and is 0 on a paired night (#290).
That join lives once in `streetscape_street_analyzer/census_walk.py`, parameterized by a `CensusWalkSpec` of exactly three bindings (the date rule and the two row-schema builders); a fourth binding would be a claim that the JOIN differs between providers, which is what the module exists to deny.
Reuse the provider's grid-run date function rather than rewriting it, or one city's grid and street artifacts disagree about the same picture.
`panoramax` is the third caller (#331), and `panoramax_streets` is a scheduler channel since #335 — **opt-in and enrolled separately from `panoramax`**, so enrolling only the walk pays a full census where enrolling both makes the walk free.
**A scheduled walk is handed `min(the scheduler's lane share, the provider's own socket ceiling)`** (`download_common.WALK_CONNECTION_LIMITS`; kartaview has none, its sweep being serial): a flag the scheduler passes UNCONDITIONALLY makes the child's own default dead code, which is how `panoramax_streets` held 50 sockets — ten times its number — against a volunteer-run host for its whole first release.
**The best-area figure (#493) has one seam, `streetscape_street_analyzer/best_area.py`**: `best_area_status` NULL means not computed, never "no urban area" (a status of its own), and its frame check is never loosened to make a walk pass.
Artifact names carry the provider token, and per-network ones the network token — generators in `naming.py` only.

**Google's driving plan → [`docs/driving-plan.md`](docs/driving-plan.md).**
Google overwrites its published plan at a single mutable URL, so every revision is permanently unobservable without our own dated archive — which is why a failed nightly fetch is reported, never silent.
The plan is **advisory, never a contract** in both directions: a closed or absent row is never evidence a city was not driven (Israel's rows say `publish=No` with 2018–19 windows; our runs record 2023 captures).
The raw feed archive lives outside `data/` (mirroring a vendor's file is not ours to republish); the derived join (`driving_plan.json.gz`) is published deliberately.

**Web frontend → [`docs/frontend.md`](docs/frontend.md).**
Static vanilla JS + Leaflet + Chart.js 4 in `www/`, no build step, fetching the published `data/`.
**Raise the one `?v=` number in every page and script when a deploy changes `www/` files that depend on each other**: the server sends no cache lifetime, so a returning browser mixes old files with new, and that number is what `refresh-page.js` notices it by.
**Before any visual change read [`docs/design-guide.md`](docs/design-guide.md) (#526)**: colours, sizes and breakpoints are tokens in `streetscape-shared.css`, and the map pages' controls live in ONE panel that is a bottom sheet on a phone.
`city.html` has ONE panel, the landing page's (`map-panel.js`, #535), holding its one legend and one layer control; street coverage renders into it and the charts, never into a second control cluster (#104).
It opens on the streets with Panoramas OFF; a year, a date or the imagery switch turns the dots on.
Over `RENDER_CAP` the pano dots are view-dependent (#77): a view whose PADDED drawn area (the map plus `DRAWN_AREA_PAD`, with hysteresis) holds at most the cap draws every pano in it, a wider one 2 px squares coloured by median capture year (every dated pano counted, no dots, no popups), so no threshold on the visible count is ever promised, and a year filter never decides which; the planner and the slippy-map-aligned index are `www/js/pano-overview.js`, and the diff overlay still stride-samples at every zoom.
**On the overview map a big enough city is drawn as the shape of its latest run's coverage (#139)**, from the optional `silhouette` block of its per-run JSON: a lit pixel says WHERE, never how much (one covered point lights it), a failed request is hatched rather than read as absence, and every restyle of a city rectangle goes through `styleCityRectangle` in `index.js`, or a hover paints the flat fill back over the shape.
`www/js/streetscape-utils.js` holds the provider registry and `adaptCityRecord`, which flattens v1/v2/v3 aggregate records into one normalized shape.
It also holds `addBasemapLayer` and the CARTO key, which is **the one place the key is spelled and the browser's one tile-URL builder** (generated Python maps build theirs through `streetscape_metadata_tracker/basemap.py`, which reads it) — because CARTO enforces its key by watermarking the tile rather than by refusing the request: a keyless request, a wrong key and the right key under the wrong parameter name all return HTTP 200 and a byte-identical PNG stamped "API KEY REQUIRED", so no error handling anywhere can see it and a duplicated call site renders perfectly, watermarked.
The key is bearer-style (the issuing domain is measurably not enforced), so exposure is unavoidable but abuse is not; the detection path is `tests/e2e/test_basemap_key.py`, which compares a keyed tile against a keyless one by bytes.
`grid.html`/`streets.html`/`driving.html` are configuration over one shared table chassis with **no pagination or virtualization** (a new page's row count is a design constraint), and `createTableControls` (`www/js/table-controls.js`) **owns the whole query string** — two instances on one page fight over it, which is why `driving.html` renders unmatched plan areas as a summary rather than a second filtered table.
All three share **one layout** — a docked, collapsible filter sidebar (#438), a one-sentence lead with the rest in a closed disclosure, and per-filter histogram-sliders — and the alternatives are **deleted, not switched off**: no `layout` option, no sorted-column distribution strip, and `histogramBuckets` takes a required domain, since a self-scaling axis is right for a strip and wrong for a slider.
But only `grid.html` and `streets.html` are pivoted to **one row per city**, providers as sub-columns (#250), so "Collected by" is a **scope, not just a row filter** — it redirects what the numeric filters read, or "coverage over 80%" silently means "some provider's".
A `driving.html` row is a **place**, so it keeps a flat single-row header — the only page that renders that `theadHtml` branch **by default**, never its only caller (grid/streets reach it whenever every grouped column is unchecked, so deleting it breaks them).
Anything fanning out over the provider registry must gate on presence in the payload — a registered provider is not a collected one.
**`grid.html` reads `provider_screen.json.gz` (#349) as UPPER BOUNDS, never coverage** — no imagery at all renders as a conclusive "0 · none", a zero 360° bound over flat imagery as "0 · flat only" (never "none"), a positive 360° bound as "≤ N" titled with the artifact's own `caveat` verbatim, out of the default preset, and an absent file renders the page as before.
**The inverse is silent, so the JS `PROVIDERS` registry is pinned to `naming.KNOWN_PROVIDERS` (#334)**: Panoramax was collectable for three PRs while unregistered, and nothing failed — the fan-outs skipped it and `getProviderFromFilename` resolved its token to gsv, so its run rendered under Google's attribution, ramp and copyright toggle.
**An UNRECOGNISED provider token now resolves to `null`, and `isValidRunFilename` is DEFINED as that lookup succeeding (#338)** — two regexes that had to agree is how they came to disagree.
"No token means gsv" is the legacy-URL contract and is untouched; "a token this build has never heard of means gsv" was the silence, and `city.js` now refuses such a run **by name, and refuses it even when `?city=` could resolve something else** — falling back renders another provider's imagery under the URL that named this one, which is the same substitution in a different costume.
`RUN_FILENAME_RE` is a deliberately STRICTER subset of `naming.FILENAME_RE`, not a mirror: it validates a URL a stranger handed the browser, so it takes `.csv.gz` only, no path component, no `#`, and integer dimensions — a name Python parses that it rejects is not a bug.
What must hold is the OVERLAP, and it is pinned across the language boundary by `test_the_js_run_filename_regex_agrees_with_python`, which reads the regex out of the JS source: **any name JS resolves to a provider, `parse_filename` resolves to the SAME provider.**
**A pivoted default preset carries EVERY metric group and the table scrolls sideways when that overflows (#350)** — #334's leaf budget is retired, because the group it dropped from the end was always a DATE (`grid.html` "Last collected" from three providers, `streets.html` "Walked" at four) and a collection date is not optional.
**There is no width to find**: a leaf is as wide as the PROVIDER NAME in its header, never as its values (GSV 95px → Panoramax 113px measured live at four), so compacting cells buys nothing and the "Walked" group alone costs 375px against a container the two other groups already fill exactly.
**The DOCUMENT must still never scroll sideways** — the width stays inside `.streets-table-wrap`, which needs its `position: relative` or the header's absolutely-positioned `.visually-hidden` span escapes and drags the page along; `driving.html` keeps the strict fits-its-container gate, having no provider fan-out to grow.
**The city column is pinned** (`position: sticky; left: 0`), or a scrolled row has no name — and it needs an opaque background, the row hover repainted on it, and `box-shadow` rather than `border-right`, since `border-collapse: collapse` paints a sticky cell's borders in the grid it left behind.
**The best area (#493) renders only where a walk's `best_area` block is published**, in words and never as 0, and its five filters are JOINT: under "Any provider" ONE provider's square must meet all of them; a filter withdrawn with its columns is CLEARED, never left narrowing rows unseen (`docs/frontend.md`).
**Neither default names a Δ leaf**, on the `isGroupDelta` flag rather than the "Δ" glyph — not for width, but because a Δ compares two named providers while a group carries every one of them; `grid.html` has to say so explicitly, or retiring the trim silently hands back three columns it has not shown since #334.
**A default preset's title is assembled from `titleParts` rather than spelled** (`withPresetTitle`), or it promises a column that is not there — the same way #295's group titles enumerated providers and went stale; clause order matches the order the HEADER renders (the column registry's), not the preset's.
Two #334 lessons outlive its rule, both about tests: a layout gate is only as wide as its fixture — prod ran a provider ahead of it twice, so `tests/test_e2e_fixture.py` now fails in the FAST suite unless the committed fixture carries a run and a walk for every `KNOWN_PROVIDERS` entry on one city, omissions named with a reason in `build_fixture.FIXTURE_OMITTED_PROVIDERS` (#354) — and **"fits" is not "says anything"** — that gate stayed green the whole time a date group was missing, because a trimmed table fits by construction.
**The KartaView pano link opens an error page and the URL is still correct** (#312): `details/{sequence_id}/{sequence_index}` is the form KartaView's own SPA writes, and their `POST /details` backend answers `osv: null` for every sequence probed **including their own documented example** — so the popup offers the map-view fallback FIRST and nobody should "fix" `viewerUrl`.
**Panoramax's link is the federation viewer** (`api.panoramax.xyz/?focus=pic&pic={id}`) with NO fallback, browser-verified before shipping — the earlier "the meta-catalog hosts no viewer, so link the JPEG" rationale was reasoned rather than probed, and wrong.
Mapillary attribution is required by their ToS.

**Tests → [`docs/testing.md`](docs/testing.md).**
`pytest`, fast, no real network: downloader tests substitute an in-memory fetch primitive rather than mocking HTTP, and autouse fixtures neutralize pacing, the host lock, the Overpass probe and the backup directory suite-wide, so the suite can run during a live nightly batch.
That doc records **what each test pins and why**; when you add a test, add to the section it belongs to, so two PRs adding tests to different subsystems do not collide.
**A change to any writer the e2e builder calls regenerates `tests/e2e/fixture/` in the same PR** (`python tests/e2e/build_fixture.py`, on vanilla zlib, never zlib-ng): the fast suite rebuilds it and fails on any file that differs (#474).

**Markdown conventions.**
Write every markdown file with **semantic line breaks** — one sentence, or one independent clause, per line — because git merges line by line, and a paragraph written as one long line conflicts every time two branches touch it (#254; `test_no_prose_line_is_long_enough_to_be_unmergeable` refuses prose lines over 700 chars).
Markdown joins consecutive lines back into one paragraph, so this changes nothing that renders.
Keep any list a doc enumerates **alphabetical**, so two branches adding an entry usually insert at different offsets and merge rather than collide.

## Notes

- **Every measured question gets a writeup in `docs/experiments/`, however small** — including negative, inconclusive and abandoned ones; "too small to write up" is not a category.
  **One standing exemption**: the per-IP block and pacing series lives in [`docs/provider-access.md`](docs/provider-access.md), #292's pre-registered jitter test included, because a block is only legible beside the ones before it and the budgets it moved.
  The derived numbers (`{topic}_metrics.json`, summary CSVs, figures) are **committed** beside the writeup; only bulk raw collection data is gitignored, in `/experiments/{topic}/` and **never** under `data/`, which is rsynced to a public web server.
  A writeup quotes the **distribution** it summarizes (percentiles and n — the shape is usually the finding), every number traces to committed JSON produced by committed code named in its `generated_by`, and a number contradicting vendor documentation gets flagged, not quietly normalized.
  Rules, rationale and failure modes: [`docs/experiments/README.md`](docs/experiments/README.md).
  Existing writeups — keep this list alphabetical, and answer "should we sample finer or differently?" from them before re-running anything:

  - `belgium-screen.md`
  - `capped-grid-centers.md`
  - `capture-date-precision.md`
  - `carto-basemap-key.md`
  - `city-map-viewport-dots.md`
  - `city-map-wide-view.md`
  - `city-map-world-copy-jump.md`
  - `csv-float-parse.md`
  - `e2e-fixture-determinism.md`
  - `grid-density.md`
  - `gsv-history-pilot.md`
  - `gsv-history-sizing.md`
  - `gsv-query-radius.md`
  - `gsv-throughput.md`
  - `kartaview-endpoint-move.md`
  - `kartaview-feasibility.md`
  - `kartaview-sweep-cost.md`
  - `kartaview-viewer-deeplink.md`
  - `korea-naver-kakao.md`
  - `landing-plot-pairs.md`
  - `mapillary-discovery-round3.md`
  - `mapillary-discovery-screen.md`
  - `mapillary-europe-screen.md`
  - `mapillary-image-quality.md`
  - `mapillary-user-activity.md`
  - `night-length.md`
  - `overview-silhouette-artifact.md`
  - `pano-spacing-cities.md`
  - `pano-spacing.md`
  - `panoramax-feasibility.md`
  - `panoramax-world-screen.md`
  - `pool-carryover.md`
  - `publish-duration.md`
  - `refresh-cycle-180.md`
  - `street-best-area.md`
  - `undated-imagery-share.md`
  - `walk-grid-unpairing.md`
  - `www-responsive-layout.md`

- Architecture decisions are recorded in `docs/adr/` — notably **ADR 0001: stay fully static, no backend**; large/dense-city rendering (#77, #58) is fixed in the page (squares in the wide view, a pano's marker only while its dot is drawn), never with a server.
- Published JSON artifacts and their schema versions are inventoried in [`docs/architecture.md`](docs/architecture.md): per-run summary v2, aggregate `cities.json.gz` v4 (v4 adds `excluded_channels`, absent when empty, so a record is byte-identical to its v3 form for an unexcluded catalog), streetwalk manifest v1, driving-plan summary v1, provider screen v1, capture-history summary v1 (#109, the sibling of each `_gsv_history_` CSV; the aggregate stays v4 and gains `providers.<p>.capture_history`, absent unless harvested and summarized).
- `data/` contains thousands of files — avoid globbing or listing it wholesale.
- Legacy pre-2026 data files are undated; they are registered as `is_baseline=1` runs by the migration script and never renamed (published URLs stay stable).
- Runtime state that must never reach the public web server lives in gitignored siblings of `data/` — `archive/` (#176), `backups/` (#145), `census_cache/` (#290), `checkpoints/` (#239, #256), `locks/` (#208), `logs/` — and the publish rsync only walks `data/`, so anything there is structurally unpublishable.
- Logs go to `logs/`, never `data/`, in three tiers: the scheduler's own rotating `streetscape_scheduler.log`; a per-attempt `collect_{city_id}_{channel}_{date}.log` holding one collection subprocess's full output (a failed child's last 25 lines are also copied into the scheduler log, whose tail is what the `[alerts]` email sends); and `streetscape_service_console.log`, the unit's `StandardOutput=append:` safety net for anything else.
- The **worldwide frame** ([`docs/worldwide_sampling.md`](docs/worldwide_sampling.md)) is a stratified curated set (~56 cities: continent × size-band × GSV-coverage-regime) built deterministically from vendored GeoNames data (CC BY 4.0) in `data_sources/` (not rsynced, not git-ignored, unlike `data/`); GeoNames population is used only for binning, never as a reported variable.
  Cities added for a specific reason (`mapillary_360_cities.csv`) get their OWN manifest in the same format, registered by the same script — never appended to `worldwide_frame.csv`, which must keep tracing to its generator, and never counted as frame cities.
  Such a batch needs `--notes-label` (or every city claims to be a frame city in `cities.notes`) and `--overlap-km 5`, because the default 25 km reuse radius silently ALIASES a genuine neighbour away instead of registering it.
  **Compute each grid BEFORE registering and read the offset from the GeoNames point** — geometry is frozen, and the default 50 km center guard caught none of the four bad matches in that batch (a wrong county 36 km away, and three administrative regions whose bbox midpoint sits 20–35 km off downtown).
- The sync-vs-async duplicate download path was removed in v2; the v1.0.0 tag preserves the old architecture.
