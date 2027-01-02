"""
SQLite catalog for Streetscape Tracker temporal data.

The database (default: data/streetscape_tracker.db) is the operational source of
truth for city identity, frozen grid geometry, collection runs, run-to-run
diffs, the daily API-request budget ledger, and scheduler state. It is a
local catalog only — published artifacts (csv.gz / json.gz) are generated
from it and the raw files; the DB itself is never synced to the web server.

Key design point: grid geometry (center, dims, step) is FROZEN in the
cities table at registration. Future runs read geometry from the DB and
never re-geocode, so grids align exactly across quarters and diffs are
meaningful.

Uses stdlib sqlite3 with WAL mode; no ORM. All timestamps are UTC ISO 8601
strings; all dates are 'YYYY-MM-DD' strings.
"""

import hashlib
import logging
import math
import os
import sqlite3
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from . import clock
from .naming import STREETWALK_NETWORK_TOKENS, network_cache_path, sanitize_city_query_str

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 24

# The v16 per-host ledger (issue #385). One constant, spliced into _SCHEMA
# below AND executed by _migrate_v15_to_v16, which runs before _SCHEMA and needs
# the table to backfill into -- so the two can never drift apart.
_HOST_USAGE_DDL = """
CREATE TABLE IF NOT EXISTS host_usage (
    recorded_at TEXT NOT NULL,
    host        TEXT NOT NULL,
    provider    TEXT NOT NULL,
    requests    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS host_usage_host_time ON host_usage(host, recorded_at);
"""

_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS cities (
    city_id        TEXT PRIMARY KEY,
    display_name   TEXT NOT NULL,
    city_name      TEXT NOT NULL,
    state_name     TEXT,
    state_code     TEXT,
    country_name   TEXT,
    country_code   TEXT,
    center_lat     REAL NOT NULL,
    center_lon     REAL NOT NULL,
    grid_width_m   INTEGER NOT NULL,
    grid_height_m  INTEGER NOT NULL,
    step_m         INTEGER NOT NULL,
    created_at     TEXT NOT NULL,
    enabled        INTEGER NOT NULL DEFAULT 1,
    notes          TEXT
);

CREATE TABLE IF NOT EXISTS city_aliases (
    alias_slug     TEXT PRIMARY KEY,
    city_id        TEXT NOT NULL REFERENCES cities(city_id)
);

