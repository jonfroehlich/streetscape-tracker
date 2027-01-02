"""
Command-line interface for the GSV Metadata Tracker tool.

Each invocation collects one dated snapshot ("run") of a city per imagery
provider named by --provider, a comma-separated channel LIST defaulting to
`gsv,mapillary` (issue #247). The named providers run back-to-back with the
same run date, so their series stay in sync; `--provider all` collects every
naming.KNOWN_PROVIDERS member and is never the default, because a KartaView
sweep is hours of serial wall-clock for a metro. Runs are cataloged in a
SQLite database (see db.py); a city's grid geometry is frozen in the catalog
at first registration so that all future runs sample the exact same grid and
run-to-run diffs are meaningful.

Skip policy (per provider): if the provider's latest run is newer than
--min-days-since-last-run days, that provider is skipped without
downloading (use --force to override).

Concurrent API requests are controlled by two key parameters:

1. batch_size: How many API requests we prepare and queue up at once
   - Example: batch_size=200 means we prepare 200 requests in one batch
   - Larger batch sizes mean more memory usage but better throughput

2. connection_limit: Maximum number of concurrent connections to the API
   - Example: connection_limit=100 means only 100 requests can be in-flight at once
   - This helps prevent overwhelming the network or API
"""

import argparse
import asyncio
import logging
import os
import sys
from datetime import date, datetime

from dotenv import find_dotenv, load_dotenv

from . import (
    clock,
    config,
    create_visualization_map,
    db,
    display_search_area,
    download_gsv_metadata_async,
    download_kartaview_metadata_async,
    download_mapillary_metadata_async,
    download_panoramax_metadata_async,
    get_city_location_data,
    get_search_dimensions,
    load_config,
    open_in_browser,
)
from .analysis import calculate_run_stats, detect_systemic_failure, print_df_summary
from .checkpointing import crawl_store_for, discard_checkpoint
from .city_registration import (
    CENTER_SOURCE_FROZEN,
    CityResolutionError,
    cap_dimensions,
    choose_center,
    enable_hint,
    new_city_identity,
    registered_city_for_identity,
    resolve_or_register_city,
    warn_overrides_ignored,
)
from .diff import compute_run_diff, generate_diff_filename, sync_diff_detail, window_moved
from .download_common import (
    SWEEP_INCOMPLETE_EXIT_CODE,
    HostBusyError,
    HostUnavailableError,
    SweepIncompleteError,
    add_crawl_clock_arguments,
    crawl_deadline_from_budget,
    host_exit_code,
    jitter_fraction,
    positive_int,
)
from .download_gsv import PIPELINE_DEPTH, max_requests_in_flight
from .download_kartaview import (
    DEFAULT_REQUEST_TIMEOUT_S,
    DEFAULT_SWEEP_REQUESTS_PER_MINUTE,
)
from .download_mapillary import DEFAULT_TILE_JITTER, DEFAULT_TILE_REQUESTS_PER_MINUTE
from .download_panoramax import DEFAULT_TILE_JITTER as DEFAULT_PANORAMAX_JITTER
from .download_panoramax import (
    DEFAULT_TILE_REQUESTS_PER_MINUTE as DEFAULT_PANORAMAX_REQUESTS_PER_MINUTE,
)
from .fileutils import load_city_csv_file
from .json_summarizer import (
    generate_aggregate_v2,
    generate_city_metadata_summary_as_json,
    generate_driving_plan_summary,
    generate_streetwalk_manifest,
)
from .naming import KNOWN_PROVIDERS, generate_run_filename, same_grid_geometry
from .paths import get_default_data_dir, get_default_vis_dir

logger = logging.getLogger(__name__)


# Promoted to download_common so the road-walk collector's copy of the same
# flag gets the same guard (issue #273); kept as an alias so nothing that
# already reads `_positive_int` in this module has to move with it.
_positive_int = positive_int


# The default channel set. Stating it beats a keyword whose meaning drifts with
# the provider count: `both` named two of two when it was written and names two
# of THREE today (issue #247), so redefining it in place would have added
# KartaView's mandatory credential and its hours-long serial sweep to every bare
# `streetscape_tracker.py "City"`.
#
# The tuple is the source of truth and the argv spelling is DERIVED from it. The
# reverse — one string, split back apart wherever a list is needed — was a
# measured trap, not a hypothetical one: this constant is also help text, so
# reformatting it to the more readable "gsv, mapillary" is an ordinary edit, and
# the one consumer that split it without stripping resolved `--provider both` to
# ['gsv'] and exited 0 under exactly that edit (PR #263 review).
DEFAULT_PROVIDERS: tuple[str, ...] = ("gsv", "mapillary")
DEFAULT_PROVIDERS_ARG = ",".join(DEFAULT_PROVIDERS)

# Retired spelling of DEFAULT_PROVIDERS, still accepted. Cron entries, shell
# history and `run_cities.py` pass-through arguments must not break over a
# rename; it warns and expands to exactly what it always meant.
_LEGACY_PROVIDER_ALIAS = "both"


def _parse_provider_list(value: str) -> list[str]:
    """
    argparse type for `--provider`: a comma-separated channel list (issue #247).

    Accepts any mix of provider names, the keyword `all` (every member of
    ``naming.KNOWN_PROVIDERS``) and the deprecated `both`. Returns the selection
    ordered by KNOWN_PROVIDERS rather than by what was typed, and with
    duplicates collapsed, so `--provider mapillary,gsv` and `--provider gsv`
    twice both behave — mirroring ``scheduler._select_providers``, which filters
    out of ``enabled_providers()`` for the same reason.

    `all` is derived from the naming contract, never restated, so a fourth
    provider joining KNOWN_PROVIDERS cannot be silently OMITTED from `all` the
    way KartaView would have been silently INCLUDED in a redefined `both`. That
    cuts both ways, which is the cost of deriving it: `all` also NAMES a token
    the rest of the CLI may not yet be able to collect, without anyone typing
    it. Selecting a provider is not the same as supporting one — that still
    takes a ``config.load_config`` arm and a ``_collect_one_run`` dispatch arm —
    so the dispatch refuses an unknown token rather than falling through to GSV,
    and ``test_every_known_provider_reaches_its_own_downloader`` asserts set
    equality against KNOWN_PROVIDERS so the gap cannot open quietly.

    `all` is deliberately never the default — a KartaView sweep is paced at 1.5
    requests/minute (the anonymous tier, #452) and serial, so a metro is hours of wall-clock, and nobody
    should get that by typing nothing.

    An empty selection is refused rather than returned. `--provider ""` and
    `--provider ,` are both reachable (argparse hands the type function whatever
    string it was given), and falling through with an empty list would collect
    nothing while exiting 0 — the zero-channel no-op ``_select_providers``
    refuses for the scheduler.
    """
    names = [n.strip() for n in value.split(",") if n.strip()]
    if not names:
        raise argparse.ArgumentTypeError(
            f"no channel named (got {value!r}); expected one or more of "
            f"{', '.join(KNOWN_PROVIDERS)}, or 'all'"
        )
    selected: set[str] = set()
    for name in names:
        if name == "all":
            selected.update(KNOWN_PROVIDERS)
        elif name == _LEGACY_PROVIDER_ALIAS:
            # Parse time is before logging is configured (see main()), so this
            # goes straight to stderr rather than through the logger.
            print(
                f"warning: --provider {_LEGACY_PROVIDER_ALIAS} is deprecated and now "
                f"names two of {len(KNOWN_PROVIDERS)} providers; it still means "
                f"'{DEFAULT_PROVIDERS_ARG}'. Use --provider {DEFAULT_PROVIDERS_ARG} "
                f"(the default), or --provider all for every provider.",
                file=sys.stderr,
            )
            selected.update(DEFAULT_PROVIDERS)
        elif name in KNOWN_PROVIDERS:
            selected.add(name)
        else:
            raise argparse.ArgumentTypeError(
                f"unknown provider {name!r}; expected one or more of "
                f"{', '.join(KNOWN_PROVIDERS)}, or 'all'"
            )
    return [p for p in KNOWN_PROVIDERS if p in selected]


