"""
CLI: road-walk street-coverage collection for a city (issue #99).

    python -m streetscape_street_analyzer.collect "Seattle, WA" \
        [--provider gsv|kartaview|mapillary|panoramax] \
        [--spacing 15] [--match-dist 25] [--network-type drive|all_public|...] \
        [--run-date YYYY-MM-DD] [--force] [--refresh] \
        [--connection-limit N] [--max-requests-per-minute R] \
        [--daily-budget N] [--estimate] [--data-dir DIR] [--db-path PATH]

A SECOND collection modality alongside the grid downloader. It walks the city's
frozen OSM network (issue #103), samples on-street points every ``--spacing``
metres along each edge, and finds the nearest pano at each point, yielding
**fractional** per-edge coverage. Unlike the grid downloader it scores only
on-street points, and its association to streets is by construction.

Every provider walks the SAME deterministic sample points, so their coverage
percentages are directly comparable — but they reach the imagery very
differently:

  * **gsv** issues one metadata request per sample location (a large city runs
    to a few hundred thousand), reusing the grid downloader's hardened request
    engine — rate limiter, OVER_QUERY_LIMIT retry, ``.downloading`` resume —
    via ``download_gsv.collect_points_async``.
  * **mapillary**, **kartaview** and **panoramax** have no per-point endpoint:
    each reads ONE census over the frozen bbox — Mapillary's z14 vector tiles,
    KartaView's radius sweep, Panoramax's z15 vector tiles — and joins it onto
    the sample points locally, a cost set by the bbox area alone, independent
    of spacing but not of city size. The join itself lives once in
    ``census_walk``; each provider supplies three bindings.

Each provider's requests are metered against its own ISOLATED ledger channel,
and where there is a credential, its own key (``GMAPS_STREETS_API_KEY``/
``gsv_streets``, ``MAPILLARY_STREETS_ACCESS_TOKEN``/``mapillary_streets``, issue
#141) so a road walk can never exhaust the production grid collectors' quota.
``kartaview_streets`` shares the grid channel's token (one host lock, so no
parallel burn to isolate) and ``panoramax_streets`` has none at all — but both
still meter into their own ledger row, which is the half of the isolation that
bounds a night either way.

Two dated artifacts are written next to the run (both published as ``*.gz``):
a raw sample snapshot ``..._streetwalk_sp{N}_{DATE}.csv.gz`` (METADATA schema,
one row per sampled location) and the derived per-edge coverage GeoJSON
``..._streetwalk_sp{N}_{DATE}_coverage.json.gz``.

**Which streets get walked** is set by ``--network-type``. The default
``drive`` is osmnx's motorized-public-roads filter, which excludes footways,
paths, pedestrian streets, cycleways, steps, tracks and every ``highway=service``
way (so alleys too). ``all_public`` is a strict superset that includes all of
them, letting the same city be compared across edge classes — GSV vs Mapillary
on park trails, say. Each network type is its OWN walk series: the artifacts
carry a network token (``drive`` emits none) and ``street_walks`` keys on it, so
walking a second network never overwrites the first.

Caveat on broad networks: ``--match-dist`` (default 25 m) is a plain proximity
test with no bearing check (#97/#98), so a footway mapped a few metres from its
road is scored covered by that road's pano. **Sidewalk coverage therefore reads
high.** Park trails are typically well beyond 25 m from any road, so they are
much less affected. The raw snapshot records each matched pano's coordinates, so
a tighter threshold can be re-cut offline without re-collecting.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime

from dotenv import find_dotenv, load_dotenv

from streetscape_metadata_tracker import clock, db
from streetscape_metadata_tracker import config as cfg
from streetscape_metadata_tracker.analysis import detect_systemic_failure
from streetscape_metadata_tracker.checkpointing import (
    CENSUS_PROVIDERS,
    census_cache_probe,
    crawl_store_for,
    discard_checkpoint,
    frozen_bbox,
)
from streetscape_metadata_tracker.config import load_config
from streetscape_metadata_tracker.download_common import (
    CENSUS_NOT_CACHED_EXIT_CODE,
    GSV_WALK_CONNECTION_LIMIT,
    MAPILLARY_WALK_CONNECTION_LIMIT,
    PANORAMAX_WALK_CONNECTION_LIMIT,
    SWEEP_INCOMPLETE_EXIT_CODE,
    WALK_CONNECTION_LIMITS,
    CensusNotCachedError,
    DownloadError,
    HostUnavailableError,
    SweepIncompleteError,
    add_crawl_clock_arguments,
    crawl_deadline_from_budget,
    host_exit_code,
    jitter_fraction,
    positive_int,
)
from streetscape_metadata_tracker.download_gsv import collect_points_async
from streetscape_metadata_tracker.download_kartaview import (
    DEFAULT_SWEEP_REQUESTS_PER_MINUTE,
    estimate_sweep_requests,
)
from streetscape_metadata_tracker.download_mapillary import (
    DEFAULT_TILE_JITTER,
    DEFAULT_TILE_REQUESTS_PER_MINUTE,
    estimate_tile_count,
)

# ALIASED, BECAUSE TWO OF THESE NAMES ARE ALREADY BOUND ABOVE TO MAPILLARY'S
# VALUES. `estimate_tile_count` counts a z15 lattice here against Mapillary's
# z14 (up to ~4x the tiles for one bbox, 2.9x at the catalog median), and
# DEFAULT_TILE_REQUESTS_PER_MINUTE is 30
# against Mapillary's 60. A bare `from ... import estimate_tile_count` would not
# be a name clash the linter flags but a SILENT REBINDING of whichever import
# came second, and the loser's channel would then be priced and paced by the
# winner's constants -- the #268 failure (one provider's cost model wearing
# another's name) reached through the import list instead of through an `else`.
#
# BE PRECISE ABOUT WHICH NAMES ACTUALLY COLLIDE, because a reader who checks an
# overstated claim and finds it false deletes the aliasing along with it. The
# two above are the real ones. Of the other names the two modules share,
# DEFAULT_TILE_JITTER is 0.6 in BOTH (same value, so a mix-up would be
# invisible rather than harmless -- alias it anyway, since the value is free to
# diverge), and `grid_bbox` is not a collision at all: both modules re-export
# the identical `download_common.grid_bbox`, and it is not imported here.
from streetscape_metadata_tracker.download_panoramax import (
    DEFAULT_TILE_JITTER as PANORAMAX_TILE_JITTER,
)
from streetscape_metadata_tracker.download_panoramax import (
    DEFAULT_TILE_REQUESTS_PER_MINUTE as PANORAMAX_TILE_REQUESTS_PER_MINUTE,
)
from streetscape_metadata_tracker.download_panoramax import (
    estimate_tile_count as estimate_panoramax_tile_count,
)
from streetscape_metadata_tracker.json_summarizer import generate_streetwalk_manifest
from streetscape_metadata_tracker.naming import (
    DEFAULT_NETWORK_TYPE,
    STREETWALK_NETWORK_TOKENS,
    generate_streetwalk_filename,
    network_cache_path,
    streetwalk_coverage_filename,
)
from streetscape_metadata_tracker.overpass_retry import (
    add_overpass_retry_arguments,
    overpass_retry_from_args,
)
from streetscape_metadata_tracker.paths import get_default_data_dir
from streetscape_metadata_tracker.walk_diff import compute_and_record_walk_diff

from .best_area import attach_best_area
from .collect_kartaview import collect_kartaview_street_samples_async
from .collect_mapillary import collect_mapillary_street_samples_async
from .collect_panoramax import collect_panoramax_street_samples_async
from .download_street_network import EDGES_WINDOW_ATTR, fetch_street_edges
from .road_sampling import dedupe_query_points, generate_samples
from .street_coverage import (
    DEFAULT_MATCH_DIST_M,
    build_streetwalk_geojson,
    compute_streetwalk_coverage,
)

logger = logging.getLogger(__name__)

# Imagery provider → its ISOLATED street budget channel. The provider is what
# lands in street_walks/the artifacts (the imagery series); the channel is the
# api_usage ledger + credential the collection is metered against, kept
# separate from the grid collectors' so a road walk can never exhaust their
# quota (issue #141).
STREET_BUDGET_CHANNELS = {
    "gsv": "gsv_streets",
    "kartaview": "kartaview_streets",
    "mapillary": "mapillary_streets",
    # panoramax_streets is a real channel with no credential behind it (issue
    # #331). The ledger half of the isolation still applies and is the half that
    # matters here -- a walk's tiles must not be charged to the grid channel's
    # daily budget -- while the credential half is vacuous, since Panoramax
    # reads are unauthenticated. See config.CHANNEL_ENV_VARS, where the row is
    # an empty tuple rather than an omission.
    "panoramax": "panoramax_streets",
}


@dataclass(frozen=True)
class StreetCostModel:
    """
    How one provider's road walk is PRICED and what one request is called.

    ``unit`` is the noun printed by ``--estimate`` and by the run summary;
    ``estimate`` is the bbox-driven cost floor, or None for a provider billed
    one request per on-street sample point.

    None is the meaningful distinction, not a missing value: a per-point
    provider's cost scales with ``--spacing`` and a census provider's does not
    (it sweeps the frozen bbox and joins locally), so the two are different
    cost SHAPES rather than two numbers.
    """

    unit: str
    estimate: Callable[[float, float, float, float, float], int] | None


# Provider -> cost model, keyed by the SAME tokens as STREET_BUDGET_CHANNELS.
#
# A TABLE, not a chain of `if provider == "gsv" ... else <mapillary>` (issue
# #268). Four of those arms existed, and every one of them made `else` mean
# Mapillary: the --estimate text, the --daily-budget pre-flight, the collector
# dispatch and the summary's unit label. All four are unreachable today because
# argparse gates --provider on STREET_BUDGET_CHANNELS -- and all four would go
# live, silently and simultaneously, the moment a third key is added there
# (#258 has to add "kartaview" for --provider kartaview to be accepted at all).
#
# The failure was not a crash but a plausible success: a KartaView walk fetched
# from tiles.mapillary.com under a KartaView token, priced with the tile cost
# model, and published under a kartaview filename -- an immutable dated snapshot
# carrying another provider's data, the exact class CLAUDE.md's filename
# contract exists to prevent. Same shape as the `_collect_one_run` chain PR #263
# closed on the grid side.
#
# test_street_cost_models_cover_every_budget_channel asserts set EQUALITY, so
# adding a channel without a cost model is a red test rather than a Mapillary
# walk wearing another provider's name.
STREET_COST_MODELS: dict[str, StreetCostModel] = {
    "gsv": StreetCostModel(unit="GSV queries", estimate=None),
    # estimate_sweep_requests is a FLOOR, not a budget: it counts one page-1 per
    # root cell and nothing else, and the cost study measured real sweeps at
    # 1.80x it (Yogyakarta ran 3.0x). The pre-flight is deliberately still built
    # on the floor -- it is the number a collector can compute up front, and the
    # safe direction is to under-refuse a walk whose census may well be free
    # from the cache anyway. See docs/experiments/kartaview-sweep-cost.md.
    "kartaview": StreetCostModel(unit="KartaView sweep requests", estimate=estimate_sweep_requests),
    "mapillary": StreetCostModel(unit="Mapillary tile requests", estimate=estimate_tile_count),
    # An exact LATTICE count, which is not the same as an exact REQUEST count.
    # The z15 tiles over the frozen bbox are counted from geometry with no
    # imagery-dependent term, so unlike KartaView's estimate there is no
    # pagination term to under-count -- but `count_request` sits INSIDE
    # download_panoramax._fetch_tile's @backoff body (deliberately, #198), so a
    # flaky tile bills up to _TILE_MAX_TRIES. Spend can therefore exceed this
    # figure on a bad night, and the --daily-budget pre-flight below can
    # correspondingly under-refuse; it is a tight floor, not a ceiling.
    # Note the zoom in the estimator, not here -- z15 is the coarsest that
    # serves the v1 `pictures` layer at all, so a bbox costs up to ~4x the
    # Mapillary row above and the two units are not interchangeable numbers.
    # ~4 is the asymptote rather than the measurement: a bbox does not divide
    # evenly, so the ratio runs 2.0x-3.9x over square grids from 0.2 to 40 km
    # and sits at 2.9x on the catalog median. Quote it as a bound, not a factor.
    "panoramax": StreetCostModel(
        unit="Panoramax tile requests", estimate=estimate_panoramax_tile_count
    ),
}


def street_cost_model(provider: str) -> StreetCostModel:
    """
    This provider's cost model, or a loud failure.

    Raises rather than defaulting, for the reason the table above exists: every
    default here is some other provider's cost model, and applying one silently
    misprices a walk instead of stopping it.
    """
    try:
        return STREET_COST_MODELS[provider]
    except KeyError:
        raise ValueError(
            f"No street cost model for provider {provider!r}. Add one to "
            f"STREET_COST_MODELS beside its STREET_BUDGET_CHANNELS entry."
        ) from None


DEFAULT_PROVIDER = "gsv"
DEFAULT_SPACING_M = 15

# Defaults mirror config/scheduler.toml's [providers.gsv_streets] / [download]
# so a manual run paces like the scheduled one. The gsv_streets key has its own
# ~30k/min GSV metadata quota; 24000 is ~80% client-side headroom. Mapillary has
# its own, far smaller pacing flag (a per-IP tile limit, issue #198), which is
# why this GSV figure must never be applied to it.
DEFAULT_MAX_REQUESTS_PER_MINUTE = 24_000


def _cached_census_marker(city, provider: str, args) -> dict | None:
    """
    Is a reusable census already on hand for this city? Marker only (issue #290).

    Two callers, and they must agree: ``--estimate`` (which prints the cost) and
    the ``--daily-budget`` pre-flight (which refuses to start when the cost does
    not fit). A walk whose census is free has to read as free in both, or the
    guard aborts exactly the collections the cache was built to make cheap.

    Deliberately conservative in three ways. It answers None for gsv, which has
    no census to share; None under ``--refetch-census``, so the flag prices the
    fetch it is about to force; and it reads the MARKER without validating the
    parts, because a planning pass must not become a disk sweep. That last makes
    a hit a strong hint rather than a promise -- the collector's own loader may
    still reject the entry and refetch, spending requests this pass priced at
    zero. That is the safe direction: the ledger records what is actually spent,
    and the alternative (pricing a free walk at full cost) is the failure this
    exists to prevent.
    """
    if provider not in CENSUS_PROVIDERS or args.refetch_census:
        return None
    return census_cache_probe(provider, city.city_id, frozen_bbox(city))


# The per-provider concurrency defaults now live in `download_common` (they are
# imported above and re-exported here, so `collect.PANORAMAX_WALK_CONNECTION_LIMIT`
# still resolves): the SCHEDULER has to honour the same ceilings when it builds
# this collector's argv, and it must not import this module to learn them --
# that would pull osmnx and geopandas into the long-lived parent process.


def _walk_connection_limit(args, provider: str) -> int:
    """An explicit --connection-limit, else this provider's own default.

    Direct indexing, never `.get`: a provider arriving here unlisted is a
    wiring bug, not a candidate for somebody else's number. Which is why it is
    called from INSIDE each arm that takes one rather than once above the
    chain -- kartaview's sweep is serial and has no such argument, so resolving
    it for every provider made the one channel that needs no answer raise for
    want of one.

    An explicit value still WINS, in both directions, because the operator
    typing it is the one thing here that knows something this table does not.
    What it no longer does is win SILENTLY: exceeding the provider's own
    ceiling is said out loud, since the host that ceiling protects publishes no
    rate limit and returns no `Retry-After` to tell us afterwards. The
    scheduler no longer reaches this branch at all -- it composes the min of
    its lane share and this ceiling itself, rather than overriding it nightly
    with a number chosen for Google (see `_street_collect_cmd`).
    """
    ceiling = WALK_CONNECTION_LIMITS[provider]
    if args.connection_limit and args.connection_limit > ceiling:
        logger.warning(
            "--connection-limit %d exceeds the %s walk default of %d; honouring "
            "the explicit value. That default is a politeness bound on one host, "
            "not a performance setting.",
            args.connection_limit,
            provider,
            ceiling,
        )
    return args.connection_limit or ceiling


def run_collect(args: argparse.Namespace) -> int:
    data_dir = args.data_dir
    provider = args.provider
    budget_channel = STREET_BUDGET_CHANNELS[provider]
    # Validated before anything touches the catalog or the network. The
    # scheduler only ever passes a policy its own loader accepted, so this
    # refuses a hand-typed flag -- e.g. a wait under the usage policy's 30 s
    # floor -- with the same exit argparse gives any other bad flag.
    try:
        overpass_retry = overpass_retry_from_args(args)
    except ValueError as e:
        logger.error("Invalid --overpass-retry-* flags: %s", e)
        return 2
    db_path = args.db_path or db.get_default_db_path(data_dir)
    if not os.path.exists(db_path):
        logger.error("Catalog DB not found at %s", db_path)
        return 1

    conn = db.connect(db_path)
    try:
        city = db.resolve_city(conn, args.city)
        if city is None:
            logger.error("City not found in catalog: %s", args.city)
            return 1

        # UTC, not `date.today()`: the census cache compares this against a UTC
        # `completed_at`, the scheduler keys `api_usage` by the UTC date, and the
        # grid CLI is already UTC -- a local date here was refused the census and
        # dated the walk a day before its own grid run west of UTC (#347).
        run_date = (
            date.fromisoformat(args.run_date) if args.run_date else clock.snapshot_date_today()
        )

        # The cheap half of required mode (issue #496), and deliberately BEFORE
        # both the network fetch and the budget pre-flight below. Before the
        # fetch, because with no census there is no walk to write, so a cold
        # network must not cost an Overpass query either (a hand run; the
        # scheduler pulls walks only on a frozen network). Before the
        # pre-flight, because a pulled walk's channel has often spent its daily
        # budget already, and with no census that arithmetic would price the
        # fetch at full and refuse it with exit 1 -- a recorded
        # consecutive_failure on a channel that was not even due. No marker
        # means nothing to reuse, so answer 91 here, having asked nothing.
        # --estimate is left to report as it always has.
        if (
            args.require_cached_census
            and not args.estimate
            and _cached_census_marker(city, provider, args) is None
        ):
            logger.info(
                "%s: no cached %s census for this city and bbox, and "
                "--require-cached-census forbids fetching one; asked the provider nothing",
                city.display_name,
                provider,
            )
            return CENSUS_NOT_CACHED_EXIT_CODE

        # Frozen network → edges (registers the #103 network row via conn).
        # A cached network costs nothing; a cold one goes to Overpass, which
        # meters by IP — so a busy or blocked host exits with that host's code
        # rather than an anonymous 1 (issue #208).
        #
        # Read BEFORE the fetch, because the fetch is what freezes it: the
        # --estimate report below has to say whether Overpass was just queried,
        # and after fetch_street_edges returns the network is always frozen.
        network_was_frozen = os.path.exists(
            network_cache_path(city.city_id, data_dir, args.network_type)
        )
        try:
            edges = fetch_street_edges(
                city,
                data_dir,
                refresh=args.refresh,
                network_type=args.network_type,
                conn=conn,
                overpass_retry=overpass_retry,
            )
        except HostUnavailableError as e:
            logger.error("Street network unavailable: %s", e)
            return host_exit_code(e)
        samples = generate_samples(edges, args.spacing)
        query_points = dedupe_query_points(samples)
        logger.info(
            "%s: %d edges → %d samples → %d unique locations (spacing %.1fm, %s)",
            city.city_id,
            len(edges),
            len(samples),
            len(query_points),
            args.spacing,
            provider,
        )

        if args.estimate:
            # Dry run: no key, no API calls — just report the work + cost.
            # Which of the two cost SHAPES applies comes from the provider's
            # StreetCostModel, not from naming a provider here: a per-point
            # provider bills per sample location, a census provider reads a
            # sweep of the frozen bbox whose size is set by the city's area and
            # not by the sample count (so --spacing does not move it).
            model = street_cost_model(provider)
            cached = _cached_census_marker(city, provider, args)
            if cached is not None:
                cost = (
                    f"0 {model.unit} (cached census fetched by "
                    f"{cached.get('fetched_by')}, crawl started "
                    f"{cached.get('crawl_started_at')})"
                )
            elif model.estimate is None:
                cost = f"{len(query_points)} unique {model.unit}"
            else:
                cost = (
                    f"~{model.estimate(city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m)}"
                    f" {model.unit} (independent of spacing)"
                )
            # "No requests" is only true of IMAGERY requests. A cold city's
            # network was fetched from Overpass and frozen by the call above
            # — that is the whole mechanism scripts/prefreeze_street_networks.py
            # relies on (issue #341) — and saying otherwise sent an operator
            # looking for a request that had already been made.
            if network_was_frozen and not args.refresh:
                issued = "No requests issued (--estimate)."
            else:
                # "re-fetched" only when there WAS a frozen network to replace;
                # --refresh on a cold city is an ordinary first fetch.
                refetched = args.refresh and network_was_frozen
                issued = (
                    "No imagery requests issued (--estimate); the street network was "
                    f"{'re-fetched' if refetched else 'cold, so it was fetched'} from "
                    "Overpass and frozen."
                )
            print(
                f"{city.city_id} [{args.network_type}]: {len(edges)} edges, "
                f"{len(samples)} samples, {cost} "
                f"(spacing={args.spacing}m). {issued}"
            )
            return 0

        if len(query_points) == 0:
            logger.error("No on-street sample points generated; nothing to collect.")
            return 1

        # Keyed on the BUDGET CHANNEL, not the provider: a walk and a grid run
        # of one city sweep the identical frozen bbox, so a path derived from
        # geometry alone would let them resume each other's census -- with the
        # spend landing in the wrong api_usage ledger, under the wrong
        # credential. Built after --estimate returns, so an estimate still
        # creates nothing and needs no token.
        #
        # AND ON THE NETWORK TYPE, which the channel does NOT separate: 'drive'
        # and 'all_public' are different series over the SAME frozen bbox in the
        # SAME street channel (which is why generate_streetwalk_filename carries
        # the network token). Without it, a walk that dies after its census but
        # before register_street_walk leaves a checkpoint the other network
        # type's walk re-finalizes for zero requests, writing the first crawl's
        # api_requests_total into the second's row. Both walks read the same
        # tiles, so the census is identical and nothing downstream would show it.
        #
        # THE CACHE PATH IS THE MIRROR IMAGE (issue #290) and is built from the
        # PROVIDER, with neither the channel nor the network type in it. The
        # paragraph above ends "both walks read the same tiles, so the census is
        # identical and nothing downstream would show it" -- that identity is a
        # HAZARD for a checkpoint, whose spend belongs to exactly one crawl, and
        # the whole POINT for a cache, which holds a finished observation any
        # consumer may republish. The grid run writes the entry minutes earlier
        # on a paired night; this walk and the other --network-type both read it
        # for zero requests.
        #
        # Both, and the "is this a census provider" test, come from ONE
        # derivation (crawl_store_for), the same one the grid run uses, so the
        # writer and this reader key the identical lattice. (None, None) for gsv.
        checkpoint_path, census_cache = crawl_store_for(
            provider,
            city,
            budget_channel,
            variant=args.network_type,
            reuse=not args.refetch_census,
            # The snapshot date being written: an entry observed after it is
            # refused rather than published into a snapshot from its past.
            run_date=run_date,
            # Reuse or ask nothing (issue #496): the fetch's own loader is the
            # final word on the entry, and this is what makes its refusal
            # end in 91 rather than a crawl.
            required=args.require_cached_census,
        )
        # The provider and network-type tokens are what keep same-night walks
        # apart. EVERY provider walks the same deterministic sample points and
        # the scheduler runs them on one run_date -- there are four of them now,
        # which is what turned this from a two-way collision into an n-way one;
        # and one frozen bbox yields both a 'drive'
        # network and a much larger 'all_public' one. Without either token the
        # second collection would find the first's snapshot already on disk and
        # skip as a silent no-op reported as success.
        stem = generate_streetwalk_filename(
            city.city_id,
            city.grid_width_m,
            city.grid_height_m,
            city.step_m,
            args.spacing,
            run_date,
            provider=provider,
            network_type=args.network_type,
        )
        csv_name = stem + ".csv.gz"
        coverage_name = streetwalk_coverage_filename(csv_name)
        out_csv = os.path.join(data_dir, csv_name)
        out_coverage = os.path.join(data_dir, coverage_name)

        # Immutable-per-date snapshot: refuse to overwrite unless --force, which
        # clears the prior artifacts so this date can be re-collected.
        if os.path.exists(out_csv):
            if not args.force:
                logger.info(
                    "Streetwalk snapshot already exists for %s [%s/%s] on %s; skipping "
                    "(use --force to re-collect, or a different --run-date).",
                    city.city_id,
                    provider,
                    args.network_type,
                    run_date,
                )
                return 0
            logger.warning("--force: removing existing snapshot %s", out_csv)
            os.remove(out_csv)
            for stale in (out_csv[: -len(".gz")] + ".downloading", out_csv + ".rejected"):
                if os.path.exists(stale):
                    os.remove(stale)

        # Pre-flight budget guard against the isolated street ledger. Only GSV
        # spends per sample location; a Mapillary walk costs its tile census.
        #
        # A cached census costs nothing, so the guard must not abort on it
        # (#290). Without this, the cheapest possible walk -- one whose census
        # the grid run already paid for -- is exactly the one a nearly-exhausted
        # street budget refuses, and the reuse never happens on the nights it
        # helps most. The probe reads the marker only, so it is honest about
        # "cost" and deliberately not about "will validate"; an entry the
        # collector then rejects costs a re-fetch that was not budgeted, which
        # is the safe direction (the ledger still records what was spent).
        model = street_cost_model(provider)
        if model.estimate is None:
            estimated_requests = len(query_points)
        elif _cached_census_marker(city, provider, args) is not None:
            estimated_requests = 0
        else:
            estimated_requests = model.estimate(
                city.center_lat,
                city.center_lon,
                city.grid_width_m,
                city.grid_height_m,
                city.step_m,
            )
        if args.daily_budget is not None:
            already = db.get_api_usage(conn, run_date, provider=budget_channel)
            # A CAPPED sweep is gated on the cap, not on the estimate, because
            # the cap is what it can actually spend: `--kartaview-max-requests`
            # stops the sweep at that many requests, checkpoints the unvisited
            # roots and exits SWEEP_INCOMPLETE_EXIT_CODE (#239/#273), so
            # `min(estimate, cap)` is an upper bound on tonight's spend where
            # the bare estimate is not.
            #
            # Without this the two halves of #273 contradict each other. The
            # scheduler hands a resumable sweep BOTH flags -- the full ceiling
            # as --daily-budget and the night's remainder as the cap -- and
            # deliberately stopped applying its own `est > budget` gate to that
            # channel, precisely so a metro priced above the budget is launched
            # capped instead of skipped forever. Gating here on the whole
            # sweep's geometry would refuse exactly those launches with exit 1:
            # a real consecutive_failure, five of which quarantine the walk for
            # a 90-day cycle. Latent on a paired night (a cached census prices
            # at 0) and live for a walk-only enrolment, an aged cache, or the
            # night the paired grid sweep itself pauses -- a checkpoint is not a
            # cache entry, so the walk prices at full.
            #
            # Scoped to the provider the cap reaches, one entry per flag the
            # dispatch below actually forwards: honouring a cap for a provider
            # nothing hands it to would relax a gate nothing enforces. Read as a
            # table rather than as a chain of `provider == ...` so adding the
            # third capped provider is a row, not a fourth branch that the next
            # reader has to check for symmetry (issue #318).
            cap = {
                "kartaview": getattr(args, "kartaview_max_requests", None),
                "mapillary": getattr(args, "mapillary_max_requests", None),
                "panoramax": getattr(args, "panoramax_max_requests", None),
            }.get(provider)
            gated_requests = min(estimated_requests, cap) if cap is not None else estimated_requests
            # `gated_requests > 0` FIRST, because a collection that spends
            # nothing cannot exceed anything -- and the ledger legitimately
            # sits OVER the budget by the time this runs. A cap is a soft
            # ceiling: the tiles already in flight when it trips finish their
            # retries, so a capped night ends up to
            # `connection_limit * (TILE_MAX_TRIES - 1)` over (#318). Without
            # this term the arithmetic refuses exactly the walk the pairing
            # exists for -- census already in the shared cache, estimate 0 --
            # with exit 1, a real consecutive_failure.
            #
            # The scheduler half of this was fixed once already: `est == 0`
            # floors the request cap at 1 rather than dropping it, precisely so
            # the free collection is LAUNCHED. It reached a child that then
            # refused it, which is why both halves are stated here and in
            # `_sweep_launch_plan`.
            if gated_requests > 0 and already + gated_requests > args.daily_budget:
                logger.error(
                    "%s daily budget %d would be exceeded: %d already spent "
                    "+ %d estimated requests%s. Aborting.",
                    budget_channel,
                    args.daily_budget,
                    already,
                    estimated_requests,
                    "" if gated_requests == estimated_requests else f" (capped at {cap})",
                )
                return 1

        # Load .env so the street credential is picked up the same way the grid
        # CLI loads its own (cli.py). Done after the --estimate return so a dry
        # run needs no key at all.
        load_dotenv()
        cfg.warn_if_credentials_world_readable(find_dotenv(usecwd=True))
        config = load_config(budget_channel)

        try:
            if provider == "gsv":
                dict_results = asyncio.run(
                    collect_points_async(
                        query_points,
                        config["api_key"],
                        out_csv,
                        city_label=city.display_name,
                        batch_size=args.batch_size,
                        connection_limit=_walk_connection_limit(args, provider),
                        request_timeout=args.timeout,
                        max_retries=args.max_retries,
                        max_requests_per_minute=args.max_requests_per_minute,
                    )
                )
            elif provider == "mapillary":
                dict_results = asyncio.run(
                    collect_mapillary_street_samples_async(
                        query_points,
                        city,
                        config["access_token"],
                        out_csv,
                        match_dist_m=args.match_dist,
                        connection_limit=_walk_connection_limit(args, provider),
                        request_timeout=args.timeout,
                        max_requests_per_minute=args.mapillary_max_requests_per_minute,
                        jitter=args.mapillary_jitter,
                        max_requests=args.mapillary_max_requests,
                        deadline_monotonic=crawl_deadline_from_budget(args.mapillary_max_seconds),
                        checkpoint_path=checkpoint_path,
                        checkpoint_channel=budget_channel,
                        checkpoint_variant=args.network_type,
                        census_cache=census_cache,
                    )
                )
            elif provider == "panoramax":
                # The walk series' own history, for the shared census's
                # collapse guard (issue #407 review): its previous walk of this
                # network, strictly before run_date.
                refuse_empty_census = not args.allow_panoramax_collapse and (
                    db.street_walk_held_imagery(
                        db.get_previous_street_walk(
                            conn,
                            city.city_id,
                            run_date,
                            provider="panoramax",
                            network_type=args.network_type,
                        )
                    )
                )
                dict_results = asyncio.run(
                    collect_panoramax_street_samples_async(
                        query_points,
                        city,
                        # NO TOKEN ARGUMENT. `config` was still loaded above and
                        # holds access_token=None for this channel; passing it
                        # would suggest a credential is being honoured when the
                        # downloader has no parameter for one.
                        out_csv,
                        match_dist_m=args.match_dist,
                        connection_limit=_walk_connection_limit(args, provider),
                        request_timeout=args.timeout,
                        max_requests_per_minute=args.panoramax_max_requests_per_minute,
                        jitter=args.panoramax_jitter,
                        max_requests=args.panoramax_max_requests,
                        deadline_monotonic=crawl_deadline_from_budget(args.panoramax_max_seconds),
                        checkpoint_path=checkpoint_path,
                        checkpoint_channel=budget_channel,
                        checkpoint_variant=args.network_type,
                        census_cache=census_cache,
                        refuse_empty_census=refuse_empty_census,
                    )
                )
            elif provider == "kartaview":
                dict_results = asyncio.run(
                    collect_kartaview_street_samples_async(
                        query_points,
                        city,
                        config["access_token"],
                        out_csv,
                        match_dist_m=args.match_dist,
                        request_timeout=args.timeout,
                        max_requests_per_minute=args.kartaview_max_requests_per_minute,
                        max_requests=args.kartaview_max_requests,
                        deadline_monotonic=crawl_deadline_from_budget(args.kartaview_max_seconds),
                        checkpoint_path=checkpoint_path,
                        checkpoint_channel=budget_channel,
                        checkpoint_variant=args.network_type,
                        census_cache=census_cache,
                    )
                )
            else:
                # Unreachable while argparse gates --provider on
                # STREET_BUDGET_CHANNELS, and that is the point: this arm is
                # what makes ADDING a key safe. Before #268 it read `else:
                # <mapillary>`, so a new provider's first walk would have gone
                # to tiles.mapillary.com carrying that provider's token and
                # been published under that provider's filename -- a plausible
                # success, not a crash. Raise instead, so wiring a channel
                # without a collector stops the walk rather than mislabelling
                # one. street_cost_model() guards the same seam for pricing.
                raise ValueError(
                    f"No street collector for provider {provider!r}. Add a dispatch "
                    f"arm here beside its STREET_BUDGET_CHANNELS entry."
                )
        except Exception as e:
            # Failed crawls still spent real requests; record them so a later
            # budget check doesn't overspend the street channel. This runs for
            # a host-unavailable failure too (HostUnavailableError IS a
            # DownloadError) — a Mapillary walk blocked partway through the
            # tile census has spent real requests, and a busy-lock failure has
            # spent none, so the same accounting is correct for both.
            #
            # `except Exception`, not DownloadError, and cli.py's register_run
            # arm says why in the same words: a Mapillary walk whose POST-FETCH
            # tail dies (ENOSPC on the gzip write, a read-back failure) raises
            # OSError/ValueError with the spend attached by the collector — and
            # because its checkpoint survives and the resume re-finalizes for ~0
            # new requests, a spend missed here would never land in ANY ledger
            # row (PR #251 review, and #256 for this path). Narrower than that,
            # the tail's requests were simply lost with the process and a re-run
            # bought them again, so nothing went unrecorded.
            spent = getattr(e, "api_requests", 0)
            if spent:
                db.add_api_usage(conn, run_date, spent, provider=budget_channel)
                logger.warning(
                    "Recorded %d %s requests spent by the failed crawl", spent, budget_channel
                )
            if isinstance(e, CensusNotCachedError):
                # The provider's loader refused an entry the marker probe above
                # accepted (a torn part, a newer checkpoint of this walk's own),
                # and required mode stopped the fetch before its first request
                # (issue #496). Not breakage: nothing was asked and nothing is
                # owed, so INFO and its own code, ahead of the DownloadError arm.
                logger.info("%s", e)
                return CENSUS_NOT_CACHED_EXIT_CODE
            if isinstance(e, SweepIncompleteError):
                # PROGRESS, not breakage: the sweep stopped at its request cap
                # or deadline and CHECKPOINTED what it paid for, so the next
                # run resumes instead of re-paying. Logged at INFO without a
                # traceback and given its own exit code, exactly as the grid
                # CLI does (cli.py) -- the scheduler amnesties 83 rather than
                # counting a consecutive_failure, and folding this into 1 would
                # quarantine a city that is making progress every night.
                # The stop phrase is what the scheduler reads back out of this
                # log to say WHICH ceiling paused the crawl (issue #344).
                logger.info(
                    "%s crawl paused at %s/%s %s (%s); re-run to resume from %s",
                    provider,
                    e.units_done,
                    e.unit_count,
                    e.unit_name,
                    e.stop_phrase,
                    e.checkpoint_path,
                )
                return SWEEP_INCOMPLETE_EXIT_CODE
            if isinstance(e, DownloadError):
                logger.error("Collection failed: %s", e)
            else:
                # Not a provider condition: log the traceback, since this is the
                # only record of it (run_collect's caller has no handler).
                logger.exception("Collection failed after the fetch: %s", e)
            if isinstance(e, HostUnavailableError):
                return host_exit_code(e)
            return 1

        df = dict_results["df"]
        db.add_api_usage(conn, run_date, dict_results["api_requests"], provider=budget_channel)

        # Reject a crawl dominated by credential/quota denials (cf. the grid
        # pipeline): it says nothing about coverage and must not be cataloged.
        failure_reason = detect_systemic_failure(df)
        if failure_reason:
            rejected_path = f"{out_csv}.rejected"
            os.replace(out_csv, rejected_path)
            logger.error(
                "Streetwalk run rejected, not cataloged: %s. Raw responses kept at %s",
                failure_reason,
                rejected_path,
            )
            return 1

        covered = compute_streetwalk_coverage(
            edges,
            samples,
            df,
            run_date.isoformat(),
            provider=provider,
            match_dist_m=args.match_dist,
        )
        geojson = build_streetwalk_geojson(
            covered,
            city_id=city.city_id,
            provider=provider,
            run_date=run_date.isoformat(),
            spacing_m=args.spacing,
            match_dist_m=args.match_dist,
            source_csv=csv_name,
            network_type=args.network_type,
            network_window=edges.attrs.get(EDGES_WINDOW_ATTR),
        )
        # The largest >= 90%-covered square (issue #493), into the artifact's
        # metadata and so into the row below. Never fail a paid-for crawl over
        # one derived figure: without it the block is absent and the row's
        # status NULL, which the night's Done: line counts and
        # scripts/backfill_streetwalk_best_area.py repairs.
        best_area_block = None
        try:
            best_area_block = attach_best_area(
                geojson,
                df,
                run_date=run_date.isoformat(),
                provider=provider,
                spacing_m=args.spacing,
                match_dist_m=args.match_dist,
            )
        except Exception:
            logger.exception("The best-area figure failed; continuing without it")
        with gzip.open(out_coverage, "wt", encoding="utf-8") as fh:
            json.dump(geojson, fh)

        totals = geojson["properties"]["metadata"]["totals"]
        walk_id = db.register_street_walk(
            conn,
            city_id=city.city_id,
            run_date=run_date,
            csv_filename=csv_name,
            provider=provider,
            coverage_filename=coverage_name,
            network_type=args.network_type,
            spacing_m=args.spacing,
            match_dist_m=args.match_dist,
            sample_points=len(samples),
            edges_total=totals["edges"],
            edges_fully_covered=totals["edges_fully_covered"],
            mean_edge_coverage=totals["mean_edge_coverage"],
            coverage_pct_by_length=totals["coverage_pct_by_length"],
            coverage_pct_by_length_any=totals["coverage_pct_by_length_any"],
            coverage_by_highway=json.dumps(
                geojson["properties"]["metadata"]["coverage_by_highway"]
            ),
            # Absolute street length (v12), fraction-weighted like the
            # percentages beside it. All indexed, not `.get()`-guarded: this
            # artifact was just built above by the CURRENT
            # summarize_streetwalk_coverage, which emits all four
            # unconditionally — a pre-#116 frame lacking coverage_fraction_any
            # still yields a length, because that function synthesizes the
            # column from coverage_fraction before summing. The salvage and
            # backfill paths DO guard the any-imagery length, for the reason
            # that does not apply here: they read artifacts off disk, and ones
            # written between #99 and the any-imagery split carry length_km
            # without length_km_covered_any.
            length_km=totals["length_km"],
            length_km_covered=totals["length_km_covered"],
            length_km_covered_any=totals["length_km_covered_any"],
            median_covered_age_years=totals["median_covered_age_years"],
            best_area=best_area_block,
            # The CRAWL's cost across resumes, not this process's: the row
            # describes the walk. add_api_usage above is fed the per-process
            # figure because it is additive and keyed by (date, provider) --
            # see the same split in cli.py's register_run (#239, #256).
            api_requests=dict_results.get("api_requests_total", dict_results["api_requests"]),
            # Which channel actually paid for this census and when it observed
            # the provider (issue #290). A walk on a paired night costs 0, and
            # these are what make that 0 legible rather than alarming; NULL for
            # gsv, which has no census to share.
            census_fetched_by=dict_results.get("census_fetched_by"),
            census_fetched_at=dict_results.get("census_fetched_at"),
            started_at=dict_results.get("started_at"),
            finished_at=dict_results.get("finished_at") or datetime.now(UTC).isoformat(),
        )

        # Only now is the checkpoint spent: the street_walks row is committed,
        # so the crawl's cost is durable and every remaining failure is cheap (a
        # lost diff or manifest rebuilds from artifacts already on disk).
        # Discarding before this line would make a register failure cost the
        # whole census again -- the placement cli.py already reasons through,
        # and the walk path had no discard at all until #256.
        if dict_results.get("checkpoint_path"):
            discard_checkpoint(dict_results["checkpoint_path"])

        # Diff against the previous walk of this series (issue #101) — before
        # the manifest refresh below so the manifest immediately advertises
        # the change block. A no-op on every first walk. Never fail a fully
        # paid-for, already-cataloged crawl over its diff: the pair can be
        # re-diffed offline.
        change = None
        try:
            change = compute_and_record_walk_diff(
                conn,
                data_dir=data_dir,
                city_id=city.city_id,
                walk_id=walk_id,
                run_date=run_date,
                provider=provider,
                network_type=args.network_type,
                spacing_m=float(args.spacing),
                match_dist_m=float(args.match_dist),
                fc_new=geojson,
            )
        except Exception:
            logger.exception("Walk diff failed; continuing (walk is cataloged)")

        # Refresh the sidecar manifest so the city page can actually find this
        # artifact (issue #155). The collector is a manual CLI outside the
        # scheduler, and the manifest is only otherwise rebuilt by a nightly
        # run-due or an explicit regenerate-aggregate — without this a freshly
        # collected walk would publish but stay invisible until the next one of
        # those. Catalog-driven and cheap (one small query, no artifact reads).
        manifest = generate_streetwalk_manifest(conn, data_dir)

        logger.info(
            "Wrote %s and %s (manifest: %d walks)",
            out_csv,
            out_coverage,
            len(manifest["walks"]),
        )
        # The any-imagery number only says something new for a provider that
        # publishes flat imagery too; for GSV it is the 360° number by
        # construction, so don't print it twice. Tested by equality rather than
        # by naming providers, so a new census arm needs no edit here.
        any_note = (
            ""
            if totals["coverage_pct_by_length_any"] == totals["coverage_pct_by_length"]
            else f", {totals['coverage_pct_by_length_any']}% including flat imagery"
        )
        unit = street_cost_model(provider).unit
        print(
            f"{city.city_id} [streetwalk {provider}/{args.network_type} {run_date}]: "
            f"{len(samples)} samples over {totals['edges']} edges "
            f"({dict_results['api_requests']} {unit}); "
            f"mean edge coverage {totals['mean_edge_coverage']:.3f}, "
            f"{totals['coverage_pct_by_length']}% of street-km covered"
            f"{any_note} "
            f"({totals['edges_fully_covered']}/{totals['edges']} edges fully covered)"
        )
        if change is not None:
            delta = change["coverage_pct_by_length_delta"]
            delta_note = f"{delta:+.1f} pp by length" if delta is not None else "delta n/a"
            print(
                f"  since {change['from']}: {delta_note}, "
                f"{change['edges_gained_coverage']} edges gained / "
                f"{change['edges_lost_coverage']} lost coverage, "
                f"{change['nearest_pano_date_changed']} pano-date changes"
            )
        return 0
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Road-walk street-coverage collection (issue #99)."
    )
    parser.add_argument("city", help="City query or catalog slug (e.g. 'Seattle, WA')")
    parser.add_argument(
        "--provider",
        choices=sorted(STREET_BUDGET_CHANNELS),
        default=DEFAULT_PROVIDER,
        help=(
            "Imagery provider to walk (default: gsv). Each is metered against "
            "its own isolated street budget channel (gsv_streets / "
            "kartaview_streets / mapillary_streets / panoramax_streets); gsv "
            "costs one request per sample point, while mapillary and panoramax "
            "read a tile census and kartaview a radius sweep — all three priced "
            "by the city's bbox area, not by spacing, and all three free when "
            "the paired grid run already cached that census. Use --estimate to "
            "price a city before spending."
        ),
    )
    parser.add_argument(
        "--spacing",
        # Integer metres only: the artifact filename encodes spacing as an
        # integer `sp{N}` token (naming.generate_streetwalk_filename), so a
        # fractional spacing would silently truncate (12.5 -> "sp12") and
        # misrepresent the run. Reject it at the CLI instead.
        type=int,
        default=DEFAULT_SPACING_M,
        help=f"Along-edge sample spacing in whole metres (default: {DEFAULT_SPACING_M})",
    )
    parser.add_argument(
        "--match-dist",
        type=float,
        default=DEFAULT_MATCH_DIST_M,
        help=f"Max sample-to-pano distance in metres (default: {DEFAULT_MATCH_DIST_M})",
    )
    parser.add_argument(
        "--network-type",
        default=DEFAULT_NETWORK_TYPE,
        choices=sorted(STREETWALK_NETWORK_TOKENS),
        help=(
            "OSM network to walk (default: drive — motorized public roads only). "
            "'all_public' adds alleys, footways, park paths, pedestrian streets, "
            "cycleways and steps. Each network type is its own walk series: the "
            "artifacts carry a network token and the catalog keys on it, so a "
            "broad walk never overwrites a drive walk"
        ),
    )
    parser.add_argument(
        "--run-date",
        default=None,
        help=(
            "Collection date YYYY-MM-DD (default: today, UTC -- the same clock the grid run "
            "and the scheduler date a snapshot by, so an evening walk pairs with its grid run "
            "and reuses its census; #347)"
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-collect this run-date, removing any existing snapshot first",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Re-download (re-freeze) the OSM network instead of using the cache",
    )
    parser.add_argument(
        "--estimate",
        action="store_true",
        help="Report edge/sample/query counts and exit — no API key or requests needed",
    )
    parser.add_argument(
        "--refetch-census",
        action="store_true",
        help="""Ask the provider again instead of reusing the census the grid
             run (or the other --network-type) already fetched for this city
             and bbox (issue #290). A no-op for gsv, which has no census. DELIBERATELY SEPARATE FROM --force: --force
             clears this run date's artifacts, and a walk whose tail died after
             writing its CSV is re-run with --force and must re-finalize for
             zero requests rather than re-pay a census it already bought.""",
    )
    parser.add_argument(
        "--require-cached-census",
        action="store_true",
        help="""Reuse the census already in the shared cache for this city and
             bbox, or exit 91 having asked the provider NOTHING (issue #496).
             The scheduler passes it to a walk it pulled into its grid run's
             night: a walk that is not due, so it must never pay a census of its
             own. Refused with --refetch-census and with --provider gsv, which
             has no census.""",
    )
    parser.add_argument(
        "--allow-panoramax-collapse",
        action="store_true",
        help="""Publish a Panoramax walk whose census holds NO imagery even
             though this series' previous walk (same city and --network-type)
             covered some street length (issue #407). Without it such a walk is
             refused (exit 1): a meta-catalog answering 204 for every tile looks
             exactly like a city that lost every picture. Ignored by other
             providers.""",
    )
    parser.add_argument("--batch-size", type=int, default=100)
    # DEFAULTED PER PROVIDER, not here (see `_walk_connection_limit`): 50 is a
    # GSV-sized number, and the flag is shared by four arms whose hosts are not.
    # The numbers are read from the table rather than spelled, because this help
    # text advertised a default the scheduler then overrode on every scheduled
    # walk -- a promise no nightly run kept (see `_street_collect_cmd`).
    parser.add_argument(
        "--connection-limit",
        type=int,
        default=None,
        help=(
            "Max concurrent requests. Default is the provider's own: "
            f"{GSV_WALK_CONNECTION_LIMIT} for gsv, "
            f"{MAPILLARY_WALK_CONNECTION_LIMIT} for mapillary and "
            f"{PANORAMAX_WALK_CONNECTION_LIMIT} for panoramax -- the last two are "
            "what each one's grid run already uses on the same per-IP host. "
            "A scheduled walk is never handed more than "
            "its provider's number; an explicit value here still wins, and is "
            "logged when it exceeds that number."
        ),
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument(
        "--max-requests-per-minute",
        type=int,
        default=DEFAULT_MAX_REQUESTS_PER_MINUTE,
        help=(
            "Client-side pacing cap for the gsv_streets key "
            f"(default: {DEFAULT_MAX_REQUESTS_PER_MINUTE}); <= 0 disables pacing"
        ),
    )
    parser.add_argument(
        "--mapillary-max-requests-per-minute",
        type=int,
        default=DEFAULT_TILE_REQUESTS_PER_MINUTE,
        help=(
            "Client-side pacing cap for Mapillary vector-tile requests "
            f"(default: {DEFAULT_TILE_REQUESTS_PER_MINUTE}); <= 0 disables "
            "pacing. Separate from the gsv_streets cap because Mapillary's "
            "tile CDN rate-limits per IP, so exceeding it blocks every "
            "Mapillary channel on this host at once (issue #198)"
        ),
    )
    parser.add_argument(
        "--mapillary-jitter",
        type=jitter_fraction,
        default=DEFAULT_TILE_JITTER,
        help=(
            "Randomize the gap between Mapillary tile requests: a floor of "
            "(1 - this) x the mean gap plus an exponential tail scaled to this, "
            "so the mean rate is unchanged and this is the gaps' coefficient of "
            f"variation (default: {DEFAULT_TILE_JITTER}; 0 restores an exact "
            "cadence). Rate and daily volume were both falsified as the per-IP "
            "block trigger, so the metronomic request pattern is the axis under "
            "test (issue #292)"
        ),
    )
    parser.add_argument(
        "--panoramax-max-requests-per-minute",
        type=int,
        default=PANORAMAX_TILE_REQUESTS_PER_MINUTE,
        help=(
            "Client-side pacing cap for Panoramax tile requests "
            f"(default: {PANORAMAX_TILE_REQUESTS_PER_MINUTE}); <= 0 disables "
            "pacing. Its own flag, and the LOWEST default tile pace in the repo "
            "(production runs 60/min since #405 stage 1): "
            "Panoramax documents no rate limit and returns no "
            "X-RateLimit-*/Retry-After header, so there is no ceiling to pace "
            "against and the conservative number is the honest one. It is "
            "volunteer-run infrastructure with no credential identifying us. "
            "Half the Mapillary module's exported 60, though the margin against "
            "what Mapillary actually RUNS at is smaller -- both Mapillary "
            "channels are configured to 40 (#292) (issues #316, #331)"
        ),
    )
    parser.add_argument(
        "--panoramax-jitter",
        type=jitter_fraction,
        default=PANORAMAX_TILE_JITTER,
        help=(
            "Randomize the gap between Panoramax tile requests, the same "
            "shifted-exponential shape and coefficient of variation as "
            f"--mapillary-jitter (default: {PANORAMAX_TILE_JITTER}; 0 restores "
            "an exact cadence)"
        ),
    )
    parser.add_argument(
        "--panoramax-max-requests",
        # positive_int for the reason both flags above carry it: 0 is not
        # "off", it is a crawl that stops before committing a tile,
        # checkpoints nothing, and exits 83 telling the operator to re-run.
        type=positive_int,
        default=None,
        help=(
            "Stop the walk's Panoramax tile census after this many requests and "
            "CHECKPOINT the rest. Nothing is published and the run exits "
            f"{SWEEP_INCOMPLETE_EXIT_CODE}, so the next run resumes rather than "
            "re-paying (issues #318, #335). A soft ceiling: requests already in "
            "flight are allowed to finish. Default: fetch every tile."
        ),
    )
    parser.add_argument(
        "--kartaview-max-requests-per-minute",
        # A float since issue #452, so the scheduler's "1.5" is not ARGV
        # REJECTED (exit 2).
        type=float,
        default=DEFAULT_SWEEP_REQUESTS_PER_MINUTE,
        help=(
            "Client-side pacing cap for KartaView sweep requests; fractions "
            f"allowed (default: {DEFAULT_SWEEP_REQUESTS_PER_MINUTE:g}, i.e. "
            f"{DEFAULT_SWEEP_REQUESTS_PER_MINUTE * 60:g}/hour); <= 0 disables "
            "pacing. Its own flag rather than the Mapillary one because "
            "api.kartaview.org is a separate per-IP-metered host, shared with no "
            "other channel (issue #258). The default sits under the documented "
            "anonymous ceiling of 100/hour: the authenticated tier is "
            "unverifiable since 2026-10-22, when the API moved to a host that "
            "validates no token (issue #452)"
        ),
    )
    parser.add_argument(
        "--mapillary-max-requests",
        # positive_int for the same reason the KartaView flag below carries it:
        # 0 is not "off", it is a crawl that stops before committing a tile,
        # checkpoints nothing, and exits 83 telling the operator to re-run.
        type=positive_int,
        default=None,
        help=(
            "Stop the walk's Mapillary tile census after this many requests and "
            "CHECKPOINT the rest. Nothing is published and the run exits "
            f"{SWEEP_INCOMPLETE_EXIT_CODE}, so the next run resumes rather than "
            "re-paying (issue #318). A soft ceiling: requests already in flight "
            "are allowed to finish. Default: fetch every tile."
        ),
    )

    parser.add_argument(
        "--kartaview-max-requests",
        # Not `int`: 0 here is the same trap the grid CLI refuses at parse time
        # -- it spends the whole calibration ladder, checkpoints zero cells,
        # and exits 83 telling the operator to re-run, which loops. The guard
        # was on the grid flag and absent on this copy of it (#273).
        type=positive_int,
        default=None,
        help=(
            "Hard ceiling on the requests this KartaView walk may issue. The "
            "--daily-budget gate is priced from estimate_sweep_requests, which "
            "is a geometric FLOOR (measured overhead 1.80x, and Yogyakarta ran "
            "3.0x), so a gate that passes does not bound what the sweep then "
            "spends against a host that meters by IP. Stopping at the cap "
            "checkpoints the work and exits "
            f"{SWEEP_INCOMPLETE_EXIT_CODE}, so the next run resumes rather "
            "than re-paying (issues #238, #273)"
        ),
    )
    # --kartaview-max-seconds / --mapillary-max-seconds / --panoramax-max-seconds
    # (issue #344), declared by the same helper cli.py calls.
    add_crawl_clock_arguments(parser)
    parser.add_argument(
        "--daily-budget",
        type=int,
        default=None,
        help=(
            "Today's FULL ceiling for this provider's street budget channel "
            "(gsv_streets / kartaview_streets / mapillary_streets / "
            "panoramax_streets). Abort when "
            "the ledger's spend so far plus this collection's estimated "
            "requests would exceed it — pass the whole daily budget, not what "
            "is left of it"
        ),
    )
    add_overpass_retry_arguments(parser)
    parser.add_argument("--data-dir", default=get_default_data_dir(), help="Data directory")
    parser.add_argument(
        "--db-path",
        default=None,
        help="Catalog DB path (default: the DB inside --data-dir)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    )
    return parser


def main(argv: list | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Contradictions, refused by name with argparse's exit (issue #496): a walk
    # that may only reuse the cache can neither refetch it nor walk gsv, which
    # has no census to reuse.
    if args.require_cached_census and args.refetch_census:
        parser.error("--require-cached-census cannot be combined with --refetch-census")
    if args.require_cached_census and args.provider not in CENSUS_PROVIDERS:
        parser.error(
            f"--require-cached-census needs a census provider; --provider {args.provider} "
            f"has no census to reuse"
        )
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return run_collect(args)


if __name__ == "__main__":
    sys.exit(main())