CREATE TABLE IF NOT EXISTS runs (
    run_id              INTEGER PRIMARY KEY,
    city_id             TEXT NOT NULL REFERENCES cities(city_id),
    provider            TEXT NOT NULL DEFAULT 'gsv',
    run_date            TEXT NOT NULL,
    csv_filename        TEXT NOT NULL UNIQUE,
    json_filename       TEXT,
    is_baseline         INTEGER NOT NULL DEFAULT 0,
    started_at          TEXT,
    finished_at         TEXT,
    duration_seconds    REAL,
    -- total_points and every status_* column are ROW counts (issue #289): they
    -- partition the run CSV's rows exactly. For an ordinary gsv run a row is a
    -- grid point (a resumed legacy baseline run can repeat one); for
    -- a census provider (mapillary, kartaview, panoramax) a row is an IMAGE,
    -- plus one row per empty point, so these count images and total_points is
    -- not the grid size. The grid size is total_grid_points below.
    total_points        INTEGER,
    status_ok           INTEGER,
    status_no_date      INTEGER,
    status_zero_results INTEGER,
    status_flat_only    INTEGER,
    status_other        INTEGER,
    unique_panos        INTEGER,
    unique_google_panos INTEGER,
    coverage_rate_pct   REAL,
    any_imagery_coverage_rate_pct REAL,
    num_flat_images     INTEGER,
    -- The three capture-date columns describe official '© Google' imagery for
    -- gsv and every pano for other providers, and exclude dates outside
    -- [provider launch, run_date] (issue #213 — third-party photospheres reach
    -- us with EXIF dated 2611 or 1970, and a min/max cannot survive one).
    -- Unlike unique_panos/unique_google_panos there is only one such column
    -- per statistic, so it carries the population the site displays; a gsv run
    -- that recorded no copyright at all (archival imports, issue #93) falls
    -- back to every pano. See analysis.calculate_run_stats.
    oldest_capture_date TEXT,
    newest_capture_date TEXT,
    median_pano_age_years REAL,
    api_requests        INTEGER,
    -- Census provenance (v14, issue #290). A Mapillary or KartaView census is
    -- fetched once per (provider, city, frozen bbox) and REUSED by every other
    -- consumer of that observation -- the paired road walk, a second
    -- --network-type, the other channel of the pair -- so a fully collected
    -- city can legitimately show api_requests = 0. These two are what make that
    -- zero explicable rather than alarming: which channel's credential and
    -- ledger actually paid, and when the provider was observed (the crawl's
    -- first commit, which on a resumed crawl is an earlier night than
    -- run_date). NULL is the honest "not measured": every gsv run, every
    -- legacy/archival row, and every run salvaged by _reconcile_orphaned_run,
    -- which reads a CSV off disk and cannot know.
    census_fetched_by   TEXT,
    census_fetched_at   TEXT,
    -- GSV query radius (v17, issue #367). status_out_of_radius counts rows
    -- whose pano lay beyond query_radius_m of its query point and so were read
    -- as uncovered (analysis.OUT_OF_RADIUS; split out of status_other like
    -- status_flat_only). query_radius_m is the tolerance the row's stats were
    -- computed under -- 50.0 for gsv, NULL for census providers the rule does
    -- not apply to, and NULL for every row not yet recomputed since v17, which
    -- is the honest "computed before the rule existed".
    status_out_of_radius INTEGER,
    query_radius_m      REAL,
    -- Distinct (query_lat, query_lon) grid points in the run (v20, issue #289):
    -- the coverage_rate_pct denominator. Never larger than total_points: equal
    -- for an ordinary gsv run, smaller for a census, and smaller for a resumed
    -- legacy baseline gsv run that repeats rows. NULL is "not measured" -- a
    -- row cataloged before v20 and not yet re-derived by
    -- scripts/recompute_run_stats.py -- never a copy of total_points.
    total_grid_points   INTEGER,
    UNIQUE (city_id, provider, run_date)
);
CREATE INDEX IF NOT EXISTS idx_runs_city_date
    ON runs(city_id, provider, run_date DESC);

CREATE TABLE IF NOT EXISTS run_diffs (
    diff_id                INTEGER PRIMARY KEY,
    city_id                TEXT NOT NULL REFERENCES cities(city_id),
    from_run_id            INTEGER NOT NULL REFERENCES runs(run_id),
    to_run_id              INTEGER NOT NULL REFERENCES runs(run_id),
    grid_aligned           INTEGER NOT NULL,
    panos_added            INTEGER,
    panos_removed          INTEGER,
    panos_persisted        INTEGER,
    capture_date_changed   INTEGER,
    points_gained_coverage INTEGER,
    points_lost_coverage   INTEGER,
    coverage_delta_pct     REAL,
    detail_filename        TEXT,
    computed_at            TEXT NOT NULL,
    UNIQUE (from_run_id, to_run_id)
);

-- Daily request-budget ledger. Besides the collection providers ('gsv',
-- 'mapillary'), the strings 'gsv_streets' / 'mapillary_streets' are reserved
-- as isolated budget channels for street-coverage collection (issue #99):
-- separate API keys so street experiments can't exhaust the production grid
-- collector's quota. Reservation is by convention — no CHECK constraint.
CREATE TABLE IF NOT EXISTS api_usage (
    usage_date  TEXT NOT NULL,
    provider    TEXT NOT NULL DEFAULT 'gsv',
    requests    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (usage_date, provider)
);

-- `member` (v13, issue #248) is per-(city, channel) membership: whether this
-- city is in this channel's nightly queue at all. NULL is the normal state and
-- means "fall back to this channel's default membership" — the table of
-- defaults is scheduler.CHANNEL_DEFAULT_MEMBERSHIP, deliberately code-side, so
-- adding a provider token cannot silently enrol 1,144 cities. Unlike every
-- other nullable column in this schema, NULL here is NOT "not measured": see
-- docs/architecture.md. It is NOT named `enabled` — cities.enabled already is,
-- and a duplicate column name is silently resolved the wrong way by the
-- `SELECT c.*` + sqlite3.Row read in get_due_cities.
--
-- `quarantine_alerted_at` (v21, issue #424) is the UTC ISO-8601 instant at
-- which run-due CLAIMED the right to email this pair's current failure streak
-- (db.claim_quarantine_alerts, its only writer). NULL means "this streak has
-- not been emailed" -- an event that has not happened, like last_success_at,
-- so it is NOT a second exception of the `member` kind. Cleared by a recorded
-- success and by reset_consecutive_failures (the two writers that zero the
-- counter), never by a failure or a membership change.
--
-- `stalled_pauses` and `crawl_hold` (v23, issue #508) replace the retired
-- 7-day checkpoint age wall. `stalled_pauses` counts consecutive exit-83
-- pauses that committed no new unit (a root cell, a tile, or a recovered
-- failed cell); it has no NULL state, and only a launched pause moves it --
-- a night the pair was not launched changes nothing. `crawl_hold` is NULL
-- when the pair is not held -- an event that has not happened, like
-- last_success_at, so it is NOT a second exception of the `member` kind --
-- and otherwise the reason: 'stalled' (three such pauses) or 'superseded'
-- (the checkpoint's first commit predates last_success_at). A held pair is
-- never due and is reported beside the quarantined ones; its checkpoint is
-- kept. Both are cleared by a recorded success and by
-- reset_consecutive_failures, and a hold never writes consecutive_failures.
CREATE TABLE IF NOT EXISTS schedule_state (
    city_id              TEXT NOT NULL REFERENCES cities(city_id),
    provider             TEXT NOT NULL DEFAULT 'gsv',
    day_of_cycle         INTEGER NOT NULL,
    last_attempt_at      TEXT,
    last_success_at      TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT,
    member               INTEGER,
    quarantine_alerted_at TEXT,
    stalled_pauses       INTEGER NOT NULL DEFAULT 0,
    crawl_hold           TEXT,
    PRIMARY KEY (city_id, provider)
);

-- Historical-dates harvests (issue #2). One row per city per harvest pass of
-- the full official-Google capture history, sourced from an unpublished
-- endpoint with no guarantee it keeps working. This catalogs the harvest (like
-- runs catalogs snapshots); the panos themselves live in the sibling csv.gz.
-- Out-of-band from the sampled run series, so it is a separate table, not a
-- 'provider' in runs.
CREATE TABLE IF NOT EXISTS history_harvests (
    harvest_id           INTEGER PRIMARY KEY,
    city_id              TEXT NOT NULL REFERENCES cities(city_id),
    provider             TEXT NOT NULL DEFAULT 'gsv',
    harvest_date         TEXT NOT NULL,
    csv_filename         TEXT NOT NULL UNIQUE,
    grid_points_queried  INTEGER,
    unique_panos         INTEGER,
    oldest_capture_date  TEXT,
    newest_capture_date  TEXT,
    api_requests         INTEGER,
    started_at           TEXT,
    finished_at          TEXT,
    UNIQUE (city_id, provider, harvest_date)
);

-- Frozen OSM street networks (issue #103). A provider-agnostic city asset,
-- like frozen grid geometry: fetched once per city (bbox derived from the
-- frozen grid) and shared by all providers and street analyses, so coverage
-- numbers stay comparable across runs. network_type distinguishes future
-- 'walk'/'all' networks (issue #99) from the default 'drive'. The GraphML
-- itself lives unpublished under data/osm_cache/; a --refresh re-fetch
-- replaces the row (no history).
CREATE TABLE IF NOT EXISTS street_networks (
    network_id       INTEGER PRIMARY KEY,
    city_id          TEXT NOT NULL REFERENCES cities(city_id),
    network_type     TEXT NOT NULL DEFAULT 'drive',
    graphml_filename TEXT NOT NULL UNIQUE,
    node_count       INTEGER,
    edge_count       INTEGER,
    osmnx_version    TEXT,
    fetched_at       TEXT NOT NULL,
    UNIQUE (city_id, network_type)
);

-- Road-walk street-coverage collection runs (issue #99). A SECOND collection
-- modality, distinct from grid `runs`: it walks each frozen OSM edge, samples
-- on-street points every `spacing_m` metres, and queries GSV per point, so its
-- unit of observation is the per-edge fractional coverage in the sibling
-- coverage GeoJSON (not grid points). Kept in its own table for the same reason
-- history_harvests is: different unit, not a 'provider' in `runs`. `provider`
-- is the imagery provider ('gsv'); the request budget is metered separately in
-- api_usage under the isolated 'gsv_streets' channel (issue #141).
CREATE TABLE IF NOT EXISTS street_walks (
    walk_id                INTEGER PRIMARY KEY,
    city_id                TEXT NOT NULL REFERENCES cities(city_id),
    provider               TEXT NOT NULL DEFAULT 'gsv',
    run_date               TEXT NOT NULL,
    csv_filename           TEXT NOT NULL UNIQUE,
    coverage_filename      TEXT,
    network_type           TEXT NOT NULL DEFAULT 'drive',
    spacing_m              REAL,
    match_dist_m           REAL,
    sample_points          INTEGER,
    edges_total            INTEGER,
    edges_fully_covered    INTEGER,
    mean_edge_coverage     REAL,
    coverage_pct_by_length REAL,
    -- Any-imagery street coverage (v8): 360° + flat/perspective. Equal to
    -- coverage_pct_by_length for GSV, which never emits FLAT_ONLY; NULL on
    -- walks collected before the column existed.
    coverage_pct_by_length_any REAL,
    -- Per-highway-bucket breakdown (v11, issue #101): json.dumps of the
    -- coverage artifact's coverage_by_highway dict, stored verbatim so
    -- "how did residential coverage change?" is answerable from the catalog
    -- (json_extract) without reading artifacts off disk. NULL = not captured
    -- (a pre-v11 walk not yet backfilled), never an empty object.
    coverage_by_highway    TEXT,
    -- Absolute street length (v12). The percentages above answer "what share
    -- of this city was covered"; these answer "how many kilometres", which is
    -- the figure a deployment estimate or a paper actually quotes, and which
    -- no percentage can reconstruct without the denominator. Length is
    -- credited PROPORTIONALLY to each edge's covered fraction (a half-driven
    -- road contributes half its length), matching coverage_pct_by_length.
    length_km              REAL,
    length_km_covered      REAL,
    -- Any-imagery (360° + flat) covered length. NULL — never a copy of
    -- length_km_covered — is the "not measured" convention
    -- coverage_pct_by_length_any uses. Two routes to it: a pre-v12 walk not
    -- yet backfilled, and a walk salvaged or backfilled from an artifact
    -- written between #99 (which added length_km) and the any-imagery split
    -- (which added this one). The collector itself always writes a value:
    -- summarize_streetwalk_coverage synthesizes the any-imagery fraction from
    -- the 360° one when the column is absent, so a fresh artifact always
    -- carries the figure.
    length_km_covered_any  REAL,
    -- Median age of the imagery covering this walk's streets, in years. Stored
    -- rather than derived because a median cannot be recovered from the
    -- per-bucket medians in coverage_by_highway (a median of medians is not
    -- the median). NULL when nothing was covered, or when no covered edge
    -- carried a capture date.
    median_covered_age_years REAL,
    -- The largest >= 90%-covered square (v24, issue #493), as
    -- streetscape_street_analyzer/best_area.py defines it: the coverage
    -- artifact's metadata.best_area block, less `definition` and `bounds`,
    -- which stay in the artifact. best_area_status is 'found',
    -- 'below_threshold' (a dense window exists, none is covered enough) or
    -- 'no_urban_area' (no window is dense); NULL means NOT COMPUTED, never "no
    -- urban area". The figures are set only for 'found', and are otherwise
    -- NULL, never 0. best_area_median_age_years is also NULL when no covered
    -- sample in the square is dated. best_area_capped = 1 reads "6+ km".
    best_area_status           TEXT,
    best_area_side_km          INTEGER,
    best_area_capped           INTEGER,
    best_area_coverage_pct     REAL,
    best_area_length_km        REAL,
    best_area_center_lat       REAL,
    best_area_center_lon       REAL,
    best_area_median_age_years REAL,
    best_area_fresh_pct        REAL,
    best_area_dated_pct        REAL,
    api_requests           INTEGER,
    -- Census provenance (v14, issue #290); see the identical pair on `runs`.
    -- A Mapillary walk on a night its city's grid run already collected costs
    -- ZERO requests, so this is where "the mapillary channel paid for it" is
    -- recorded -- otherwise api_requests = 0 on a fully walked city reads as a
    -- bug. NULL for every gsv walk, every pre-v14 row, and every walk salvaged
    -- by _reconcile_orphaned_walk, which reads artifacts off disk.
    census_fetched_by      TEXT,
    census_fetched_at      TEXT,
    started_at             TEXT,
    finished_at            TEXT,
    -- network_type is part of the key (v9): one frozen bbox yields a small
    -- 'drive' network and a much larger 'all_public' one (alleys, footways,
    -- park paths, cycleways, steps), and both can be walked the same night.
    UNIQUE (city_id, provider, network_type, run_date)
);

-- Snapshots of Google's published Street View driving-plan feed (issue #176).
-- The feed is a single mutable URL Google overwrites in place, so revisions
-- are unobservable without our own dated archive. One row per fetch, even when
-- the content is unchanged — the row IS the observation "we looked, it was X".
-- The gzipped artifact and the exploded entries below exist only for fetches
-- whose sha256 differs from the previous snapshot. First catalog family (bar
-- api_usage) that is not city-keyed: the unit of observation is Google's whole
-- worldwide plan. RAW artifacts live OUTSIDE data/ (archive/gsv_driving_plan/)
-- because data/ is rsynced to the public web server and the whitelist would
-- republish Google's feed verbatim. The DERIVED join built from these tables
-- (data/driving_plan.json.gz, json_summarizer.generate_driving_plan_summary)
-- is published deliberately — mirror vs. analysis; see driving_plan.py.
CREATE TABLE IF NOT EXISTS driving_plan_snapshots (
    snapshot_id       INTEGER PRIMARY KEY,
    fetch_date        TEXT NOT NULL UNIQUE,
    fetched_at        TEXT NOT NULL,
    sha256            TEXT NOT NULL,
    record_count      INTEGER NOT NULL,
    changed           INTEGER NOT NULL,
    artifact_filename TEXT,
    source_url        TEXT
);

-- One row per (feed record, district): the feed's `districts` field is a
-- comma-joined string (US districts are counties, which join onto catalog
-- places). `publish` is stored verbatim and NEVER filtered at ingest — the
-- Yes -> No transition across snapshots is the campaign-closed signal, data in
-- its own right. Dirty datestart/dateend values (e.g. '13/1/19', 'Septemb…')
-- keep the raw string beside a NULL parsed date; a row is never dropped
-- because its date failed to parse. Rows exist only for changed snapshots.
CREATE TABLE IF NOT EXISTS driving_plan_entries (
    entry_id       INTEGER PRIMARY KEY,
    snapshot_id    INTEGER NOT NULL REFERENCES driving_plan_snapshots(snapshot_id),
    country        TEXT,
    code           TEXT,
    svspc          TEXT,
    region         TEXT,
    district       TEXT,
    publish        TEXT,
    date_start_raw TEXT,
    date_start     TEXT,
    date_end_raw   TEXT,
    date_end       TEXT
);
CREATE INDEX IF NOT EXISTS idx_dpe_snapshot ON driving_plan_entries(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_dpe_country_region ON driving_plan_entries(country, region);

-- Run-to-run road-walk diffs (issue #101) — the street analogue of run_diffs.
-- Compares two coverage GeoJSONs of the same (city, provider, network_type)
-- series per edge_id (the stable unordered OSM node pair). edges_aligned is
-- the edge_id intersection size; a --refresh'd network shrinks it, and
-- one-sided edges are counted as added/removed but NEVER as coverage gained/
-- lost (network churn is not imagery churn). Headline counters overlap by
-- design: an edge can both gain coverage and change its nearest-pano date.
-- Purely additive (v11): no migration function, CREATE TABLE IF NOT EXISTS
-- suffices (the v2 -> v3 pattern).
CREATE TABLE IF NOT EXISTS street_walk_diffs (
    diff_id                          INTEGER PRIMARY KEY,
    city_id                          TEXT NOT NULL REFERENCES cities(city_id),
    from_walk_id                     INTEGER NOT NULL REFERENCES street_walks(walk_id),
    to_walk_id                       INTEGER NOT NULL REFERENCES street_walks(walk_id),
    edges_aligned                    INTEGER NOT NULL,
    edges_added                      INTEGER,
    edges_removed                    INTEGER,
    edges_gained_coverage            INTEGER,
    edges_lost_coverage              INTEGER,
    coverage_fraction_changed        INTEGER,
    nearest_pano_date_changed        INTEGER,
    edges_fully_covered_delta        INTEGER,
    coverage_pct_by_length_delta     REAL,
    -- NULL when either side predates the v8 any-imagery column ("not
    -- measured", never a copy of the 360° delta).
    coverage_pct_by_length_any_delta REAL,
    detail_filename                  TEXT,
    computed_at                      TEXT NOT NULL,
    UNIQUE (from_walk_id, to_walk_id)
);
-- The manifest looks diffs up by their 'to' walk; the UNIQUE index above
-- leads with from_walk_id and can't serve that.
CREATE INDEX IF NOT EXISTS idx_swd_to_walk ON street_walk_diffs(to_walk_id);

-- One dated whole-catalog SCREEN of a provider (v15, issue #316): is there any
-- imagery in this city yet? Not a run and never a substitute for one -- every
-- count here is an UPPER BOUND: it sums every hexagon OVERLAPPING the city's
-- bbox, whole, so a hexagon straddling the edge brings in imagery from outside
-- it (and the bbox is a rectangle, not the city). Coarse hexagons in coarse
-- tiles are what make a whole-catalog pass cost 113 requests. A zero is
-- conclusive ("nothing in this bbox"); a positive number means only "look
-- closer", and only a real collection settles how much.
--
-- Keyed by `provider` because the instrument is not Panoramax-specific: any
-- provider serving a coarse count layer screens into these same columns. The
-- rows are what makes the series answerable -- "when did this city first go
-- non-zero" is a MIN over screen_date, which no single latest-value column
-- could answer.
--
-- Purely additive (the v2 -> v3 pattern): no migration function, the CREATE
-- TABLE IF NOT EXISTS below builds it on any older catalog.
CREATE TABLE IF NOT EXISTS provider_screen (
    provider                  TEXT NOT NULL,
    city_id                   TEXT NOT NULL REFERENCES cities(city_id),
    screen_date               TEXT NOT NULL,
    -- Upper bounds, summed over the hexagons OVERLAPPING the city's frozen
    -- bbox. NOT NULL: a screen that could not read a tile is refused whole
    -- rather than written with holes, so an absent row means "not screened"
    -- and a zero always means "screened, and empty".
    pictures_upper_bound      INTEGER NOT NULL,
    pictures_360_upper_bound  INTEGER NOT NULL,
    pictures_flat_upper_bound INTEGER NOT NULL,
    -- How many hexagons the sum ran over. Zero cells and zero pictures are
    -- different answers: no cell at all means the provider knows nothing about
    -- this area, while a cell counting zero is an area it has looked at.
    cells                     INTEGER NOT NULL,
    screened_at               TEXT NOT NULL,
    PRIMARY KEY (provider, city_id, screen_date)
);
-- The published series groups by date across all cities; the primary key leads
-- with city_id and cannot serve that.
CREATE INDEX IF NOT EXISTS idx_provider_screen_date
    ON provider_screen(provider, screen_date);

-- v19: what the CELLS of one dated screen were, MEASURED -- one row per H3
-- resolution decoded from the hexagon ids that pass read, with how many
-- distinct hexagons carried it. The published description of a screen cell
-- used to be a constant ("H3 resolution 6"), and the ids said 7 (#406); this
-- is what lets the artifact say what each pass actually read, and what makes
-- `cells` interpretable across dates if the provider ever changes resolution.
--
-- `cell_resolution` is NULL for ids that are NOT H3 cells at all: counted, not
-- dropped, so a layer that changed id scheme shows up here. No primary key for
-- that reason (NULLs are distinct in a UNIQUE); `record_provider_screen`
-- replaces a date's rows wholesale instead, which an upsert could not do -- a
-- same-day re-run that no longer sees some resolution must not keep its row.
--
-- Three states per screen date, and they must stay distinguishable:
--   no rows at all             -> screened before v19: resolution NOT MEASURED;
--   one row (NULL, 0)          -> measured, and the pass decoded NO hexagons
--                                 (only an --allow-collapse pass can record it);
--   rows with hexagons > 0     -> the measured histogram.
-- The (NULL, 0) sentinel cannot collide with the non-H3 bucket, which only
-- ever holds a positive count.
--
-- Purely additive (the v2 -> v3 pattern): no migration function.
CREATE TABLE IF NOT EXISTS provider_screen_cells (
    provider        TEXT NOT NULL,
    screen_date     TEXT NOT NULL,
    cell_resolution INTEGER,
    hexagons        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_provider_screen_cells_date
    ON provider_screen_cells(provider, screen_date);

-- v16 (issue #385): a TIMESTAMPED per-host spend ledger beside api_usage.
-- api_usage is keyed by (usage_date, provider), so it cannot answer "how much
-- has this per-IP host taken in the last 24 h" -- neither across the two
-- channels that share a host nor across a UTC date boundary. Block 4
-- (2026-09-28) fell through exactly that gap: a daytime catch-up charged to
-- the next UTC date plus the following night, ~4,600 tile requests in ~24.5 h,
-- with neither channel's daily row over its budget.
--
-- One row per add_api_usage call on a channel in
-- download_common.CHANNEL_METERED_HOST, stamped when the call is made. A
-- child records its spend when it FINISHES, so a long crawl's whole spend is
-- stamped at its end: that shifts it LATER within any window, which makes the
-- rolling gate slightly more conservative on the following night, never less.
--
-- Append-only and pruned in the nightly tail (prune_host_usage, 30 days):
-- the window needs 24 h and forensics a few days more.
--
-- recorded_at is _utc_iso(clock.utc_now()), always UTC with a +00:00 offset,
-- so lexical order IS chronological order and get_host_usage compares strings.
-- The DDL itself is _HOST_USAGE_DDL, appended below.
"""
    + _HOST_USAGE_DDL
    + """
-- v18 (issue #404): which collections were EARLY REFRESHES -- taken by
-- run-due's fill phase on a night the due slate left under-full, before the
-- channel's cycle_days - grace_days wall. One row per (city, channel, run
-- date) the fill collected successfully. A shortened interval is then a fact
-- in the series rather than something inferred from run dates.
--
-- Its own table rather than a column on `runs`, because a walk channel's run
-- lives in street_walks, and because the migration is then purely additive
-- (the v2 -> v3 pattern): no function, the CREATE TABLE IF NOT EXISTS builds
-- it on any older catalog, and pre-#404 code ignores it after a rollback.
-- prior_success_at is the channel's last success BEFORE the fill run, so the
-- interval the fill shortened is recorded with it; floor_days is the
-- [schedule].fill_min_days it was admitted under.
--
-- `channel` holds a SCHEDULER CHANNEL name (gsv, gsv_streets, mapillary,
-- mapillary_streets -- the schedule_state.provider vocabulary), deliberately
-- not called `provider`: everywhere else in this catalog `provider` names an
-- imagery provider (runs.provider, street_walks.provider), and a walk channel
-- is not one. A grid channel's name IS its runs.provider, so the aggregate
-- joins grid rows on (city_id, channel = runs.provider, run_date).
--
-- network_type is the walk's OSM network type ([providers.<walk>].network_type
-- at the time) and NULL for a grid channel. Recorded now, while the table is
-- empty, because a walk series is keyed by network type (street_walks has one
-- series per type) and a later join of these rows onto street_walks needs it:
-- (city_id, STREET_CHANNELS[channel], network_type, run_date). Not in the key,
-- because a channel runs ONE network type a night.
CREATE TABLE IF NOT EXISTS early_refreshes (
    city_id          TEXT NOT NULL REFERENCES cities(city_id),
    channel          TEXT NOT NULL,
    run_date         TEXT NOT NULL,
    network_type     TEXT,
    prior_success_at TEXT NOT NULL,
    floor_days       INTEGER NOT NULL,
    recorded_at      TEXT NOT NULL,
    PRIMARY KEY (city_id, channel, run_date)
);
-- v18 (issue #404): the nights the fill ATTEMPTED a city, written at
-- admission, whatever its channels then did. What finds an ORPHANED fill
-- checkpoint (a fill crawl that paused, on a channel nothing due-side will
-- resume): keyed on the attempt, not on early_refreshes, which needs some
-- channel to have SUCCEEDED -- a city whose gsv failed while its mapillary
-- paused has no early refresh at all. Additive in the same v17 -> v18 rung.
CREATE TABLE IF NOT EXISTS fill_attempts (
    city_id  TEXT NOT NULL REFERENCES cities(city_id),
    run_date TEXT NOT NULL,
    PRIMARY KEY (city_id, run_date)
);
-- v22 (issue #444): every verdict this machine has had from a per-IP host.
-- A `refused` row is written wherever the scheduler classifies a child exit
-- as a host REFUSAL (the blocked family: 75/76/81/84), and by `scheduler
-- probe-host` when its one request is refused; a `cleared` row only by
-- probe-host. Before this a refusal lived only in the rotating log, so "how
-- long has the tile CDN been silent" and "when did it last refuse us" had to
-- be re-derived from log archaeology. The cross-night refusal cooldown keys on
-- the newest `refused` row ONLY: a clearance never shortens it.
--
-- recorded_at is the UTC ISO-8601 instant of the classification. `source` is
-- the command that wrote it (run-due, assess-city, probe-host); `channel` and
-- `city_id` are the refused child's, NULL for a probe. requests_before is the
-- host's host_usage total over the 24 h before recorded_at (NULL for a host
-- no ledger meters, e.g. Overpass) -- the rolling figure #444 had to rebuild
-- by hand for every onset, and it includes whatever the refused child itself
-- charged. `detail` is the outcome's reason (redacted) or the probe's status
-- line. No FK on city_id: a probe row has none, and a refusal is a fact about
-- the host that must survive whatever happens to the city.
--
-- Purely additive (the v2 -> v3 pattern): no migration function; the
-- CREATE TABLE IF NOT EXISTS builds it on any older catalog, and pre-#444 code
-- ignores it after a rollback (though it refuses the v22 stamp).
CREATE TABLE IF NOT EXISTS host_refusals (
    id              INTEGER PRIMARY KEY,
    recorded_at     TEXT NOT NULL,
    host            TEXT NOT NULL,
    verdict         TEXT NOT NULL CHECK (verdict IN ('refused', 'cleared')),
    source          TEXT NOT NULL,
    channel         TEXT,
    city_id         TEXT,
    exit_code       INTEGER,
    detail          TEXT,
    requests_before INTEGER
);
CREATE INDEX IF NOT EXISTS host_refusals_host_verdict_time
    ON host_refusals(host, verdict, recorded_at);
"""
)

# v1 → v2: add the provider dimension. Three tables need constraint changes
# (a widened UNIQUE / composite PKs), which SQLite only supports via the
# standard rebuild: create new, copy with provider='gsv', drop, rename.
_MIGRATE_V1_TO_V2 = """
CREATE TABLE runs_v2 (
    run_id              INTEGER PRIMARY KEY,
    city_id             TEXT NOT NULL REFERENCES cities(city_id),
    provider            TEXT NOT NULL DEFAULT 'gsv',
    run_date            TEXT NOT NULL,
    csv_filename        TEXT NOT NULL UNIQUE,
    json_filename       TEXT,
    is_baseline         INTEGER NOT NULL DEFAULT 0,
    started_at          TEXT,
    finished_at         TEXT,
    duration_seconds    REAL,
    total_points        INTEGER,
    status_ok           INTEGER,
    status_zero_results INTEGER,
    status_other        INTEGER,
    unique_panos        INTEGER,
    unique_google_panos INTEGER,
    coverage_rate_pct   REAL,
    oldest_capture_date TEXT,
    newest_capture_date TEXT,
    median_pano_age_years REAL,
    api_requests        INTEGER,
    UNIQUE (city_id, provider, run_date)
);
INSERT INTO runs_v2
    (run_id, city_id, provider, run_date, csv_filename, json_filename,
     is_baseline, started_at, finished_at, duration_seconds, total_points,
     status_ok, status_zero_results, status_other, unique_panos,
     unique_google_panos, coverage_rate_pct, oldest_capture_date,
     newest_capture_date, median_pano_age_years, api_requests)
SELECT run_id, city_id, 'gsv', run_date, csv_filename, json_filename,
       is_baseline, started_at, finished_at, duration_seconds, total_points,
       status_ok, status_zero_results, status_other, unique_panos,
       unique_google_panos, coverage_rate_pct, oldest_capture_date,
       newest_capture_date, median_pano_age_years, api_requests
FROM runs;
DROP TABLE runs;
ALTER TABLE runs_v2 RENAME TO runs;
CREATE INDEX idx_runs_city_date ON runs(city_id, provider, run_date DESC);

CREATE TABLE api_usage_v2 (
    usage_date  TEXT NOT NULL,
    provider    TEXT NOT NULL DEFAULT 'gsv',
    requests    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (usage_date, provider)
);
INSERT INTO api_usage_v2 (usage_date, provider, requests)
SELECT usage_date, 'gsv', requests FROM api_usage;
DROP TABLE api_usage;
ALTER TABLE api_usage_v2 RENAME TO api_usage;

CREATE TABLE schedule_state_v2 (
    city_id              TEXT NOT NULL REFERENCES cities(city_id),
    provider             TEXT NOT NULL DEFAULT 'gsv',
    day_of_cycle         INTEGER NOT NULL,
    last_attempt_at      TEXT,
    last_success_at      TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT,
    PRIMARY KEY (city_id, provider)
);
INSERT INTO schedule_state_v2
    (city_id, provider, day_of_cycle, last_attempt_at, last_success_at,
     consecutive_failures, last_error)
SELECT city_id, 'gsv', day_of_cycle, last_attempt_at, last_success_at,
       consecutive_failures, last_error
FROM schedule_state;
DROP TABLE schedule_state;
ALTER TABLE schedule_state_v2 RENAME TO schedule_state;
"""

# v3 -> v4: split "present but dateless" panos out of the status_other error
# bucket so they can count toward coverage and pano totals. Purely additive —
# a plain ADD COLUMN, no table rebuild. Existing rows get status_no_date=NULL
# (unknown until scripts/recompute_run_stats.py backfills it from the CSVs and
# recomputes coverage_rate_pct / unique_panos).
_MIGRATE_V3_TO_V4 = """
ALTER TABLE runs ADD COLUMN status_no_date INTEGER;
"""

# v6 -> v7: stratify Mapillary coverage by imagery type (issue #116). Flat-only
# grid points now get a FLAT_ONLY row instead of ZERO_RESULTS, so runs gain a
# status_flat_only bucket (split out of status_other, like NO_DATE in v3), an
# any_imagery_coverage_rate_pct (360° + flat footprint), and num_flat_images
# (flat census magnitude). Purely additive — plain ADD COLUMNs, no rebuild.
# Existing (pre-v7) runs get NULL: their CSVs carry no FLAT_ONLY rows, so
# status_flat_only=0 / any_imagery==coverage would be recoverable via
# scripts/recompute_run_stats.py, but num_flat_images is not (the flat census
# was never collected), so it stays NULL.
_MIGRATE_V6_TO_V7 = """
ALTER TABLE runs ADD COLUMN status_flat_only INTEGER;
ALTER TABLE runs ADD COLUMN any_imagery_coverage_rate_pct REAL;
ALTER TABLE runs ADD COLUMN num_flat_images INTEGER;
"""

# v8 -> v9: a walk is per (city, provider, network type, date). One frozen grid
# bbox yields a small 'drive' OSM network and a much larger 'all_public' one
# (which adds alleys, footways, park paths, cycleways, steps), and both can be
# walked on the same night, so network_type belongs in the key. SQLite cannot
# ALTER a UNIQUE constraint, hence the standard rebuild — the same shape as
# _MIGRATE_V1_TO_V2. Every pre-v9 row already carries network_type='drive'
# (column default since v5), so the copy is column-for-column.
#
# Wrapped in an explicit transaction: sqlite3's executescript() runs statements
# in autocommit, so without it a crash between the DROP and the RENAME leaves NO
# street_walks table at all — and the next connect() would take the "absent
# table" early exit in _migrate_v8_to_v9, let _SCHEMA create it empty, and stamp
# user_version=9, silently losing every walk row. The leading DROP of a stray
# scratch table covers a catalog left mid-migration by a pre-transaction build
# (a surviving street_walks_v9 would otherwise fail every later connect on
# CREATE TABLE).
_MIGRATE_V8_TO_V9 = """
BEGIN;

DROP TABLE IF EXISTS street_walks_v9;

CREATE TABLE street_walks_v9 (
    walk_id                INTEGER PRIMARY KEY,
    city_id                TEXT NOT NULL REFERENCES cities(city_id),
    provider               TEXT NOT NULL DEFAULT 'gsv',
    run_date               TEXT NOT NULL,
    csv_filename           TEXT NOT NULL UNIQUE,
    coverage_filename      TEXT,
    network_type           TEXT NOT NULL DEFAULT 'drive',
    spacing_m              REAL,
    match_dist_m           REAL,
    sample_points          INTEGER,
    edges_total            INTEGER,
    edges_fully_covered    INTEGER,
    mean_edge_coverage     REAL,
    coverage_pct_by_length REAL,
    coverage_pct_by_length_any REAL,
    api_requests           INTEGER,
    started_at             TEXT,
    finished_at            TEXT,
    UNIQUE (city_id, provider, network_type, run_date)
);

INSERT INTO street_walks_v9
    (walk_id, city_id, provider, run_date, csv_filename, coverage_filename,
     network_type, spacing_m, match_dist_m, sample_points, edges_total,
     edges_fully_covered, mean_edge_coverage, coverage_pct_by_length,
     coverage_pct_by_length_any, api_requests, started_at, finished_at)
SELECT
     walk_id, city_id, provider, run_date, csv_filename, coverage_filename,
     network_type, spacing_m, match_dist_m, sample_points, edges_total,
     edges_fully_covered, mean_edge_coverage, coverage_pct_by_length,
     coverage_pct_by_length_any, api_requests, started_at, finished_at
FROM street_walks;

DROP TABLE street_walks;
ALTER TABLE street_walks_v9 RENAME TO street_walks;

COMMIT;
"""


@dataclass
class CityRow:
    """A row from the cities table."""

    city_id: str
    display_name: str
    city_name: str
    state_name: str | None
    state_code: str | None
    country_name: str | None
    country_code: str | None
    center_lat: float
    center_lon: float
    grid_width_m: int
    grid_height_m: int
    step_m: int
    created_at: str
    enabled: bool
    notes: str | None


@dataclass
class RunRow:
    """A row from the runs table."""

    run_id: int
    city_id: str
    provider: str
    run_date: str
    csv_filename: str
    json_filename: str | None
    is_baseline: bool
    started_at: str | None
    finished_at: str | None
    duration_seconds: float | None
    total_points: int | None
    status_ok: int | None
    status_no_date: int | None
    status_zero_results: int | None
    status_flat_only: int | None
    status_other: int | None
    unique_panos: int | None
    unique_google_panos: int | None
    coverage_rate_pct: float | None
    any_imagery_coverage_rate_pct: float | None
    num_flat_images: int | None
    oldest_capture_date: str | None
    newest_capture_date: str | None
    median_pano_age_years: float | None
    api_requests: int | None
    # v14 (issue #290). NOT optional on the dataclass even though the columns
    # are nullable: _row_to_run builds RunRow(**dict(row)) from SELECT *, so a
    # column without a field here is an unexpected keyword argument and
    # get_latest_run raises on every catalog at v14.
    census_fetched_by: str | None = None
    census_fetched_at: str | None = None
    # v17 (issue #367); defaulted for the same SELECT * reason as v14's pair.
    status_out_of_radius: int | None = None
    query_radius_m: float | None = None
    # v20 (issue #289); defaulted for the same SELECT * reason as v14's pair.
    # The GRID size, where total_points above is a ROW count.
    total_grid_points: int | None = None


def utc_now_iso() -> str:
    """Current UTC time as an ISO 8601 string, read from the shared clock (#347)."""
    return clock.utc_now_iso()


def get_default_db_path(data_dir: str) -> str:
    """The catalog lives alongside the data it describes."""
    return os.path.join(data_dir, "streetscape_tracker.db")


# Legacy catalog filename from before the GSV Tracker → Streetscape Tracker
# rename. connect() transparently migrates it to the new name on first open so
# existing local/deployed catalogs are never orphaned.
_LEGACY_DB_FILENAME = "gsv_tracker.db"


def _migrate_legacy_db_if_present(db_path: str) -> None:
    """If the target DB is absent but a legacy ``gsv_tracker.db`` sits alongside
    it, rename the legacy file (and any WAL/SHM sidecars) to the new name. This
    is a no-op once migrated or when starting from a fresh catalog."""
    if os.path.exists(db_path):
        return
    legacy_path = os.path.join(os.path.dirname(os.path.abspath(db_path)), _LEGACY_DB_FILENAME)
    if not os.path.exists(legacy_path):
        return
    for suffix in ("", "-wal", "-shm"):
        src = legacy_path + suffix
        if os.path.exists(src):
            os.rename(src, db_path + suffix)
    logger.info("Migrated legacy catalog %s -> %s", legacy_path, db_path)


def connect(db_path: str) -> sqlite3.Connection:
    """
    Open (creating if needed) the catalog database with WAL mode and
    foreign keys enabled, and ensure the schema exists.
    """
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    _migrate_legacy_db_if_present(db_path)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create tables if needed, migrate old schemas, stamp the version."""
    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    if user_version > SCHEMA_VERSION:
        raise RuntimeError(
            f"Database schema version {user_version} is newer than this code "
            f"supports ({SCHEMA_VERSION}). Update the code before proceeding."
        )
    if user_version == 1:
        _migrate_v1_to_v2(conn)
        user_version = 2
    # v2 -> v3 is purely additive (the history_harvests table), so it needs no
    # rebuild migration: the CREATE TABLE IF NOT EXISTS in _SCHEMA creates it on
    # any older catalog, and the version stamp below records the upgrade.
    if user_version == 2:
        user_version = 3
    if user_version == 3:
        _migrate_v3_to_v4(conn)
        user_version = 4
    # v4 -> v5 (street_networks) and v5 -> v6 (street_walks, issue #99) are both
    # purely additive, so like v2 -> v3 they need no rebuild migration: the
    # CREATE TABLE IF NOT EXISTS in _SCHEMA creates the new table on any older
    # catalog, and the version stamp below records the upgrade.
    if user_version in (4, 5, 6):
        _migrate_v6_to_v7(conn)
        user_version = 7
    if user_version == 7:
        _migrate_v7_to_v8(conn)
        user_version = 8
    if user_version == 8:
        _migrate_v8_to_v9(conn)
        user_version = 9
    # v9 -> v10 is purely additive (driving_plan_snapshots / driving_plan_entries,
    # issue #176), so like v2 -> v3 it needs no rebuild migration: the CREATE
    # TABLE IF NOT EXISTS in _SCHEMA creates the tables on any older catalog,
    # and the version stamp below records the upgrade.
    if user_version == 9:
        user_version = 10
    # v10 -> v11 (issue #101): street_walks gains coverage_by_highway; the
    # street_walk_diffs table is purely additive and needs no migration
    # function (the CREATE TABLE IF NOT EXISTS in _SCHEMA creates it).
    if user_version == 10:
        _migrate_v10_to_v11(conn)
        user_version = 11
    # v11 -> v12: street_walks gains the absolute street-length columns.
    if user_version == 11:
        _migrate_v11_to_v12(conn)
        user_version = 12
    # v12 -> v13 (issue #248): schedule_state gains the per-channel `member`
    # column. Additive and nullable, so every existing pair keeps today's
    # behaviour via the channel default.
    if user_version == 12:
        _migrate_v12_to_v13(conn)
        user_version = 13
    # v13 -> v14 (issue #290): runs and street_walks gain the census-provenance
    # pair. Additive and nullable, so every existing row keeps the honest "not
    # measured" -- a census fetched before the cache existed has no recorded
    # payer.
    if user_version == 13:
        _migrate_v13_to_v14(conn)
        user_version = 14
    # v14 -> v15 (issue #316): the provider_screen table. Purely additive, so
    # like v2 -> v3 it needs no migration function -- the CREATE TABLE IF NOT
    # EXISTS in _SCHEMA creates it on any older catalog, and the version stamp
    # below records the upgrade.
    if user_version == 14:
        user_version = 15
    # v15 -> v16 (issue #385): the host_usage table, BACKFILLED from the last
    # two UTC dates of api_usage so the first night after deploy is gated.
    if user_version == 15:
        _migrate_v15_to_v16(conn)
        user_version = 16
    # v16 -> v17 (issue #367): the GSV query-radius pair on `runs`. Keyed on
    # 16 so a v15 catalog takes BOTH rungs in order. The step itself is the
    # unconditional _migrate_add_query_radius_columns call below; it is run here
    # too so the rung that records the upgrade is the one that performed it.
    if user_version == 16:
        _migrate_add_query_radius_columns(conn)
        user_version = 17
    # v17 -> v18 (issue #404): the early_refreshes and fill_attempts tables.
    # Purely additive, so like v2 -> v3 it needs no migration function.
    if user_version == 17:
        user_version = 18
    # v18 -> v19: the provider_screen_cells table (the screen's measured H3
    # resolution, #406). v18 is #411's early_refreshes table. Both are purely
    # additive, so like v2 -> v3 neither needs a migration function: the CREATE
    # TABLE IF NOT EXISTS in _SCHEMA builds every missing table on every
    # connect, whichever order the two branches landed in. Keyed on 17 as well
    # so a v17 catalog is correct on a tree that does not yet carry the v18 rung;
    # once it does, that rung runs first and this one sees 18.
    if user_version in (17, 18):
        user_version = 19
    # v19 -> v20 (issue #289): runs.total_grid_points. Like the v17 pair, the
    # step is also run unconditionally below, so a catalog another in-flight
    # branch stamped v20 for a different reason still gains the column.
    if user_version == 19:
        _migrate_add_total_grid_points_column(conn)
        user_version = 20
    # v20 -> v21 (issue #424): schedule_state.quarantine_alerted_at. Like the
    # v20 step, it is also run unconditionally below.
    if user_version == 20:
        _migrate_add_quarantine_alerted_at_column(conn)
        user_version = 21
    # v21 -> v22 (issue #444): the host_refusals table. Purely additive, so
    # like v2 -> v3 it needs no migration function -- the CREATE TABLE IF NOT
    # EXISTS in _SCHEMA below builds it on any older catalog, and on one another
    # branch stamped v22 for a different reason.
    if user_version == 21:
        user_version = 22
    # v22 -> v23 (issue #508): schedule_state.stalled_pauses and crawl_hold.
    # Like the v20 and v21 steps, also run unconditionally below.
    if user_version == 22:
        _migrate_add_crawl_hold_columns(conn)
        user_version = 23
    # v23 -> v24 (issue #493): street_walks gains the best-area columns. Like
    # the v20, v21 and v23 steps, also run unconditionally below.
    if user_version == 23:
        _migrate_add_best_area_columns(conn)
        user_version = 24
    conn.executescript(_SCHEMA)
    # The GSV query-radius pair (issue #367) is ALSO added on every connect, not
    # only on its rung: while in flight it and PR #388 both stamped v16, so a
    # catalog touched by either branch alone can read user_version >= 16 without
    # these columns, and a rung-gated step would then never fire. It is idempotent
    # per column, so on a current catalog it is one PRAGMA table_info and nothing else.
    # After executescript(_SCHEMA), so a fresh catalog (built current) is a no-op.
    # The v20 grid-point count, the v21 quarantine alert stamp, the v23
    # crawl-hold pair and the v24 best-area columns follow the same rule, for
    # the same reason.
    _migrate_add_query_radius_columns(conn)
    _migrate_add_total_grid_points_column(conn)
    _migrate_add_quarantine_alerted_at_column(conn)
    _migrate_add_crawl_hold_columns(conn)
    _migrate_add_best_area_columns(conn)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """
    Rebuild runs/api_usage/schedule_state with the provider dimension; all
    existing rows become provider='gsv'. Foreign keys are disabled for the
    rebuild (DROP TABLE runs would otherwise trip run_diffs' references).
    """
    logger.info("Migrating catalog schema v1 -> v2 (adding provider dimension)")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.executescript(_MIGRATE_V1_TO_V2)
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(f"Schema migration produced foreign key violations: {violations}")
        conn.commit()
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
    """Add the status_no_date column to runs (additive; no table rebuild).

    Idempotent: skips the ADD COLUMN if the column already exists, so a
    catalog created fresh at the current schema (runs already carries the
    column) can still be stamped forward through this step.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    if "status_no_date" in cols:
        return
    logger.info("Migrating catalog schema v3 -> v4 (adding runs.status_no_date)")
    conn.executescript(_MIGRATE_V3_TO_V4)
    conn.commit()


def _migrate_v6_to_v7(conn: sqlite3.Connection) -> None:
    """Add the imagery-type stratification columns to runs (issue #116).

    Additive (status_flat_only, any_imagery_coverage_rate_pct,
    num_flat_images); no table rebuild. Idempotent: skips the ADD COLUMNs if
    they already exist, so a catalog created fresh at the current schema can
    still be stamped forward through this step.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    if "status_flat_only" in cols:
        return
    logger.info(
        "Migrating catalog schema v6 -> v7 "
        "(adding runs.status_flat_only / any_imagery_coverage_rate_pct / num_flat_images)"
    )
    conn.executescript(_MIGRATE_V6_TO_V7)
    conn.commit()


def _migrate_v7_to_v8(conn: sqlite3.Connection) -> None:
    """Add street_walks.coverage_pct_by_length_any (any-imagery road coverage).

    Additive; no table rebuild. Idempotent like _migrate_v6_to_v7, so a catalog
    created fresh at the current schema can still be stamped forward. The
    column is nullable: walks collected before it existed keep NULL rather than
    claiming their 360° number covers flat imagery too.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(street_walks)").fetchall()}
    if "coverage_pct_by_length_any" in cols or not cols:
        # Absent table → the CREATE TABLE in _SCHEMA below builds it current.
        return
    logger.info("Migrating catalog schema v7 -> v8 (street_walks.coverage_pct_by_length_any)")
    conn.execute("ALTER TABLE street_walks ADD COLUMN coverage_pct_by_length_any REAL")
    conn.commit()


def _migrate_v8_to_v9(conn: sqlite3.Connection) -> None:
    """Widen street_walks' UNIQUE to include network_type.

    A walk is per (city, provider, OSM network type, date): one frozen grid bbox
    yields a small 'drive' network and a much larger 'all_public' one, and both
    can legitimately be walked on the same night. The v8 key
    (city_id, provider, run_date) collapses them onto one row, so the second
    walk's register_street_walk would overwrite the first's.

    SQLite cannot ALTER a UNIQUE constraint, so this is the standard rebuild
    (create/copy/drop/rename), following _migrate_v1_to_v2. Every existing row
    already carries a non-null network_type ('drive' by column default), so the
    copy is a straight column-for-column SELECT. Idempotent: detects the widened
    index and returns, so a catalog created fresh at the current schema can
    still be stamped forward through this step.

    The rebuild itself is wrapped in a transaction (see _MIGRATE_V8_TO_V9), so
    it either fully applies or leaves the v8 table untouched — an interrupted
    run can never reach the "absent table" branch below with walk rows still to
    migrate.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(street_walks)").fetchall()}
    if not cols:
        # Absent table → the CREATE TABLE in _SCHEMA builds it already widened.
        return
    # The UNIQUE constraint surfaces as an auto-index; find the one over the key
    # columns and check whether network_type is already part of it.
    # The pragma table-valued functions (rather than bare PRAGMA statements) so
    # the index name can be bound as a parameter, and so the columns can be
    # selected by name whether or not the caller set a Row factory.
    unique_indexes = conn.execute(
        "SELECT name FROM pragma_index_list('street_walks') WHERE \"unique\" = 1"
    ).fetchall()
    for (index_name,) in unique_indexes:
        index_cols = {
            row[0] for row in conn.execute("SELECT name FROM pragma_index_info(?)", (index_name,))
        }
        if "run_date" in index_cols and "network_type" in index_cols:
            return
    logger.info("Migrating catalog schema v8 -> v9 (street_walks UNIQUE gains network_type)")
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.executescript(_MIGRATE_V8_TO_V9)
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(f"Schema migration produced foreign key violations: {violations}")
        conn.commit()
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _migrate_v10_to_v11(conn: sqlite3.Connection) -> None:
    """Add street_walks.coverage_by_highway (per-bucket JSON, issue #101).

    Additive; no table rebuild. Idempotent like _migrate_v7_to_v8: skips when
    the column exists (fresh catalog stamped forward) or the table is absent
    (the CREATE TABLE in _SCHEMA below builds it current). A pre-v9 catalog
    arriving here mid-connect has just been rebuilt to the v9 shape by
    _MIGRATE_V8_TO_V9 (whose frozen SQL must NOT gain this column), so the
    ADD COLUMN applies to it too. The column is nullable: walks cataloged
    before it existed keep NULL ("not captured") until backfilled from their
    coverage artifacts (scripts/backfill_streetwalk_coverage.py).
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(street_walks)").fetchall()}
    if "coverage_by_highway" in cols or not cols:
        # Absent table → the CREATE TABLE in _SCHEMA below builds it current.
        return
    logger.info("Migrating catalog schema v10 -> v11 (street_walks.coverage_by_highway)")
    conn.execute("ALTER TABLE street_walks ADD COLUMN coverage_by_highway TEXT")
    conn.commit()


# The v12 street-length columns, in DDL order. Named once so the migration and
# its idempotency guard cannot drift apart.
_V12_STREET_WALK_COLUMNS = (
    "length_km",
    "length_km_covered",
    "length_km_covered_any",
    "median_covered_age_years",
)


def _migrate_v11_to_v12(conn: sqlite3.Connection) -> None:
    """Add the street_walks absolute-length columns (v12).

    Additive; no table rebuild, exactly like _migrate_v10_to_v11. Idempotent:
    each ADD COLUMN is skipped when that column already exists, so a catalog
    interrupted midway through this migration completes on the next connect
    rather than failing on the first duplicate. An absent table means the
    CREATE TABLE in _SCHEMA below builds it current.

    Every column is nullable: walks cataloged before v12 keep NULL ("not
    captured") until backfilled from their coverage artifacts by
    scripts/backfill_streetwalk_length.py.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(street_walks)").fetchall()}
    if not cols:
        # Absent table → the CREATE TABLE in _SCHEMA below builds it current.
        return
    missing = [c for c in _V12_STREET_WALK_COLUMNS if c not in cols]
    if not missing:
        return
    logger.info(f"Migrating catalog schema v11 -> v12 (street_walks: {', '.join(missing)})")
    for column in missing:
        conn.execute(f"ALTER TABLE street_walks ADD COLUMN {column} REAL")
    conn.commit()


# The v13 schedule_state columns, in DDL order. Named once so the migration and
# its idempotency guard cannot drift apart (same shape as _V12_STREET_WALK_COLUMNS).
_V13_SCHEDULE_STATE_COLUMNS = ("member",)


def _migrate_v12_to_v13(conn: sqlite3.Connection) -> None:
    """Add schedule_state.member — per-(city, channel) membership (v13, issue #248).

    Additive; no table rebuild, exactly like _migrate_v11_to_v12, and idempotent
    for the same reason: the ADD COLUMN is skipped when the column already
    exists, and an absent table means the CREATE TABLE in _SCHEMA below builds
    it current. A v1 catalog reaches here having been rebuilt to the v2 shape by
    _MIGRATE_V1_TO_V2 (whose frozen SQL must NOT gain this column), so the ADD
    COLUMN applies to it too.

    Deliberately declared with **no DEFAULT**: SQLite's ADD COLUMN without one
    is O(1) and fills every existing row NULL, which is exactly the semantics
    wanted — NULL means "use this channel's default membership"
    (scheduler.CHANNEL_DEFAULT_MEMBERSHIP). Every pair in an existing catalog
    therefore keeps its current dueness, because all four scheduled channels
    default to member.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(schedule_state)").fetchall()}
    if not cols:
        # Absent table → the CREATE TABLE in _SCHEMA below builds it current.
        return
    missing = [c for c in _V13_SCHEDULE_STATE_COLUMNS if c not in cols]
    if not missing:
        return
    logger.info(f"Migrating catalog schema v12 -> v13 (schedule_state: {', '.join(missing)})")
    for column in missing:
        conn.execute(f"ALTER TABLE schedule_state ADD COLUMN {column} INTEGER")
    conn.commit()


# The v14 provenance columns, in DDL order, per table. Named once so the
# migration and its idempotency guard cannot drift apart (the shape
# _V12_STREET_WALK_COLUMNS and _V13_SCHEDULE_STATE_COLUMNS already use).
_V14_CENSUS_PROVENANCE_COLUMNS = ("census_fetched_by", "census_fetched_at")


def _migrate_v13_to_v14(conn: sqlite3.Connection) -> None:
    """Add census provenance to runs and street_walks (v14, issue #290).

    Additive; no table rebuild, exactly like _migrate_v12_to_v13, and idempotent
    for the same reason: each ADD COLUMN is skipped when the column already
    exists, so a catalog interrupted midway completes on the next connect. An
    absent table means the CREATE TABLE in _SCHEMA below builds it current.

    Deliberately declared with **no DEFAULT**: SQLite's ADD COLUMN without one
    is O(1) and fills every existing row NULL, which is exactly the semantics
    wanted. NULL here means "not measured" -- these runs and walks were
    collected before the shared census cache existed, so nothing recorded which
    channel paid, and inventing a value would claim provenance we do not have.

    Applies to a rebuilt v1 catalog too (whose frozen _MIGRATE_V1_TO_V2 SQL must
    NOT gain these columns), because that rebuild lands on the v2 shape and then
    walks forward through every migration including this one.
    """
    for table in ("runs", "street_walks"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if not cols:
            # Absent table -> the CREATE TABLE in _SCHEMA below builds it current.
            continue
        missing = [c for c in _V14_CENSUS_PROVENANCE_COLUMNS if c not in cols]
        if not missing:
            continue
        logger.info(f"Migrating catalog schema v13 -> v14 ({table}: {', '.join(missing)})")
        for column in missing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    conn.commit()


# The v17 query-radius columns on `runs`, name -> SQL type, in DDL order. Named
# once so the migration and its idempotency guard cannot drift apart.
_QUERY_RADIUS_RUN_COLUMNS = {"status_out_of_radius": "INTEGER", "query_radius_m": "REAL"}


def _migrate_add_query_radius_columns(conn: sqlite3.Connection) -> None:
    """Add the GSV query-radius pair to runs (v17, issue #367).

    Named by what it adds rather than by version number. init_schema calls it
    from the v16 -> v17 rung AND on every connect: while in flight this change
    also stamped v16, colliding with PR #388's host_usage, so a dev catalog
    stamped v16 or v17 by either branch alone can lack these columns and must
    still gain them. Idempotent like
    _migrate_v13_to_v14 -- each ADD COLUMN is skipped when the column already
    exists, so an interrupted migration completes on the next connect -- and an
    absent table means the CREATE TABLE in _SCHEMA below builds it current.
    Race-safe against concurrent first connects: see _add_missing_columns.

    No DEFAULT, deliberately: NULL is "computed before the rule existed", and
    inventing a 0 would claim every historical run had been checked.
    """
    _add_missing_columns(
        conn, "runs", _QUERY_RADIUS_RUN_COLUMNS, "GSV query-radius columns (issue #367)"
    )


def _add_missing_columns(
    conn: sqlite3.Connection, table: str, columns: dict[str, str], label: str
) -> None:
    """ADD each of ``columns`` (name -> SQL type) that ``table`` lacks, race-safely.

    The shared body of the every-connect column steps
    (_migrate_add_query_radius_columns, _migrate_add_total_grid_points_column,
    _migrate_add_quarantine_alerted_at_column). ``table`` is a literal from
    those callers, never user input.
    Those run on EVERY connect, so the first connect after a deploy is a race:
    the 02:00 run-due, a hand-run command and the backup timer can all open a
    pre-migration catalog at once. Done as a bare check-then-ALTER, every racer
    reads the column as missing and all but the first then fail with
    ``duplicate column name`` -- measured in the PR #422 review at 164 of 240
    connects (6 processes first-connecting one v19 catalog, 40 trials), and a
    run-due that loses the race loses the night.

    So the check that decides to ALTER and the ALTERs share one ``BEGIN
    IMMEDIATE`` transaction, as _migrate_v15_to_v16 does: a second racer waits
    on the write lock (``busy_timeout``), then re-reads the schema and finds the
    columns present. SQLite DDL is transactional, so an ALTER that fails rolls
    back with the rest. A lock-free read comes first, so a current catalog --
    every connect but the first after a deploy -- returns without taking the
    write lock at all. An absent ``table`` adds nothing: the CREATE TABLE
    in _SCHEMA builds it current.
    """

    def missing_columns() -> list[str]:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        return [c for c in columns if c not in cols] if cols else []

    if not missing_columns():
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Re-read under the lock: another process may have added them meanwhile.
        missing = missing_columns()
        if missing:
            logger.info(f"Migrating catalog: adding {label} ({table}: {', '.join(missing)})")
            for column in missing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {columns[column]}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _migrate_add_crawl_hold_columns(conn: sqlite3.Connection) -> None:
    """Add schedule_state.stalled_pauses and crawl_hold (v23, issue #508).

    Named by content and idempotent, for the same reason as
    _migrate_add_quarantine_alerted_at_column: init_schema calls it from the
    v22 -> v23 rung AND on every connect, race-safely (_add_missing_columns).

    ``stalled_pauses`` takes ``NOT NULL DEFAULT 0``, which SQLite's ADD COLUMN
    allows and fills on every existing row: a pair that has never paused has
    paused zero times, so there is no "not measured" state to preserve.
    ``crawl_hold`` has no default: NULL is "not held", and no existing pair is.
    """
    _add_missing_columns(
        conn,
        "schedule_state",
        {"stalled_pauses": "INTEGER NOT NULL DEFAULT 0", "crawl_hold": "TEXT"},
        "the crawl-hold pair (issue #508)",
    )


# The v24 street_walks columns and their types, in DDL order.
_V24_STREET_WALK_COLUMNS = {
    "best_area_status": "TEXT",
    "best_area_side_km": "INTEGER",
    "best_area_capped": "INTEGER",
    "best_area_coverage_pct": "REAL",
    "best_area_length_km": "REAL",
    "best_area_center_lat": "REAL",
    "best_area_center_lon": "REAL",
    "best_area_median_age_years": "REAL",
    "best_area_fresh_pct": "REAL",
    "best_area_dated_pct": "REAL",
}


def _migrate_add_best_area_columns(conn: sqlite3.Connection) -> None:
    """Add the street_walks best-area columns (v24, issue #493).

    Named by content and idempotent, for the same reason as
    _migrate_add_quarantine_alerted_at_column: init_schema calls it from the
    v23 -> v24 rung AND on every connect, race-safely (_add_missing_columns).

    No column has a default: NULL is "not computed", which is every walk
    cataloged before v24 until scripts/backfill_streetwalk_best_area.py runs.
    """
    _add_missing_columns(
        conn,
        "street_walks",
        _V24_STREET_WALK_COLUMNS,
        "the best-area columns (issue #493)",
    )


def _migrate_add_total_grid_points_column(conn: sqlite3.Connection) -> None:
    """Add runs.total_grid_points (v20, issue #289).

    Named by content and idempotent, for the same reason as
    _migrate_add_query_radius_columns: init_schema calls it from the v19 -> v20
    rung AND on every connect, so a catalog stamped v20 by a branch that did not
    carry this column still gains it, and an absent table means the CREATE TABLE
    in _SCHEMA builds it current. Race-safe against concurrent first connects,
    which every-connect makes the normal case after a deploy: see
    _add_missing_columns.

    No DEFAULT and no backfill from total_points, deliberately: for a census
    run total_points is a row count that overstates the grid, so copying it
    would write a wrong number under the right name. NULL is "not measured"
    until scripts/recompute_run_stats.py re-derives the row from its CSV.
    """
    _add_missing_columns(
        conn, "runs", {"total_grid_points": "INTEGER"}, "the grid-point count (issue #289)"
    )


def _migrate_add_quarantine_alerted_at_column(conn: sqlite3.Connection) -> None:
    """Add schedule_state.quarantine_alerted_at (v21, issue #424).

    Named by content and idempotent, for the same reason as
    _migrate_add_total_grid_points_column: init_schema calls it from the
    v20 -> v21 rung AND on every connect, so a catalog stamped v21 by a branch
    that did not carry this column still gains it, and an absent table means the
    CREATE TABLE in _SCHEMA builds it current. Race-safe against concurrent
    first connects: see _add_missing_columns.

    No DEFAULT and no backfill, deliberately: NULL is "this failure streak has
    not been emailed", and a backfilled stamp would silence the one email a
    quarantine that predates #423's alert never got. So the first night after
    the deploy emails every standing quarantined pair once.
    """
    _add_missing_columns(
        conn,
        "schedule_state",
        {"quarantine_alerted_at": "TEXT"},
        "the quarantine alert stamp (issue #424)",
    )


def derive_city_id(city_name: str, state_name: str | None, country_name: str | None) -> str:
    """
    Canonical city id: the sanitized slug of the full (never abbreviated)
    location names, e.g. 'albany--new-york--united-states'. Derived once at
    registration; thereafter it is a stored key immune to geocoder drift.
    """
    components = [c for c in (city_name, state_name, country_name) if c]
    return sanitize_city_query_str(", ".join(components))


def register_city(
    conn: sqlite3.Connection,
    *,
    city_name: str,
    state_name: str | None,
    state_code: str | None,
    country_name: str | None,
    country_code: str | None,
    center_lat: float,
    center_lon: float,
    grid_width_m: float,
    grid_height_m: float,
    step_m: float,
    notes: str | None = None,
    enabled: bool = True,
) -> str:
    """
    Register a city with its frozen grid geometry. Idempotent: if the city
    already exists, the existing row wins (geometry is never overwritten).

    ``enabled=False`` registers the city outside the scheduler rotation (e.g.
    sampling-frame cities awaiting boundary vetting, issue #110; since #431
    every ad-hoc registration path passes it too, so the ``True`` default is
    reached only by the migration script and test fixtures).

    Returns the canonical city_id.
    """
    city_id = derive_city_id(city_name, state_name, country_name)
    display_parts = [c for c in (city_name, state_name, country_name) if c]
    conn.execute(
        """INSERT OR IGNORE INTO cities
           (city_id, display_name, city_name, state_name, state_code,
            country_name, country_code, center_lat, center_lon,
            grid_width_m, grid_height_m, step_m, created_at, enabled, notes)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            city_id,
            ", ".join(display_parts),
            city_name,
            state_name,
            state_code,
            country_name,
            country_code,
            center_lat,
            center_lon,
            int(grid_width_m),
            int(grid_height_m),
            int(step_m),
            utc_now_iso(),
            int(enabled),
            notes,
        ),
    )
    conn.commit()
    return city_id


def set_city_enabled(conn: sqlite3.Connection, city_id: str, enabled: bool) -> None:
    """
    Turn a registered city's scheduler rotation on or off.

    Separate from ``register_city``'s ``enabled`` argument, which only ever
    applies at registration (the INSERT is ``OR IGNORE``, so a second call with
    a different ``enabled`` is silently a no-op). A city registered out of
    rotation — a sampling-frame city awaiting boundary vetting (issue #110), or
    one arriving through a laptop investigation (issue #330) — otherwise has no
    way back in short of hand-editing the catalog.

    Note this is ``cities.enabled``, the city-wide gate, NOT
    ``schedule_state.member``, the per-channel one. ``get_due_cities`` reads
    both, and only the second is what ``enroll-city`` writes.

    Raises KeyError if the city is unknown, so a typo cannot be a silent no-op.
    """
    cur = conn.execute("UPDATE cities SET enabled = ? WHERE city_id = ?", (int(enabled), city_id))
    if cur.rowcount == 0:
        raise KeyError(city_id)
    conn.commit()


# The cities.notes lines that record a PERSON choosing a city's grid geometry.
# All three are READ as well as written: scripts/reregister_boundaries.py never
# auto-resizes a city whose notes carry one (issues #459, #476), so none of
# these texts may ever change: rewording one silently unprotects every row
# written before the change.
#
# scripts/resize_city.py resized the grid.
MANUAL_RESIZE_NOTE = "manual resize (scripts/resize_city.py)"
# scripts/apply_decisions.py applied a rectangle chosen on the review page. It
# shares the prefix "regeom #91" with the AUDIT's own resize note
# (reregister_boundaries.REGEOM_NOTE), so it is only ever matched whole.
REVIEWED_DECISION_NOTE = "regeom #91: applied reviewed boundary decision"
# city_registration.resolve_or_register_city was given --width/--height.
EXPLICIT_GEOMETRY_NOTE = "explicit grid size at registration (--width/--height)"

HAND_CHOSEN_GEOMETRY_NOTES = (
    MANUAL_RESIZE_NOTE,
    REVIEWED_DECISION_NOTE,
    EXPLICIT_GEOMETRY_NOTE,
)


def hand_chosen_geometry_notes(notes: str | None) -> tuple[str, ...]:
    """Which of HAND_CHOSEN_GEOMETRY_NOTES a ``cities.notes`` value carries.

    Empty when the geometry was never recorded as a person's choice. That is
    not proof that nobody chose it: docs/operations.md lists the paths that
    freeze a chosen geometry and leave no note.

    Example:
        >>> hand_chosen_geometry_notes("tranche 3\\nmanual resize (scripts/resize_city.py)")
        ('manual resize (scripts/resize_city.py)',)
        >>> hand_chosen_geometry_notes(None)
        ()
    """
    return tuple(note for note in HAND_CHOSEN_GEOMETRY_NOTES if note in (notes or ""))


class StreetNetworkHeldError(ValueError):
    """A geometry change was refused: the city holds a frozen street network."""


def cities_holding_networks(
    conn: sqlite3.Connection, city_ids: Iterable[str], data_dir: str | None = None
) -> dict[str, list[str]]:
    """Which of ``city_ids`` have a frozen street network, as
    ``{city_id: [network_type, ...]}``. Cities without one are absent.

    A frozen network covers the window it was fetched for, so each geometry
    script asks this about ALL its targets before its first write (issue #185).
    With ``data_dir``, a frozen file that has no catalog row counts too: the
    next walk would adopt it (``fetch_graph`` backfills the row).
    """
    wanted = set(city_ids)
    held: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT city_id, network_type FROM street_networks ORDER BY city_id, network_type"
    ):
        if row["city_id"] in wanted:
            held.setdefault(row["city_id"], []).append(row["network_type"])
    if data_dir is not None:
        for city_id in sorted(wanted):
            for network_type in STREETWALK_NETWORK_TOKENS:
                if network_type not in held.get(city_id, ()) and os.path.exists(
                    network_cache_path(city_id, data_dir, network_type)
                ):
                    held.setdefault(city_id, []).append(network_type)
    return held


def networks_held_message(held: dict[str, list[str]], *, execute: bool) -> str:
    """What a batch geometry script prints when it refuses (issue #185)."""
    lines = [
        f"{'REFUSING' if execute else 'WOULD REFUSE under --execute'}: {len(held)} of the cities to change hold a frozen street network, which "
        "covers their current window only. No city was changed."
    ]
    lines += [f"  {city_id} [{', '.join(types)}]" for city_id, types in held.items()]
    lines.append(
        "Leave them out, or change each on its own with "
        "scripts/resize_city.py ... --retire-networks, then re-run."
    )
    return "\n".join(lines)


def update_city_geometry(
    conn: sqlite3.Connection,
    *,
    city_id: str,
    center_lat: float,
    center_lon: float,
    grid_width_m: float,
    grid_height_m: float,
    notes: str | None = None,
    drop_networks: bool = False,
) -> None:
    """
    Overwrite a city's frozen grid geometry (center + dimensions).

    Geometry is normally immutable (register_city is INSERT OR IGNORE); this is
    the deliberate escape hatch used only by the one-time boundary
    re-registration (issue #91) to correct grids that were centered on the
    geocoder's point instead of the OSM bounding-box midpoint. Callers own the
    policy of when this is safe — normal collection runs never mutate geometry.

    If ``notes`` is given it is appended (newline-separated) to any existing
    notes so the correction leaves an audit trail on the row.

    A frozen street network covers the window it was fetched for, so a change
    of center or size raises ``StreetNetworkHeldError`` while the city has a
    ``street_networks`` row (issue #185). ``drop_networks`` deletes those rows
    in the same transaction as the geometry write; the caller must already have
    moved the files aside (``scripts/resize_city.py --retire-networks``, the one
    caller that passes it). A call that changes neither keeps the networks.
    """
    current = conn.execute(
        "SELECT center_lat, center_lon, grid_width_m, grid_height_m FROM cities WHERE city_id = ?",
        (city_id,),
    ).fetchone()
    if current is None:
        raise KeyError(f"Cannot update geometry: unknown city_id '{city_id}'")
    changed = tuple(current) != (center_lat, center_lon, int(grid_width_m), int(grid_height_m))
    held = cities_holding_networks(conn, [city_id]) if changed else {}
    if held and not drop_networks:
        raise StreetNetworkHeldError(
            f"Cannot change the geometry of '{city_id}': it holds a frozen street network "
            f"({', '.join(held[city_id])}) for its current window. Retire it with "
            "scripts/resize_city.py --retire-networks."
        )

    if notes:
        existing = conn.execute("SELECT notes FROM cities WHERE city_id = ?", (city_id,)).fetchone()
        prior = existing["notes"] if existing and existing["notes"] else None
        notes = f"{prior}\n{notes}" if prior else notes

    with conn:  # one transaction: no network row outlives its window, or goes without it
        if held:
            conn.execute("DELETE FROM street_networks WHERE city_id = ?", (city_id,))
        conn.execute(
            """UPDATE cities
               SET center_lat = ?, center_lon = ?,
                   grid_width_m = ?, grid_height_m = ?,
                   notes = COALESCE(?, notes)
               WHERE city_id = ?""",
            (center_lat, center_lon, int(grid_width_m), int(grid_height_m), notes, city_id),
        )


def append_city_note(conn: sqlite3.Connection, city_id: str, note: str) -> bool:
    """Append one audit line to ``cities.notes``. Returns True if it was written.

    The same newline-separated convention :func:`update_city_geometry` already
    uses, extracted because a second writer inventing a second convention is
    how an audit trail stops being greppable. ``notes`` is where
    ``scripts/register_frame.py`` records WHY a city is in the catalog, so a
    batch operation that changes what a city is enrolled in belongs there too
    (issue #307).

    APPENDS, never overwrites: the prior text is a registration's provenance
    and losing it is not recoverable from anything else in the row.

    Idempotent on an exact line match, so re-running a batch does not
    accumulate identical clauses. Exact rather than fuzzy deliberately -- a
    second enrolment at a DIFFERENT threshold is a different fact and has to
    show up as a second line, or the row would claim a threshold that no
    longer describes it.

    Raises KeyError for an unknown city, matching update_city_geometry: a
    silent zero-row success on an audit write is worse than no audit write.
    """
    row = conn.execute("SELECT notes FROM cities WHERE city_id = ?", (city_id,)).fetchone()
    if row is None:
        raise KeyError(f"Cannot append a note: unknown city_id '{city_id}'")
    prior = row["notes"] or ""
    if note in prior.split("\n"):
        return False
    conn.execute(
        "UPDATE cities SET notes = ? WHERE city_id = ?",
        (f"{prior}\n{note}" if prior else note, city_id),
    )
    conn.commit()
    return True


def add_alias(conn: sqlite3.Connection, alias_slug: str, city_id: str) -> None:
    """Map a legacy filename slug (e.g. 'albany--ny') to a canonical city."""
    conn.execute(
        "INSERT OR IGNORE INTO city_aliases (alias_slug, city_id) VALUES (?, ?)",
        (alias_slug, city_id),
    )
    conn.commit()


def resolve_city(conn: sqlite3.Connection, query: str) -> CityRow | None:
    """
    Resolve a city query string or slug to its catalog row.

    Tries, in order: exact city_id match on the sanitized query, an alias
    match, then a display_name match (case-insensitive).
    """
    slug = sanitize_city_query_str(query)
    row = conn.execute("SELECT * FROM cities WHERE city_id = ?", (slug,)).fetchone()
    if row is None:
        row = conn.execute(
            """SELECT c.* FROM cities c
               JOIN city_aliases a ON a.city_id = c.city_id
               WHERE a.alias_slug = ?""",
            (slug,),
        ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM cities WHERE lower(display_name) = lower(?)", (query.strip(),)
        ).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["enabled"] = bool(d["enabled"])
    return CityRow(**d)


def register_run(
    conn: sqlite3.Connection,
    *,
    city_id: str,
    run_date: date,
    csv_filename: str,
    provider: str = "gsv",
    json_filename: str | None = None,
    is_baseline: bool = False,
    started_at: str | None = None,
    finished_at: str | None = None,
    duration_seconds: float | None = None,
    total_points: int | None = None,
    status_ok: int | None = None,
    status_no_date: int | None = None,
    status_zero_results: int | None = None,
    status_flat_only: int | None = None,
    status_other: int | None = None,
    unique_panos: int | None = None,
    unique_google_panos: int | None = None,
    coverage_rate_pct: float | None = None,
    any_imagery_coverage_rate_pct: float | None = None,
    num_flat_images: int | None = None,
    oldest_capture_date: str | None = None,
    newest_capture_date: str | None = None,
    median_pano_age_years: float | None = None,
    api_requests: int | None = None,
    census_fetched_by: str | None = None,
    census_fetched_at: str | None = None,
    status_out_of_radius: int | None = None,
    query_radius_m: float | None = None,
    total_grid_points: int | None = None,
) -> int:
    """
    Register a completed collection run. Raises sqlite3.IntegrityError if a
    run already exists for (city_id, provider, run_date) or the csv_filename
    is taken.

    Returns the new run_id.
    """
    cur = conn.execute(
        """INSERT INTO runs
           (city_id, provider, run_date, csv_filename, json_filename,
            is_baseline, started_at, finished_at, duration_seconds,
            total_points, status_ok, status_no_date, status_zero_results,
            status_flat_only, status_other, unique_panos, unique_google_panos,
            coverage_rate_pct, any_imagery_coverage_rate_pct, num_flat_images,
            oldest_capture_date, newest_capture_date, median_pano_age_years,
            api_requests, census_fetched_by, census_fetched_at,
            status_out_of_radius, query_radius_m, total_grid_points)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                   ?, ?, ?, ?, ?)""",
        (
            city_id,
            provider,
            run_date.isoformat(),
            csv_filename,
            json_filename,
            int(is_baseline),
            started_at,
            finished_at,
            duration_seconds,
            total_points,
            status_ok,
            status_no_date,
            status_zero_results,
            status_flat_only,
            status_other,
            unique_panos,
            unique_google_panos,
            coverage_rate_pct,
            any_imagery_coverage_rate_pct,
            num_flat_images,
            oldest_capture_date,
            newest_capture_date,
            median_pano_age_years,
            api_requests,
            census_fetched_by,
            census_fetched_at,
            status_out_of_radius,
            query_radius_m,
            total_grid_points,
        ),
    )
    conn.commit()
    return cur.lastrowid


def update_run_json_filename(conn: sqlite3.Connection, run_id: int, json_filename: str) -> None:
    """Record the per-run summary JSON filename after it is generated."""
    conn.execute("UPDATE runs SET json_filename = ? WHERE run_id = ?", (json_filename, run_id))
    conn.commit()


def _row_to_run(row: sqlite3.Row) -> RunRow:
    d = dict(row)
    d["is_baseline"] = bool(d["is_baseline"])
    return RunRow(**d)


def get_latest_run(conn: sqlite3.Connection, city_id: str, provider: str = "gsv") -> RunRow | None:
    """Most recent run for a (city, provider) by run_date, or None."""
    row = conn.execute(
        """SELECT * FROM runs WHERE city_id = ? AND provider = ?
           ORDER BY run_date DESC LIMIT 1""",
        (city_id, provider),
    ).fetchone()
    return _row_to_run(row) if row else None


def get_previous_run(
    conn: sqlite3.Connection, city_id: str, before_date: date, provider: str = "gsv"
) -> RunRow | None:
    """Most recent run strictly before the given date, or None."""
    row = conn.execute(
        """SELECT * FROM runs WHERE city_id = ? AND provider = ?
           AND run_date < ?
           ORDER BY run_date DESC LIMIT 1""",
        (city_id, provider, before_date.isoformat()),
    ).fetchone()
    return _row_to_run(row) if row else None


def run_held_imagery(run: RunRow | None) -> bool:
    """
    Did this run observe ANY imagery? False for None (no run at all).

    Read from every column that can say so rather than one, because the census
    providers fill them differently: ``unique_panos`` counts 360° pictures only
    and ``num_flat_images`` is NULL on rows collected before it existed, while
    the status counts carry any point that matched a picture of either kind.
    Backs the Panoramax collapse guard (issue #407 review): an empty census is
    refused only when the previous run of the same series was positive.
    """
    if run is None:
        return False
    counts = (
        run.unique_panos,
        run.num_flat_images,
        run.status_ok,
        run.status_no_date,
        run.status_flat_only,
    )
    return any((value or 0) > 0 for value in counts)


def street_walk_held_imagery(walk: sqlite3.Row | None) -> bool:
    """
    Did this road walk cover ANY street length? False for None (no walk).

    The walk-series twin of :func:`run_held_imagery`. A walk's own record of
    imagery is street coverage -- it stores no picture count -- so a census
    with pictures that matched no sample reads as not positive here. That is the
    permissive direction: such a series is never refused, only left unguarded.
    """
    if walk is None:
        return False
    keys = ("coverage_pct_by_length", "coverage_pct_by_length_any", "length_km_covered")
    return any((walk[key] or 0) > 0 for key in keys)


def get_runs_for_city(
    conn: sqlite3.Connection, city_id: str, provider: str | None = "gsv"
) -> list[RunRow]:
    """
    Runs for a city, oldest first. provider=None returns runs for all
    providers (used by the aggregate builder, which groups them itself).
    """
    if provider is None:
        rows = conn.execute(
            "SELECT * FROM runs WHERE city_id = ? ORDER BY run_date ASC", (city_id,)
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT * FROM runs WHERE city_id = ? AND provider = ?
               ORDER BY run_date ASC""",
            (city_id, provider),
        ).fetchall()
    return [_row_to_run(r) for r in rows]


def get_all_cities(conn: sqlite3.Connection, enabled_only: bool = False) -> list[CityRow]:
    """All registered cities, ordered by city_id."""
    sql = "SELECT * FROM cities"
    if enabled_only:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY city_id"
    out = []
    for row in conn.execute(sql).fetchall():
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        out.append(CityRow(**d))
    return out


def record_diff(
    conn: sqlite3.Connection,
    *,
    city_id: str,
    from_run_id: int,
    to_run_id: int,
    grid_aligned: bool,
    panos_added: int,
    panos_removed: int,
    panos_persisted: int,
    capture_date_changed: int,
    points_gained_coverage: int | None,
    points_lost_coverage: int | None,
    coverage_delta_pct: float | None,
    detail_filename: str | None,
) -> int:
    """Store a run-to-run diff summary. Idempotent on (from_run, to_run)."""
    cur = conn.execute(
        """INSERT OR REPLACE INTO run_diffs
           (city_id, from_run_id, to_run_id, grid_aligned,
            panos_added, panos_removed, panos_persisted, capture_date_changed,
            points_gained_coverage, points_lost_coverage, coverage_delta_pct,
            detail_filename, computed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            city_id,
            from_run_id,
            to_run_id,
            int(grid_aligned),
            panos_added,
            panos_removed,
            panos_persisted,
            capture_date_changed,
            points_gained_coverage,
            points_lost_coverage,
            coverage_delta_pct,
            detail_filename,
            utc_now_iso(),
        ),
    )
    conn.commit()
    return cur.lastrowid


def update_diff(
    conn: sqlite3.Connection,
    diff_id: int,
    *,
    grid_aligned: bool,
    panos_added: int,
    panos_removed: int,
    panos_persisted: int,
    capture_date_changed: int,
    points_gained_coverage: int | None,
    points_lost_coverage: int | None,
    coverage_delta_pct: float | None,
    detail_filename: str | None,
) -> None:
    """
    Overwrite an existing diff's recomputed columns IN PLACE, keeping its
    ``diff_id`` (issue #245's repair handle, ``scripts/recompute_run_diffs.py``).

    Not ``record_diff``: that is INSERT OR REPLACE on (from_run_id, to_run_id),
    which deletes the row and inserts a new one under a NEW ``diff_id``. The id
    is not cosmetic — ``get_latest_runs_all`` and ``get_diff_for_run`` pick the
    MAX ``diff_id`` per ``to_run_id`` ("the most recently computed comparison
    wins"), so re-recording an OLDER comparison into a run that also has a newer
    one would silently change which baseline the published change blocks
    advertise. A repair must not change which comparison is current.

    ``computed_at`` IS refreshed: the row's numbers were recomputed now, and the
    column records when, not when the pair was first compared. The identity
    columns (city_id, from_run_id, to_run_id) are never touched.

    Raises ``LookupError`` when no row has ``diff_id`` — a repair that updated
    nothing must not read as one that succeeded.
    """
    cur = conn.execute(
        """UPDATE run_diffs SET
             grid_aligned = ?, panos_added = ?, panos_removed = ?, panos_persisted = ?,
             capture_date_changed = ?, points_gained_coverage = ?,
             points_lost_coverage = ?, coverage_delta_pct = ?, detail_filename = ?,
             computed_at = ?
           WHERE diff_id = ?""",
        (
            int(grid_aligned),
            panos_added,
            panos_removed,
            panos_persisted,
            capture_date_changed,
            points_gained_coverage,
            points_lost_coverage,
            coverage_delta_pct,
            detail_filename,
            utc_now_iso(),
            diff_id,
        ),
    )
    if cur.rowcount != 1:
        conn.rollback()
        raise LookupError(f"run_diffs has no row with diff_id {diff_id}")
    conn.commit()


def get_diff_for_run(conn: sqlite3.Connection, to_run_id: int) -> sqlite3.Row | None:
    """The diff whose 'to' side is the given run, or None.

    When a run has been diffed against two predecessors (an earlier run was
    purged and the diff recomputed), the newest ``diff_id`` wins — the same
    explicit choice ``get_latest_runs_all`` makes, so the per-run JSON's
    replayed change block, the aggregate's ``change`` block and the driving
    page cannot advertise different baselines for one run. An unordered
    ``fetchone`` here returned whichever row SQLite scanned first.
    """
    return conn.execute(
        "SELECT * FROM run_diffs WHERE to_run_id = ? ORDER BY diff_id DESC LIMIT 1",
        (to_run_id,),
    ).fetchone()


def get_latest_runs_all(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """
    The latest run of every (city, provider), in one query.

    The aggregate builder walks runs city-by-city because it needs each city's
    full run history; a consumer that only wants the current state of all
    cities would otherwise issue one query per city (1,214 on the production
    catalog, twice over if it also wants diffs). Same "latest row per group"
    shape as ``get_latest_street_walks_all``, with the diff's headline counter
    joined on so callers need no second pass.

    The diff join picks ONE row explicitly. ``run_diffs`` is UNIQUE on
    (from_run_id, to_run_id), not on to_run_id alone, so a run diffed against
    two different predecessors — which is what happens when an earlier run is
    purged and the diff recomputed — matches twice. A bare LEFT JOIN would then
    emit that (city, provider) twice and leave a last-write-wins caller
    advertising whichever baseline SQLite happened to return last. Taking the
    newest ``diff_id`` makes the choice explicit: the most recently computed
    comparison wins.
    """
    return conn.execute(
        """SELECT r.*, d.capture_date_changed, d.coverage_delta_pct,
                  d.panos_added, d.panos_removed, f.run_date AS diff_from_run_date
           FROM runs r
           JOIN (SELECT city_id, provider, MAX(run_date) AS run_date
                 FROM runs GROUP BY city_id, provider) latest
             ON latest.city_id = r.city_id
            AND latest.provider = r.provider
            AND latest.run_date = r.run_date
           LEFT JOIN run_diffs d
             ON d.diff_id = (SELECT MAX(diff_id) FROM run_diffs
                             WHERE to_run_id = r.run_id)
           LEFT JOIN runs f ON f.run_id = d.from_run_id
           ORDER BY r.city_id, r.provider"""
    ).fetchall()


# ── Historical-dates harvests (issue #2) ───────────────────────────────────


def register_history_harvest(
    conn: sqlite3.Connection,
    *,
    city_id: str,
    harvest_date: date,
    csv_filename: str,
    provider: str = "gsv",
    grid_points_queried: int | None = None,
    unique_panos: int | None = None,
    oldest_capture_date: str | None = None,
    newest_capture_date: str | None = None,
    api_requests: int | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
) -> int:
    """
    Catalog a completed historical-dates harvest. Idempotent on the filename
    and on (city_id, provider, harvest_date): re-harvesting the same city on the
    same day replaces the prior row rather than erroring, since a harvest is a
    full re-census, not an incremental append.

    Returns the harvest_id.
    """
    conn.execute(
        """INSERT INTO history_harvests
           (city_id, provider, harvest_date, csv_filename, grid_points_queried,
            unique_panos, oldest_capture_date, newest_capture_date,
            api_requests, started_at, finished_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(city_id, provider, harvest_date) DO UPDATE SET
             csv_filename = excluded.csv_filename,
             grid_points_queried = excluded.grid_points_queried,
             unique_panos = excluded.unique_panos,
             oldest_capture_date = excluded.oldest_capture_date,
             newest_capture_date = excluded.newest_capture_date,
             api_requests = excluded.api_requests,
             started_at = excluded.started_at,
             finished_at = excluded.finished_at""",
        (
            city_id,
            provider,
            harvest_date.isoformat(),
            csv_filename,
            grid_points_queried,
            unique_panos,
            oldest_capture_date,
            newest_capture_date,
            api_requests,
            started_at,
            finished_at,
        ),
    )
    conn.commit()
    row = conn.execute(
        """SELECT harvest_id FROM history_harvests
           WHERE city_id = ? AND provider = ? AND harvest_date = ?""",
        (city_id, provider, harvest_date.isoformat()),
    ).fetchone()
    return row["harvest_id"]


def get_latest_history_harvest(
    conn: sqlite3.Connection, city_id: str, provider: str = "gsv"
) -> sqlite3.Row | None:
    """Most recent history harvest for a (city, provider), or None."""
    return conn.execute(
        """SELECT * FROM history_harvests
           WHERE city_id = ? AND provider = ?
           ORDER BY harvest_date DESC LIMIT 1""",
        (city_id, provider),
    ).fetchone()


def get_latest_history_harvests_all(
    conn: sqlite3.Connection,
) -> dict[tuple[str, str], sqlite3.Row]:
    """The newest history harvest of every (city, provider), keyed by that pair.

    One query for the whole catalog, for the aggregate builder (issue #109):
    the same reason as ``get_channel_exclusions_all`` -- 1,200 point lookups
    is the shape that makes a nightly tail slow. "Newest" is the same rule as
    ``get_latest_history_harvest``: the greatest ``harvest_date``, which
    ``UNIQUE (city_id, provider, harvest_date)`` makes unambiguous.
    """
    rows = conn.execute(
        """SELECT h.* FROM history_harvests h
           WHERE h.harvest_date = (SELECT MAX(harvest_date) FROM history_harvests
                                   WHERE city_id = h.city_id AND provider = h.provider)
           ORDER BY h.city_id, h.provider"""
    ).fetchall()
    return {(row["city_id"], row["provider"]): row for row in rows}


def get_history_harvests(conn: sqlite3.Connection, city_id: str | None = None) -> list[sqlite3.Row]:
    """Every history harvest row, oldest first -- or one city's, given ``city_id``.

    For ``scripts/backfill_history_json.py`` (issue #109), which summarizes
    every harvest on disk, not only the latest one the aggregate points at.
    """
    if city_id is None:
        return conn.execute(
            "SELECT * FROM history_harvests ORDER BY harvest_date, city_id, provider"
        ).fetchall()
    return conn.execute(
        """SELECT * FROM history_harvests WHERE city_id = ?
           ORDER BY harvest_date, provider""",
        (city_id,),
    ).fetchall()


# ── Frozen OSM street networks (issue #103) ────────────────────────────────


def register_street_network(
    conn: sqlite3.Connection,
    *,
    city_id: str,
    graphml_filename: str,
    network_type: str = "drive",
    node_count: int | None = None,
    edge_count: int | None = None,
    osmnx_version: str | None = None,
    fetched_at: str | None = None,
) -> int:
    """
    Catalog a city's frozen OSM street network. Idempotent on
    (city_id, network_type): a --refresh re-fetch replaces the prior row
    (counts, osmnx version, fetched_at) rather than erroring — the network is
    a frozen asset with replace-on-refresh semantics, not a history.

    ``fetched_at`` defaults to now — the collector calls this right after the
    download — but a caller cataloging a network fetched elsewhere (the bundle
    importer, issue #330) passes the original, since it is when the OSM
    snapshot was taken, not when this row was written.

    Returns the network_id.
    """
    conn.execute(
        """INSERT INTO street_networks
           (city_id, network_type, graphml_filename, node_count, edge_count,
            osmnx_version, fetched_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(city_id, network_type) DO UPDATE SET
             graphml_filename = excluded.graphml_filename,
             node_count = excluded.node_count,
             edge_count = excluded.edge_count,
             osmnx_version = excluded.osmnx_version,
             fetched_at = excluded.fetched_at""",
        (
            city_id,
            network_type,
            graphml_filename,
            node_count,
            edge_count,
            osmnx_version,
            fetched_at or utc_now_iso(),
        ),
    )
    conn.commit()
    row = conn.execute(
        """SELECT network_id FROM street_networks
           WHERE city_id = ? AND network_type = ?""",
        (city_id, network_type),
    ).fetchone()
    return row["network_id"]


def get_street_network(
    conn: sqlite3.Connection, city_id: str, network_type: str = "drive"
) -> sqlite3.Row | None:
    """The city's frozen street network of the given type, or None."""
    return conn.execute(
        """SELECT * FROM street_networks
           WHERE city_id = ? AND network_type = ?""",
        (city_id, network_type),
    ).fetchone()


# ── Road-walk street-coverage collection runs (issue #99) ──────────────────

# Mirrors of best_area.DEFINITION and best_area.STATUSES. The statistic is
# defined in streetscape_street_analyzer/best_area.py, which this package never
# imports; tests/test_db.py fails if either side moves alone.
BEST_AREA_DEFINITION = 1
BEST_AREA_STATUSES = ("found", "below_threshold", "no_urban_area")

_BEST_AREA_PREFIX = "best_area_"
# The figures a found square may lack: it has no dated, or no covered, street.
_BEST_AREA_NULLABLE = {
    "best_area_median_age_years",
    "best_area_fresh_pct",
    "best_area_dated_pct",
}


def _is_best_area_figure(column: str, value: Any) -> bool:
    """Whether ``value`` may stand in ``column`` of a ``found`` block."""
    if value is None:
        return column in _BEST_AREA_NULLABLE
    if column == "best_area_capped":
        return isinstance(value, bool)
    if isinstance(value, int):
        # SQLite's integer range, and math.isfinite overflows on a far larger one.
        return not isinstance(value, bool) and -(2**63) <= value < 2**63
    return isinstance(value, float) and math.isfinite(value)


def best_area_columns(block: dict | None) -> dict[str, Any]:
    """
    The ``best_area_*`` column values for a coverage artifact's
    ``metadata.best_area`` block (issue #493). ``None`` (not computed) is NULL
    in every column. Raises ValueError, and nothing else, on a malformed block,
    which must not become a row that reads as computed: an unknown status, a
    ``found`` block with a figure missing or not a number, or another status
    that carries a figure.

    ``definition`` and ``bounds`` have no column: they stay in the artifact.

    Example:
        >>> best_area_columns({"status": "no_urban_area"})["best_area_status"]
        'no_urban_area'
    """
    if block is None:
        return dict.fromkeys(_V24_STREET_WALK_COLUMNS)
    if not isinstance(block, dict) or block.get("status") not in BEST_AREA_STATUSES:
        raise ValueError(f"not a best_area block: {block!r}")
    columns = {c: block.get(c.removeprefix(_BEST_AREA_PREFIX)) for c in _V24_STREET_WALK_COLUMNS}
    found = block["status"] == "found"
    bad = [
        c
        for c, v in columns.items()
        if c != "best_area_status" and not (_is_best_area_figure(c, v) if found else v is None)
    ]
    if bad:
        raise ValueError(f"not a best_area block (bad {', '.join(bad)}): {block!r}")
    if found:
        columns["best_area_capped"] = int(columns["best_area_capped"])
    return columns


def best_area_block_from_row(row: sqlite3.Row) -> dict[str, Any] | None:
    """
    The inverse of `best_area_columns`: a ``street_walks`` row's best-area
    block, or None when it was never computed. A status other than ``found``
    yields ``{"status": ...}`` alone, as in the artifact.
    """
    status = row["best_area_status"]
    if status is None:
        return None
    if status != "found":
        return {"status": status}
    block = {c.removeprefix(_BEST_AREA_PREFIX): row[c] for c in _V24_STREET_WALK_COLUMNS}
    block["capped"] = bool(block["capped"])
    return block


def register_street_walk(
    conn: sqlite3.Connection,
    *,
    city_id: str,
    run_date: date,
    csv_filename: str,
    provider: str = "gsv",
    coverage_filename: str | None = None,
    network_type: str = "drive",
    spacing_m: float | None = None,
    match_dist_m: float | None = None,
    sample_points: int | None = None,
    edges_total: int | None = None,
    edges_fully_covered: int | None = None,
    mean_edge_coverage: float | None = None,
    coverage_pct_by_length: float | None = None,
    coverage_pct_by_length_any: float | None = None,
    coverage_by_highway: str | None = None,
    length_km: float | None = None,
    length_km_covered: float | None = None,
    length_km_covered_any: float | None = None,
    median_covered_age_years: float | None = None,
    best_area: dict | None = None,
    api_requests: int | None = None,
    census_fetched_by: str | None = None,
    census_fetched_at: str | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
) -> int:
    """
    Catalog a completed road-walk collection. Idempotent on the filename and on
    (city_id, provider, network_type, run_date): re-collecting the same
    city/provider/network on the same day replaces the prior row rather than
    erroring (a road-walk is a full re-census of the frozen network, not an
    incremental append). network_type is part of the key because 'drive' and
    'all_public' are different networks that can be walked on the same night —
    without it the second walk would silently overwrite the first's row.

    ``best_area`` is the coverage artifact's ``metadata.best_area`` block, or
    None when it was not computed (`best_area_columns`).

    Returns the walk_id.
    """
    best_area_values = best_area_columns(best_area)
    best_area_names = ", ".join(best_area_values)
    best_area_updates = ",\n             ".join(f"{c} = excluded.{c}" for c in best_area_values)
    conn.execute(
        f"""INSERT INTO street_walks
           (city_id, provider, run_date, csv_filename, coverage_filename,
            network_type, spacing_m, match_dist_m, sample_points, edges_total,
            edges_fully_covered, mean_edge_coverage, coverage_pct_by_length,
            coverage_pct_by_length_any, coverage_by_highway, length_km,
            length_km_covered, length_km_covered_any, median_covered_age_years,
            api_requests, census_fetched_by, census_fetched_at,
            started_at, finished_at, {best_area_names})
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                   {", ".join("?" * len(best_area_values))})
           ON CONFLICT(city_id, provider, network_type, run_date) DO UPDATE SET
             csv_filename = excluded.csv_filename,
             coverage_filename = excluded.coverage_filename,
             spacing_m = excluded.spacing_m,
             match_dist_m = excluded.match_dist_m,
             sample_points = excluded.sample_points,
             edges_total = excluded.edges_total,
             edges_fully_covered = excluded.edges_fully_covered,
             mean_edge_coverage = excluded.mean_edge_coverage,
             coverage_pct_by_length = excluded.coverage_pct_by_length,
             coverage_pct_by_length_any = excluded.coverage_pct_by_length_any,
             coverage_by_highway = excluded.coverage_by_highway,
             length_km = excluded.length_km,
             length_km_covered = excluded.length_km_covered,
             length_km_covered_any = excluded.length_km_covered_any,
             median_covered_age_years = excluded.median_covered_age_years,
             api_requests = excluded.api_requests,
             census_fetched_by = excluded.census_fetched_by,
             census_fetched_at = excluded.census_fetched_at,
             started_at = excluded.started_at,
             finished_at = excluded.finished_at,
             {best_area_updates}""",
        (
            city_id,
            provider,
            run_date.isoformat(),
            csv_filename,
            coverage_filename,
            network_type,
            spacing_m,
            match_dist_m,
            sample_points,
            edges_total,
            edges_fully_covered,
            mean_edge_coverage,
            coverage_pct_by_length,
            coverage_pct_by_length_any,
            coverage_by_highway,
            length_km,
            length_km_covered,
            length_km_covered_any,
            median_covered_age_years,
            api_requests,
            census_fetched_by,
            census_fetched_at,
            started_at,
            finished_at,
            *best_area_values.values(),
        ),
    )
    conn.commit()
    row = conn.execute(
        """SELECT walk_id FROM street_walks
           WHERE city_id = ? AND provider = ? AND network_type = ? AND run_date = ?""",
        (city_id, provider, network_type, run_date.isoformat()),
    ).fetchone()
    return row["walk_id"]


def get_latest_street_walk(
    conn: sqlite3.Connection,
    city_id: str,
    provider: str = "gsv",
    network_type: str = "drive",
) -> sqlite3.Row | None:
    """Most recent road-walk collection for a (city, provider, network), or None.

    network_type defaults to 'drive' — the original and still-scheduled network
    — so callers that predate the broader networks keep their exact behaviour.
    """
    return conn.execute(
        """SELECT * FROM street_walks
           WHERE city_id = ? AND provider = ? AND network_type = ?
           ORDER BY run_date DESC LIMIT 1""",
        (city_id, provider, network_type),
    ).fetchone()


def get_latest_street_walks_all(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """
    The most recent road-walk collection for every (city_id, provider,
    network_type) that has one, ordered by city, provider, then network type
    DESCENDING. Backs the published ``streetwalks.json.gz`` manifest (issue
    #155).

    network_type is part of the grouping, not filtered out: a city may have both
    a 'drive' walk and a broader 'all_public' one, and collapsing them would
    advertise whichever the JOIN happened to pick. The frontend selects by
    network type (defaulting to 'drive'), so the manifest must carry both.

    The DESCENDING network order is deliberate. ``data/`` and ``www/`` publish
    by separate mechanisms, and the collector regenerates this manifest on its
    own, so a browser can hold a cached pre-network-type ``streetscape-utils.js``
    whose lookup takes the FIRST entry matching (city, provider). Descending
    puts 'drive' — the scheduled series, and what every such client has always
    rendered — ahead of 'all_public' ('a' < 'd'), so a stale client degrades to
    the right walk instead of silently switching street-km denominators.
    """
    return conn.execute(
        """SELECT sw.* FROM street_walks sw
           JOIN (
               SELECT city_id, provider, network_type, MAX(run_date) AS max_date
               FROM street_walks
               GROUP BY city_id, provider, network_type
           ) latest
             ON sw.city_id = latest.city_id
            AND sw.provider = latest.provider
            AND sw.network_type = latest.network_type
            AND sw.run_date = latest.max_date
           ORDER BY sw.city_id, sw.provider, sw.network_type DESC""",
    ).fetchall()


def walks_without_best_area(conn: sqlite3.Connection, run_date: str) -> set[int]:
    """``walk_id`` of the walks dated ``run_date`` that have a coverage artifact
    but no best-area status (issue #493). The collector catalogs a walk whose
    best-area computation raised, so this is how a batch reports it. Scoped to
    one date because every walk from before schema v24 is NULL until it is
    backfilled; the ids let a batch subtract those that were there when it
    started (an earlier batch of the same UTC date, or a pre-v24 one).
    """
    rows = conn.execute(
        """SELECT walk_id FROM street_walks
           WHERE run_date = ? AND best_area_status IS NULL
             AND coverage_filename IS NOT NULL""",
        (run_date,),
    ).fetchall()
    return {row[0] for row in rows}


# ── Road-walk diffs (issue #101) ───────────────────────────────────────────


def get_previous_street_walk(
    conn: sqlite3.Connection,
    city_id: str,
    before_date: date,
    provider: str = "gsv",
    network_type: str = "drive",
) -> sqlite3.Row | None:
    """Most recent walk of the same series strictly before the date, or None.

    The series identity is (city, provider, network_type) — the street_walks
    UNIQUE key minus the date. Spacing and match-distance are deliberately NOT
    filtered here: the caller gates on them so a changed sample frame diffs
    against nothing, rather than silently reaching past the immediate
    predecessor to an older same-frame walk (the same_grid_geometry gate
    semantics of the grid pipeline).
    """
    return conn.execute(
        """SELECT * FROM street_walks
           WHERE city_id = ? AND provider = ? AND network_type = ?
             AND run_date < ?
           ORDER BY run_date DESC LIMIT 1""",
        (city_id, provider, network_type, before_date.isoformat()),
    ).fetchone()


def record_street_walk_diff(
    conn: sqlite3.Connection,
    *,
    city_id: str,
    from_walk_id: int,
    to_walk_id: int,
    edges_aligned: int,
    edges_added: int,
    edges_removed: int,
    edges_gained_coverage: int,
    edges_lost_coverage: int,
    coverage_fraction_changed: int,
    nearest_pano_date_changed: int,
    edges_fully_covered_delta: int | None,
    coverage_pct_by_length_delta: float | None,
    coverage_pct_by_length_any_delta: float | None,
    detail_filename: str | None,
) -> int:
    """Store a walk-to-walk diff summary. Idempotent on (from_walk, to_walk)."""
    cur = conn.execute(
        """INSERT OR REPLACE INTO street_walk_diffs
           (city_id, from_walk_id, to_walk_id, edges_aligned,
            edges_added, edges_removed, edges_gained_coverage,
            edges_lost_coverage, coverage_fraction_changed,
            nearest_pano_date_changed, edges_fully_covered_delta,
            coverage_pct_by_length_delta, coverage_pct_by_length_any_delta,
            detail_filename, computed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            city_id,
            from_walk_id,
            to_walk_id,
            edges_aligned,
            edges_added,
            edges_removed,
            edges_gained_coverage,
            edges_lost_coverage,
            coverage_fraction_changed,
            nearest_pano_date_changed,
            edges_fully_covered_delta,
            coverage_pct_by_length_delta,
            coverage_pct_by_length_any_delta,
            detail_filename,
            utc_now_iso(),
        ),
    )
    conn.commit()
    return cur.lastrowid


def get_walk_diff_for_walk(conn: sqlite3.Connection, to_walk_id: int) -> sqlite3.Row | None:
    """The diff whose 'to' side is the given walk, or None.

    Joins the from-walk to expose its run_date as ``from_run_date``, so the
    manifest can state the comparison span without a second query.
    """
    return conn.execute(
        """SELECT d.*, fw.run_date AS from_run_date
           FROM street_walk_diffs d
           JOIN street_walks fw ON fw.walk_id = d.from_walk_id
           WHERE d.to_walk_id = ?""",
        (to_walk_id,),
    ).fetchone()


def delete_walk_diff_for_walk(conn: sqlite3.Connection, to_walk_id: int) -> list[str]:
    """Drop any recorded diff whose 'to' side is the given walk, returning the
    detail filenames the deleted rows pointed at (NULL ``detail_filename``
    omitted).

    A same-day re-collection replaces the walk's street_walks row in place
    (the register upsert keeps walk_id), so a diff recorded against the
    replaced artifact is stale the moment the walk is re-registered. The
    orchestrator clears it before deciding whether a fresh diff is possible;
    a no-op returning ``[]`` when no diff exists (every nightly walk).

    The names are returned because this function touches no files, and the
    row is the only durable record of which published file it vouched for
    (issue #265): the caller deletes exactly those files. Removing by the
    row's own pointer is what stays correct if the walk's predecessor has
    changed since the diff was recorded — a name re-derived from TODAY's
    predecessor would miss the file the old row named.
    """
    rows = conn.execute(
        "SELECT detail_filename FROM street_walk_diffs WHERE to_walk_id = ?", (to_walk_id,)
    ).fetchall()
    conn.execute("DELETE FROM street_walk_diffs WHERE to_walk_id = ?", (to_walk_id,))
    conn.commit()
    return [row["detail_filename"] for row in rows if row["detail_filename"]]


# Which UTC dates of api_usage the v16 backfill seeds from: today and
# yesterday. Two, because a rolling 24 h window read at any time of day can
# reach back into yesterday's UTC date and no further.
_HOST_USAGE_BACKFILL_DAYS = 2


def _migrate_v15_to_v16(conn: sqlite3.Connection) -> None:
    """Create ``host_usage`` and seed it from recent ``api_usage`` (v16, issue #385).

    Creates the table itself rather than leaving it to ``_SCHEMA``, because the
    migration chain runs BEFORE ``executescript(_SCHEMA)`` and the backfill
    needs somewhere to write.

    **Why a backfill at all:** without one, the first night after deploy reads
    an empty window and is ungated -- the rolling host budget would start
    counting from zero on precisely the night after whatever burst prompted it.
    So every ``api_usage`` row of a channel in ``CHANNEL_METERED_HOST`` whose
    ``usage_date`` is today or yesterday (UTC, from ``clock.snapshot_date_today``)
    becomes one ``host_usage`` row.

    **Stamped CONSERVATIVELY, at the latest instant the spend can have
    happened:** ``min(23:59:59 UTC of its usage_date, the migration's own
    clock)``. The daily row cannot say when inside its date the requests were
    made, and the stamp decides when they LEAVE the window, so every other
    choice under-counts some real spend. Noon was the first choice and the
    wrong one: prod's night runs ~09:00-21:00 UTC, so most of a night's spend
    lands after noon, and a noon stamp released it at 12:00 UTC the next day --
    three hours into the very night the backfill exists to protect -- while
    ~3/4 of that spend was still inside the true 24 h.

    The cost of the late stamp is fail-closed and bounded: yesterday's spend
    stays in the window until 23:59:59 UTC today, and today's (at most) until
    the migration's clock plus 24 h, so the first night after deploy may defer
    up to one night more than a timestamped ledger would have. That is the
    direction a staging guard should err in; it never ages out EARLIER than the
    real spend would have.

    gsv/gsv_streets rows are never backfilled -- they are not in the metered
    map, because Google meters by project, not by IP.

    Idempotent and race-safe: the empty-table check and the inserts share one
    ``BEGIN IMMEDIATE`` transaction, so two processes connecting to a v15
    catalog at once cannot both find the table empty and double-seed it (the
    second waits on the write lock, then finds the first's rows). A catalog
    interrupted after the create, or a hand re-run, seeds nothing either.
    """
    # Lazy for the reason add_api_usage's is: see there.
    from .download_common import CHANNEL_METERED_HOST

    conn.executescript(_HOST_USAGE_DDL)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM host_usage LIMIT 1").fetchone() is not None:
            conn.rollback()
            return
        has_api_usage = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'api_usage'"
        ).fetchone()
        if has_api_usage is None:
            conn.rollback()
            return
        now = clock.utc_now()
        today = clock.snapshot_date_today()
        since = today - timedelta(days=_HOST_USAGE_BACKFILL_DAYS - 1)
        rows = conn.execute(
            "SELECT usage_date, provider, requests FROM api_usage WHERE usage_date >= ?",
            (since.isoformat(),),
        ).fetchall()
        seeded = 0
        for usage_date, provider, requests in rows:
            host = CHANNEL_METERED_HOST.get(provider)
            if host is None or not requests or requests <= 0:
                continue
            end_of_date = datetime.combine(
                date.fromisoformat(usage_date), time(23, 59, 59), tzinfo=UTC
            )
            conn.execute(
                "INSERT INTO host_usage (recorded_at, host, provider, requests) "
                "VALUES (?, ?, ?, ?)",
                (_utc_iso(min(end_of_date, now)), host, provider, requests),
            )
            seeded += 1
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    logger.info(f"Migrating catalog schema v15 -> v16 (host_usage, {seeded} row(s) backfilled)")


# ── API budget ledger ──────────────────────────────────────────────────────


def add_api_usage(
    conn: sqlite3.Connection,
    usage_date: date,
    n: int,
    provider: str = "gsv",
    *,
    meter_host: bool = True,
) -> None:
    """Add n requests to the given (date, provider) ledger row.

    Also THE write seam of the per-host rolling ledger (issue #385): when
    ``meter_host`` is true, ``provider`` is in
    ``download_common.CHANNEL_METERED_HOST`` and ``n > 0``, one ``host_usage``
    row is stamped ``_utc_iso(clock.utc_now())`` beside the daily one. One seam, so
    no call site -- the grid CLI, the road walk, the Panoramax screen -- can
    forget it, and config-independent, so the ledger is complete whatever the
    ``[hosts.*]`` budgets say.

    ``meter_host=False`` is for spend that did NOT come from this machine's IP:
    ``bundle_import`` lands a laptop's ledger, and charging it to this host's
    rolling window would defer tonight's work over requests another address
    made.
    """
    # Imported here, not at module level, only to keep db's own module-level
    # imports what they were before #385 (stdlib, clock, naming) and to keep a
    # db -> download_common edge out of the import graph, where a future import
    # the other way would make it a cycle. It buys no independence from numpy:
    # the package __init__ imports download_gsv, so any submodule import loads
    # the full stack regardless.
    from .download_common import CHANNEL_METERED_HOST

    conn.execute(
        """INSERT INTO api_usage (usage_date, provider, requests)
           VALUES (?, ?, ?)
           ON CONFLICT(usage_date, provider)
           DO UPDATE SET requests = requests + ?""",
        (usage_date.isoformat(), provider, n, n),
    )
    host = CHANNEL_METERED_HOST.get(provider)
    if meter_host and host is not None and n > 0:
        conn.execute(
            "INSERT INTO host_usage (recorded_at, host, provider, requests) VALUES (?, ?, ?, ?)",
            (_utc_iso(clock.utc_now()), host, provider, n),
        )
    conn.commit()


def _utc_iso(when: datetime) -> str:
    """``when`` as the UTC ISO string ``host_usage.recorded_at`` is compared in.

    Refuses a naive datetime rather than guessing its zone: the comparison is
    lexical, and a naive string sorts as if it were UTC whatever it meant.
    """
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError(f"host_usage windows need an aware datetime, got naive {when!r}")
    return when.astimezone(UTC).isoformat()


def get_host_usage(conn: sqlite3.Connection, host: str, since: datetime) -> int:
    """Requests recorded against per-IP ``host`` at or after ``since`` (issue #385).

    INCLUSIVE at ``since``: a row stamped exactly ``now - 24h`` still counts,
    one a second earlier does not. Every channel on the host is summed -- the
    whole point is that the two Mapillary channels share one IP and one CDN.
    """
    row = conn.execute(
        "SELECT COALESCE(SUM(requests), 0) FROM host_usage WHERE host = ? AND recorded_at >= ?",
        (host, _utc_iso(since)),
    ).fetchone()
    return int(row[0])


def get_host_usage_rows(
    conn: sqlite3.Connection, host: str, since: datetime
) -> list[tuple[datetime, int]]:
    """``host``'s ``(recorded_at, requests)`` rows at or after ``since``, ascending.

    The rows :func:`get_host_usage` sums, INCLUSIVE at ``since`` like it, for a
    caller that needs to know WHEN each leaves the window (issue #497).
    """
    rows = conn.execute(
        "SELECT recorded_at, requests FROM host_usage "
        "WHERE host = ? AND recorded_at >= ? ORDER BY recorded_at, rowid",
        (host, _utc_iso(since)),
    ).fetchall()
    return [(datetime.fromisoformat(row[0]), int(row[1])) for row in rows]


# The two verdicts host_refusals holds (issue #444); its CHECK constraint names
# the same pair.
HOST_REFUSED = "refused"
HOST_CLEARED = "cleared"


def record_host_verdict(
    conn: sqlite3.Connection,
    host: str,
    verdict: str,
    *,
    source: str,
    channel: str | None = None,
    city_id: str | None = None,
    exit_code: int | None = None,
    detail: str | None = None,
    at: datetime | None = None,
) -> None:
    """Record one per-IP host verdict in ``host_refusals`` and commit (issue #444).

    ``verdict`` is :data:`HOST_REFUSED` or :data:`HOST_CLEARED`. ``at``
    defaults to now (UTC, through ``clock``). ``requests_before`` is filled
    here from ``host_usage`` over the 24 h before ``at``, or left NULL for a
    host no channel's ledger meters. Example::

        record_host_verdict(conn, "mapillary_tiles", HOST_REFUSED,
                            source="run-due", channel="mapillary",
                            city_id="carlsbad--california--united-states",
                            exit_code=75, detail="exited 75 (...)")
    """
    if verdict not in (HOST_REFUSED, HOST_CLEARED):
        raise ValueError(f"verdict must be {HOST_REFUSED!r} or {HOST_CLEARED!r}, not {verdict!r}")
    at = clock.utc_now() if at is None else at
    from .download_common import CHANNEL_METERED_HOST

    requests_before = (
        get_host_usage(conn, host, at - timedelta(hours=24))
        if host in set(CHANNEL_METERED_HOST.values())
        else None
    )
    conn.execute(
        """INSERT INTO host_refusals
           (recorded_at, host, verdict, source, channel, city_id, exit_code, detail,
            requests_before)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            _utc_iso(at),
            host,
            verdict,
            source,
            channel,
            city_id,
            exit_code,
            detail,
            requests_before,
        ),
    )
    conn.commit()


def newest_host_verdict(
    conn: sqlite3.Connection, host: str, verdict: str, *, before: datetime | None = None
) -> sqlite3.Row | None:
    """The newest ``host_refusals`` row for ``host`` with ``verdict``, or None (issue #444).

    ``before`` (exclusive) limits it to rows recorded before that instant --
    how a night asks about refusals from BEFORE it started.
    """
    sql = "SELECT * FROM host_refusals WHERE host = ? AND verdict = ?"
    params: list[Any] = [host, verdict]
    if before is not None:
        sql += " AND recorded_at < ?"
        params.append(_utc_iso(before))
    return conn.execute(sql + " ORDER BY recorded_at DESC, id DESC LIMIT 1", params).fetchone()


def host_verdict_hosts(conn: sqlite3.Connection) -> list[str]:
    """Every host ``host_refusals`` holds a row for, sorted (issue #444)."""
    return [r[0] for r in conn.execute("SELECT DISTINCT host FROM host_refusals ORDER BY host")]


def record_early_refresh(
    conn: sqlite3.Connection,
    city_id: str,
    channel: str,
    run_date: date,
    *,
    prior_success_at: str,
    floor_days: int,
    network_type: str | None = None,
) -> None:
    """Record that ``channel``'s ``run_date`` collection of a city was an early refresh (#404).

    ``channel`` is a scheduler channel name (``gsv_streets``, not ``gsv``) and
    ``network_type`` is set for a walk channel only. Written by ``run-due``'s
    fill phase after the channel succeeded. Idempotent on the key, so a second
    write for the same night replaces the first.
    """
    conn.execute(
        """INSERT OR REPLACE INTO early_refreshes
           (city_id, channel, run_date, network_type, prior_success_at, floor_days,
            recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            city_id,
            channel,
            run_date.isoformat(),
            network_type,
            prior_success_at,
            floor_days,
            utc_now_iso(),
        ),
    )
    conn.commit()


def get_early_refresh_keys(conn: sqlite3.Connection) -> set[tuple[str, str, str]]:
    """Every early refresh as ``(city_id, channel, run_date)`` (issue #404).

    One query for the catalog, for the aggregate builder, which marks each
    matching GRID run in ``cities.json.gz`` (a grid channel's name is its
    ``runs.provider``; a walk channel's rows match no run).
    """
    return {
        (row["city_id"], row["channel"], row["run_date"])
        for row in conn.execute("SELECT city_id, channel, run_date FROM early_refreshes")
    }


def record_fill_attempt(conn: sqlite3.Connection, city_id: str, run_date: date) -> None:
    """Record that the fill attempted ``city_id`` on ``run_date`` (issue #404); idempotent."""
    conn.execute(
        "INSERT OR IGNORE INTO fill_attempts (city_id, run_date) VALUES (?, ?)",
        (city_id, run_date.isoformat()),
    )
    conn.commit()


def prune_fill_attempts(conn: sqlite3.Connection, before: date) -> int:
    """Delete fill attempts dated before ``before``; return the count (issue #404).

    An attempt only matters while the channel it left a checkpoint on is not
    yet due (past that the due path resumes it), so the fill prunes everything
    older than ``cycle_days - grace_days`` days as it starts (issue #508).
    """
    cur = conn.execute("DELETE FROM fill_attempts WHERE run_date < ?", (before.isoformat(),))
    conn.commit()
    return cur.rowcount


def get_recent_fill_attempt_city_ids(conn: sqlite3.Connection, since: date) -> set[str]:
    """Cities the fill attempted on or after ``since`` (issue #404).

    The candidates for an ORPHANED fill checkpoint: the fill attempted the
    city, one of its resumable channels paused, and that channel is not due,
    so nothing but the fill resumes it.
    """
    return {
        row["city_id"]
        for row in conn.execute(
            "SELECT DISTINCT city_id FROM fill_attempts WHERE run_date >= ?",
            (since.isoformat(),),
        )
    }


def delete_early_refresh_for_run(conn: sqlite3.Connection, run_id: int) -> int:
    """Drop the early-refresh mark of the grid run ``run_id``, if it has one (#404).

    For the scripts that DELETE a run: a mark left behind would point at a run
    that no longer exists, and a re-collection on the same date would inherit
    it. Call BEFORE deleting the run (the key is read off it). Does not commit;
    the caller's transaction does.
    """
    row = conn.execute(
        "SELECT city_id, provider, run_date FROM runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    if row is None:
        return 0
    cur = conn.execute(
        "DELETE FROM early_refreshes WHERE city_id = ? AND channel = ? AND run_date = ?",
        (row["city_id"], row["provider"], row["run_date"]),
    )
    return cur.rowcount


def get_fill_candidates(
    conn: sqlite3.Connection,
    *,
    today: date,
    channels: Sequence[str],
    default_membership: dict[str, bool],
    fill_min_days: int,
    due_threshold_days: int,
    ran_since: str | None = None,
    ran_tonight: dict[str, Collection[str]] | None = None,
) -> list[tuple[CityRow, dict[str, str]]]:
    """Cities ``run-due``'s fill phase may refresh early, and the channels it would run (#404).

    The fill ALIGNS a city: it runs every channel the city is a member of
    (``channels`` is every enabled channel, opt-in ones included) on one UTC
    date. A channel that already ran tonight is on that date already and is
    left out of the run: live, one that succeeded at or after ``ran_since``
    (the batch start); in the dry run, the city's channels in ``ran_tonight``
    (tonight's due slate, assumed to succeed). Every OTHER member channel must
    have succeeded before, at least ``fill_min_days`` ago (the floor) and
    under ``due_threshold_days`` (``cycle_days - grace_days``) ago -- a due
    or never-collected channel belongs to the due phase (a late opt-in
    enrolment is caught up there, through the bounded hoist, and the fill then
    finishes the city's other channels the same night). One channel short of
    the floor skips the city whole.

    No consecutive failure since its last success, and no crawl hold (#508):
    on a DEFAULT channel either skips the city, so the fill adds at most one failure per channel between
    successes and can never quarantine it. On an OPT-IN channel it drops only
    that channel from the run -- a failing KartaView must not freeze the city
    out of the fill for good -- and the scheduler reports it as a blocked
    realignment.

    Returns ``(city, {channel to run: last_success_at})``, ordered:

    1. a city PARTLY collected tonight first: its fresh channel will be under
       the floor tomorrow, so tonight is its one chance to be aligned;
    2. then by the day of the oldest last success among the channels to run;
    3. then MISALIGNED before aligned (member channels on different days);
    4. then ``city_id``.
    """
    if not channels:
        return []
    states: dict[str, dict[str, sqlite3.Row]] = {}
    marks = ",".join("?" for _ in channels)
    for row in conn.execute(
        f"""SELECT city_id, provider, member, last_success_at, consecutive_failures,
                   crawl_hold, julianday(?) - julianday(last_success_at) AS age_days
            FROM schedule_state WHERE provider IN ({marks})""",
        (today.isoformat(), *channels),
    ):
        states.setdefault(row["city_id"], {})[row["provider"]] = row
    ranked = []
    for city in get_all_cities(conn, enabled_only=True):
        rows = states.get(city.city_id, {})
        assumed = set((ran_tonight or {}).get(city.city_id, ()))
        days: set[str | None] = set()
        to_run: dict[str, str] = {}
        partial = False
        ok = True
        for channel in channels:
            row = rows.get(channel)
            member = row["member"] if row is not None else None
            if (default_membership[channel] if member is None else member) != 1:
                continue
            last = row["last_success_at"] if row is not None else None
            if channel in assumed or (
                last is not None and ran_since is not None and last >= ran_since
            ):
                days.add(today.isoformat())
                partial = True
                continue  # already collected tonight: on tonight's date
            days.add(last[:10] if last else None)
            # A HELD crawl (issue #508) is treated exactly as a failing one: it
            # is not to be launched until an operator releases it.
            if row is not None and (row["consecutive_failures"] > 0 or row["crawl_hold"]):
                if default_membership[channel]:
                    ok = False
                    break
                continue  # a failing opt-in channel: dropped, reported by the caller
            if last is None or not (fill_min_days <= row["age_days"] < due_threshold_days):
                ok = False
                break
            to_run[channel] = last
        if not ok or not to_run:
            continue
        stale = min(v[:10] for v in to_run.values())
        ranked.append(
            (0 if partial else 1, stale, 0 if len(days) > 1 else 1, city.city_id, city, to_run)
        )
    ranked.sort(key=lambda t: t[:4])
    return [(city, to_run) for *_k, city, to_run in ranked]


def prune_host_usage(conn: sqlite3.Connection, before: datetime) -> int:
    """Delete ``host_usage`` rows stamped strictly before ``before``; return the count."""
    cur = conn.execute("DELETE FROM host_usage WHERE recorded_at < ?", (_utc_iso(before),))
    conn.commit()
    return cur.rowcount


def get_api_usage(conn: sqlite3.Connection, usage_date: date, provider: str = "gsv") -> int:
    """Requests recorded for the given (date, provider) (0 if none)."""
    row = conn.execute(
        "SELECT requests FROM api_usage WHERE usage_date = ? AND provider = ?",
        (usage_date.isoformat(), provider),
    ).fetchone()
    return row[0] if row else 0


# ── Scheduler state ────────────────────────────────────────────────────────


def compute_day_of_cycle(city_id: str, cycle_days: int) -> int:
    """
    Stable stagger assignment: hash the city_id onto a day of the cycle.
    Deterministic across machines and runs.
    """
    digest = hashlib.sha256(city_id.encode("utf-8")).hexdigest()
    return int(digest, 16) % cycle_days


def assign_schedule(conn: sqlite3.Connection, cycle_days: int, providers: tuple = ("gsv",)) -> int:
    """
    Ensure every enabled city has a schedule_state row per provider with its
    day_of_cycle. The day is hashed from city_id alone, so all providers of
    a city land on the same day (paired same-day snapshots). Recomputed each
    call (stable hash, so assignments only change if cycle_days changed).

    The upsert writes ``day_of_cycle`` and nothing else, so an existing row's
    ``member`` (issue #248), clocks and failure count all survive. That is
    load-bearing rather than incidental: ``cmd_run_due`` calls this on every
    night before collecting, so a broader ``DO UPDATE`` would un-enrol every
    opted-in (city, channel) pair nightly. Pinned by a test, not a comment.

    Returns the number of cities assigned.
    """
    cities = get_all_cities(conn, enabled_only=True)
    for city in cities:
        day = compute_day_of_cycle(city.city_id, cycle_days)
        for provider in providers:
            conn.execute(
                """INSERT INTO schedule_state (city_id, provider, day_of_cycle)
                   VALUES (?, ?, ?)
                   ON CONFLICT(city_id, provider)
                   DO UPDATE SET day_of_cycle = ?""",
                (city.city_id, provider, day, day),
            )
    conn.commit()
    return len(cities)


def get_due_cities_with_last_success(
    conn: sqlite3.Connection,
    *,
    today: date,
    cycle_days: int,
    grace_days: int,
    max_consecutive_failures: int,
    default_membership: bool,
    provider: str = "gsv",
) -> list[tuple[CityRow, str | None]]:
    """
    :func:`get_due_cities`, each row paired with its ``last_success_at``.

    THE query lives here and :func:`get_due_cities` delegates, rather than the
    other way round or a second SELECT beside it. The dueness clause is four
    gates that have to agree — ``cities.enabled``, ``COALESCE(s.member, ?)``,
    the failure quarantine (with its sibling, the #508 crawl hold) and the
    staleness threshold — and
    :func:`count_channel_members`' docstring already records why a second copy
    of the membership half is the wrong shape: the copy that was forgotten
    fails open.

    ``last_success_at`` is what separates a city's FIRST collection on this
    channel from a refresh, which is the distinction
    ``scheduler._collect_due`` needs to reserve a share of a capped night's
    slots for cities that will actually gain a second dated interval (issue
    #308). None means the channel has never succeeded here. Note what the
    non-None case already guarantees, because the reserve rests on it entirely:
    every row returned has cleared the staleness gate below, so a "refresh" is
    never a city collected recently — it is one at least
    ``cycle_days - grace_days`` days stale, the same wall every other due city
    cleared.

    The pairing is a tuple rather than a field on ``CityRow`` deliberately:
    ``CityRow`` mirrors the ``cities`` table and is constructed from ``SELECT
    c.*`` in several places, so a schedule-state column on it would be a field
    that is sometimes populated and sometimes not.
    """
    threshold = cycle_days - grace_days
    # `s.member` is deliberately NOT in the SELECT list. Nothing downstream
    # needs it, and `SELECT c.*` under sqlite3.Row is exactly where a
    # duplicate column name would be resolved silently and wrongly — the
    # reason the column is not called `enabled` (see _SCHEMA).
    rows = conn.execute(
        """SELECT c.*, s.last_success_at, s.consecutive_failures
           FROM cities c
           LEFT JOIN schedule_state s
             ON s.city_id = c.city_id AND s.provider = ?
           WHERE c.enabled = 1
             AND COALESCE(s.member, ?) = 1
             AND COALESCE(s.consecutive_failures, 0) < ?
             AND s.crawl_hold IS NULL
             AND (s.last_success_at IS NULL
                  OR julianday(?) - julianday(s.last_success_at) >= ?)
           ORDER BY s.last_success_at ASC NULLS FIRST, c.city_id ASC""",
        (
            provider,
            1 if default_membership else 0,
            max_consecutive_failures,
            today.isoformat(),
            threshold,
        ),
    ).fetchall()
    out = []
    for row in rows:
        d = {k: row[k] for k in row.keys() if k not in ("last_success_at", "consecutive_failures")}
        d["enabled"] = bool(d["enabled"])
        out.append((CityRow(**d), row["last_success_at"]))
    return out


def get_due_cities(
    conn: sqlite3.Connection,
    *,
    today: date,
    cycle_days: int,
    grace_days: int,
    max_consecutive_failures: int,
    default_membership: bool,
    provider: str = "gsv",
) -> list[CityRow]:
    """
    Cities due for collection today for the given provider, ordered
    stalest-first so backlog self-heals after outages.

    A city is due when it is enabled, is a MEMBER of this channel, hasn't
    exceeded the failure cap, and either has never succeeded or its last
    success is at least (cycle_days - grace_days) old.

    ``default_membership`` is what a NULL ``schedule_state.member`` means for
    this channel — the caller reads it from
    ``scheduler.CHANNEL_DEFAULT_MEMBERSHIP[provider]``. It is **required and
    keyword-only, with no default value**, deliberately: a ``= True`` here fails
    open in the one direction that costs a 186-hour nightly queue (issue #248),
    and it is the same shape ``_collect_due``'s ``providers`` and
    ``_run_city_loop``'s ``max_cities`` already refuse for the same reason. A
    signature test pins the absence of a default.

    Membership and the ``consecutive_failures`` quarantine are independent
    gates: a non-member never appears here however healthy it is, and a member
    over the failure cap is still quarantined.

    A thin projection of :func:`get_due_cities_with_last_success`, which holds
    the query. Every caller that does not need to tell a first collection from
    a refresh keeps this signature and this return type.
    """
    return [
        city
        for city, _last_success_at in get_due_cities_with_last_success(
            conn,
            today=today,
            cycle_days=cycle_days,
            grace_days=grace_days,
            max_consecutive_failures=max_consecutive_failures,
            default_membership=default_membership,
            provider=provider,
        )
    ]


def record_attempt(
    conn: sqlite3.Connection,
    city_id: str,
    *,
    success: bool,
    error: str | None = None,
    provider: str = "gsv",
) -> None:
    """Update schedule_state after a collection attempt."""
    now = utc_now_iso()
    if success:
        conn.execute(
            """INSERT INTO schedule_state
               (city_id, provider, day_of_cycle, last_attempt_at,
                last_success_at, consecutive_failures, last_error)
               VALUES (?, ?, 0, ?, ?, 0, NULL)
               ON CONFLICT(city_id, provider) DO UPDATE SET
                 last_attempt_at = ?, last_success_at = ?,
                 consecutive_failures = 0, last_error = NULL,
                 quarantine_alerted_at = NULL,
                 stalled_pauses = 0, crawl_hold = NULL""",
            (city_id, provider, now, now, now, now),
        )
    else:
        # quarantine_alerted_at is deliberately KEPT (issue #424): clearing it
        # here would let two overlapping run-dues recording a 5th and a 6th
        # failure each claim, and email, the same streak.
        conn.execute(
            """INSERT INTO schedule_state
               (city_id, provider, day_of_cycle, last_attempt_at,
                consecutive_failures, last_error)
               VALUES (?, ?, 0, ?, 1, ?)
               ON CONFLICT(city_id, provider) DO UPDATE SET
                 last_attempt_at = ?,
                 consecutive_failures = consecutive_failures + 1,
                 last_error = ?""",
            (city_id, provider, now, error, now, error),
        )
    conn.commit()


# One predicate for "this pair is quarantined", shared by get_quarantined and
# claim_quarantine_alerts so the standing count and the alert cannot drift.
# Binds (channel, default membership as 0/1, max_consecutive_failures).
#
# A HELD crawl (issue #508) is reported through the same predicate: it is
# skipped by dueness just as a quarantined pair is, is emailed once through the
# same claim, and is released by the same `reset-failures`. Callers render it
# from `crawl_hold`, never as a failure count, since its counter is untouched.
_QUARANTINED_WHERE = """s.provider = ?
                     AND c.enabled = 1
                     AND COALESCE(s.member, ?) = 1
                     AND (s.consecutive_failures >= ? OR s.crawl_hold IS NOT NULL)"""


def get_quarantined(
    conn: sqlite3.Connection,
    *,
    channels: Sequence[str],
    default_membership: dict[str, bool],
    max_consecutive_failures: int,
) -> list[sqlite3.Row]:
    """The (city, channel) pairs ``get_due_cities`` drops for failing too often (issue #421).

    A pair is QUARANTINED when it would otherwise be eligible on this channel --
    the city is enabled and a member, ``COALESCE(member, default)`` exactly as
    dueness reads it -- and ``consecutive_failures`` has reached
    ``max_consecutive_failures``. That is the one gate of the four in
    :func:`get_due_cities_with_last_success` that nothing but a success (or
    ``scheduler reset-failures``) ever lifts, and a quarantined pair is never
    attempted again, so it never fails again, so it never alerts again: this
    query is what lets the scheduler say so instead.

    Staleness is deliberately NOT part of it. A quarantined pair that happens
    not to be stale yet is still one that will be skipped the night it is, and
    reporting it only once due would make the standing count flicker with the
    cycle rather than track the set an operator has to clear.

    A disabled city and a non-member are left out: neither can be due on this
    channel whatever its counter says, so counting them would be a quarantine
    with nothing behind it. ``default_membership`` is the code-side
    ``scheduler.CHANNEL_DEFAULT_MEMBERSHIP`` (passed in rather than imported,
    the same shape :func:`get_fill_candidates` takes), and it is indexed rather
    than ``.get()``-ed, so a channel missing from it is a ``KeyError`` and never
    a silent default.

    Returns rows with ``city_id``, ``provider``, ``consecutive_failures``,
    ``last_error``, ``last_attempt_at``, ``quarantine_alerted_at`` (issue
    #424), ``crawl_hold`` and ``stalled_pauses`` (issue #508; a held pair is
    returned whatever its counter), ordered by channel then city so a report built from them is stable
    night to night.
    """
    out: list[sqlite3.Row] = []
    for channel in channels:
        out.extend(
            conn.execute(
                f"""SELECT s.city_id, s.provider, s.consecutive_failures, s.last_error,
                          s.last_attempt_at, s.quarantine_alerted_at, s.crawl_hold,
                          s.stalled_pauses
                   FROM schedule_state s
                   JOIN cities c ON c.city_id = s.city_id
                   WHERE {_QUARANTINED_WHERE}
                   ORDER BY s.city_id""",
                (channel, 1 if default_membership[channel] else 0, max_consecutive_failures),
            ).fetchall()
        )
    out.sort(key=lambda r: (r["provider"], r["city_id"]))
    return out


def claim_quarantine_alerts(
    conn: sqlite3.Connection,
    *,
    channels: Sequence[str],
    default_membership: dict[str, bool],
    max_consecutive_failures: int,
) -> list[sqlite3.Row]:
    """Claim, and stamp, every quarantined pair whose streak is not yet emailed (issue #424).

    The candidates are exactly :func:`get_quarantined`'s pairs (the shared
    ``_QUARANTINED_WHERE``) whose ``quarantine_alerted_at`` is NULL. The gates
    -- city enabled, channel member, counter at the cap -- are evaluated HERE,
    at claim time, so a disabled at-cap city keeps a NULL stamp and is emailed
    the night after it is re-enabled, and the same for a lowered cap, an
    enrolment and a newly configured channel.

    The decision to email and the stamp are one statement: a compare-and-set
    ``UPDATE ... WHERE quarantine_alerted_at IS NULL AND consecutive_failures
    >= cap``, and a row is claimed iff that UPDATE's ``rowcount`` is 1. A single
    UPDATE is atomic in SQLite; two processes' UPDATEs serialize on the write
    lock (``busy_timeout`` from :func:`connect`), and the loser re-evaluates
    ``IS NULL`` against the committed stamp and matches nothing -- so two
    overlapping run-due processes cannot both email a pair. The counter term makes a
    concurrent success or ``reset-failures`` between the SELECT and the UPDATE a
    no-op rather than an alert for a pair that is no longer quarantined.
    The UPDATE re-checks only the counter and the stamp, not ``enabled`` or
    membership, so an exclusion or a disable that another process commits
    between the SELECT and the UPDATE can still be stamped and emailed once --
    a window of microseconds, accepted.

    A per-row compare-and-set, not ``BEGIN IMMEDIATE`` + SELECT + UPDATE (the
    shape of the v15 -> v16 migration): the decision to email rests on each
    UPDATE's own ``WHERE`` and ``rowcount``, so correctness never depends on a
    multi-statement transaction's isolation, and a night with nothing to claim
    -- most nights -- runs only SELECTs and never takes the write lock, where
    ``BEGIN IMMEDIATE`` would take it every night, in the nightly tail, before
    knowing whether there is anything to write. The helper uses only
    ``conn.execute``, ``conn.commit`` and ``conn.rollback``.

    Stamp, then email: the caller sends after this returns, so a crash between
    the two loses that email (at-most-once) -- the ``Done:`` line still counts
    the pair and the unit's ``OnFailure=`` email reports the crash. The other
    order would be at-least-once, which is the duplicate this column exists to
    stop. A raise anywhere before the final ``commit()`` -- including after
    some UPDATEs have stamped -- is rolled back before it propagates, so every
    stamp stays unwritten and the next night claims them. Any write the caller
    left pending on ``conn`` is committed on entry, so that rollback discards
    only this claim's stamps.

    Returns the claimed rows (``city_id``, ``provider``,
    ``consecutive_failures``, ``last_error``, ``last_attempt_at``,
    ``crawl_hold``, ``stalled_pauses``), ordered by channel then city. A held
    crawl (issue #508) is claimed exactly as a quarantined pair is; its stamp
    is NULLed by :func:`hold_crawl` when the hold is placed, so a stamp left
    by an earlier failure streak cannot silence it.
    """
    now = utc_now_iso()
    claimed: list[sqlite3.Row] = []
    # The caller's own pending writes are committed first -- the success path
    # below would commit them anyway -- so the rollback further down discards
    # this claim's stamps and nothing of the caller's.
    if conn.in_transaction:
        conn.commit()
    try:
        for channel in channels:
            candidates = conn.execute(
                f"""SELECT s.city_id, s.provider, s.consecutive_failures, s.last_error,
                           s.last_attempt_at, s.crawl_hold, s.stalled_pauses
                    FROM schedule_state s
                    JOIN cities c ON c.city_id = s.city_id
                    WHERE {_QUARANTINED_WHERE}
                      AND s.quarantine_alerted_at IS NULL
                    ORDER BY s.city_id""",
                (channel, 1 if default_membership[channel] else 0, max_consecutive_failures),
            ).fetchall()
            for row in candidates:
                cur = conn.execute(
                    """UPDATE schedule_state SET quarantine_alerted_at = ?
                       WHERE city_id = ? AND provider = ?
                         AND quarantine_alerted_at IS NULL
                         AND (consecutive_failures >= ? OR crawl_hold IS NOT NULL)""",
                    (now, row["city_id"], row["provider"], max_consecutive_failures),
                )
                if cur.rowcount == 1:
                    claimed.append(row)
        conn.commit()
    except BaseException:
        # Without this, stamps written before the raise sit in an open implicit
        # transaction on the SHARED connection, and the tail's next commit
        # (prune_host_usage, in _finish_batch) persists them: those pairs read as
        # emailed and are never emailed. It also releases the write lock, which
        # the open transaction would otherwise hold through the whole tail.
        conn.rollback()
        raise
    claimed.sort(key=lambda r: (r["provider"], r["city_id"]))
    return claimed


def reset_consecutive_failures(conn: sqlite3.Connection, city_id: str, provider: str) -> int:
    """Zero one pair's ``consecutive_failures``; return the count it held (issue #421).

    The operator's way out of a quarantine, so the alert's suggested fix is a
    command rather than hand-written SQL against the live catalog.

    The quarantine alert stamp goes with the counter (issue #424), so a pair
    that is quarantined again after a reset is emailed again.

    Only the counter and the stamp move. ``last_success_at`` is untouched -- a reset is not
    a success, and stamping one would make the pair look fresh and push its
    next attempt a whole cycle away, which is the opposite of what an operator
    clearing a quarantine wants. ``last_error`` is KEPT for the same reason a
    failure keeps it: it is the only record of why the pair was quarantined,
    and the next attempt overwrites it either way.

    It also RELEASES a crawl hold (issue #508): ``crawl_hold`` goes to NULL and
    ``stalled_pauses`` to 0, so a stalled pair resumes its checkpoint on its
    next launch with the first ceiling again. A superseded pair is held again
    at that launch unless its checkpoint was deleted first; the command's
    preview says so.

    Returns the failure count it held. Writes nothing when there is no row, or
    nothing to clear -- no failure, no hold and no stall count -- and the caller
    decides whether that is an error (it reads the row itself to tell a held
    pair with zero failures from that case).
    """
    row = conn.execute(
        "SELECT consecutive_failures, crawl_hold, stalled_pauses FROM schedule_state "
        "WHERE city_id = ? AND provider = ?",
        (city_id, provider),
    ).fetchone()
    if row is None or not (
        row["consecutive_failures"] or row["crawl_hold"] or row["stalled_pauses"]
    ):
        return 0
    conn.execute(
        """UPDATE schedule_state SET consecutive_failures = 0, quarantine_alerted_at = NULL,
                  crawl_hold = NULL, stalled_pauses = 0
           WHERE city_id = ? AND provider = ?""",
        (city_id, provider),
    )
    conn.commit()
    return row["consecutive_failures"]


def get_schedule_state(conn: sqlite3.Connection, city_id: str, provider: str) -> sqlite3.Row | None:
    """This (city, channel) pair's ``schedule_state`` row, or None if it has none.

    The whole row, for a caller that reads several of its columns together and
    must read them from ONE snapshot -- the walk pull-in (issue #496) asks
    ``last_success_at``, ``crawl_hold`` and ``consecutive_failures`` of the
    same pair.
    """
    return conn.execute(
        "SELECT * FROM schedule_state WHERE city_id = ? AND provider = ?",
        (city_id, provider),
    ).fetchone()


# ── Crawl holds (issue #508) ────────────────────────────────────────────────
#
# What replaced the 7-day checkpoint age wall. Both holds count LAUNCHES or
# compare instants, never elapsed days, because a due crawl can sit unlaunched
# for a week through no fault of its own (tile-CDN pool deferrals, rest
# nights, cooldowns, the city cap). Only the scheduler writes these: it alone
# knows a child's exit family.

CRAWL_HOLD_STALLED = "stalled"
CRAWL_HOLD_SUPERSEDED = "superseded"
CRAWL_HOLD_REASONS = (CRAWL_HOLD_STALLED, CRAWL_HOLD_SUPERSEDED)


def _ensure_schedule_row(conn: sqlite3.Connection, city_id: str, provider: str) -> None:
    """A schedule_state row for the pair, so a hold or a count has somewhere to land.

    ``day_of_cycle`` 0, as :func:`record_attempt`'s insert writes; the nightly
    ``assign_schedule`` recomputes it.
    """
    conn.execute(
        """INSERT INTO schedule_state (city_id, provider, day_of_cycle) VALUES (?, ?, 0)
           ON CONFLICT(city_id, provider) DO NOTHING""",
        (city_id, provider),
    )


def get_crawl_state(conn: sqlite3.Connection, city_id: str, provider: str) -> sqlite3.Row | None:
    """The pair's ``stalled_pauses``, ``crawl_hold`` and ``last_success_at``, or None."""
    return conn.execute(
        """SELECT stalled_pauses, crawl_hold, last_success_at FROM schedule_state
           WHERE city_id = ? AND provider = ?""",
        (city_id, provider),
    ).fetchone()


def record_stalled_pause(conn: sqlite3.Connection, city_id: str, provider: str) -> int:
    """Count one exit-83 pause that committed no new unit; return the new count.

    Never touches ``consecutive_failures``: a pause is amnestied, and #421's
    invariant is that no amnestied exit family can trip the quarantine.
    """
    _ensure_schedule_row(conn, city_id, provider)
    conn.execute(
        """UPDATE schedule_state SET stalled_pauses = stalled_pauses + 1
           WHERE city_id = ? AND provider = ?""",
        (city_id, provider),
    )
    conn.commit()
    row = get_crawl_state(conn, city_id, provider)
    return int(row["stalled_pauses"])


def clear_stalled_pauses(conn: sqlite3.Connection, city_id: str, provider: str) -> None:
    """Zero the pair's stall count: a launch committed a unit (issue #508)."""
    conn.execute(
        """UPDATE schedule_state SET stalled_pauses = 0
           WHERE city_id = ? AND provider = ? AND stalled_pauses != 0""",
        (city_id, provider),
    )
    conn.commit()


def hold_crawl(
    conn: sqlite3.Connection, city_id: str, provider: str, *, reason: str, error: str
) -> bool:
    """Hold one pair's crawl, keeping its checkpoint; True iff this call placed it.

    ONE compare-and-set: ``crawl_hold`` is written only where it is NULL, and
    the same statement NULLs ``quarantine_alerted_at``, so the hold is emailed
    once by the next :func:`claim_quarantine_alerts` even when an old failure
    streak's stamp survived (a stamp is cleared only by a success or a reset,
    and a pair can be held without either having happened since). Two
    overlapping runs cannot both re-arm it: the loser matches nothing.
    ``consecutive_failures`` is never written.
    """
    if reason not in CRAWL_HOLD_REASONS:
        raise ValueError(f"unknown crawl hold reason {reason!r}")
    _ensure_schedule_row(conn, city_id, provider)
    cur = conn.execute(
        """UPDATE schedule_state
           SET crawl_hold = ?, last_error = ?, quarantine_alerted_at = NULL
           WHERE city_id = ? AND provider = ? AND crawl_hold IS NULL""",
        (reason, error, city_id, provider),
    )
    conn.commit()
    return cur.rowcount == 1


def get_channel_membership(conn: sqlite3.Connection, city_id: str, provider: str) -> int | None:
    """This pair's explicit ``schedule_state.member``, or None.

    None covers both "no schedule_state row yet" and "row exists, member unset";
    they are the same thing to dueness, which COALESCEs either onto the
    channel default. Callers that need to tell them apart should query the row.
    """
    row = conn.execute(
        "SELECT member FROM schedule_state WHERE city_id = ? AND provider = ?",
        (city_id, provider),
    ).fetchone()
    return None if row is None else row["member"]


def city_touched_opt_in_channels(
    conn: sqlite3.Connection,
    city_id: str,
    channels: Sequence[str],
    providers: Sequence[str],
) -> bool:
    """Has this city ever been collected on, or attempted on, an opt-in channel?

    True on any ``schedule_state.last_attempt_at`` on one of ``channels``, any
    ``runs`` row, or any ``street_walks`` row whose provider is one of
    ``providers`` (the imagery providers behind those channels). It is how
    ``assess-city`` decides a city is still eligible for #374's automatic
    opt-in enrolment, and it is keyed on the OPT-IN channels on purpose:
    ``enable-city`` may run between ``--estimate`` and ``--yes``, and a
    long-tracked city can be assessed, so a gsv attempt can precede the
    ``--yes`` run, and a history signal
    that counted that attempt would silently skip the enrolment the documented
    order exists to produce. Explicit memberships are not read here: they are
    per pair, and ``enroll_opt_in_channels`` leaves them alone as ``already_set``.
    """
    ch = list(channels)
    pv = list(providers)
    ch_marks = ",".join("?" * len(ch)) or "NULL"
    pv_marks = ",".join("?" * len(pv)) or "NULL"
    row = conn.execute(
        f"""SELECT
             EXISTS (SELECT 1 FROM schedule_state WHERE city_id = ?
                     AND provider IN ({ch_marks}) AND last_attempt_at IS NOT NULL)
             OR EXISTS (SELECT 1 FROM runs WHERE city_id = ? AND provider IN ({pv_marks}))
             OR EXISTS (SELECT 1 FROM street_walks
                        WHERE city_id = ? AND provider IN ({pv_marks}))""",
        (city_id, *ch, city_id, *pv, city_id, *pv),
    ).fetchone()
    return bool(row[0])


def set_channel_membership(
    conn: sqlite3.Connection,
    city_id: str,
    provider: str,
    member: bool | None,
    *,
    cycle_days: int,
) -> None:
    """Set this pair's membership (issue #248). ``None`` clears it to the channel default.

    Inserts the ``schedule_state`` row if it does not exist yet — which is the
    normal case for an opt-in channel, since ``assign_schedule`` only creates
    rows for channels the config already enables. The inserted
    ``day_of_cycle`` comes from :func:`compute_day_of_cycle`, matching
    ``assign_schedule``, rather than ``record_attempt``'s literal 0. Nothing
    gates on the column — dueness is pure staleness — so the 0 is a display
    wart in ``cmd_status`` rather than a scheduling bug; the reason to write
    the real value here is that a third writer inventing a third convention is
    how a display wart grows into a trusted-looking lie.
    """
    set_channel_membership_bulk(conn, [city_id], provider, member, cycle_days=cycle_days)


# The one membership upsert. Both writers below go through it, so the
# day_of_cycle convention this docstring defends cannot be reinvented by the
# bulk path -- which is exactly how "a third writer inventing a third
# convention" starts.
_MEMBERSHIP_UPSERT = """INSERT INTO schedule_state (city_id, provider, day_of_cycle, member)
   VALUES (?, ?, ?, ?)
   ON CONFLICT(city_id, provider) DO UPDATE SET member = ?"""


def set_channel_membership_bulk(
    conn: sqlite3.Connection,
    city_ids: Iterable[str],
    provider: str,
    member: bool | None,
    *,
    cycle_days: int,
) -> int:
    """Set membership for many cities in ONE transaction. Returns how many rows.

    The bulk half of :func:`set_channel_membership`, which delegates here so
    there is a single upsert and a single ``day_of_cycle`` convention.

    One commit, not one per city, and that is the point rather than a
    micro-optimisation: a tranche interrupted part-way through a per-city loop
    leaves an enrolment nobody can size from the catalog afterwards, while the
    command that wrote it has already printed a count and a
    nights-to-work-through estimate for a set that was never committed.
    Re-running is idempotent either way, so this buys legibility, not
    recoverability.
    """
    value = None if member is None else (1 if member else 0)
    rows = [
        (city_id, provider, compute_day_of_cycle(city_id, cycle_days), value, value)
        for city_id in city_ids
    ]
    conn.executemany(_MEMBERSHIP_UPSERT, rows)
    conn.commit()
    return len(rows)


def set_channel_membership_pairs(
    conn: sqlite3.Connection,
    rows: Iterable[tuple[str, str]],
    member: bool | None,
    *,
    cycle_days: int,
) -> int:
    """Set membership for several (city_id, provider) pairs in ONE transaction.

    The same upsert and ``day_of_cycle`` convention as
    :func:`set_channel_membership_bulk`, across providers rather than cities —
    which is what a provider's grid-and-walk pair needs (issue #374): a commit
    per channel lets a crash between the two leave half a pair, and a pair with
    one explicit half is then left alone forever. All or nothing: any failure
    rolls the whole set back. Returns how many rows.
    """
    value = None if member is None else (1 if member else 0)
    params = [
        (city_id, provider, compute_day_of_cycle(city_id, cycle_days), value, value)
        for city_id, provider in rows
    ]
    with conn:
        conn.executemany(_MEMBERSHIP_UPSERT, params)
    return len(params)


def count_channel_members(conn: sqlite3.Connection, provider: str, default_membership: bool) -> int:
    """How many ENABLED cities are members of this channel, under its default.

    The denominator half of ``cmd_status``' per-channel footer. Mirrors
    :func:`get_due_cities`' membership clause exactly (``COALESCE(s.member, ?)
    = 1`` over ``cities.enabled = 1``) and deliberately nothing else: this
    counts membership, not dueness, so a quarantined or freshly-collected
    member still counts.
    """
    return conn.execute(
        """SELECT COUNT(*) FROM cities c
           LEFT JOIN schedule_state s
             ON s.city_id = c.city_id AND s.provider = ?
           WHERE c.enabled = 1 AND COALESCE(s.member, ?) = 1""",
        (provider, 1 if default_membership else 0),
    ).fetchone()[0]


def get_channel_exclusions_all(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Every explicit ``member = 0``, as ``{city_id: [provider, ...]}``.

    One query for the whole catalog, because the aggregate builder needs this
    per city and 1,200 point lookups is the shape that makes a nightly tail
    slow. Sorted providers so the published artifact is byte-stable run to run.

    EXPLICIT zeroes only, deliberately, and that is what makes this publishable
    at all: a NULL means "use the channel default", which is a code-side table
    (``scheduler.CHANNEL_DEFAULT_MEMBERSHIP``) rather than a fact about the
    city, and publishing a derived default would freeze today's table into
    every artifact. An explicit 0 is a decision somebody made about this city,
    which is exactly what a reader of the site needs in order to tell "excluded
    from gsv" from "not collected yet" (issue #301).
    """
    out: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT city_id, provider FROM schedule_state WHERE member = 0 ORDER BY city_id, provider"
    ):
        out.setdefault(row["city_id"], []).append(row["provider"])
    return out


def count_channel_exclusions(
    conn: sqlite3.Connection, provider: str, *, enabled_only: bool = False
) -> int:
    """How many cities are EXPLICITLY excluded from this channel (``member = 0``).

    Deliberately not ``count_channel_members``' complement, on both axes:

    * It counts explicit zeroes only, never "everyone the membership clause
      omits". On an opt-in channel those are wildly different numbers — the
      second is the whole catalog — and only the first records a decision.
    * It does **not** filter on ``cities.enabled``. An exclusion pre-set before
      a city is enabled is a supported and load-bearing state (it is the only
      rollout order that never exposes the city to a night's collection), so
      scoping this to enabled cities would report ``0`` immediately after a
      write that plainly succeeded.

    That second choice means this is *not* ``n_enabled - count_channel_members``
    on a default-membership channel whenever a pending exclusion exists. One
    definition, used by both the footer and ``enroll-city --list --excluded``,
    is worth more than an arithmetic identity that only holds sometimes.

    ``enabled_only=True`` asks the same question scoped the way
    :func:`count_channel_members` is, and exists so a caller printing BOTH
    numbers in one sentence can say how many of the exclusions its ``of N
    enabled cities`` denominator cannot see. Without it the footer read
    ``1,221 of 1,221 enabled cities collect this channel (10 explicitly
    excluded)`` during exactly the rollout the unscoped count exists to make
    visible — two halves of one sentence over two different populations, which
    reads as the write not having taken.
    """
    if enabled_only:
        return conn.execute(
            """SELECT COUNT(*) FROM schedule_state s
               JOIN cities c ON c.city_id = s.city_id
               WHERE s.provider = ? AND s.member = 0 AND c.enabled = 1""",
            (provider,),
        ).fetchone()[0]
    return conn.execute(
        "SELECT COUNT(*) FROM schedule_state WHERE provider = ? AND member = 0",
        (provider,),
    ).fetchone()[0]


# ── GSV driving-plan feed (issue #176) ─────────────────────────────────────


def register_driving_plan_snapshot(
    conn: sqlite3.Connection,
    *,
    fetch_date: date,
    sha256: str,
    record_count: int,
    changed: bool,
    artifact_filename: str | None,
    source_url: str | None = None,
) -> int:
    """
    Catalog one fetch of the driving-plan feed. Idempotent on fetch_date: a
    forced same-day re-fetch replaces the prior row rather than erroring, since
    a snapshot is a full re-census of the feed, not an incremental append.

    Returns the snapshot_id.
    """
    conn.execute(
        """INSERT INTO driving_plan_snapshots
           (fetch_date, fetched_at, sha256, record_count, changed,
            artifact_filename, source_url)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(fetch_date) DO UPDATE SET
             fetched_at = excluded.fetched_at,
             sha256 = excluded.sha256,
             record_count = excluded.record_count,
             changed = excluded.changed,
             artifact_filename = excluded.artifact_filename,
             source_url = excluded.source_url""",
        (
            fetch_date.isoformat(),
            utc_now_iso(),
            sha256,
            record_count,
            int(changed),
            artifact_filename,
            source_url,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT snapshot_id FROM driving_plan_snapshots WHERE fetch_date = ?",
        (fetch_date.isoformat(),),
    ).fetchone()
    return row["snapshot_id"]


def replace_driving_plan_entries(
    conn: sqlite3.Connection, snapshot_id: int, entries: list[tuple]
) -> int:
    """
    Replace the exploded per-district entries of one snapshot. Delete-then-
    insert so a forced same-day re-ingest is idempotent rather than
    duplicating rows. Each entry tuple must match the column order below.

    Returns the number of rows inserted.
    """
    conn.execute("DELETE FROM driving_plan_entries WHERE snapshot_id = ?", (snapshot_id,))
    conn.executemany(
        """INSERT INTO driving_plan_entries
           (snapshot_id, country, code, svspc, region, district, publish,
            date_start_raw, date_start, date_end_raw, date_end)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        entries,
    )
    conn.commit()
    return len(entries)


def get_latest_driving_plan_snapshot(
    conn: sqlite3.Connection, *, before_date: str | None = None
) -> sqlite3.Row | None:
    """
    Most recent driving-plan snapshot, or None. `before_date` (exclusive,
    'YYYY-MM-DD') lets ingest compare against the snapshot preceding today's
    own row, so a forced re-fetch never compares against itself.
    """
    if before_date is not None:
        return conn.execute(
            """SELECT * FROM driving_plan_snapshots WHERE fetch_date < ?
               ORDER BY fetch_date DESC LIMIT 1""",
            (before_date,),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM driving_plan_snapshots ORDER BY fetch_date DESC LIMIT 1"
    ).fetchone()


def get_driving_plan_snapshot(conn: sqlite3.Connection, fetch_date: date) -> sqlite3.Row | None:
    """The snapshot row for one fetch date, or None."""
    return conn.execute(
        "SELECT * FROM driving_plan_snapshots WHERE fetch_date = ?",
        (fetch_date.isoformat(),),
    ).fetchone()


def get_active_driving_plans(
    conn: sqlite3.Connection, *, country: str | None = "United States"
) -> list[sqlite3.Row]:
    """
    Entries of the latest content-changed snapshot — the current picture of
    Google's published plan. Includes publish='No' rows (retired windows);
    filter in the caller if only live campaigns matter.

    ``country=None`` returns every country's entries, which is what the
    driving-plan artifact builds from: it matches the whole catalog at once and
    cannot know in advance which countries are represented.
    """
    latest = conn.execute(
        """SELECT snapshot_id FROM driving_plan_snapshots WHERE changed = 1
           ORDER BY fetch_date DESC LIMIT 1"""
    ).fetchone()
    if latest is None:
        return []
    if country is None:
        return conn.execute(
            """SELECT * FROM driving_plan_entries WHERE snapshot_id = ?
               ORDER BY country, region, district""",
            (latest["snapshot_id"],),
        ).fetchall()
    return conn.execute(
        """SELECT * FROM driving_plan_entries
           WHERE snapshot_id = ? AND country = ?
           ORDER BY region, district""",
        (latest["snapshot_id"], country),
    ).fetchall()


def get_changed_driving_plan_snapshots(
    conn: sqlite3.Connection, *, limit: int | None = None
) -> list[sqlite3.Row]:
    """
    Snapshots whose content differed from the previous fetch, newest first.

    Only these carry `driving_plan_entries` — an unchanged fetch writes a
    snapshot row and nothing else — so consecutive members of this list are
    exactly the pairs a revision log can diff, with no gaps to reason about.
    """
    sql = "SELECT * FROM driving_plan_snapshots WHERE changed = 1 ORDER BY fetch_date DESC"
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def get_driving_plan_entries(conn: sqlite3.Connection, snapshot_id: int) -> list[sqlite3.Row]:
    """Every exploded entry of one snapshot, ordered for stable comparison."""
    return conn.execute(
        """SELECT * FROM driving_plan_entries WHERE snapshot_id = ?
           ORDER BY country, region, district""",
        (snapshot_id,),
    ).fetchall()


def get_driving_plan_history(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """
    Aggregate shape of the archive: how many times we have fetched the feed,
    how many of those saw a content change, and the span covered.

    The page states this outright because it is the archive's main caveat: the
    first fetch is 2026-07-31, so for any drive that already happened the join
    can only report "the plan is silent or stale" — never "it was not planned".
    A reader has to be able to see how thin the record still is.
    """
    return conn.execute(
        """SELECT COUNT(*) AS fetch_count,
                  SUM(changed) AS change_count,
                  MIN(fetch_date) AS first_fetch,
                  MAX(fetch_date) AS latest_fetch,
                  MAX(CASE WHEN changed = 1 THEN fetch_date END) AS latest_change
           FROM driving_plan_snapshots"""
    ).fetchone()


def record_provider_screen(
    conn: sqlite3.Connection,
    *,
    provider: str,
    screen_date: date,
    rows: list[dict[str, Any]],
    cell_resolutions: dict[int | None, int] | None = None,
) -> int:
    """
    Write one dated whole-catalog screen (issue #316).

    Idempotent on (provider, city_id, screen_date): a re-run on the same day
    REPLACES that day's rows rather than erroring, because a screen is a full
    re-read of every city and not an incremental append — the same contract
    ``register_driving_plan_snapshot`` has for the same reason.

    Each row needs ``city_id``, ``cells``, ``pictures_upper_bound``,
    ``pictures_360_upper_bound`` and ``pictures_flat_upper_bound``.

    ``cell_resolutions`` is the pass's measured histogram (resolution -> distinct
    hexagons, ``None`` for ids that are not H3 cells; see
    ``panoramax_screen.cell_resolution_counts``). When given it REPLACES the
    date's `provider_screen_cells` rows in the same transaction; when omitted
    the date's cells are left untouched, so a caller that measured nothing
    never erases a measurement.

    Written in ONE transaction. A screen is only interpretable whole: half a
    catalog's cities carrying today's date and half carrying last week's would
    make the published series' "cities positive on this date" a count over two
    different observations.

    Returns the number of rows written.
    """
    stamp = utc_now_iso()
    conn.executemany(
        """INSERT INTO provider_screen
           (provider, city_id, screen_date, pictures_upper_bound,
            pictures_360_upper_bound, pictures_flat_upper_bound, cells, screened_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(provider, city_id, screen_date) DO UPDATE SET
             pictures_upper_bound = excluded.pictures_upper_bound,
             pictures_360_upper_bound = excluded.pictures_360_upper_bound,
             pictures_flat_upper_bound = excluded.pictures_flat_upper_bound,
             cells = excluded.cells,
             screened_at = excluded.screened_at""",
        [
            (
                provider,
                row["city_id"],
                screen_date.isoformat(),
                int(row["pictures_upper_bound"]),
                int(row["pictures_360_upper_bound"]),
                int(row["pictures_flat_upper_bound"]),
                int(row["cells"]),
                stamp,
            )
            for row in rows
        ],
    )
    if cell_resolutions is not None:
        conn.execute(
            "DELETE FROM provider_screen_cells WHERE provider = ? AND screen_date = ?",
            (provider, screen_date.isoformat()),
        )
        # An EMPTY histogram is a measurement ("no hexagons decoded"), not the
        # absence of one, so it is stored as the (NULL, 0) sentinel -- writing
        # nothing would read back as "not measured".
        histogram = cell_resolutions or {None: 0}
        conn.executemany(
            """INSERT INTO provider_screen_cells
               (provider, screen_date, cell_resolution, hexagons) VALUES (?, ?, ?, ?)""",
            [(provider, screen_date.isoformat(), res, int(n)) for res, n in histogram.items()],
        )
    conn.commit()
    return len(rows)


def get_provider_screen_cells(
    conn: sqlite3.Connection, provider: str
) -> dict[str, dict[int | None, int]]:
    """
    Per screen date, the measured resolution histogram of that pass's hexagons.

    A date absent from the result was screened before v19 recorded cells: its
    resolution was never measured. A date mapping to ``{}`` was measured and
    decoded no hexagon at all (the stored (NULL, 0) sentinel). The two are not
    the same and are never folded together.
    """
    out: dict[str, dict[int | None, int]] = {}
    for row in conn.execute(
        """SELECT screen_date, cell_resolution, hexagons FROM provider_screen_cells
            WHERE provider = ? ORDER BY screen_date, cell_resolution""",
        (provider,),
    ).fetchall():
        histogram = out.setdefault(row["screen_date"], {})
        if row["hexagons"]:
            histogram[row["cell_resolution"]] = int(row["hexagons"])
    return out


def get_latest_provider_screen(conn: sqlite3.Connection, provider: str) -> list[sqlite3.Row]:
    """
    The most recent screen row for each city, newest-per-city, ordered by city_id.

    Per city rather than "every row of the newest screen date": a city
    registered since the last screen has no row at that date, and taking the
    date first would silently drop cities that DO have an older answer.
    """
    return conn.execute(
        """SELECT ps.* FROM provider_screen ps
           JOIN (SELECT city_id, MAX(screen_date) AS latest
                   FROM provider_screen WHERE provider = ?
                  GROUP BY city_id) m
             ON ps.city_id = m.city_id AND ps.screen_date = m.latest
           WHERE ps.provider = ?
           ORDER BY ps.city_id""",
        (provider, provider),
    ).fetchall()


def get_provider_screen_firsts(conn: sqlite3.Connection, provider: str) -> dict[str, str]:
    """
    Per city, the earliest screen date at which it was NOT empty.

    This is the growth signal the whole instrument exists for, and it carries
    one caveat that must travel with it: a city already positive at our FIRST
    screen has a first-positive date equal to that first screen, which says when
    WE started looking, not when the imagery arrived. Readers get the archive's
    own start date beside this (see :func:`get_provider_screen_series`) so the
    two cases stay distinguishable.
    """
    rows = conn.execute(
        """SELECT city_id, MIN(screen_date) AS first_positive
             FROM provider_screen
            WHERE provider = ? AND pictures_upper_bound > 0
            GROUP BY city_id""",
        (provider,),
    ).fetchall()
    return {row["city_id"]: row["first_positive"] for row in rows}


def get_provider_screen_series(conn: sqlite3.Connection, provider: str) -> list[sqlite3.Row]:
    """
    One catalog-level row per screen date, oldest first: how many cities were
    screened, how many held anything, and the summed upper bounds.

    The summed upper bound is deliberately reported as such. It double-counts
    imagery in a hexagon overlapping two cities and counts imagery outside every
    city's bbox, so it is a trend line and never an inventory of the platform.
    """
    return conn.execute(
        """SELECT screen_date,
                  COUNT(*) AS cities_screened,
                  SUM(CASE WHEN pictures_upper_bound > 0 THEN 1 ELSE 0 END) AS cities_positive,
                  SUM(pictures_upper_bound) AS pictures_upper_bound,
                  SUM(pictures_360_upper_bound) AS pictures_360_upper_bound,
                  SUM(pictures_flat_upper_bound) AS pictures_flat_upper_bound
             FROM provider_screen
            WHERE provider = ?
            GROUP BY screen_date
            ORDER BY screen_date""",
        (provider,),
    ).fetchall()


def provider_screen_positive_count(conn: sqlite3.Connection, provider: str) -> int:
    """
    How many cities have EVER screened non-zero for this provider.

    Read by the screen command's collapse guard: a pass that finds nothing
    anywhere, in a catalog that has previously found something, is far more
    likely to be a changed endpoint or a silently empty layer than a platform
    that deleted its imagery.
    """
    row = conn.execute(
        """SELECT COUNT(DISTINCT city_id) AS n FROM provider_screen
            WHERE provider = ? AND pictures_upper_bound > 0""",
        (provider,),
    ).fetchone()
    return int(row["n"] or 0)


def get_screened_providers(conn: sqlite3.Connection) -> list[str]:
    """Providers with at least one screen row, alphabetically."""
    return [
        row["provider"]
        for row in conn.execute(
            "SELECT DISTINCT provider FROM provider_screen ORDER BY provider"
        ).fetchall()
    ]