def parse_args():
    """
    Parse and validate command line arguments.

    Supports two optional override mechanisms (used only when a city is not
    yet registered in the catalog; registered cities reuse their frozen
    geometry so grids align across runs):

    1. --lat / --lng: Override geocoded city center coordinates.
    2. --width / --height: Override inferred city boundary dimensions.

    For the Google Street View Static API (30,000 requests/minute limit):
    - Conservative: batch_size=100, connection_limit=50
    - Moderate: batch_size=200, connection_limit=100
    - Aggressive: batch_size=400, connection_limit=200

    Returns:
        argparse.Namespace: Parsed command line arguments
    """
    parser = argparse.ArgumentParser(
        description="GSV Metadata Tracker", formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )

    parser.add_argument("city", help="City name to analyze")

    parser.add_argument(
        "--provider",
        # Selectable from the naming contract rather than from a hand-kept list,
        # which is the kind that drifts one provider behind. Selectable is all it
        # is, though: a provider that joins KNOWN_PROVIDERS is nameable here at
        # once, and still needs a `load_config` arm and a `_collect_one_run`
        # dispatch arm before it can COLLECT. `all` makes that gap reachable
        # without anyone typing the new token, so
        # test_every_known_provider_reaches_its_own_downloader pins it shut.
        #
        # The default is the STRING spelling, not the tuple, on purpose:
        # argparse runs `type` only over a string default and passes anything
        # else straight through, so this is what makes args.provider a parsed
        # channel list when nobody types the flag — while
        # ArgumentDefaultsHelpFormatter still renders the default as the list an
        # operator would type. Load-bearing and invisible, so
        # test_omitting_provider_runs_the_type_function_over_the_default pins it.
        # (Comma-separated only, not also repeatable like `scheduler run-due
        # --provider`: argparse's append action cannot carry a displayable
        # default without the shared-mutable-default trap, and the comma form
        # covers every use.)
        type=_parse_provider_list,
        default=DEFAULT_PROVIDERS_ARG,
        metavar="LIST",
        help="Comma-separated imagery provider(s) to collect: "
        f"{', '.join(KNOWN_PROVIDERS)}, or 'all' for every one of them. Each "
        "provider keeps its own independent run series (dated files, diffs, "
        "skip policy) on the same frozen city grid, and the providers named "
        "here run back-to-back with the same run date so their series stay in "
        "sync. The default does NOT include KartaView, which must be asked for "
        "by name or via 'all': its sweep is paced at "
        f"{DEFAULT_SWEEP_REQUESTS_PER_MINUTE} requests/minute and serial, so "
        "a large city is hours of wall-clock and should never be something "
        "you get by typing nothing. The retired spelling 'both' is still "
        "accepted, with a warning.",
    )

    parser.add_argument(
        "--download-dir",
        type=str,
        help="Dir to save downloaded data (defaults to ./data)",
        default=get_default_data_dir(),
    )

    parser.add_argument(
        "--width",
        type=float,
        default=None,
        help="Search grid width in meters. Only used when the city is not "
        "yet registered; registered cities reuse frozen geometry. Without "
        "--lat/--lng the grid is centered on the geocoder's point for the query. "
        "(Default if inference fails: 1000m)",
    )

    parser.add_argument(
        "--height", type=float, default=None, help="Search grid height in meters. See --width."
    )

    parser.add_argument(
        "--lat",
        type=float,
        default=None,
        help="Latitude of city center. Must be used with --lng. Only used "
        "when the city is not yet registered.",
    )

    parser.add_argument(
        "--lng", type=float, default=None, help="Longitude of city center. Must be used with --lat."
    )

    parser.add_argument(
        "--step",
        type=float,
        default=20,
        help="Step size in meters between sample points in the grid "
        "(only used when the city is not yet registered)",
    )

    # Temporal tracking / run policy
    run_group = parser.add_argument_group("Run Policy")
    run_group.add_argument(
        "--run-date",
        type=date.fromisoformat,
        default=None,
        metavar="YYYY-MM-DD",
        help="Date recorded for this run (default: today, UTC). Embedded in the output filename.",
    )
    run_group.add_argument(
        "--force", action="store_true", help="Collect even if a recent run exists"
    )
    run_group.add_argument(
        "--refetch-census",
        action="store_true",
        help="""Ask the provider again instead of reusing a census another
             channel already fetched for this city and bbox (mapillary and
             kartaview only, issue #290). DELIBERATELY SEPARATE FROM --force:
             --force is about this run DATE's artifacts, and a collection whose
             tail crashed after writing its CSV is re-run with --force and must
             re-finalize for zero requests rather than re-pay a census it
             already bought. This flag is about the OBSERVATION, for an operator
             who wants it taken now. A refetch still promotes its result, so the
             consumers behind it get the fresher census.""",
    )
    run_group.add_argument(
        "--allow-panoramax-collapse",
        action="store_true",
        help="""Publish a Panoramax census that holds NO imagery even though
             this city's previous Panoramax run held some (issue #407). Without
             it such a run is refused (exit 1), because a meta-catalog that
             answers 204 for every tile looks exactly like a city that lost
             every picture. Pass it only after checking the endpoint by hand;
             the accepted empty run then becomes the series' new baseline.""",
    )
    run_group.add_argument(
        "--min-days-since-last-run",
        type=int,
        default=80,
        help="Skip (exit 0) if the latest run is newer than this many days",
    )
    run_group.add_argument(
        "--db-path",
        type=str,
        default=None,
        help="Path to the run catalog database (default: {download-dir}/streetscape_tracker.db)",
    )
    run_group.add_argument(
        "--no-publish-json",
        action="store_true",
        help="Skip regenerating the aggregate cities.json.gz (the per-run "
        "JSON is always written). Useful in batch/scheduler contexts "
        "that regenerate the aggregate once at the end.",
    )

    # Parameters controlling concurrent processing
    concurrency_group = parser.add_argument_group("Concurrency Control")
    concurrency_group.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="""Number of requests to prepare and queue at once.
             The GSV engine keeps a few batches in flight at once, so a
             --connection-limit above that many batches' worth is clamped to it
             with a warning (no more requests are ever in flight).
             Higher values use more memory
             but can be more efficient. API limit is 500/second.""",
    )

    concurrency_group.add_argument(
        "--connection-limit",
        type=int,
        default=50,
        help="""Maximum number of concurrent connections to the API.
             Controls how many requests are actually in-flight at once.
             Clamped, with a warning, to the few batches' worth of requests the
             GSV engine keeps in flight: sockets past that never get work.
             Conservative values prevent overwhelming the network or API.""",
    )

    concurrency_group.add_argument(
        "--max-requests-per-minute",
        type=int,
        default=24_000,
        help="""Client-side cap on GSV metadata requests per minute (gsv
             provider only). Default 24,000 is 80%% of the API's default
             30,000/min project quota; scale with your granted quota.
             0 disables pacing. Exceeding the server-side quota returns
             OVER_QUERY_LIMIT responses, which burn retries and can abort
             the run.""",
    )

    concurrency_group.add_argument(
        "--mapillary-max-requests-per-minute",
        type=int,
        default=DEFAULT_TILE_REQUESTS_PER_MINUTE,
        help=f"""Client-side cap on Mapillary vector-tile requests per minute
             (mapillary provider only). Separate from the GSV cap above
             because the limit it respects is a different KIND: Mapillary's
             tile CDN rate-limits per IP rather than per token or project,
             and exceeding it blocks the whole host — every Mapillary channel
             at once, including the nightly scheduler's. Default
             {DEFAULT_TILE_REQUESTS_PER_MINUTE}; 0 disables pacing.""",
    )

    concurrency_group.add_argument(
        "--mapillary-jitter",
        type=jitter_fraction,
        default=DEFAULT_TILE_JITTER,
        help=f"""Randomize the gap between Mapillary tile requests (mapillary
             provider only): each gap is a floor of (1 - this) x the mean plus
             an exponential tail scaled to this, so the mean rate is unchanged
             and this number is the gaps' coefficient of variation (1.0 is an
             organic client's Poisson arrivals). A saturated token bucket emits
             tiles at an exact cadence, and after three per-IP blocks that
             regularity is the one property of our traffic never changed between
             restarts — rate and daily volume were both falsified as the trigger
             (issue #292). Default {DEFAULT_TILE_JITTER}; 0 restores the exact
             cadence.""",
    )

    concurrency_group.add_argument(
        "--mapillary-max-requests",
        type=_positive_int,
        default=None,
        help="""Stop a Mapillary tile census after this many requests and
             CHECKPOINT the rest (mapillary provider only, issue #318). Not a
             sampling knob: nothing is published, because a partial census dated
             today would diff against its predecessor as 'every pano in the rest
             of the city removed'. What it buys is that the spend survives — the
             run exits 83 and the next invocation resumes from the tiles already
             fetched, so a city that does not fit tonight's remaining budget is
             collected over two nights instead of skipped. A SOFT ceiling, but a
             tight one: a tile reserves its request at the check, so the cap is
             not overshot at all unless a tile already in flight retries, and
             that residue is bounded by connection_limit x (TILE_MAX_TRIES - 1)
             — 20 on this GRID path, because cli.py forwards
             --connection-limit only on the gsv arm, so this census runs at
             the DOWNLOADER's own default of 5 (not this flag's argparse
             default, which is 50, and not the scheduler's per-child share).
             The road walks receive that share but are clamped to their
             provider's own 5 (#361), so their residue is 20 too. Requires a
             checkpoint to write to. Default:
             fetch every tile.""",
    )

    concurrency_group.add_argument(
        "--kartaview-max-requests-per-minute",
        # A float since issue #452: the anonymous tier (100/h) is not a whole
        # number per minute, and an int parser would exit 2 on the scheduler's
        # "1.5" -- which the scheduler classifies as ARGV REJECTED.
        type=float,
        default=DEFAULT_SWEEP_REQUESTS_PER_MINUTE,
        help=f"""Client-side cap on KartaView sweep requests per minute
             (kartaview provider only); fractions allowed. A third separate
             flag rather than a shared one because all three limits are a
             different KIND: the GSV cap above is a project quota, Mapillary's
             is an undocumented per-IP tile limit, and this one paces to
             KartaView's PUBLISHED hourly ceiling — which is necessary because
             the API returns no X-RateLimit-* or Retry-After headers at all, so
             a client cannot observe its own budget and has to assume the
             documented number is real. Default
             {DEFAULT_SWEEP_REQUESTS_PER_MINUTE:g} ({DEFAULT_SWEEP_REQUESTS_PER_MINUTE * 60:g}/hour),
             under the documented anonymous ceiling of 100/hour: the
             authenticated tier is unverifiable since 2026-10-22, when the API
             moved to a host that validates no token (issue #452). 0 disables
             pacing.""",
    )

    concurrency_group.add_argument(
        "--kartaview-max-requests",
        type=_positive_int,
        default=None,
        help="""Stop a KartaView sweep after this many requests and CHECKPOINT
             the rest (kartaview provider only, issue #239). Not a sampling
             knob: nothing is published, because a partial census dated today
             would diff against its predecessor as 'every pano in the rest of
             the city removed'. What it buys is that the spend survives — the
             run exits 83 and the next invocation resumes from the cells
             already answered, so a metro that needs 10 hours can be taken a
             night at a time. Default: sweep to completion.""",
    )

    concurrency_group.add_argument(
        "--panoramax-max-requests-per-minute",
        type=int,
        default=DEFAULT_PANORAMAX_REQUESTS_PER_MINUTE,
        help=f"""Client-side cap on Panoramax vector-tile requests per minute
             (panoramax provider only). A FOURTH separate flag because this
             limit is a fourth kind again: Panoramax documents no limit at all
             — not in its API docs, not in its OpenAPI spec, and no
             X-RateLimit-*/Retry-After header comes back — so there is no
             published number to pace to and this one is chosen, not measured.
             The DEFAULT is deliberately below the Mapillary cap against a
             host with strictly less published guidance, and one that is a
             single volunteer-run meta-catalog taking all of our load.
             Production reverses that (60/min since #405 stage 1, against
             Mapillary's 40): separate hosts, separate limits, and #405's
             evidence is about this host alone. Default
             {DEFAULT_PANORAMAX_REQUESTS_PER_MINUTE}; 0 disables pacing.""",
    )

    concurrency_group.add_argument(
        "--panoramax-jitter",
        type=jitter_fraction,
        default=DEFAULT_PANORAMAX_JITTER,
        help=f"""Randomize the gap between Panoramax tile requests (panoramax
             provider only), with the same shifted-exponential shape and the
             same meaning as --mapillary-jitter: this number is the gaps'
             coefficient of variation, not a plus-or-minus range, and the mean
             rate is unchanged. Adopted here BEFORE any incident rather than
             after three (issue #292). Default {DEFAULT_PANORAMAX_JITTER}; 0
             restores the exact cadence.""",
    )

    concurrency_group.add_argument(
        "--panoramax-max-requests",
        type=_positive_int,
        default=None,
        help="""Stop a Panoramax tile census after this many requests and
             CHECKPOINT the rest (panoramax provider only, issue #318). Not a
             sampling knob: nothing is published, because a partial census dated
             today would diff against its predecessor as 'every pano in the rest
             of the city removed'. What it buys is that the spend survives — the
             run exits 83 and the next invocation resumes from the tiles already
             fetched, so a city that does not fit tonight's remaining budget is
             collected over two nights instead of skipped. A SOFT ceiling, but a
             tight one: a tile reserves its request at the check, so the cap is
             not overshot at all unless a tile already in flight retries, and
             that residue is bounded by connection_limit x (TILE_MAX_TRIES - 1)
             — 20 on this GRID path, because cli.py forwards
             --connection-limit only on the gsv arm, so this census runs at
             the DOWNLOADER's own default of 5 (not this flag's argparse
             default, which is 50, and not the scheduler's per-child share).
             The road walks receive that share but are clamped to their
             provider's own 5 (#361), so their residue is 20 too. Requires a
             checkpoint to write to. Default:
             fetch every tile.""",
    )

    # --kartaview-max-seconds / --mapillary-max-seconds / --panoramax-max-seconds
    # (issue #344): the clock stop beside each cap above, declared by the helper
    # collect.py also calls, so the grid and walk surfaces cannot drift.
    add_crawl_clock_arguments(concurrency_group)

    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Timeout in seconds for each individual API request. Default: 30, "
        "except 60 for kartaview — its nearby-photos endpoint is a database "
        "query whose heaviest documented shape is a 2,000-row page, not a "
        "static-content fetch, so the sweep's own engineered default applies "
        "unless this flag overrides it explicitly.",
    )

    parser.add_argument(
        "--check-boundary",
        "--check-size",
        action="store_true",
        help="Generate visualization of search area without downloading data. "
        "Useful for verifying the area before starting a download.",
    )

    parser.add_argument(
        "--no-visual", action="store_true", help="Skip generating visualizations of the results"
    )

    parser.add_argument(
        "--log-level",
        type=str,
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Set the logging level for output messages",
    )

    args = parser.parse_args()

    if (args.lat is None) != (args.lng is None):
        parser.error("--lat and --lng must be used together")

    if (args.width is None) != (args.height is None):
        parser.error("--width and --height must be used together")

    in_flight_cap = max_requests_in_flight(args.batch_size)
    if args.connection_limit > in_flight_cap:
        # Inert, not invalid: the GSV engine keeps PIPELINE_DEPTH batches in
        # flight (#304), so at most PIPELINE_DEPTH x batch_size requests exist to
        # occupy sockets and any past that never get work. A hard refusal here
        # cost a hand-run its collection and, under the scheduler, quarantined
        # the city (issue #359). Parse time is before logging is configured
        # (see main()), so stderr.
        print(
            f"warning: --connection-limit {args.connection_limit} exceeds "
            f"{PIPELINE_DEPTH} x --batch-size {args.batch_size} = {in_flight_cap}; at "
            f"most that many requests are ever in flight, so the effective connection "
            f"limit is {in_flight_cap}. Raise --batch-size to use more sockets.",
            file=sys.stderr,
        )
        args.connection_limit = in_flight_cap

    return args


def _resolve_geometry(conn, args):
    """
    Resolve the city's identity and grid geometry.

    Registered cities reuse their frozen geometry from the catalog (zero
    geocoding calls). Unknown cities are geocoded once, their grid inferred
    (or taken from explicit --lat/--lng/--width/--height overrides), and
    registered so future runs align.

    Returns:
        (city_row: db.CityRow, newly_registered: bool)
    """
    # The logic itself lives in city_registration so the scheduler can register a
    # city without importing this module's collectors (issue #215). Only the CLI's
    # exit-on-failure policy stays here: a bad city query is a usage error for a
    # one-shot command, but a raised exception for a library caller.
    try:
        return resolve_or_register_city(
            conn,
            query=args.city,
            lat=args.lat,
            lng=args.lng,
            width=args.width,
            height=args.height,
            step=args.step,
        )
    except CityResolutionError as e:
        logger.error(str(e))
        sys.exit(1)


def _compute_and_record_diff(
    conn, city_row, prev_run, run_id, run_date, df_new, download_dir, provider="gsv"
):
    """
    Diff the new run against the previous one of the same provider, persist
    the summary row, and return the JSON change block.

    The published detail csv.gz is a function of the diff result (issue
    #265), the rule ``walk_diff.compute_and_record_walk_diff`` shares: written
    (overwriting) when the diff has changes, removed when it has none. Before
    #265 it was only ever written, and ``db.record_diff`` is INSERT OR REPLACE,
    so a recomputed no-change diff replaced the row with a NULL pointer and
    stranded the file in ``data/`` — published, unreferenced.

    No row lookup is needed, unlike the walk side, because the name the old
    row held and the name derived here are the same string: both come from
    the two runs' dates and the provider, and a run date is UNIQUE within a
    (city, provider) series. A grid run is never replaced in place either.
    ``register_run`` is a plain INSERT, and the runs table's UNIQUE
    (city_id, provider, run_date) refuses a duplicate date before any diff is
    computed; ``_collect_one_run``'s "nothing to do" check is only an early
    exit for the LATEST run's date. A backdated ``--run-date`` matching an
    older cataloged run gets past it and is refused before any diff, by the
    existing-snapshot guard when that run's CSV name is on disk and by the
    INSERT's UNIQUE constraint otherwise. And a
    ``runs`` row cannot be deleted while a ``run_diffs`` row references
    it (foreign keys are on; ``scripts/purge_tainted_runs.py`` removes the
    diff rows AND their files first). So every call diffs a freshly inserted
    ``to_run_id``, and the only file this pair can ever have had is the
    deterministic one — which is what the no-changes branch removes, healing
    an orphan left by a manually deleted row.

    The "previous run file missing" return cannot strand a file: it fires
    before any row or file is written, for a ``to_run_id`` that (per the
    above) has no ``run_diffs`` row yet. A file already sitting at the
    deterministic name there was orphaned by something else; it is left for
    ``scripts/sweep_orphan_diff_details.py`` rather than deleted on behalf of
    a comparison this call never made.

    The "window moved" return (issue #185) is the same: the two CSVs queried
    different rectangles at the same dimensions, which the callers' filename
    gate cannot see, so nothing is written and None is returned.
    """
    prev_csv_path = os.path.join(download_dir, prev_run.csv_filename)
    if not os.path.exists(prev_csv_path):
        logger.warning(f"Previous run file missing, skipping diff: {prev_csv_path}")
        return None

    df_old = load_city_csv_file(prev_csv_path)
    moved = window_moved(df_old, df_new)
    if moved:
        logger.warning(
            f"Skipping diff for {city_row.city_id} [{provider}]: {moved} since the previous "
            f"run {prev_run.csv_filename}; diffs resume once two runs share a window"
        )
        return None
    diff = compute_run_diff(df_old, df_new)

    detail_name = generate_diff_filename(
        city_row.city_id, prev_run.run_date, run_date.isoformat(), provider=provider
    )
    # Written or removed by the one helper the repair script also uses (#245).
    detail_filename = sync_diff_detail(diff, download_dir, detail_name)

    db.record_diff(
        conn,
        city_id=city_row.city_id,
        from_run_id=prev_run.run_id,
        to_run_id=run_id,
        grid_aligned=diff.grid_aligned,
        panos_added=diff.panos_added,
        panos_removed=diff.panos_removed,
        panos_persisted=diff.panos_persisted,
        capture_date_changed=diff.capture_date_changed,
        points_gained_coverage=diff.points_gained_coverage,
        points_lost_coverage=diff.points_lost_coverage,
        coverage_delta_pct=diff.coverage_delta_pct,
        detail_filename=detail_filename,
    )

    print(f"\nChanges since {prev_run.run_date}:")
    print(f"  Panos added:          {diff.panos_added:,}")
    print(f"  Panos removed:        {diff.panos_removed:,}")
    print(f"  Capture date changed: {diff.capture_date_changed:,}")
    if diff.grid_aligned:
        print(f"  Coverage delta:       {diff.coverage_delta_pct:+.2f} pct points")
    else:
        print("  (query grids differ; coverage transitions not computed)")

    return {
        "from_run_date": prev_run.run_date,
        "panos_added": diff.panos_added,
        "panos_removed": diff.panos_removed,
        "capture_date_changed": diff.capture_date_changed,
        "coverage_delta_pct": diff.coverage_delta_pct,
        "grid_aligned": diff.grid_aligned,
        "diff_file": detail_filename,
    }


async def async_main():
    """
    Main async function that coordinates one GSV metadata collection run:
    resolve city (frozen geometry) -> skip policy -> download -> catalog run
    -> diff vs previous run -> per-run JSON -> aggregate JSON -> map.
    """
    # Load environment variables from .env file immediately
    load_dotenv()
    config.warn_if_credentials_world_readable(find_dotenv(usecwd=True))

    args = parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    os.makedirs(args.download_dir, exist_ok=True)
    logging.info(f"Using download directory: {args.download_dir}")

    run_date = args.run_date or clock.snapshot_date_today()
    db_path = args.db_path or db.get_default_db_path(args.download_dir)

    # Already a validated, canonically ordered, non-empty channel list — the
    # expansion of `all`, `both` and the comma form all happened in
    # _parse_provider_list, at parse time, before anything was spent.
    providers = args.provider

    try:
        conn = db.connect(db_path)

        vis_path = get_default_vis_dir()
        os.makedirs(vis_path, exist_ok=True)

        # Boundary preview: geocode + visualize, but don't register or download.
        # It returns BEFORE the credential check below, because it contacts no
        # provider API at all — only Nominatim. Behind that check, previewing a
        # search area needed every named provider's key, so `--provider all
        # --check-boundary` demanded three credentials to draw a rectangle
        # (PR #263 review) — a barrier with nothing on the other side of it.
        if args.check_boundary:
            return _check_boundary(conn, args, vis_path)

        # Fail fast: require every requested provider's credential before any
        # downloading, so a missing key can't leave the series unpaired. This
        # applies to `--provider all` too, deliberately: `all` means all, and a
        # host missing one provider's key should be told so rather than quietly
        # collecting a subset — the escape hatch is naming the list instead.
        configs = {provider: load_config(provider) for provider in providers}

        city_row, newly_registered = _resolve_geometry(conn, args)

        print(f"City: {city_row.display_name} ({city_row.city_id})")
        print(
            f"Grid: {city_row.grid_width_m}m x {city_row.grid_height_m}m, "
            f"step {city_row.step_m}m, centered at "
            f"{city_row.center_lat:.5f}, {city_row.center_lon:.5f}"
        )
        if not city_row.enabled:
            # Issue #431: this run still happens (the CLI never read
            # cities.enabled), but nothing repeats it nightly until the operator
            # enables the city.
            print(enable_hint(city_row.city_id))

        # Collect each provider in turn (same run_date, so series pair up).
        # One provider failing must not prevent the other from collecting.
        failed = []
        # Hosts that refused us, or that another local process is already
        # talking to. These are whole-machine conditions, so they get their own
        # exit code and the scheduler reacts to the host rather than counting a
        # per-city failure (issue #208).
        unavailable: list[HostUnavailableError] = []
        # Sweeps that stopped with work left and CHECKPOINTED it (issue #239).
        # Not a failure in the sense the others are: the spend is on disk and
        # the next attempt continues from it, which is why this gets its own
        # exit code rather than being folded into 1. See the aggregation below.
        incomplete: list[SweepIncompleteError] = []
        for provider in providers:
            try:
                await _collect_one_run(
                    conn, args, city_row, run_date, provider, configs[provider], vis_path
                )
            except SweepIncompleteError as e:
                # Progress, not breakage — logged at INFO with the fraction
                # done, and deliberately without a traceback.
                # The stop phrase is what the scheduler reads back out of this
                # log to say WHICH ceiling paused the crawl (issue #344).
                logging.info(
                    f"{provider} crawl paused at {e.units_done}/{e.unit_count} {e.unit_name} "
                    f"({e.stop_phrase}); re-run to resume from {e.checkpoint_path}"
                )
                failed.append(provider)
                incomplete.append((provider, e))
            except HostUnavailableError as e:
                # A known environmental condition, not a bug: log the message
                # (which names the host and what to do) without a traceback.
                logging.error(f"{provider} collection stopped: {e}")
                failed.append(provider)
                unavailable.append(e)
            except Exception as e:
                logging.exception(f"{provider} collection failed: {e}")
                failed.append(provider)

        if not args.no_publish_json:
            generate_aggregate_v2(conn, args.download_dir)
            generate_streetwalk_manifest(conn, args.download_dir)
            generate_driving_plan_summary(conn, args.download_dir)

        if failed:
            # A paused sweep is reported as itself only when it is the ONLY
            # thing that went wrong, on exactly the reasoning the host branch
            # below uses: 83 tells the caller "this made progress, run it
            # again", and a mixed run where GSV also genuinely broke must not
            # wear that code and have the real failure read as progress.
            #
            # It is checked FIRST because the two conditions are not symmetric.
            # A host refusal is a property of the machine that the next city
            # inherits; an incomplete sweep is a property of this city's budget
            # and says nothing about the next one. If a sweep both paused and
            # some other channel hit a blocked host, the host verdict is the
            # one worth acting on, so this returns 83 only when `unavailable`
            # is empty by construction (every failure being incomplete leaves
            # no room for one).
            #
            # And it is decided BEFORE the FAILED print: the except clause
            # calls a pause "progress, not breakage", so announcing FAILED on
            # stdout and then contradicting it with PAUSED would have a wrapper
            # (or an operator grepping stdout) escalate — or --force re-run —
            # every legitimately budget-capped night of a multi-night sweep.
            if len(incomplete) == len(failed):
                paused_provider, pause = incomplete[0]
                print(
                    f"PAUSED: {paused_provider} checkpointed at "
                    f"{pause.units_done}/{pause.unit_count} {pause.unit_name}. "
                    f"Re-run the same command to resume; nothing was published."
                )
                return SWEEP_INCOMPLETE_EXIT_CODE
            print(f"FAILED: {', '.join(failed)} (see log for details)")
            # Only report a host-level exit when EVERY failure was that host:
            # a mixed night (Mapillary blocked, GSV genuinely broken) must not
            # let the breaker mask a real bug behind an environmental code.
            hosts = {e.host for e in unavailable}
            if len(unavailable) == len(failed) and len(hosts) == 1:
                # If one channel found the host blocked and another merely found
                # it busy, report BLOCKED: over-reacting costs the night's
                # remaining channels on that host, under-reacting keeps firing
                # into a CDN that is already refusing us. THROTTLED (#444) needs
                # no rank of its own: only the Mapillary tile host raises it, and
                # a grid run has one Mapillary provider, so it never meets a
                # BLOCKED error from the same host here. ENDPOINT MOVED (#452,
                # exits 89/90) needs none for the same reason: a grid run has one
                # provider per host, so its error is the only one for that host.
                worst = next(
                    (e for e in unavailable if not isinstance(e, HostBusyError)), unavailable[0]
                )
                return host_exit_code(worst)
            return 1
        return 0

    except Exception as e:
        logging.exception(f"Error: {str(e)}")
        sys.exit(1)


async def _collect_one_run(conn, args, city_row, run_date, provider, config, vis_path) -> None:
    """
    Collect, catalog, diff, and summarize one (city, provider) run.
    Returns silently when the skip policy applies; raises on failure.
    """
    # Skip policy: honor --min-days-since-last-run unless --force.
    # Each provider is an independent run series.
    latest = db.get_latest_run(conn, city_row.city_id, provider)
    if latest is not None:
        days_since = (run_date - date.fromisoformat(latest.run_date)).days
        if latest.run_date == run_date.isoformat():
            print(
                f"A {provider} run already exists for {city_row.city_id} "
                f"on {run_date} ({latest.csv_filename}); nothing to do. "
                f"Use --run-date to record a different date."
            )
            return
        if not args.force and days_since < args.min_days_since_last_run:
            print(
                f"SKIP: latest {provider} run for {city_row.city_id} is "
                f"{days_since} days old ({latest.run_date}), newer than "
                f"--min-days-since-last-run={args.min_days_since_last_run}. "
                f"Use --force to collect anyway."
            )
            return

    # Dated, immutable output file for this run
    run_base = generate_run_filename(
        city_row.city_id,
        city_row.grid_width_m,
        city_row.grid_height_m,
        city_row.step_m,
        run_date,
        provider=provider,
    )
    output_csv_gz_path = os.path.join(args.download_dir, f"{run_base}.csv.gz")

    # Immutable-snapshot guard: an existing file with this run's name is
    # either a concurrent collection in flight or an orphan from a run that
    # crashed between file-write and cataloging. Overwriting is never safe
    # (the published file could diverge from the cataloged stats/diffs), so
    # refuse and let the operator delete a confirmed orphan.
    if os.path.exists(output_csv_gz_path):
        raise RuntimeError(
            f"{output_csv_gz_path} already exists but no {provider} run is "
            f"cataloged for {run_date}. Refusing to overwrite an existing "
            f"snapshot (concurrent run in progress, or orphan from a crashed "
            f"run — if confirmed orphan, delete it and re-run)."
        )

    logging.info(f"Collecting {provider} run {run_date} for {city_row.city_id}")

    # --timeout's default is per provider: 30 s for GSV metadata and Mapillary
    # tiles, DEFAULT_REQUEST_TIMEOUT_S (60 s) for a KartaView sweep, whose
    # nearby-photos endpoint is a database query rather than a static-content
    # fetch. Passing args.timeout straight through silently halved that
    # engineered default on every real CLI sweep, timing out exactly the heavy
    # pages the 60 s exists for (PR #251 review). An explicit flag wins
    # everywhere.
    request_timeout = args.timeout
    if request_timeout is None:
        request_timeout = DEFAULT_REQUEST_TIMEOUT_S if provider == "kartaview" else 30.0

    # Built HERE rather than inside a downloader because it is keyed on the
    # CHANNEL, and only the caller knows which channel it is: a road walk
    # sweeps the same frozen bbox with the same geometry, so a path derived
    # from the geometry alone would let a grid run and a walk resume each
    # other's crawl -- under different ledgers, and for Mapillary under
    # different credentials (#239, #256). GSV resumes through a `.downloading`
    # sibling of its output instead and needs nothing here.
    #
    # The SHARED census cache (issue #290) is built beside it and keyed
    # deliberately unlike it: no channel, no variant, no date, because the
    # census content depends on (provider, frozen bbox, when fetched) and nothing
    # else. That is what lets the paired road walk -- which sweeps this exact
    # bbox minutes later -- read this run's census for zero requests instead of
    # buying a second copy against the same per-IP limit. Both paths, and the
    # "is this a census provider" test, come from ONE derivation
    # (crawl_store_for), so the grid run and every reader key the same lattice
    # and a provider cannot be cached on one surface and priced at full cost on
    # another. (None, None) for gsv.
    checkpoint_path, census_cache = crawl_store_for(
        provider,
        city_row,
        provider,
        reuse=not args.refetch_census,
        # The snapshot date being written: an entry observed after it is refused
        # (a backdated --force --run-date must not publish rows from its future).
        run_date=run_date,
    )

    try:
        if provider == "mapillary":
            dict_results = await download_mapillary_metadata_async(
                city_name=city_row.display_name,
                center_lat=city_row.center_lat,
                center_lon=city_row.center_lon,
                grid_width=city_row.grid_width_m,
                grid_height=city_row.grid_height_m,
                step_length=city_row.step_m,
                access_token=config["access_token"],
                output_csv_gz_path=output_csv_gz_path,
                request_timeout=request_timeout,
                max_requests_per_minute=args.mapillary_max_requests_per_minute,
                jitter=args.mapillary_jitter,
                max_requests=args.mapillary_max_requests,
                deadline_monotonic=crawl_deadline_from_budget(args.mapillary_max_seconds),
                checkpoint_path=checkpoint_path,
                # The channel again, this time INSIDE the commit record: the
                # path separates channels only as long as every caller derives
                # it correctly, so the state file also records which ledger its
                # spend belongs to and refuses to resume another's.
                checkpoint_channel=provider,
                census_cache=census_cache,
            )
        elif provider == "kartaview":
            dict_results = await download_kartaview_metadata_async(
                city_name=city_row.display_name,
                center_lat=city_row.center_lat,
                center_lon=city_row.center_lon,
                grid_width=city_row.grid_width_m,
                grid_height=city_row.grid_height_m,
                step_length=city_row.step_m,
                access_token=config["access_token"],
                output_csv_gz_path=output_csv_gz_path,
                request_timeout=request_timeout,
                max_requests_per_minute=args.kartaview_max_requests_per_minute,
                max_requests=args.kartaview_max_requests,
                deadline_monotonic=crawl_deadline_from_budget(args.kartaview_max_seconds),
                checkpoint_path=checkpoint_path,
                # The channel again, this time INSIDE the commit record: the
                # path above separates channels only as long as every caller
                # derives it correctly, so the state file also records which
                # ledger its spend belongs to and refuses to resume another's.
                checkpoint_channel=provider,
                census_cache=census_cache,
            )
        elif provider == "panoramax":
            # NO access_token, and that is not an omission: Panoramax reads are
            # unauthenticated, so `config` here is the credential-free arm's
            # {"access_token": None} and the downloader takes no such parameter
            # (issue #316).
            #
            # THE COLLAPSE GUARD'S HISTORY (issue #407 review) is read here,
            # because only the caller has a catalog: an empty census is refused
            # when the previous run of THIS series held imagery. Strictly before
            # run_date, so a --force re-run of the same date compares against
            # the run before it rather than against the row it is replacing.
            refuse_empty_census = not args.allow_panoramax_collapse and db.run_held_imagery(
                db.get_previous_run(conn, city_row.city_id, run_date, provider="panoramax")
            )
            dict_results = await download_panoramax_metadata_async(
                city_name=city_row.display_name,
                center_lat=city_row.center_lat,
                center_lon=city_row.center_lon,
                grid_width=city_row.grid_width_m,
                grid_height=city_row.grid_height_m,
                step_length=city_row.step_m,
                output_csv_gz_path=output_csv_gz_path,
                request_timeout=request_timeout,
                max_requests_per_minute=args.panoramax_max_requests_per_minute,
                jitter=args.panoramax_jitter,
                max_requests=args.panoramax_max_requests,
                deadline_monotonic=crawl_deadline_from_budget(args.panoramax_max_seconds),
                checkpoint_path=checkpoint_path,
                # The channel again, this time INSIDE the commit record: the
                # path separates channels only as long as every caller derives
                # it correctly, so the state file also records which ledger its
                # spend belongs to and refuses to resume another's.
                checkpoint_channel=provider,
                census_cache=census_cache,
                refuse_empty_census=refuse_empty_census,
            )
        elif provider == "gsv":
            logging.info(
                f"Using batch_size={args.batch_size}, connection_limit={args.connection_limit}, "
                f"max_requests_per_minute={args.max_requests_per_minute}"
            )
            dict_results = await download_gsv_metadata_async(
                city_name=city_row.display_name,
                center_lat=city_row.center_lat,
                center_lon=city_row.center_lon,
                grid_width=city_row.grid_width_m,
                grid_height=city_row.grid_height_m,
                step_length=city_row.step_m,
                api_key=config["api_key"],
                output_csv_gz_path=output_csv_gz_path,
                batch_size=args.batch_size,
                connection_limit=args.connection_limit,
                request_timeout=request_timeout,
                max_requests_per_minute=args.max_requests_per_minute,
            )
        else:
            # GSV used to be the `else`, which made this dispatch fail OPEN: a
            # provider added to naming.KNOWN_PROVIDERS but not wired here would
            # collect as GSV — a Google-keyed grid sweep written into a file
            # named for the new provider, cataloged, diffed and published as
            # that provider's series, in an immutable dated snapshot. Nobody had
            # to type the new token to reach it either, since `--provider all`
            # expands from KNOWN_PROVIDERS (PR #263 review). Refused instead, and
            # test_every_known_provider_reaches_its_own_downloader asserts set
            # equality so the branch stays unreachable in practice.
            raise ValueError(
                f"No downloader is wired for provider {provider!r}. It is in "
                f"naming.KNOWN_PROVIDERS (so --provider names it, and "
                f"--provider all selects it) but _collect_one_run has no arm "
                f"for it."
            )
    except Exception as e:
        # Failed downloads still spent real (budgeted, possibly billable)
        # requests; record them so tomorrow's budget check doesn't overspend.
        # `except Exception`, not DownloadError: a KartaView sweep whose
        # POST-FETCH tail dies (ENOSPC on the gzip write, a read-back failure)
        # raises OSError/ValueError with the spend attached by the downloader —
        # and because its checkpoint survives and the resume re-finalizes for
        # ~0 new requests, a spend missed here would never land in ANY ledger
        # row (PR #251 review). Providers that attach nothing fall through at 0.
        spent = getattr(e, "api_requests", 0)
        if spent:
            db.add_api_usage(conn, run_date, spent, provider=provider)
            logger.warning(f"Recorded {spent} {provider} API requests spent by the failed download")
        raise
    df = dict_results["df"]

    # Record API usage in the daily per-provider budget ledger (the
    # requests were spent even if the run is rejected below)
    db.add_api_usage(conn, run_date, dict_results["api_requests"], provider=provider)

    # Refuse to catalog a run dominated by credential/quota denials: it
    # says nothing about the city, and once registered it would become the
    # diff baseline and get published. The raw responses are kept under a
    # .rejected suffix (excluded from the *.csv.gz publish glob).
    failure_reason = detect_systemic_failure(df)
    if failure_reason:
        rejected_path = f"{output_csv_gz_path}.rejected"
        os.replace(output_csv_gz_path, rejected_path)
        raise RuntimeError(
            f"{provider} run rejected, not cataloged: {failure_reason}. "
            f"Raw responses kept at {rejected_path}"
        )

    print(f"\nDownload Summary for {city_row.display_name} [{provider}]")
    print("=" * 50)
    # Said out loud, because a reused census is otherwise invisible in the
    # artifact: the run collected a whole city and issued no request (#290).
    if dict_results.get("census_reused"):
        print(
            f"Census REUSED from the shared cache: fetched by "
            f"{dict_results.get('census_fetched_by')}, crawl started "
            f"{dict_results.get('census_fetched_at')}. 0 requests issued."
        )
    print_df_summary(df, provider=provider)

    # Catalog the run
    stats = calculate_run_stats(df, run_date, provider=provider)
    duration = None
    started = dict_results.get("started_at")
    finished = dict_results.get("finished_at")
    if started and finished:
        duration = (
            datetime.fromisoformat(finished) - datetime.fromisoformat(started)
        ).total_seconds()
    run_id = db.register_run(
        conn,
        city_id=city_row.city_id,
        run_date=run_date,
        csv_filename=os.path.basename(output_csv_gz_path),
        provider=provider,
        started_at=started,
        finished_at=finished,
        duration_seconds=duration,
        # The COLLECTION's cost, not this process's: the row describes the run,
        # so it must say what the run cost, while db.add_api_usage above is fed
        # the per-process figure because it is additive and keyed by (date,
        # provider) -- charging it the cumulative total would bill last
        # night's requests against tonight's budget gate a second time. Both
        # census providers publish the cumulative figure (#239, #256); the
        # fallback UNDER-counts a GSV run resumed via its .downloading sibling,
        # whose earlier processes' spend is recorded only in api_usage -- a
        # pre-existing limitation of that checkpoint, noted rather than fixed
        # here.
        api_requests=dict_results.get("api_requests_total", dict_results["api_requests"]),
        # Flat-image census (issue #116) is a Mapillary downloader artifact,
        # not derivable from the CSV — GSV runs omit it (stored NULL).
        num_flat_images=dict_results.get("num_flat_images"),
        # Which channel actually paid for this census and when it observed the
        # provider (issue #290). On a cross-channel reuse api_requests above is
        # 0, and these two are the only thing that makes a fully collected city
        # with a zero-cost run legible. NULL for gsv, which has no census.
        census_fetched_by=dict_results.get("census_fetched_by"),
        census_fetched_at=dict_results.get("census_fetched_at"),
        **stats,
    )

    # Only now is the checkpoint spent: the runs row is committed, so the
    # collection's cost is durable in the catalog and every recovery path is
    # cheap (a lost diff/JSON below regenerates from the CSV; a crash BEFORE
    # this line leaves an orphan CSV whose "delete it and re-run" remedy
    # re-finalizes from the checkpoint for ~0 requests). Discarding it inside
    # the downloader — before this row existed — made a register_run failure
    # cost the whole multi-night crawl again (PR #251 review). Best effort by
    # discard_checkpoint's own contract: an unremovable checkpoint never fails
    # a run that succeeded.
    if dict_results.get("checkpoint_path"):
        discard_checkpoint(dict_results["checkpoint_path"])

    # Diff against the previous run of the same provider, if any — but only
    # when both runs sampled the same grid geometry. Archival baselines
    # (issue #93) carry their own width/height/step, recoverable only from
    # the filename; a cross-geometry diff would compare different sampled
    # areas and produce meaningless added/removed counts.
    change_block = None
    prev_run = db.get_previous_run(conn, city_row.city_id, run_date, provider=provider)
    if prev_run is not None:
        new_csv_filename = os.path.basename(output_csv_gz_path)
        if same_grid_geometry(prev_run.csv_filename, new_csv_filename):
            change_block = _compute_and_record_diff(
                conn, city_row, prev_run, run_id, run_date, df, args.download_dir, provider=provider
            )
        else:
            logger.warning(
                f"Skipping diff for {city_row.city_id} [{provider}]: previous "
                f"run {prev_run.csv_filename} has different grid geometry than "
                f"{new_csv_filename}; diffs resume once two same-geometry runs "
                f"exist"
            )

    # Per-run summary JSON (schema v2, ages pinned to run_date)
    json_path = generate_city_metadata_summary_as_json(
        output_csv_gz_path,
        df,
        city_row.city_name,
        city_row.state_name,
        city_row.country_name,
        city_row.grid_width_m,
        city_row.grid_height_m,
        city_row.step_m,
        force_recreate_file=True,
        run_date=run_date,
        change_from_previous_run=change_block,
        provider=provider,
        census_fetched_at=dict_results.get("census_fetched_at"),
    )
    db.update_run_json_filename(conn, run_id, os.path.basename(json_path))

    if not args.no_visual:
        map_path = os.path.join(vis_path, f"{run_base}.html")
        map_obj = create_visualization_map(df, city_row.display_name, provider=provider)
        print(f"Saving map visualization to {map_path}")
        map_obj.save(map_path)
        logging.info(f"Map visualization saved to {map_path}")


def _check_boundary(conn, args, vis_path: str) -> int:
    """
    Preview the search area without registering or downloading.

    Uses the same identity and geometry a real run would: a registered city
    keeps its canonical city_id and frozen geometry (so the preview filename
    matches the run files exactly); an unknown city is geocoded and its
    canonical id derived the same way register_city would — without
    registering it.
    """
    from .naming import generate_base_filename

    city_row = db.resolve_city(conn, args.city)
    chosen = None
    if city_row is not None:
        print(f"'{args.city}' is registered as {city_row.city_id}; previewing its frozen geometry")
    else:
        city_loc_data = get_city_location_data(args.city)
        # The same seam the real registration goes through, so the preview
        # cannot show a center the run would not freeze (#186).
        chosen = choose_center(
            city_loc_data,
            lat=args.lat,
            lng=args.lng,
            explicit_dimensions=args.width is not None,
        )
        if chosen is None:
            logging.error(
                f"Could not find coordinates for {args.city}. "
                f"Use --lat and --lng to provide them manually."
            )
            return 1
        # Same canonical id register_city would derive, so the preview filename
        # matches the files an eventual run will produce — and the same lookup
        # registration does, because a new SPELLING of a registered city keeps
        # that city's frozen row, not the center chosen above.
        city_id, city_row = registered_city_for_identity(
            conn, new_city_identity(args.city, city_loc_data)
        )
        if city_row is not None:
            print(
                f"'{args.city}' geocodes to registered city {city_row.city_id}; previewing "
                f"its frozen geometry (a real run would alias this spelling to it)"
            )

    if city_row is not None:
        warn_overrides_ignored(args.city, city_row, lat=args.lat, width=args.width)
        city_id = city_row.city_id
        center_lat, center_lng = city_row.center_lat, city_row.center_lon
        grid_width, grid_height = city_row.grid_width_m, city_row.grid_height_m
        step = city_row.step_m
        center_source = CENTER_SOURCE_FROZEN
    else:
        center_lat, center_lng, center_source = chosen
        if args.width is not None:
            grid_width, grid_height = args.width, args.height
        else:
            grid_width, grid_height = get_search_dimensions(args.city, 1000, 1000)
            grid_width, grid_height = cap_dimensions(grid_width, grid_height, args.city)
        # What register_city will actually freeze: it stores int() of each
        # dimension and the step, so a fractional --width previews as the
        # value the catalog will hold rather than the one typed.
        grid_width, grid_height, step = int(grid_width), int(grid_height), int(args.step)

    print(f"The search dimensions for {args.city} are {grid_width:.1f}m x {grid_height:.1f}m")
    # The center too, in the same form a real run prints it: the preview used to
    # report only dimensions, so a grid frozen in the wrong place was invisible
    # without opening the HTML (#186).
    print(
        f"Grid: {grid_width}m x {grid_height}m, step {step}m, centered at "
        f"{center_lat:.5f}, {center_lng:.5f}"
    )
    print(f"Center source: {center_source}")

    base_name = generate_base_filename(city_id, grid_width, grid_height, step)
    boundary_vis_full_path = os.path.join(vis_path, f"{base_name}_search_boundary.html")

    search_area_map = display_search_area(
        # `step`, not args.step: a registered city previews its FROZEN step
        args.city,
        center_lat,
        center_lng,
        grid_width,
        grid_height,
        step,
    )
    search_area_map.save(boundary_vis_full_path)

    print(f"\nSearch area preview saved to: {boundary_vis_full_path}")
    print("Review the visualization and adjust parameters if needed.")
    print("\nTo download data with these parameters, run the same command without --check-boundary")

    success, error_msg = open_in_browser(boundary_vis_full_path)
    if not success:
        logging.warning(f"Could not automatically open visualization: {error_msg}")
        print(
            f"Please open {boundary_vis_full_path} in your web browser to view the visualization."
        )

    return 0


def main():
    """
    Entry point for the command line interface.

    Sets up the async environment and manages the lifecycle of:
    - Async event loop
    - Connection pools
    - Batch processing
    """

    # Windows and Unix-like systems handle async I/O differently at the OS level
    # Windows has two event loop implementations:
    # 1. ProactorEventLoop (default): Good for subprocess/pipes but can have issues with some async operations
    # 2. SelectorEventLoop: More compatible with networking operations like what we're doing
    # So, on Windows, we explicitly set the event loop to use SelectorEventLoop
    if sys.platform.startswith("win"):
        # Override default Windows event loop policy to ensure compatibility
        # with aiohttp's async networking operations
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    try:
        return asyncio.run(async_main()) or 0
    except KeyboardInterrupt:
        print("\nOperation cancelled by user")
        sys.exit(1)
    except Exception as e:
        logging.exception(f"Fatal error: {str(e)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
