import gzip
import hashlib
import itertools
import json
import logging
import math
import os
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any

import numpy as np
import pandas as pd

from . import db, driving_plan, mapillary_quality, panoramax_screen, plan_match, silhouette
from .analysis import (
    GSV_QUERY_RADIUS_M,
    PRESENT_STATUSES,
    calculate_coverage_stats,
    calculate_pano_stats,
    count_grid_points,
    plausible_capture_mask,
)
from .fileutils import get_list_of_city_csv_files, load_city_csv_file
from .geoutils import get_city_location_data, get_country_code, get_state_abbreviation
from .naming import parse_filename
from .progress import progress

logger = logging.getLogger(__name__)


def observation_window_start(census_fetched_at: str | None, run_date: Any) -> str | None:
    """The UTC date a census run's observation began, when before its run date.

    A resumable census crawl (KartaView, Mapillary, Panoramax) is dated by the
    UTC day it COMPLETES, while ``census_fetched_at`` is its first commit, the
    instant the provider was first observed. Since #508 no checkpoint is
    discarded for its age, so that window can span weeks; this is the one place
    it is turned into the published ``observed_from`` field.

    Returns ``census_fetched_at``'s UTC calendar date as ``YYYY-MM-DD`` when it
    is strictly earlier than ``run_date``, else ``None`` (same day, no census,
    or an unreadable value), so a caller emits the key only when the window
    spans days and every other record stays byte-identical.

    >>> observation_window_start("2026-12-16T03:10:00+00:00", "2026-12-28")
    '2026-12-16'
    >>> observation_window_start("2026-12-28T01:00:00+00:00", "2026-12-28") is None
    True
    >>> observation_window_start(None, "2026-12-28") is None
    True
    """
    if not census_fetched_at or run_date is None:
        return None
    try:
        started = datetime.fromisoformat(str(census_fetched_at))
        run_day = run_date if isinstance(run_date, date) else date.fromisoformat(str(run_date))
    except ValueError:
        return None
    if isinstance(run_day, datetime):
        run_day = run_day.date()
    if started.tzinfo is None:
        # Every writer stamps UTC (clock.utc_now_iso); a naive value is read as
        # UTC rather than as this host's local time (#347).
        started = started.replace(tzinfo=UTC)
    start_day = started.astimezone(UTC).date()
    return start_day.isoformat() if start_day < run_day else None


# ── Capture-history summaries (issue #109) ─────────────────────────────────
#
# A `_gsv_history_` harvest (issue #2) gets a sibling `.json.gz` summary, the
# way every run CSV does. Its own schema, versioned separately from the per-run
# summary (it is a census of an archive, not a sampled run), and the aggregate
# only POINTS at it: see _capture_history_block.
CAPTURE_HISTORY_SCHEMA_VERSION = 1
CAPTURE_HISTORY_ENDPOINT = "GeoPhotoService.SingleImageSearch (unpublished)"

# The one place this wording lives. It is published inside every summary and
# the city page renders it VERBATIM (www/js/capture-history.js), so a reword
# here reaches the site on the next regeneration and never forks into a
# paraphrase in JS (the provider-screen rule, docs/frontend.md).
CAPTURE_HISTORY_CAVEAT = (
    "Harvested from an unpublished Google endpoint (GeoPhotoService.SingleImageSearch) "
    "that no documented Google API exposes; there is no guarantee it keeps working. "
    "A harvest is a one-time census of every official Google panorama surfaced by "
    "searches at this city's grid points, deduplicated by panorama id — not part of "
    "the dated snapshot series, and not comparable to the sampled counts beside it."
)

# A harvest derived from a road-walk crawl (#442, scripts/import_gsv_history.py)
# came from another route and searched a stated PART of a city, so the constants
# above are false of it: its summary carries a `coverage` block, and the two
# functions below word it. Same rule: the wording lives here, the page renders
# `coverage.note` and `source.caveat` verbatim.
CAPTURE_HISTORY_CRAWL_ENDPOINT = "MapsJsInternalService/SingleImageSearch (unpublished)"


def capture_history_coverage_note(coverage: dict[str, Any]) -> str:
    """
    One sentence saying how much of the city a partial harvest searched.

    Example:
        >>> capture_history_coverage_note({"street_segments_searched": 9,
        ...     "street_segments_in_walk": 10, "sample_points_in_walk": 1200})
        'Partial harvest: up to 1 search per street segment; 9 of 10 segments searched, out of 1,200 road-walk sample points.'
    """
    return (
        "Partial harvest: up to 1 search per street segment; "
        f"{coverage['street_segments_searched']:,} of {coverage['street_segments_in_walk']:,} "
        f"segments searched, out of {coverage['sample_points_in_walk']:,} road-walk sample points."
    )


def capture_history_coverage_caveat(coverage: dict[str, Any]) -> str:
    """The caveat of a partial harvest: what its counts are, and what a gap does not mean."""
    first, last = coverage["first_answer_at"][:10], coverage["last_answer_at"][:10]
    when = f"on {first}" if first == last else f"between {first} and {last}"
    return (
        "Harvested from an unpublished Google endpoint that no documented Google API exposes; "
        "there is no guarantee it keeps working. A search returns the captures at one point, "
        "not along a street, so panoramas and capture months between the searched points are "
        "missing, and a year with no bar may still have imagery there. Counts are distinct "
        f"official Google panoramas found {when}, not comparable to the sampled counts beside it."
    )


def sanitize_for_json(obj: Any) -> Any:
    """
    Recursively replace NaN/Infinity float values with None so the result
    is valid strict JSON (json.dump with allow_nan=False would otherwise
    raise, and allow_nan=True emits literal NaN which JSON.parse rejects).
    """
    if isinstance(obj, dict):
        return {k: sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_for_json(v) for v in obj]
    if isinstance(obj, float) and not np.isfinite(obj):
        return None
    return obj


def _write_json_gz_atomic(path: str, payload: Any, *, create_parent: bool = False) -> None:
    """
    Write a ``.json.gz`` via a temp sibling + ``os.replace`` so a crash or
    concurrent reader (including the publish rsync, whose glob skips the
    ``.tmp`` name) never sees a truncated file.

    ``create_parent`` is opt-in, and two callers pass it: the driving-plan
    summary and the provider screen, both of which can legitimately run on a
    host where no collection has happened yet.
    Every other caller runs after a collection has already populated
    ``data_dir``, so a missing directory there means a misconfigured path — a
    mistyped ``--download-dir``, an unmounted volume — and raising
    FileNotFoundError is the correct, loud answer. Creating it unconditionally
    would write cities.json.gz into the typo, report success, and leave the
    publish rsync shipping nothing from the real data/, which reads as a
    scheduler fault rather than the path error it is. The plan summary needs
    the opposite because it regenerates even on a night that collected nothing
    — the case a fresh deployment starts from.
    """
    if create_parent:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
    tmp_path = path + ".tmp"
    with gzip.open(tmp_path, "wt", encoding="utf-8") as f:
        json.dump(sanitize_for_json(payload), f, indent=2, allow_nan=False)
    os.replace(tmp_path, path)


def find_missing_json_files(data_dir: str) -> list[str]:
    """
    Find all csv.gz files that don't have corresponding JSON.gz files.

    Args:
        data_dir: Directory to search for files

    Returns:
        List of paths to csv.gz files needing JSON metadata
    """
    csv_files = get_list_of_city_csv_files(data_dir)

    missing_json = []
    for csv_file in csv_files:
        json_file = csv_file.rsplit(".csv.gz", 1)[0] + ".json.gz"
        if not os.path.exists(json_file):
            missing_json.append(csv_file)

    return missing_json


def generate_missing_city_json_files(data_dir: str) -> None:
    """
    Generate missing JSON metadata files for all csv.gz files in directory.

    This is useful if a .json file was never created for a given city or if
    the .json file needs to be recreated due to changes in analysis code.
    """
    logger.info(f"Scanning {data_dir} for csv.gz files missing JSON metadata...")

    all_csv_files = get_list_of_city_csv_files(data_dir)
    missing_json_files = find_missing_json_files(data_dir)

    if not missing_json_files:
        file_text = "file" if len(all_csv_files) == 1 else "files"
        logger.info(
            f"Found {len(all_csv_files)} csv.gz {file_text}. All csv.gz files already have a corresponding .json metadata file."
        )
        return

    file_text = "file" if len(missing_json_files) == 1 else "files"
    logger.info(
        f"Found {len(missing_json_files)} of {len(all_csv_files)} {file_text} needing a .json metadata file."
    )

    cnt_generated_json_files = 0
    for csv_path in progress(missing_json_files, desc="Generating metadata .json files"):
        try:
            params = parse_filename(csv_path)
            city_query_str = params.city_query_str
            search_width = params.width_meters
            search_height = params.height_meters
            step = params.step_meters

            logger.debug(
                f"Parsed filename into city: {city_query_str}, width: {search_width}, height: {search_height}, step: {step}"
            )

            df = load_city_csv_file(csv_path)

            center_lat = float(df["query_lat"].mean())
            center_lon = float(df["query_lon"].mean())

            # Reverse geocode city name with lat,lng as hints
            city_loc_data = get_city_location_data(city_query_str, center_lat, center_lon)

            logger.debug(
                f"Generating .json metadata for {csv_path} at {city_loc_data.city}, {city_loc_data.state}, {city_loc_data.country}"
            )

            generate_city_metadata_summary_as_json(
                csv_gz_path=csv_path,
                df=df,
                city_name=city_loc_data.city,
                state_name=city_loc_data.state,
                country_name=city_loc_data.country,
                grid_width=search_width,
                grid_height=search_height,
                step_length=step,
            )

            logger.debug(
                f"Generated .json metadata for {csv_path} at {city_loc_data.city}, {city_loc_data.state}, {city_loc_data.country}"
            )
            cnt_generated_json_files += 1
        except Exception as e:
            logger.error(f"Error processing {csv_path}: {str(e)}")
            continue

    logger.info(f"Metadata generation completed for {cnt_generated_json_files} file(s).")


def _merge_histogram_into(histogram, accumulator, year_keys: bool) -> None:
    """
    Add one city's capture-date histogram into an accumulator dict.

    Accepts both the current {"counts": {...}} shape and the bare-dict shape
    of older per-run JSONs. Yearly histograms use int keys, daily use ISO
    date strings.
    """
    counts = histogram.get("counts", histogram) if isinstance(histogram, dict) else {}
    for key, count in counts.items():
        if year_keys:
            try:
                key = int(key)
            except (ValueError, TypeError) as e:
                logger.warning(f"Error converting year '{key}' to integer: {e}")
                continue
        accumulator[key] = accumulator.get(key, 0) + count


def merge_capture_date_histograms(cities_data: list[dict]) -> dict[str, dict[int | str, int]]:
    """
    Merge yearly and daily histograms from multiple cities' per-run JSONs.

    The google_panos section is optional (absent for non-GSV providers and
    merged only when present); cities missing the all_panos histograms
    (very old schema) are skipped with a warning.

    Returns:
        Dict with all_panos_yearly / google_panos_yearly / all_panos_daily /
        google_panos_daily merged histograms. Yearly histograms use integer
        years as keys, daily histograms use ISO date strings.
    """
    logger.debug(f"Merging capture date histograms for {len(cities_data)} cities")

    merged = {
        "all_panos_yearly": {},
        "google_panos_yearly": {},
        "all_panos_daily": {},
        "google_panos_daily": {},
    }

    skipped_cities = []
    for city_data in cities_data:
        city_name = f"{city_data.get('city', {}).get('name', 'unknown')}, {city_data.get('city', {}).get('state', {}).get('abbreviation', '??')}"
        logger.debug(f"Merging histograms for {city_name}")

        all_panos = city_data.get("all_panos", {})
        missing_fields = [
            f"all_panos.{f}"
            for f in ("histogram_of_capture_dates_by_year", "histogram_of_capture_dates")
            if f not in all_panos
        ]
        if missing_fields:
            logger.warning(f"Skipping {city_name}: missing fields: {', '.join(missing_fields)}")
            skipped_cities.append((city_name, missing_fields))
            continue

        _merge_histogram_into(
            all_panos["histogram_of_capture_dates_by_year"],
            merged["all_panos_yearly"],
            year_keys=True,
        )
        _merge_histogram_into(
            all_panos["histogram_of_capture_dates"], merged["all_panos_daily"], year_keys=False
        )

        google_panos = city_data.get("google_panos")
        if google_panos:
            _merge_histogram_into(
                google_panos.get("histogram_of_capture_dates_by_year", {}),
                merged["google_panos_yearly"],
                year_keys=True,
            )
            _merge_histogram_into(
                google_panos.get("histogram_of_capture_dates", {}),
                merged["google_panos_daily"],
                year_keys=False,
            )

    if skipped_cities:
        logger.warning(f"\n{'=' * 60}")
        logger.warning(f"Skipped {len(skipped_cities)} cities with outdated JSON schema:")
        for name, fields in skipped_cities:
            logger.warning(f"  {name}: missing {', '.join(fields)}")
        logger.warning("To fix: delete their .json.gz files and rerun generate_json.py")
        logger.warning(f"{'=' * 60}\n")

    return {key: dict(sorted(value.items())) for key, value in merged.items()}


def compute_mapillary_meta(df: pd.DataFrame) -> dict[str, Any] | None:
    """
    Lightweight summary of the free per-image Mapillary metadata (issue: capture
    all free tile metadata), for ranking candidate cities at a glance without
    re-parsing the CSV.

    Computed over the 360-degree pano census (rows with status OK or NO_DATE) —
    the subset relevant to Project Sidewalk viability:
        n_images            pano rows
        n_distinct_orgs     distinct non-null organization_id (systematic
                            city-wide programs: municipal fleets, scooter sweeps)
        pct_with_org        % of panos attributed to an organization
        pct_on_foot         % of panos captured on foot (vs vehicle)
        median_quality_score median Mapillary quality_score (0-1)
        quality             the quality_score DISTRIBUTION (issue #321), see
                            compute_mapillary_quality. Absent -- never zeros
                            or nulls -- when the CSV has no quality_score
                            column or no pano is scored. A census without a
                            sequence_id column still gets the block, with
                            its sequence-weighted cut null (no drives).

    Returns None for a legacy Mapillary file that predates the enriched schema
    (the extra columns are absent) or a run with no pano rows, so callers can
    simply omit the block.

    Columnar (issue #157): the pano mask is applied one COLUMN at a time, never
    as ``df[mask]``, and the quality block is built from one-dimensional
    arrays. That is not a memory saving: the block's arrays (factorize codes,
    on_foot codes, the sort order and its gathers) roughly replace the dropped
    frame copy, and a tracemalloc spot check (PR #427) put the peak within
    ~2% of the pre-#321 code. What the shape buys is that the cost stays
    linear -- no groupby().apply, no per-row Python.
    """
    if "organization_id" not in df.columns:
        return None
    pano_mask = df["status"].isin(PRESENT_STATUSES).to_numpy(dtype=bool)
    n = int(pano_mask.sum())
    if n == 0:
        return None

    org = df["organization_id"][pano_mask]
    on_foot = df["on_foot"][pano_mask]
    # Every enriched census carries quality_score beside organization_id (they
    # arrived in one commit), but a frame without it must lose the score, not
    # raise and take the per-run JSON down with it.
    quality = df["quality_score"][pano_mask] if "quality_score" in df.columns else None

    n_with_org = int(org.notna().sum())
    n_foot_known = int(on_foot.notna().sum())
    median_quality = quality.median() if quality is not None else None  # skips NA

    meta: dict[str, Any] = {
        "n_images": n,
        "n_distinct_orgs": int(org.nunique(dropna=True)),
        "pct_with_org": round(100.0 * n_with_org / n, 1),
        "pct_on_foot": (
            round(100.0 * int((on_foot == True).sum()) / n_foot_known, 1)  # noqa: E712
            if n_foot_known
            else None
        ),
        "median_quality_score": (
            None if pd.isna(median_quality) else round(float(median_quality), 3)
        ),
    }
    if quality is not None:
        block = compute_mapillary_quality(df, pano_mask, quality=quality, on_foot=on_foot)
        if block is not None:
            meta["quality"] = block
    return meta


def compute_mapillary_quality(
    df: pd.DataFrame,
    pano_mask: np.ndarray | None = None,
    *,
    quality: pd.Series | None = None,
    on_foot: pd.Series | None = None,
) -> dict[str, Any] | None:
    """
    The ``mapillary_meta.quality`` block (issue #321) for one run's census.

    The one place a frame becomes the three arrays
    ``mapillary_quality.quality_block`` takes, so the live summarizer and the
    backfill (``scripts/recompute_run_stats.py
    --regenerate-json-mapillary-meta``, which reads only the four columns this
    needs) cannot build the block two ways.

    Args:
        df: A census frame carrying at least ``status`` and ``quality_score``;
            ``sequence_id`` and ``on_foot`` are optional (absent reads as "no
            sequence" and "unknown" for every image).
        pano_mask: The pano-row mask (status OK or NO_DATE), when the caller
            already holds it.
        quality, on_foot: The two columns already masked, when the caller
            already holds them (``compute_mapillary_meta`` does).

    Returns:
        The block, or None when there is no ``quality_score`` column or no
        pano row is scored -- the caller then OMITS the key.

    Example::

        block = compute_mapillary_quality(
            pd.read_csv(path, usecols=mapillary_quality.BLOCK_COLUMNS, ...)
        )
    """
    if mapillary_quality.QUALITY_COLUMN not in df.columns:
        return None
    if pano_mask is None:
        pano_mask = df["status"].isin(PRESENT_STATUSES).to_numpy(dtype=bool)
    if quality is None:
        quality = df[mapillary_quality.QUALITY_COLUMN][pano_mask]
    n = len(quality)
    if "sequence_id" in df.columns:
        # factorize, not a dict walk: NA -> -1, which is the "no sequence" the
        # sequence-weighted cut drops. int32 is ample for the drives in one city.
        codes = pd.factorize(df["sequence_id"][pano_mask])[0].astype(np.int32)
    else:
        codes = np.full(n, -1, dtype=np.int32)
    if on_foot is None and "on_foot" in df.columns:
        on_foot = df["on_foot"][pano_mask]
    foot = (
        _foot_codes(on_foot)
        if on_foot is not None
        else np.full(n, mapillary_quality.FOOT_UNKNOWN, dtype="int8")
    )
    return mapillary_quality.quality_block(
        pd.to_numeric(quality, errors="coerce").to_numpy(dtype="float64", na_value=np.nan),
        codes,
        foot,
    )


def _foot_codes(on_foot: pd.Series) -> np.ndarray:
    """``on_foot`` as int8 in ``mapillary_quality``'s encoding (1/0/-1).

    The loader hands back a nullable bool, which is read numerically (True 1,
    False 0, NA NaN) without building a string per row: the string view costs
    ~57 B per pano under pandas 2.x's Python string storage. A column read
    WITHOUT the Mapillary dtypes is text ("True", "1.0", "false", ...), and
    only that takes the study's lower-cased string normalization.
    """
    codes = np.full(len(on_foot), mapillary_quality.FOOT_UNKNOWN, dtype="int8")
    if pd.api.types.is_bool_dtype(on_foot.dtype):
        values = on_foot.to_numpy(dtype="float64", na_value=np.nan)
        codes[values == 1.0] = mapillary_quality.FOOT_ON
        codes[values == 0.0] = mapillary_quality.FOOT_VEHICLE
        return codes
    text = on_foot.astype("string").str.lower()
    codes[text.isin(["true", "1", "1.0"]).to_numpy(dtype=bool)] = mapillary_quality.FOOT_ON
    codes[text.isin(["false", "0", "0.0"]).to_numpy(dtype=bool)] = mapillary_quality.FOOT_VEHICLE
    return codes


def silhouette_block(df: pd.DataFrame, csv_path: str, provider: str) -> dict[str, Any] | None:
    """
    The ``silhouette`` block for one run (issue #139), or None when it cannot be built.

    The geometry is read from the run's OWN filename, never the city's current
    frozen grid. Never raises: a raster is an optional picture, so any failure is
    logged and the key omitted rather than costing the run its summary. The block
    is built from the same frame as the statistics beside it, so a rebuilt JSON
    can never carry a raster older than its numbers.
    """
    try:
        parsed = parse_filename(csv_path)
        return silhouette.build_silhouette(
            df,
            width_m=parsed.width_meters,
            height_m=parsed.height_meters,
            step_m=parsed.step_meters,
            provider=provider,
        )
    except Exception:
        logger.warning(
            f"No coverage silhouette for {os.path.basename(csv_path)}; "
            "the summary is written without it",
            exc_info=True,
        )
        return None


def generate_city_metadata_summary_as_json(
    csv_gz_path: str,
    df: pd.DataFrame,
    city_name: str,
    state_name: str,
    country_name: str,
    grid_width: float,
    grid_height: float,
    step_length: float,
    force_recreate_file: bool = False,
    run_date: Any | None = None,
    is_baseline: bool = False,
    change_from_previous_run: dict[str, Any] | None = None,
    provider: str = "gsv",
    census_fetched_at: str | None = None,
) -> str:
    """
    Generate and save download statistics for an individual city run to a
    compressed JSON file (schema v2).

    ``census_fetched_at`` (a census run's first commit, #290) adds
    ``run.observed_from`` when it falls on an earlier UTC date than
    ``run_date`` (#508, ``observation_window_start``); absent otherwise.

    Returns the .json.gz filename with path

    Args:
        csv_gz_path: Full path to the compressed CSV file (including filename)
        df: DataFrame containing the run data
        city_name: Name of the city
        state_name: Name of the state (if one exists)
        country_name: Name of the country
        grid_width: Width of search grid in meters
        grid_height: Height of search grid in meters
        step_length: Distance between sample points in meters
        force_recreate_file: forces the recreation of the .json file (defaults False)
        run_date: datetime.date of the collection run. Age statistics are
            computed relative to this date (so regeneration is deterministic
            and cross-run age comparisons are meaningful). When None, ages
            fall back to generation wall-clock time.
        is_baseline: True for legacy pre-temporal-tracking snapshots
        change_from_previous_run: summary dict of the diff vs the previous
            run (see cli.py), or None for a city's first run
        provider: imagery provider. GSV runs additionally get the
            'google_panos' block (the Google-copyright subset of all_panos);
            for other providers all rows are already provider imagery, so
            only 'all_panos' is emitted.
    """
    logger.debug(
        f"Generating metadata summary for {city_name}, {state_name}, {country_name} from {csv_gz_path}"
    )

    # Generate JSON.gz path by replacing .csv.gz extension with .json.gz
    json_filename_with_path = csv_gz_path.rsplit(".csv.gz", 1)[0] + ".json.gz"

    if os.path.exists(json_filename_with_path) and not force_recreate_file:
        logger.info(f"JSON.gz file already exists: {json_filename_with_path}; returning...")
        return json_filename_with_path

    # Calculate center coordinates from query points
    center_lat = float(df["query_lat"].mean())
    center_lon = float(df["query_lon"].mean())

    # Calculate ranges to verify grid dimensions
    diagonal_meters = np.sqrt(grid_width**2 + grid_height**2)

    # Calculate extents
    query_bounds = {
        "min_lat": float(df["query_lat"].min()),
        "max_lat": float(df["query_lat"].max()),
        "min_lon": float(df["query_lon"].min()),
        "max_lon": float(df["query_lon"].max()),
    }

    # Get start and end times from query_timestamp
    df["query_timestamp_converted"] = pd.to_datetime(df["query_timestamp"], errors="coerce")
    problematic_timestamps = df[df["query_timestamp_converted"].isna()]

    if len(problematic_timestamps) > 0:
        logger.warning(f"\nFound {len(problematic_timestamps)} problematic timestamps:")
        logger.warning("\nOriginal problematic values:")
        for idx, row in problematic_timestamps.iterrows():
            logger.warning(f"Row {idx}: {row['query_timestamp']}")
    else:
        logger.debug(f"All timestamps converted successfully in {csv_gz_path}!")

    start_time = df["query_timestamp_converted"].min()
    end_time = df["query_timestamp_converted"].max()

    try:
        duration = end_time - start_time
        duration_seconds = duration.total_seconds()
        logger.debug(f"Duration: {duration_seconds:.2f} seconds")
    except Exception as e:
        logger.error(f"Error calculating duration: {str(e)}")
        duration_seconds = None

    # Ages are pinned to run_date when known so the output is deterministic
    now = pd.Timestamp(run_date) if run_date is not None else pd.Timestamp.now()

    # Calculate all pano statistics. Archival GSV imports (issue #93) never
    # captured copyright_info; for those runs the Google subset is unknown,
    # so the google_panos block is omitted and a flag records why.
    all_pano_stats = calculate_pano_stats(df, now, provider=provider)
    gsv_copyright_available = True
    if provider == "gsv":
        present_rows = df[df["status"].isin(PRESENT_STATUSES)]
        gsv_copyright_available = len(present_rows) == 0 or bool(
            present_rows["copyright_info"].notna().any()
        )
    google_pano_stats = (
        calculate_pano_stats(df, now, google_only=True, provider=provider)
        if provider == "gsv" and gsv_copyright_available
        else None
    )

    # Calculate coverage statistics
    coverage_stats = calculate_coverage_stats(df)

    top_10_photographers = dict(
        sorted(
            all_pano_stats.photographer_stats.photographer_counts.items(),
            key=lambda x: x[1],
            reverse=True,
        )[:10]
    )

    run_block: dict[str, Any] = {
        "run_date": (run_date.isoformat() if run_date is not None else None),
        "is_baseline": is_baseline,
    }
    # Issue #508. Present only when the census window spans UTC days, so every
    # other run's JSON is byte-identical and the schema stays v2.
    observed_from = observation_window_start(census_fetched_at, run_date)
    if observed_from is not None:
        run_block["observed_from"] = observed_from

    metadata = {
        "schema_version": 2,
        "provider": provider,
        "run": run_block,
        "change_from_previous_run": change_from_previous_run,
        "data_file": {
            "filename": os.path.basename(csv_gz_path),
            "format": "csv.gz",
            "rows": len(df),
            "size_bytes": os.path.getsize(csv_gz_path),
        },
        "city": {
            "name": city_name,
            "state": {"name": state_name, "code": get_state_abbreviation(state_name)},
            "country": {"name": country_name, "code": get_country_code(country_name)},
            "center": {"latitude": center_lat, "longitude": center_lon},
            "bounds": query_bounds,
        },
        "search_grid": {
            "width_meters": grid_width,
            "height_meters": grid_height,
            "step_length_meters": step_length,
            "diagonal_meters": diagonal_meters,
            # Unique query points, not len(df): a census run has one row per
            # image, so several rows can share a grid point. The same function
            # that fills runs.total_grid_points (issue #289), so the published
            # grid size and the catalog's can never disagree.
            "total_search_points": count_grid_points(df),
            "area_km2": (grid_width * grid_height) / 1_000_000,
        },
        "download": {
            "start_time": start_time.isoformat() if start_time is not None else None,
            "end_time": end_time.isoformat() if end_time is not None else None,
            "duration_seconds": duration_seconds,
        },
        # num_points_out_of_radius rides in via asdict; query_radius_m names the
        # tolerance it was counted against (issue #367), null for providers the
        # rule does not apply to. Both additive, so schema_version stays 2.
        "coverage": {
            **asdict(coverage_stats),
            "query_radius_m": GSV_QUERY_RADIUS_M if provider == "gsv" else None,
        },
        "all_panos": {
            "duplicate_stats": asdict(all_pano_stats.duplicate_stats),
            "age_stats": asdict(all_pano_stats.age_stats),
            "histogram_of_capture_dates_by_year": asdict(all_pano_stats.yearly_distribution),
            "histogram_of_capture_dates": asdict(all_pano_stats.daily_distribution),
            "top_10_photographers": top_10_photographers,
        },
    }
    if provider == "gsv":
        metadata["copyright_info_available"] = gsv_copyright_available
    if google_pano_stats is not None:
        metadata["google_panos"] = {
            "duplicate_stats": asdict(google_pano_stats.duplicate_stats),
            "age_stats": asdict(google_pano_stats.age_stats),
            "histogram_of_capture_dates_by_year": asdict(google_pano_stats.yearly_distribution),
            "histogram_of_capture_dates": asdict(google_pano_stats.daily_distribution),
        }
    if provider == "mapillary":
        mapillary_meta = compute_mapillary_meta(df)
        if mapillary_meta is not None:
            metadata["mapillary_meta"] = mapillary_meta
    # Issue #139. Additive and optional, so the schema stays 2.
    silhouette_raster = silhouette_block(df, csv_gz_path, provider)
    if silhouette_raster is not None:
        metadata["silhouette"] = silhouette_raster

    # Save compressed JSON (atomic; sanitized — NaN is not valid JSON)
    _write_json_gz_atomic(json_filename_with_path, metadata)

    logger.info(f"Saved compressed JSON to: {json_filename_with_path}")
    return json_filename_with_path


def _history_json_filename(csv_filename: str) -> str:
    """
    The capture-history summary's name: the harvest CSV's `.json.gz` sibling.

    The ONE derivation, used by the writer and by the aggregate's reader, so
    the catalog needs no ``json_filename`` column for it (issue #109): it is a
    function of ``history_harvests.csv_filename``, which is already UNIQUE.
    Works on a bare name or a full path.

    Example:
        >>> _history_json_filename("x_width_100_height_100_step_20_gsv_history_2026-04-10.csv.gz")
        'x_width_100_height_100_step_20_gsv_history_2026-04-10.json.gz'
    """
    return csv_filename.rsplit(".csv.gz", 1)[0] + ".json.gz"


def build_history_summary(
    csv_gz_path: str,
    df: pd.DataFrame,
    *,
    city_id: str,
    harvest_date: date,
    provider: str = "gsv",
    grid_points_queried: int | None = None,
    api_requests: int | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    A harvest's capture-history summary (issue #109), built and not written.

    The capture-date guard is ``analysis.plausible_capture_mask`` -- the same
    function every run statistic reads through ``dated_unique_panos`` -- with
    the provider's floor (2007-01-01 for gsv) and the HARVEST DATE as the
    inclusive ceiling: nothing can have been captured after the search that
    saw it, and the endpoint's month precision is pinned to the 1st, so a true
    date can only round toward the past.
    ``dated_unique_panos`` itself is not called because it needs a run's
    ``status`` column, which a harvest has no use for. The third-party
    exclusion a run applies by copyright is applied here on the harvest's
    ``third_party`` column (HISTORY_DTYPES since #442): on the RPC route user
    photospheres come DATED, so a present date is no longer the signal of
    official imagery it was on the retired route, and every statistic below
    counts official panos only. A harvest without the column predates the
    column -- the retired route, where "dated" was "official" by
    construction -- and is read as all official.
    The frame is deduplicated by ``pano_id`` defensively (the harvester
    already does, keeping the first row of its date-sorted output).
    What the mask drops is published as ``implausible_dates_dropped``, never
    silently: an undocumented endpoint is exactly where a sentinel date would
    arrive.
    That count also includes dates the loader could not parse (coerced to NaT,
    which the mask rejects), so it reads "implausible OR unreadable", never
    only "out of range" -- the city page words it that way.

    Args:
        csv_gz_path: the harvest's `.csv.gz` path. It need not exist yet:
            only ``data_file.size_bytes`` reads it, and is then None.
        df: the harvest as read by ``fileutils.load_history_csv_file``
            (``capture_date`` already datetime64; a string column is parsed
            here the same way, so a caller holding the harvester's raw frame
            gets the identical answer).
        city_id: the catalog city.
        harvest_date: the harvest's date -- the mask's ceiling.
        provider: always gsv today (the history marker is gsv-specific).
        grid_points_queried, api_requests, started_at, finished_at: copied
            from the caller; may be None (a backfilled early harvest).
        coverage: for a harvest that searched part of a city (#442), what it
            searched. It is published as the ``coverage`` block with its
            ``note`` added, and ``source`` names the route that answered. None
            for a grid-point harvest, whose summary has no such key.
    """
    official = df
    if "third_party" in df.columns:
        official = df[~_as_bool(df["third_party"])]
    dated = official.drop_duplicates(subset=["pano_id"]).copy()
    if not pd.api.types.is_datetime64_any_dtype(dated["capture_date"]):
        dated["capture_date"] = pd.to_datetime(
            dated["capture_date"], format="ISO8601", errors="coerce"
        )
    mask = plausible_capture_mask(dated["capture_date"], pd.Timestamp(harvest_date), provider)
    kept = dated.loc[mask, "capture_date"]

    by_year = {int(y): int(n) for y, n in kept.dt.year.value_counts().sort_index().items()}
    by_month = {
        str(m): int(n) for m, n in kept.dt.strftime("%Y-%m").value_counts().sort_index().items()
    }
    oldest = kept.min().date().isoformat() if len(kept) else None
    newest = kept.max().date().isoformat() if len(kept) else None

    summary = {
        "schema_version": CAPTURE_HISTORY_SCHEMA_VERSION,
        "artifact": "capture_history",
        "provider": provider,
        "city_id": city_id,
        "harvest": {
            "harvest_date": harvest_date.isoformat(),
            "grid_points_queried": grid_points_queried,
            "api_requests": api_requests,
            "started_at": started_at,
            "finished_at": finished_at,
        },
        "data_file": {
            "filename": os.path.basename(csv_gz_path),
            "format": "csv.gz",
            "rows": int(len(df)),
            "size_bytes": os.path.getsize(csv_gz_path) if os.path.exists(csv_gz_path) else None,
        },
        "source": {
            "endpoint": CAPTURE_HISTORY_ENDPOINT,
            "caveat": CAPTURE_HISTORY_CAVEAT,
        }
        if coverage is None
        else {
            "endpoint": CAPTURE_HISTORY_CRAWL_ENDPOINT,
            "caveat": capture_history_coverage_caveat(coverage),
        },
        "panos": {
            "unique_panos": int(len(dated)),
            "plausibly_dated_panos": int(len(kept)),
            "implausible_dates_dropped": int(len(dated) - len(kept)),
            "oldest_capture_date": oldest,
            "newest_capture_date": newest,
            "years_with_imagery": len(by_year),
        },
        "histogram_of_capture_dates_by_year": by_year,
        "histogram_of_capture_dates_by_month": by_month,
    }
    if coverage is not None:
        summary["coverage"] = {**coverage, "note": capture_history_coverage_note(coverage)}
    return summary


def generate_history_summary_as_json(
    csv_gz_path: str,
    df: pd.DataFrame,
    *,
    force_recreate_file: bool = False,
    **kwargs: Any,
) -> str:
    """
    Write the capture-history summary JSON beside a harvest CSV (issue #109).

    Returns the summary's path. Like the run summarizer, an existing file is
    left untouched (and its path returned) unless ``force_recreate_file``.
    Every other argument is ``build_history_summary``'s.

    Example:
        >>> generate_history_summary_as_json(path, load_history_csv_file(path),
        ...     city_id="bend--oregon--united-states", harvest_date=date(2026, 7, 8))  # doctest: +SKIP
        '.../bend--oregon--united-states_width_5000_height_5000_step_20_gsv_history_2026-07-08.json.gz'
    """
    json_path = _history_json_filename(csv_gz_path)
    if os.path.exists(json_path) and not force_recreate_file:
        logger.info(f"Capture-history summary already exists: {json_path}; returning...")
        return json_path
    _write_json_gz_atomic(json_path, build_history_summary(csv_gz_path, df, **kwargs))
    logger.info(f"Saved capture-history summary to: {json_path}")
    return json_path


def _as_bool(column: pd.Series) -> pd.Series:
    """A ``third_party`` column as booleans, whether it was read as bool or as text."""
    if column.dtype == bool:
        return column
    return column.astype(str).str.strip().str.lower().isin(("true", "1"))


def _replay_change_block(conn, run_id: int) -> dict[str, Any] | None:
    """
    Rebuild a run's ``change_from_previous_run`` block from its ``run_diffs``
    row, in the shape ``cli._compute_and_record_diff`` returns.

    Read-only and CSV-free: the diff was computed once and its result is in the
    catalog, so a JSON rebuild can restore the published block without redoing
    the comparison. Returns None when the run has no diff row.
    """
    from . import db  # local import to keep module import order simple

    diff = db.get_diff_for_run(conn, run_id)
    if diff is None:
        return None
    # from_run_date lives on the runs row, not the diff; the block is keyed by
    # date because that is what the page prints ("Since 2026-05-01: …").
    from_run = conn.execute(
        "SELECT run_date FROM runs WHERE run_id = ?", (diff["from_run_id"],)
    ).fetchone()
    if from_run is None:
        logger.warning(
            f"regenerate_run_json: diff for run {run_id} references missing "
            f"run {diff['from_run_id']}; publishing without a change block"
        )
        return None
    return {
        "from_run_date": from_run["run_date"],
        "panos_added": diff["panos_added"],
        "panos_removed": diff["panos_removed"],
        "capture_date_changed": diff["capture_date_changed"],
        "coverage_delta_pct": diff["coverage_delta_pct"],
        "grid_aligned": bool(diff["grid_aligned"]),
        "diff_file": diff["detail_filename"],
    }


def regenerate_run_json(conn, run_id: int, data_dir: str) -> str | None:
    """
    Rebuild the per-run summary JSON for an already-cataloged run from its CSV
    and set ``runs.json_filename`` to match.

    Recovery path for a run whose row was committed (``register_run``) but whose
    pipeline tail was interrupted before the JSON was written — e.g. a scheduler
    subprocess SIGKILLed a few seconds after the download finished but during
    the diff/JSON step, leaving a valid run with ``json_filename = NULL`` that
    the aggregate then skips. The scheduler calls this to self-heal (see
    ``cmd_run_due``); it is also usable as a manual repair.

    Reuses the exact functions the live pipeline uses
    (``generate_city_metadata_summary_as_json``), so the output is identical to
    a normal run's JSON, INCLUDING the change block: it is REPLAYED from the
    ``run_diffs`` row rather than recomputed, so no CSV beyond this run's own is
    read. That distinction matters because the two callers want opposite things
    from a missing block. For the self-heal case (``cmd_run_due``, which only
    calls this when ``json_filename IS NULL``) the run never had a JSON, so
    dropping the block cost nothing. Issue #213's repair pass points this at
    runs whose JSON is complete and merely holds an impossible capture date, and
    there a dropped block is a regression: ``city.js`` renders "Since <date>:
    +N new / −N removed / …" straight from it, and falls back to constructing
    the detail filename from run history when it is absent — so a pair that
    legitimately published no detail file starts 404ing. Recomputing the diff
    would re-load the previous run's CSV (the cost that caused the interruption
    in the first place); replaying the catalog row costs two indexed queries.

    A run with no ``run_diffs`` row still gets ``None`` — a first run, or one
    whose diff was skipped for mismatched grid geometry, has nothing to replay.

    Returns the JSON basename, or ``None`` if the run's CSV is missing on disk.
    """
    from datetime import date

    row = conn.execute(
        "SELECT run_id, city_id, provider, run_date, csv_filename, is_baseline, "
        "census_fetched_at FROM runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        logger.warning(f"regenerate_run_json: run {run_id} not found")
        return None

    csv_path = os.path.join(data_dir, row["csv_filename"])
    if not os.path.exists(csv_path):
        logger.warning(f"regenerate_run_json: CSV missing, cannot rebuild: {csv_path}")
        return None

    city = db.resolve_city(conn, row["city_id"])
    if city is None:
        logger.warning(f"regenerate_run_json: city {row['city_id']} unresolvable")
        return None

    # Grid geometry comes from the RUN's own filename, not the city's current
    # frozen grid. For the self-heal case the two are identical — the filename
    # was generated from that frozen grid seconds earlier — but a historical run
    # may have been collected on a different lattice: a legacy import, or a city
    # since resized catalog-only by scripts/cap_oversized_grids.py (#166). In one
    # catalog snapshot 161 of 1,160 runs were in that position, and relabelling
    # such a snapshot with today's geometry would misreport what was sampled
    # (width/height/step and the area_km2 derived from them). An unparseable
    # name can only be a hand-made file, so fall back to the city's grid.
    try:
        parsed = parse_filename(row["csv_filename"])
        grid_w, grid_h, grid_step = parsed.width_meters, parsed.height_meters, parsed.step_meters
    except ValueError as e:
        # Warn rather than fall back silently: this branch does the very
        # relabelling the block above argues against, and an operator watching a
        # multi-hour repair pass has no other signal that it happened.
        logger.warning(
            f"regenerate_run_json: cannot parse grid geometry from "
            f"{row['csv_filename']} ({e}); labelling run {run_id} with the "
            f"city's current grid, which may not be what was sampled"
        )
        grid_w, grid_h, grid_step = city.grid_width_m, city.grid_height_m, city.step_m

    df = load_city_csv_file(csv_path)
    y, m, d = (int(x) for x in row["run_date"].split("-"))
    json_path = generate_city_metadata_summary_as_json(
        csv_path,
        df,
        city.city_name,
        city.state_name,
        city.country_name,
        grid_w,
        grid_h,
        grid_step,
        force_recreate_file=True,
        run_date=date(y, m, d),
        is_baseline=bool(row["is_baseline"]),
        change_from_previous_run=_replay_change_block(conn, run_id),
        provider=row["provider"],
        census_fetched_at=row["census_fetched_at"],
    )
    basename = os.path.basename(json_path)
    db.update_run_json_filename(conn, run_id, basename)
    logger.info(f"regenerate_run_json: rebuilt {basename} for run {run_id}")
    return basename


def _load_city_json(json_path: str) -> dict[str, Any] | None:
    """Load a per-run city json.gz, returning None on any failure."""
    try:
        with gzip.open(json_path, "rt", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Error reading {json_path}: {e}")
        return None


def _capture_history_block(row, data_dir: str) -> dict[str, Any] | None:
    """
    The aggregate's pointer to one (city, provider)'s latest harvest (issue #109).

    READS the harvest's summary JSON and never builds it: the nightly tail must
    not grow a CSV pass, and the summary is written by
    ``scripts/import_gsv_history.py`` (or, for a grid-point harvest that
    predates it, by ``scripts/backfill_history_json.py``).
    Returns None -- and the caller then omits the key -- when the summary is
    missing or unreadable, warning with the command that fixes it.
    The scalars come from the summary's ``panos`` block (post-mask), never from
    the catalog row, so the site and the JSON it links cannot disagree.

    Args:
        row: a ``history_harvests`` row (``db.get_latest_history_harvests_all``).
        data_dir: where the harvest CSV and its summary live.
    """
    json_file = _history_json_filename(row["csv_filename"])
    json_path = os.path.join(data_dir, json_file)
    summary = _load_city_json(json_path) if os.path.exists(json_path) else None
    if summary is None:
        logger.warning(
            f"{row['city_id']} [{row['provider']}]: history harvest "
            f"{row['csv_filename']} has no summary JSON; run "
            f"scripts/backfill_history_json.py (or, for an imported crawl, "
            f"scripts/import_gsv_history.py)"
        )
        return None
    panos = summary.get("panos") or {}
    return {
        "harvest_date": row["harvest_date"],
        "data_file": row["csv_filename"],
        "json_file": json_file,
        "unique_panos": panos.get("unique_panos"),
        "plausibly_dated_panos": panos.get("plausibly_dated_panos"),
        "oldest_capture_date": panos.get("oldest_capture_date"),
        "newest_capture_date": panos.get("newest_capture_date"),
        "years_with_imagery": panos.get("years_with_imagery"),
    }


def _build_provider_summary(
    runs, latest_json, data_dir, conn, early_refreshes: frozenset[tuple[str, str, str]]
) -> dict[str, Any]:
    """
    Build one provider's {latest, runs, change} block for a city's
    aggregate record. `runs` is that provider's run series (oldest first)
    and `latest_json` the loaded per-run JSON of its newest run.

    `early_refreshes` is ``db.get_early_refresh_keys`` read once for the
    catalog: a run whose ``(city_id, provider, run_date)`` is in it was taken
    by run-due's fill phase before its cycle wall (issue #404), and its
    ``runs[]`` entry carries ``"early_refresh": true``.
    """
    from . import db  # local import to keep module import order simple

    latest = runs[-1]
    csv_path = os.path.join(data_dir, latest.csv_filename)
    csv_size = os.path.getsize(csv_path) if os.path.exists(csv_path) else None

    panorama_counts = {
        "unique_panos": latest_json["all_panos"]["duplicate_stats"]["total_unique_panos"],
    }
    histograms_by_year = {
        "all_panos": latest_json["all_panos"]["histogram_of_capture_dates_by_year"],
    }
    latest_block = {
        "run_date": latest.run_date,
        "is_baseline": latest.is_baseline,
        "data_file": {
            "filename": latest.csv_filename,
            "size_bytes": csv_size,
        },
        "json_file": latest.json_filename,
        "search_area_km2": latest_json["search_grid"]["area_km2"],
        # The grid's size in sample points, and the geometry that produced it.
        # coverage_rate_percent is a share OF these points, so without the
        # denominator a reader cannot tell a 40% built from 1,681 points from a
        # 40% built from 2 million — the difference between a village and a
        # metro.
        #
        # Indexed, not `.get()`-guarded, exactly like search_area_km2 above:
        # all four keys are written by one dict literal in
        # generate_city_metadata_summary_as_json and have coexisted since the
        # file's earliest tracked form, so a search_grid missing one is a
        # corrupt JSON worth failing on, not a generation to tolerate. A guard
        # here would also emit {width: null, height: null, step: null} — a
        # truthy all-null block that no `if (rec.grid)` consumer can reject,
        # which is precisely what the absent-not-null convention exists to
        # avoid (see _trim_coverage_by_highway below).
        #
        # NOTE: this is the LATEST RUN's grid, not the city's current frozen
        # geometry — the two diverge for cities resized catalog-only by
        # scripts/cap_oversized_grids.py (#166) until their next collection.
        # That is the right pairing here: total_search_points is this run's
        # denominator, so it must travel with the geometry that produced it.
        "total_search_points": latest_json["search_grid"]["total_search_points"],
        "grid": {
            "width_meters": latest_json["search_grid"]["width_meters"],
            "height_meters": latest_json["search_grid"]["height_meters"],
            "step_length_meters": latest_json["search_grid"]["step_length_meters"],
        },
        # From the DB, not the per-run JSON: the DB holds the
        # points-with-pano coverage definition for every generation
        # (issue #90), while per-run JSONs written before the fix may
        # carry the briefly-used unique-pano rate until regenerated
        "coverage_rate_percent": latest.coverage_rate_pct,
        # Any-imagery (360° + flat) coverage, Mapillary-only signal (issue
        # #116). For GSV and pre-v7 runs this equals coverage_rate_percent;
        # NULL falls back to the 360° rate at read time in the frontend.
        "any_imagery_coverage_rate_percent": latest.any_imagery_coverage_rate_pct,
        "num_flat_images": latest.num_flat_images,
        "panorama_counts": panorama_counts,
        "all_panos_age_stats": latest_json["all_panos"]["age_stats"],
        "collection_info": latest_json["download"],
        "histogram_of_capture_dates_by_year": histograms_by_year,
    }
    # GSV runs carry the Google-copyright breakdown; other providers don't.
    # Archival GSV imports flag copyright_info_available=false instead and
    # omit google_panos (frontends fall back to all-pano stats).
    if "copyright_info_available" in latest_json:
        latest_block["copyright_info_available"] = latest_json["copyright_info_available"]
    # Issue #508: the census window's start, from the CATALOG (so a run whose
    # per-run JSON predates the field still gets it); absent unless it spans
    # UTC days, so the aggregate keeps schema_version 4.
    latest_observed_from = observation_window_start(latest.census_fetched_at, latest.run_date)
    if latest_observed_from is not None:
        latest_block["observed_from"] = latest_observed_from
    google_panos = latest_json.get("google_panos")
    if google_panos:
        panorama_counts["unique_google_panos"] = google_panos["duplicate_stats"][
            "total_unique_panos"
        ]
        latest_block["google_panos_age_stats"] = google_panos["age_stats"]
        histograms_by_year["google_panos"] = google_panos["histogram_of_capture_dates_by_year"]
    # Mapillary's free per-image metadata summary, including the quality_score
    # distribution and the on-foot counts that must travel with it (issue
    # #321). Present only when the per-run JSON carries it, so every other
    # provider's block -- and a Mapillary run predating the enriched schema --
    # is byte-identical to its pre-#321 form and the aggregate keeps
    # schema_version 4 (the additive-field rule).
    mapillary_meta = latest_json.get("mapillary_meta")
    if mapillary_meta:
        latest_block["mapillary_meta"] = mapillary_meta
    # Issue #139: the raster itself stays in the per-run JSON (it would add about
    # 0.9 MB to a file every visitor fetches); this only says one is there, so
    # the overview requests no JSON that has none. Absent otherwise, never false.
    if latest_json.get("silhouette"):
        latest_block["has_silhouette"] = True

    # Change summary vs the previous run (None for the first run)
    change = None
    diff_row = db.get_diff_for_run(conn, latest.run_id)
    if diff_row is not None and len(runs) >= 2:
        change = {
            "from": runs[-2].run_date,
            "to": latest.run_date,
            "panos_added": diff_row["panos_added"],
            "panos_removed": diff_row["panos_removed"],
            "capture_date_changed": diff_row["capture_date_changed"],
            "coverage_delta_pct": diff_row["coverage_delta_pct"],
            "diff_file": diff_row["detail_filename"],
        }

    runs_out = []
    for r in runs:
        entry = {
            "run_date": r.run_date,
            "is_baseline": r.is_baseline,
            "data_file": r.csv_filename,
            "json_file": r.json_filename,
            "unique_panos": r.unique_panos,
            "unique_google_panos": r.unique_google_panos,
            "coverage_rate_percent": r.coverage_rate_pct,
            "any_imagery_coverage_rate_percent": r.any_imagery_coverage_rate_pct,
            "median_pano_age_years": r.median_pano_age_years,
        }
        # Issue #404. Present only when true, so every run the fill did not
        # take is byte-identical to its pre-#404 form and the aggregate keeps
        # schema_version 4 (the additive-field rule the per-run v2 summary
        # follows for its v17 columns).
        if (r.city_id, r.provider, r.run_date) in early_refreshes:
            entry["early_refresh"] = True
        observed_from = observation_window_start(r.census_fetched_at, r.run_date)
        if observed_from is not None:
            entry["observed_from"] = observed_from
        runs_out.append(entry)
    return {
        "latest": latest_block,
        "runs": runs_out,
        "change": change,
    }


def generate_aggregate_v2(conn, data_dir: str) -> dict[str, Any]:
    """
    Generate the aggregate cities.json.gz (schema v3) from the SQLite
    catalog. (The function name predates the provider dimension; it is the
    catalog-driven successor to the legacy directory-scan aggregate.)

    One entry per city, grouped by provider:

        { "city_id": ..., "city": {...},
          "providers": {
              "gsv":       { "latest": {...}, "runs": [...], "change": {...},
                             "capture_history": {...} },   # optional, #109
              "mapillary": { ... } } }

    Each provider block has a `latest` summary for the map display, a slim
    `runs[]` history, and a `change` block summarizing the diff between the
    provider's two most recent runs. A provider block also carries
    `capture_history` -- a pointer to its latest harvest's summary JSON --
    only when that (city, provider) has a harvest row AND a readable summary
    (issue #109); a harvested city with no run at all is still not a record.
    Global capture-date histograms are
    keyed by provider and merge each city's LATEST run only (so re-running
    a city never double-counts).

    Args:
        conn: open catalog connection (db.connect)
        data_dir: directory holding the per-run json.gz files; the aggregate
            is written here as cities.json.gz

    Returns:
        The aggregate summary dict.
    """
    from . import db  # local import to keep module import order simple

    cities_out = []
    # Raw per-run JSON of each city's latest run per provider, for the merge
    latest_run_jsons_by_provider: dict[str, list[dict]] = {}

    # progress(), never a bare tqdm, and that is load bearing here rather than
    # cosmetic: this bar is the FIRST statement of the scheduler's tail
    # (_finish_batch), so a bar that raises costs the aggregate, the manifest,
    # the driving-plan summary, the tail catalog backup AND the publish — which
    # is exactly what happened on 2026-08-17, when a manual `run-due ... |
    # tail -40` whose reader had gone away collected 10/10 cities and published
    # none of them. progress() draws a bar only when BOTH output streams are
    # terminals; see streetscape_metadata_tracker/progress.py for why tqdm's own
    # disable=None is not enough (it inspects stderr, then flushes both).
    # One query for the catalog rather than a lookup per city (issue #301).
    exclusions_by_city = db.get_channel_exclusions_all(conn)
    early_refreshes = frozenset(db.get_early_refresh_keys(conn))
    history_by_key = db.get_latest_history_harvests_all(conn)
    for city in progress(db.get_all_cities(conn), desc="Aggregating cities", unit="city"):
        runs_by_provider: dict[str, list] = {}
        for run in db.get_runs_for_city(conn, city.city_id, provider=None):
            runs_by_provider.setdefault(run.provider, []).append(run)

        providers_out = {}
        city_block = None
        for provider in sorted(runs_by_provider, key=lambda p: p != "gsv"):
            runs = runs_by_provider[provider]
            latest = runs[-1]
            latest_json = None
            json_filename = latest.json_filename
            if not json_filename:
                # A crash between register_run and update_run_json_filename
                # leaves json_filename NULL even though the sibling file may
                # exist (or be regenerated later by
                # generate_missing_city_json_files). Fall back to the
                # derived name so one bad night doesn't drop the provider
                # from the aggregate forever.
                derived = latest.csv_filename.rsplit(".csv.gz", 1)[0] + ".json.gz"
                if os.path.exists(os.path.join(data_dir, derived)):
                    logger.warning(
                        f"{city.city_id} [{provider}]: run has no cataloged "
                        f"json_filename; using derived sibling {derived}"
                    )
                    json_filename = derived
            if json_filename:
                latest_json = _load_city_json(os.path.join(data_dir, json_filename))
            if latest_json is None:
                logger.warning(
                    f"Skipping {city.city_id} [{provider}]: missing/unreadable "
                    f"per-run JSON ({json_filename or latest.json_filename})"
                )
                continue
            providers_out[provider] = _build_provider_summary(
                runs, latest_json, data_dir, conn, early_refreshes
            )
            # Issue #109. The schema stays 4: like `excluded_channels`, the key
            # is ABSENT unless this (city, provider) has a harvest row AND its
            # summary JSON loads, so an unharvested catalog publishes records
            # byte-identical to before, and the key's presence is the signal.
            history_row = history_by_key.get((city.city_id, provider))
            if history_row is not None:
                block = _capture_history_block(history_row, data_dir)
                if block:
                    providers_out[provider]["capture_history"] = block
            latest_run_jsons_by_provider.setdefault(provider, []).append(latest_json)
            if city_block is None:  # gsv first, so GSV's city block wins
                city_block = latest_json["city"]

        if not providers_out:
            continue
        record = {
            "city_id": city.city_id,
            "city": city_block,
            "providers": providers_out,
        }
        # schema v4. Absent when there are none, which is every city on every
        # production config until an operator excludes one -- so each RECORD is
        # byte-identical to its v3 form for an unexcluded catalog (the document
        # still differs, by `schema_version`), and the key's PRESENCE is itself
        # the signal.
        #
        # Without this, `member` reached no published artifact and only
        # `city.enabled` did, so no page could tell "deliberately excluded from
        # gsv" from "not collected yet" from "failing". Every mislabel in
        # driving.html and streets.html traced back to that one gap.
        excluded = exclusions_by_city.get(city.city_id)
        if excluded:
            record["excluded_channels"] = excluded
        cities_out.append(record)

    merged_histograms = {
        provider: merge_capture_date_histograms(jsons)
        for provider, jsons in sorted(latest_run_jsons_by_provider.items())
    }

    summary = {
        "schema_version": 4,
        "generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "cities_count": len(cities_out),
        "histogram_of_capture_dates": merged_histograms,
        "cities": cities_out,
    }

    output_path = os.path.join(data_dir, "cities.json.gz")
    _write_json_gz_atomic(output_path, summary)
    logger.info(f"Wrote v4 aggregate for {len(cities_out)} cities to {output_path}")

    return summary


# Per-highway-class fields the streets page renders, in display order. The
# stored breakdown carries more (edges_sampled, edges_any_coverage,
# mean_edge_coverage, coverage_pct_by_count on the grid-attribution variant),
# none of which any consumer reads — and the manifest is fetched by every
# visitor, so it carries only what is used. The catalog keeps the full block.
#
# Extending this list is cheap and needs no re-collection: the catalog already
# holds every field, so `scheduler regenerate-aggregate --publish` rebuilds the
# manifest from it with no API calls. Trim aggressively here rather than
# publishing fields speculatively against an unwritten frontend.
_PUBLISHED_HIGHWAY_FIELDS = (
    "edges",
    "length_km",
    "length_km_covered",
    "length_km_covered_any",
    "coverage_pct_by_length",
    "coverage_pct_by_length_any",
    "median_covered_age_years",
)


def _trim_coverage_by_highway(raw: str | None) -> dict[str, dict[str, Any]] | None:
    """
    Parse the stored ``coverage_by_highway`` JSON down to the published fields.

    Returns None for a NULL column, unparseable JSON, or an empty breakdown, so
    the caller can omit the key entirely rather than publishing a null. Bucket
    ORDER is preserved: the artifact's key order is the road → service →
    non-motorized hierarchy (`_BUCKET_DISPLAY_ORDER` in
    streetscape_street_analyzer/street_coverage.py) and the frontend legend
    trusts it. Per-bucket fields absent from an older artifact are simply not
    emitted, the same "not measured" convention used elsewhere.

    Args:
        raw: the street_walks.coverage_by_highway TEXT value, or None.

    Returns:
        {bucket: {field: value}} in stored order, or None.
    """
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        # A malformed breakdown is a bad row, not a bad manifest: the walk's
        # headline stats are still sound, so publish the entry without it.
        logger.warning("Skipping unparseable coverage_by_highway in streetwalk manifest")
        return None
    if not isinstance(parsed, dict):
        return None
    trimmed = {}
    for bucket, block in parsed.items():
        if not isinstance(block, dict):
            continue
        trimmed[bucket] = {f: block[f] for f in _PUBLISHED_HIGHWAY_FIELDS if f in block}
    return trimmed or None


def generate_streetwalk_manifest(conn, data_dir: str) -> dict[str, Any]:
    """
    Build and write ``streetwalks.json.gz`` — a small sidecar index of the
    latest road-walk street-coverage artifact per (city, provider, network
    type), from the ``street_walks`` catalog table (issue #155).

    The city page needs this because the streetwalk coverage GeoJSON is NOT a
    sibling of the grid run file (its ``sp{N}`` spacing is a free parameter and
    its run-date differs from the grid run's), so the frontend cannot derive the
    artifact URL the way it derives ``_streets.json.gz``. The manifest maps
    (city_id, provider, network_type) → the exact ``coverage_filename`` plus
    headline stats.

    Kept deliberately separate from the aggregate ``cities.json.gz`` (schema v3):
    the aggregate contract stays untouched, and #102 later folds these stats in
    properly. Published automatically by the ``*.json.gz`` publish glob.

    ``schema_version`` stays 1 across the v12 additions (``length_km``,
    ``length_km_covered``, ``length_km_covered_any``,
    ``median_covered_age_years`` and the optional ``coverage_by_highway``
    block) because every one of them is additive — no existing key changed
    shape or meaning. Consumers must therefore treat a missing/NULL length as
    "this walk has no length cataloged", NOT as "this manifest predates
    lengths": a v1 manifest can legitimately contain both, since a walk
    cataloged before schema v12 reads NULL until
    ``scripts/backfill_streetwalk_length.py`` runs. The optional ``best_area``
    block (schema v24) is additive too: absent until
    ``scripts/backfill_streetwalk_best_area.py`` has filled the walk.

    Empty catalog → ``walks: []`` (the file is still written so the frontend
    fetch succeeds and simply renders no streetwalk overlays).

    Args:
        conn: open catalog connection (db.connect).
        data_dir: directory the manifest is written to (alongside cities.json.gz).

    Returns:
        The manifest dict.
    """
    from . import db  # local import to keep module import order simple

    walks = []
    for row in db.get_latest_street_walks_all(conn):
        pct = row["coverage_pct_by_length"]
        entry = {
            "city_id": row["city_id"],
            "provider": row["provider"],
            # Which OSM network was walked. 'drive' (motorized roads only)
            # is the original and still-scheduled series; 'all_public' adds
            # alleys, footways, park paths, cycleways and steps. A city can
            # have an entry for each, so consumers must select on this —
            # the frontend defaults to 'drive'.
            "network_type": row["network_type"],
            "coverage_filename": row["coverage_filename"],
            "run_date": row["run_date"],
            "spacing_m": row["spacing_m"],
            "match_dist_m": row["match_dist_m"],
            "coverage_pct_by_length": pct,
            # Any-imagery street coverage (360° + flat). NULL on walks
            # predating the column — deliberately NOT defaulted to `pct`, so
            # the streets page can show "no data" instead of implying the
            # flat footprint was measured.
            "coverage_pct_by_length_any": row["coverage_pct_by_length_any"],
            # The complement of `coverage_pct_by_length`, derived here because
            # street_walks has no uncovered column. Every headline on the site
            # now quotes coverage in the POSITIVE ("X% of street-km has
            # imagery"), so nothing in the frontend reads this today; it stays
            # because it is a published manifest field, and a consumer asking
            # "how big is the gap?" should not have to do the subtraction.
            "uncovered_pct_by_length": None if pct is None else round(100 - pct, 1),
            "edges": row["edges_total"],
            "edges_fully_covered": row["edges_fully_covered"],
            "mean_edge_coverage": row["mean_edge_coverage"],
            # Absolute street length (schema v12). The percentages above are
            # shares; these are the kilometres a deployment estimate or a paper
            # actually quotes, and no percentage recovers them without the
            # denominator. NULL on walks cataloged before v12 and not yet
            # backfilled (scripts/backfill_streetwalk_length.py).
            "length_km": row["length_km"],
            "length_km_covered": row["length_km_covered"],
            "length_km_covered_any": row["length_km_covered_any"],
            # Median age of the imagery covering this walk's streets. Not
            # derivable from the per-bucket medians below (a median of medians
            # is not the median), which is why it is stored and published.
            "median_covered_age_years": row["median_covered_age_years"],
        }
        # Per-highway-class breakdown (residential vs footway vs alley …), the
        # cut that answers "is there imagery where pedestrians actually walk".
        # Key ABSENT (not null) when the column is NULL, matching the `change`
        # block below: an additive key should not sprinkle nulls through every
        # entry that predates it. Trimmed to the fields the frontend renders —
        # the full block carries per-class edge counts and sampled/any-coverage
        # tallies that no consumer reads, and this file is fetched by every
        # visitor to the streets page.
        breakdown = _trim_coverage_by_highway(row["coverage_by_highway"])
        if breakdown:
            entry["coverage_by_highway"] = breakdown
        # The largest >= 90%-covered square (issue #493). Key ABSENT when it was
        # never computed; {"status": ...} alone when there is no such square, so
        # "no urban area" and "not computed" stay distinct. The square's bounds
        # are in the coverage artifact only.
        best_area = db.best_area_block_from_row(row)
        if best_area is not None:
            entry["best_area"] = best_area
        # Issue #508: when the walk's census was first observed, if on an
        # earlier UTC date than the walk's run date. Absent otherwise, so the
        # manifest keeps schema_version 1.
        observed_from = observation_window_start(row["census_fetched_at"], row["run_date"])
        if observed_from is not None:
            entry["observed_from"] = observed_from
        # "Since the last walk" change block (issue #101), from the walk-diff
        # catalog like the aggregate's change key. Key ABSENT (not null) when
        # no diff exists — most walks are still first walks, and an additive
        # manifest key shouldn't sprinkle nulls into every prior entry.
        diff_row = db.get_walk_diff_for_walk(conn, row["walk_id"])
        if diff_row is not None:
            entry["change"] = {
                "from": diff_row["from_run_date"],
                "to": row["run_date"],
                "edges_gained_coverage": diff_row["edges_gained_coverage"],
                "edges_lost_coverage": diff_row["edges_lost_coverage"],
                "coverage_pct_by_length_delta": diff_row["coverage_pct_by_length_delta"],
                "coverage_pct_by_length_any_delta": diff_row["coverage_pct_by_length_any_delta"],
                "nearest_pano_date_changed": diff_row["nearest_pano_date_changed"],
                "diff_file": diff_row["detail_filename"],
            }
        walks.append(entry)

    manifest = {
        "schema_version": 1,
        "generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "walks": walks,
    }

    output_path = os.path.join(data_dir, "streetwalks.json.gz")
    _write_json_gz_atomic(output_path, manifest)
    logger.info(f"Wrote streetwalk manifest for {len(walks)} walks to {output_path}")

    return manifest


# ── Driving plan × observed imagery (issue #176 payoff) ────────────────────

# The feed's own caveat, reproduced on the page so no reader mistakes an absent
# row for a guarantee. Google's wording, not ours.
_PLAN_DISCLAIMER = (
    "Google notes that listed regions “may include smaller cities and towns "
    "within driving distance”, so absence from this plan is not a guarantee "
    "that an area will not be driven."
)

# How many plan revisions the artifact publishes. The archive gains roughly one
# a week and this file is fetched by every visitor, so the log is a recent
# history rather than a complete one; the catalog keeps every snapshot.
_MAX_REVISIONS = 26

# District names published per CITY row (see _plan_block). Bounds both the
# artifact's size and what the page's search box can match on a city row.
_MAX_CITY_DISTRICTS = 8


def _clean(value: Any) -> Any:
    """Strip surrounding whitespace from a feed string, leaving None alone."""
    return value.strip() if isinstance(value, str) else value


def _record_id(key: tuple) -> str:
    """
    A stable, unique id for a feed record.

    The table sorts with a tiebreak on the row's id, so plan-area rows need one
    that survives regeneration — an ordinal would shift every time Google adds
    a record. Derived from the record's own identity, so it changes only when
    the record does, and prefixed to keep it obviously distinct from a
    ``city_id`` in a URL or a bug report.
    """
    digest = hashlib.sha1("\x1f".join(str(part) for part in key).encode("utf-8")).hexdigest()
    return f"plan:{digest[:12]}"


def _capture_year_counts(block: Any) -> dict[str, Any] | None:
    """
    The year → count map out of a per-run JSON's capture-year histogram,
    tolerating both shapes the archive contains.

    Per-run JSONs come in two generations and BOTH are on disk:

        newer:  {"histogram_of_capture_dates_by_year": {"counts": {"2019": 12}}}
        older:  {"histogram_of_capture_dates_by_year": {"2008": 3, "2012": 566}}

    Reading only the nested form silently dropped the capture history for 178
    of 1,144 catalogued cities (15%) — invisible in tests and fixtures, which
    are all written in the current shape, and only apparent when the page was
    rendered against the real archive. Files are immutable dated snapshots, so
    the old shape is never going away and must be read, not migrated.

    Disambiguated by the ``counts`` key, which cannot collide with a year.
    """
    if not isinstance(block, dict):
        return None
    counts = block.get("counts") if "counts" in block else block
    return counts if isinstance(counts, dict) else None


def _compact_capture_years(counts: dict[str, Any] | None, today: date) -> list[Any] | None:
    """
    A capture-year histogram as ``[first_year, [counts…]]``, or None.

    The per-run JSON stores ``{"2018": 1, "2020": 1, "2024": 1}``. Published
    verbatim for 1,214 cities that repeats a four-character year key thousands
    of times; the dense form names the first year once and lets position carry
    the rest, with explicit zeros for years that saw no capture (which are
    themselves meaningful — a gap between drives).

    Source is deliberately the per-run JSON's ``google_panos`` block, which is
    already filtered to official ``© Google`` imagery. Until issue #213 that
    made the sparkline *more* trustworthy than the ``newest_capture_date``
    column beside it, whose ``all_panos`` source carried corrupt third-party
    EXIF; the catalog's capture-date columns are now filtered the same way, so
    the two views finally describe one population.
    """
    if not counts:
        return None
    # Implausible years are dropped INDIVIDUALLY, against the one plausibility
    # window the project already defines (plan_match.EARLIEST_PLAUSIBLE_CAPTURE
    # → today, the same bound _observation_block filters newest_capture with).
    # Rejecting the whole histogram when its span exceeded some separate
    # threshold — what this did before — meant a single corrupt 1970 or 2611
    # bucket, exactly issue #213's signature, erased a city's entire real
    # capture history rather than the one bad year. Two plausibility rules in
    # one codebase also drift; this keeps it at one.
    earliest = plan_match.EARLIEST_PLAUSIBLE_CAPTURE.year
    latest = today.year
    years = []
    for raw, count in counts.items():
        try:
            year, n = int(raw), int(count)
        except (TypeError, ValueError):
            continue
        if earliest <= year <= latest:
            years.append((year, n))
    if not years:
        return None
    years.sort()
    first, last = years[0][0], years[-1][0]
    dense = [0] * (last - first + 1)
    for year, count in years:
        dense[year - first] += count
    return [first, dense]


def _observation_block(run: Any, today: date) -> dict[str, Any]:
    """
    One provider's observed imagery for a city, as the page renders it.

    ``newest_capture`` is still filtered through
    ``plan_match.plausible_capture_date`` rather than copied, even though issue
    #213 fixed the columns at the source: a catalog row written before that fix
    and not yet recomputed still carries 2611, and the fix cannot help a
    corrupt date that happens to carry a ``© Google`` copyright. Publishing one
    would put an absurd date on the page and manufacture a ``driven_unplanned``
    verdict — the exact claim this page exists to make — out of a typo, so the
    render-time guard stays as the last line rather than the only one.

    ``median_pano_age_years`` is suppressed alongside it, because it is derived
    from the SAME pano set: a row carrying ``newest 2611-09-01`` carries a
    median of ``-292.0`` beside it. Blanking one column while the other renders
    "-292.0 yrs" would leave the page self-contradicting, so the two travel
    together. A negative median is rejected on its own terms as well — imagery
    cannot be captured after the run that observed it — which catches the case
    where a corrupt date poisoned the median without owning the maximum.
    """
    newest = plan_match.plausible_capture_date(run["newest_capture_date"], today)
    median_age = run["median_pano_age_years"]
    if median_age is not None and (
        (run["newest_capture_date"] is not None and newest is None) or median_age < 0
    ):
        median_age = None
    block: dict[str, Any] = {
        "run_date": run["run_date"],
        # The city page is addressed by run filename (city.html?file=…), not by
        # city_id, so a row cannot link out without carrying it.
        "csv_filename": run["csv_filename"],
        "coverage_rate_pct": run["coverage_rate_pct"],
        "any_imagery_coverage_rate_pct": run["any_imagery_coverage_rate_pct"],
        "newest_capture": newest.isoformat() if newest else None,
        "median_pano_age_years": median_age,
    }
    # Years since the newest capture — the "who is overdue" sort. Derived here
    # rather than in the browser so the page and any downstream analysis agree
    # on the arithmetic.
    if newest is not None:
        block["years_since_newest_capture"] = round((today - newest).days / 365.25, 2)
    # gsv only: the official-Google pano count is the drive-imagery magnitude.
    # NULL for other providers by construction, so omit rather than publish a
    # null that reads as "measured, and zero".
    if run["unique_google_panos"] is not None:
        block["google_panos"] = run["unique_google_panos"]
    # "Did the imagery actually refresh since last time?" Absent (not null)
    # when this run has no diff — a first run has not failed to change, it has
    # nothing to be compared against.
    if run["diff_from_run_date"] is not None:
        block["change"] = {
            "from": run["diff_from_run_date"],
            "capture_date_changed": run["capture_date_changed"],
            "coverage_delta_pct": run["coverage_delta_pct"],
            "panos_added": run["panos_added"],
            "panos_removed": run["panos_removed"],
        }
    return block


def _plan_block(summary: plan_match.PlanSummary, tier: str) -> dict[str, Any]:
    """Google's published plan for one city, reduced to what the page shows."""
    block: dict[str, Any] = {
        "match_tier": tier,
        "entry_count": summary.entry_count,
        "active_count": summary.active_count,
        "window_start": summary.window_start,
        "window_end": summary.window_end,
    }
    # Marks a window whose bounds came from the day-first reading of a dirty
    # raw value rather than the feed's own ISO date. Absent when every bound
    # was clean, so the page only has to render the caveat where it applies.
    if summary.approximate:
        block["window_approximate"] = True
    # A handful of district names, enough to show WHY a city matched without
    # shipping all 44 counties of Idaho — or all 254 of Texas — to every
    # visitor, once per city in that state.
    #
    # NOTE this cap also bounds what the page's search box can find, since
    # driving.js joins exactly this list into its searchable string. Districts
    # are sorted, so "Ada" still finds Boise, but a late-alphabet county will
    # not find its city. Plan-AREA rows carry their record's full district list
    # (there is one row per record, not per city, so it costs nothing there),
    # which is why the affordance is stronger for untracked places than tracked
    # ones. Raising this is a size decision, not a correctness one.
    if summary.districts:
        block["districts"] = summary.districts[:_MAX_CITY_DISTRICTS]
        if len(summary.districts) > _MAX_CITY_DISTRICTS:
            block["districts_total"] = len(summary.districts)
    return block


def generate_driving_plan_summary(conn, data_dir: str, today: date | None = None) -> dict[str, Any]:
    """
    Build and write ``driving_plan.json.gz`` — Google's published driving plan
    joined against the imagery we have actually observed (issue #176).

    A normal run records where imagery IS; the plan records where Google says
    it is GOING. Neither is trustworthy alone, which is the whole point: the
    feed's Israeli rows all read ``publish=No`` with 2018-19 windows, while our
    own runs record captures in 2023-09 and 2023-10. Google drove Israel four
    years after the feed said the campaign closed and never revised it. So a
    ``closed`` or ``not_listed`` verdict must never be read as "not driven" —
    the page says so, and ``driven_unplanned`` names that case outright.

    **This is the one artifact derived from a third party's content.** The raw
    feed stays unpublished in ``archive/gsv_driving_plan/``; what ships here is
    a join keyed by our own cities, carrying only the plan fields the verdict
    rests on, with attribution and the source URL. See the module docstring of
    ``driving_plan.py`` for why the raw archive stays out of ``data/``.

    Two collections, because the page answers two questions:

    * ``cities`` — one per tracked city (~1,214): "when does MY city get
      driven, and has it been?" Both ``plan`` and ``observed`` are
      absent-not-null, so an unlisted or never-collected city carries no key
      rather than a block of nulls no ``if (rec.plan)`` consumer can reject.
    * ``records`` — one per feed record (~3,715), NOT per exploded district
      (~11,765): "where is Google driving that we do not track?" The table
      chassis renders every matching row on each keystroke with no
      virtualization, and 11,765 is far past anything it runs at today.

    Empty catalog → empty collections, with the file still written so the
    frontend fetch succeeds.

    Args:
        conn: open catalog connection (db.connect).
        data_dir: directory the artifact is written to (alongside cities.json.gz).
        today: the date every plan window and capture date is judged against.
            Defaults to the local calendar date; tests pin it, because a
            fixture window that is open today is closed a few months later
            (issue #458).

    Returns:
        The summary dict.
    """
    if today is None:
        today = date.today()
    entries = db.get_active_driving_plans(conn, country=None)
    index = plan_match.build_index(entries)

    runs_by_city: dict[str, dict[str, Any]] = {}
    for run in db.get_latest_runs_all(conn):
        runs_by_city.setdefault(run["city_id"], {})[run["provider"]] = run

    cities_out = []
    matched_city_ids: dict[tuple, list[str]] = {}
    exclusions_by_city = db.get_channel_exclusions_all(conn)
    for city in db.get_all_cities(conn):
        tier, matched = plan_match.match_city(city, index)
        summary = plan_match.summarize_entries(matched) if matched else None

        runs = runs_by_city.get(city.city_id, {})
        gsv_run = runs.get("gsv")
        newest = (
            plan_match.plausible_capture_date(gsv_run["newest_capture_date"], today)
            if gsv_run is not None
            else None
        )

        record: dict[str, Any] = {
            "city_id": city.city_id,
            "display_name": city.display_name,
            "city_name": city.city_name,
            "state_name": city.state_name,
            "country_name": city.country_name,
            "enabled": city.enabled,
            "verdict": plan_match.classify(summary, newest, today),
        }
        # Issue #301. This page's every Google column is derived from the gsv
        # run, so a city EXCLUDED from gsv renders as "Tracked" with all of them
        # blank while the legend says blank means "no Google imagery". It means
        # "we never looked", and only this key can tell the two apart. Absent
        # when there are none, matching the artifact's absent-not-null
        # convention.
        excluded = exclusions_by_city.get(city.city_id)
        if excluded:
            record["excluded_channels"] = excluded
        if summary is not None and tier is not None:
            record["plan"] = _plan_block(summary, tier)
        observed = {
            provider: _observation_block(run, today)
            for provider, run in sorted(runs.items(), key=lambda kv: kv[0] != "gsv")
        }
        if observed:
            record["observed"] = observed

        # When was this city actually driven, not just how old is the median?
        # A city with 2019 + 2022 + 2024 imagery and one with a single 2021
        # pass can share a median and mean entirely different things. Read from
        # the latest gsv run's per-run JSON, and absent (not null) when the run
        # has no JSON or no dated official imagery.
        #
        # This is a SECOND read of files generate_aggregate_v2 also opens:
        # _load_city_json does no caching, and the aggregate holds nothing open
        # for us. Up to ~1,200 gzip decompressions, a few seconds, and paid on
        # quiet nights too (the aggregate is gated on succeeded > 0, this is
        # not). Sharing a cache across the two would mean holding every city's
        # parsed JSON in memory at once, which is the trade this deliberately
        # does not make — #157 is what a memory contract costs here.
        if gsv_run is not None and gsv_run["json_filename"]:
            run_json = _load_city_json(os.path.join(data_dir, gsv_run["json_filename"]))
            years = _compact_capture_years(
                _capture_year_counts(
                    ((run_json or {}).get("google_panos") or {}).get(
                        "histogram_of_capture_dates_by_year"
                    )
                ),
                today,
            )
            if years:
                record["capture_years"] = years

        cities_out.append(record)

        # Remember the reverse direction so a plan record can advertise which
        # of our cities it covers — that is the "we should be collecting here"
        # signal, and it is only computable while the match is in hand. Keyed
        # by the record's identity rather than the row object, so the two
        # passes agree without depending on the entry list staying alive.
        #
        # A country-tier match is deliberately excluded. It means only "this
        # city's country appears somewhere in the plan", which is enough to
        # show the city a plan block (labelled `country`, so the weakness is
        # visible) but NOT enough to claim a particular record covers it —
        # otherwise Salem, Oregon lands in Idaho's matched list purely because
        # both are in the United States, and every "no tracked city" record
        # in a country we collect anywhere silently disappears from the
        # collection-target list.
        if tier in ("manual", "region", "district"):
            for entry in matched:
                matched_city_ids.setdefault(plan_match.record_key(entry), []).append(city.city_id)

    # Regroup the exploded entries back into feed records. The catalog stores
    # one row per (record, district) because the feed comma-joins districts;
    # everything except `district` is shared by a record's rows.
    grouped: dict[tuple, dict[str, Any]] = {}
    entries_by_record: dict[tuple, list[Any]] = {}
    for entry in entries:
        key = plan_match.record_key(entry)
        entries_by_record.setdefault(key, []).append(entry)
        plan_record = grouped.get(key)
        if plan_record is None:
            start, start_approx = plan_match.entry_date(entry, "date_start", "date_start_raw")
            end, end_approx = plan_match.entry_date(entry, "date_end", "date_end_raw")
            plan_record = {
                # Stable across regenerations so an area row can be deep-linked
                # and can act as the table's sort tiebreak, the way city_id
                # does for a city row.
                "record_id": _record_id(key),
                # Trimmed for display: the feed ships at least one value with a
                # leading space (" Leningrad region"), which sorts a row to the
                # very top of an alphabetical table for no reason a reader can
                # see. Matching already folds whitespace, so this is a display
                # fix only and does not change which cities match.
                "country": _clean(entry["country"]),
                "country_matched": plan_match.normalize_country(entry["country"]),
                "region": _clean(entry["region"]),
                # Trimmed like the three above, and for a sharper reason than
                # display: the browser reads this flag to label a row's plan
                # status, and it compares against the literal "Yes". Python
                # reads the same flag through plan_match.is_published, which
                # strips and casefolds. Publishing " Yes " verbatim would put a
                # verdict of "Driving now" beside a plan status of "Closed" on
                # the same row. The CATALOG still stores the feed's own bytes
                # untouched (driving_plan.py never filters); this is the
                # published join, where one reading has to win.
                "publish": _clean(entry["publish"]),
                "window_start": start,
                "window_end": end,
                "districts": [],
                # Published although the page reads only `matched_city_count`
                # below. It is the evidence behind that count — the same
                # "verdict plus every metric behind it" convention the verdict
                # column follows — and it is the only place the join is
                # auditable from the artifact alone: without it, a reader who
                # thinks a record should have matched their city has no way to
                # tell a tier decision from a normalization miss. Roughly one
                # entry per (city, matching record), so ~1.7k short strings.
                "matched_city_ids": sorted(set(matched_city_ids.get(key, ()))),
            }
            if start_approx or end_approx:
                plan_record["window_approximate"] = True
            grouped[key] = plan_record
        if entry["district"]:
            plan_record["districts"].append(_clean(entry["district"]))

    records_out = []
    for key, plan_record in grouped.items():
        plan_record["district_count"] = len(plan_record["districts"])
        plan_record["matched_city_count"] = len(plan_record["matched_city_ids"])
        # A record with no tracked city becomes a row in its own right on the
        # Driving page, so it needs the same verdict vocabulary the city rows
        # use — computed here, through the same `classify`, rather than
        # reimplemented in JavaScript where the two would drift. There is no
        # imagery to weigh against it by definition, so the verdict can only
        # ever be a plan status (never drive_confirmed / driven_unplanned).
        plan_record["verdict"] = plan_match.classify(
            plan_match.summarize_entries(entries_by_record[key]), None, today
        )
        records_out.append(plan_record)

    # What Google actually changed, revision by revision. Entries exist only
    # for content-changed snapshots, so consecutive members of this list are
    # exactly the comparable pairs — no gap to reason about, no need to
    # reconstruct an unchanged fetch. Capped: the archive grows one revision a
    # week and every visitor fetches this file.
    #
    # Each snapshot's entries are read ONCE and carried forward: walking
    # newest-first, every snapshot is the "newer" side of one pair and the
    # "older" side of the next, so fetching per pair read all ~11.7k entries of
    # each snapshot twice over.
    changed = db.get_changed_driving_plan_snapshots(conn, limit=_MAX_REVISIONS + 1)
    revisions = []
    newer_entries = db.get_driving_plan_entries(conn, changed[0]["snapshot_id"]) if changed else []
    for newer, older in itertools.pairwise(changed):
        older_entries = db.get_driving_plan_entries(conn, older["snapshot_id"])
        diff = plan_match.diff_snapshots(older_entries, newer_entries)
        revisions.append({"from": older["fetch_date"], "to": newer["fetch_date"], **diff})
        newer_entries = older_entries

    history = db.get_driving_plan_history(conn)
    plan_meta = {
        "source_url": driving_plan.FEED_URL,
        "disclaimer": _PLAN_DISCLAIMER,
        "fetch_count": (history["fetch_count"] if history else 0) or 0,
        "change_count": (history["change_count"] if history else 0) or 0,
        "first_fetch": history["first_fetch"] if history else None,
        "latest_fetch": history["latest_fetch"] if history else None,
        "latest_change": history["latest_change"] if history else None,
    }

    summary_doc = {
        "schema_version": 1,
        "generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "plan": plan_meta,
        "cities": cities_out,
        "records": records_out,
        "revisions": revisions,
    }

    output_path = os.path.join(data_dir, "driving_plan.json.gz")
    # The one caller that creates its parent: this regenerates on nights that
    # collected nothing, so data_dir may legitimately not exist yet on a fresh
    # deployment. See _write_json_gz_atomic for why that is not the default.
    _write_json_gz_atomic(output_path, summary_doc, create_parent=True)
    logger.info(
        f"Wrote driving-plan summary for {len(cities_out)} cities and "
        f"{len(records_out)} plan records to {output_path}"
    )

    return summary_doc


# What each provider's screen actually measured, published beside the numbers.
# A reader who takes `pictures_upper_bound` for a picture count will overstate
# every city, so the caveat travels IN the artifact rather than living only in a
# page's prose — the page is one consumer of this file, not the only one.
_SCREEN_INSTRUMENTS: dict[str, dict[str, Any]] = {
    "panoramax": {
        # Read from the screen module, never spelled again here. A literal would
        # keep advertising the OLD endpoint on the day the endpoint moves —
        # i.e. during precisely the incident the screen's two refusal guards
        # exist to catch — and this file is what every visitor downloads.
        "endpoint": panoramax_screen.SCREEN_URL_TEMPLATE,
        "layer": panoramax_screen.SCREEN_LAYER,
        "zoom": panoramax_screen.SCREEN_ZOOM,
        # No "cell" here: it is MEASURED per screen pass and filled in by
        # `_screen_cell_fields`. It was a literal ("H3 resolution 6 (~36 km²)")
        # until the ids were read and said 7 (#406).
        "selection": "hexagons overlapping the city's frozen grid bbox, each counted whole",
        "attribution": "© Panoramax contributors",
    },
}

# Why the figures are upper bounds, stated as the MECHANISM rather than as a
# size comparison. It used to say the cells were "LARGER than the city inside
# them", which rested on the hardcoded resolution 6 (~36 km²) against a 19.5 km²
# median city; at the measured resolution 7 (~5.2 km²) that is false for most
# cities, while the bound itself never depended on it. Every clause below holds
# at any resolution a z6 tile can still DRAW: selection is by overlap, a
# selected hexagon's counters are for the WHOLE hexagon, and the bbox is a
# rectangle around the city. Hexagons finer than that can vanish in
# quantization, which is why such a pass is refused
# (`panoramax_screen.MAX_SCREEN_H3_RESOLUTION`) rather than described here.
#
# "A zero is conclusive" survives for the same reason, and is stated for the
# bbox rather than for "the city": no overlapping hexagon counting anything
# means nothing the provider had indexed lies anywhere in the box -- and a pass
# that could not read every tile is refused rather than written (which, for a
# tile answering 404, holds once #407's reading of 404 as an UNREAD tile lands).
_SCREEN_CAVEAT = (
    "Upper bounds, not counts. Each figure sums provider-published counters over "
    "every map cell that overlaps the city's bounding box, and counts each such "
    "cell whole — so a cell straddling the box's edge contributes the imagery "
    "outside it too, and the box is itself a rectangle around the city, not its "
    "boundary. A figure can therefore over-count the city but never under-count "
    "the box. A zero is conclusive — the provider had indexed no imagery anywhere "
    "in the box — while a positive number means only that a closer look is worth "
    "taking. Only a collection run measures coverage."
)

# The published H3 average-area table the `cell` description is sized from.
_H3_AREA_SOURCE = "https://h3geo.org/docs/core-library/restable"


def _screen_cell_list(counts: dict[int | None, int]) -> list[dict[str, Any]]:
    """A measured resolution histogram as published rows, commonest first."""
    return [
        {
            "resolution": res,
            "hexagons": n,
            "average_area_km2": panoramax_screen.H3_AVERAGE_HEX_AREA_KM2.get(res),
        }
        for res, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0] is None, kv[0] or 0))
    ]


def _format_area_km2(area: float) -> str:
    """
    An average area to three significant figures, never in scientific notation.

    Example::

        >>> [_format_area_km2(a) for a in (4357449.416078381, 36.129062164, 0.000000895)]
        ['4,357,449', '36.1', '0.000000895']
    """
    if area >= 100:
        return f"{area:,.0f}"
    decimals = max(0, 2 - math.floor(math.log10(area)))
    return f"{area:.{decimals}f}"


def _describe_screen_cells(counts: dict[int | None, int] | None, screen_date: str | None) -> str:
    """
    The `cell` sentence for a screen, from what that pass MEASURED.

    Example::

        >>> _describe_screen_cells({7: 261913}, "2026-10-08")
        'H3 resolution 7 (~5.16 km² average)'
    """
    if counts is None:
        return (
            f"H3 hexagons; resolution not recorded for the screen of {screen_date} "
            f"(it predates per-pass measurement)"
        )
    if not counts:
        return f"No hexagons decoded in the screen of {screen_date}"
    parts = []
    for row in _screen_cell_list(counts):
        n = row["hexagons"]
        hexagons = f"{n:,} hexagon{'s' if n != 1 else ''}"
        if row["resolution"] is None:
            ids = "ids are" if n != 1 else "id is"
            parts.append(f"{hexagons} whose {ids} not H3 cells")
            continue
        area = row["average_area_km2"]
        text = f"H3 resolution {row['resolution']} (~{_format_area_km2(area)} km² average)"
        parts.append(text if len(counts) == 1 else f"{text} for {hexagons}")
    return parts[0] if len(parts) == 1 else "Mixed: " + "; ".join(parts)


def _screen_cell_fields(
    cells_by_date: dict[str, dict[int | None, int]], latest_screen_date: str | None
) -> dict[str, Any]:
    """
    The instrument's measured-cell keys, describing the LATEST screen.

    ``cell`` stays a string, as it was in v1; ``cell_resolutions`` is the
    histogram behind it (null when that screen predates the measurement), and
    ``cell_warning`` is present only when the pass saw anything but the one
    expected resolution — absent-not-null, like ``first_positive_date``.
    """
    counts = cells_by_date.get(latest_screen_date) if latest_screen_date else None
    fields: dict[str, Any] = {
        "cell": _describe_screen_cells(counts, latest_screen_date),
        "cell_resolutions": _screen_cell_list(counts) if counts is not None else None,
    }
    if counts is not None:
        # Cited only when an area was actually quoted from it: a pass that
        # decoded nothing, or only ids that are not H3 cells, sized nothing.
        if any(res is not None for res in counts):
            fields["cell_area_source"] = _H3_AREA_SOURCE
        unexpected = panoramax_screen.unexpected_cell_resolutions(counts)
        too_fine = panoramax_screen.too_fine_cell_resolutions(counts)
        if too_fine:
            # Only reachable through --allow-fine-cells, and the one case where
            # "still upper bounds" cannot be promised.
            fields["cell_warning"] = (
                f"This screen's hexagons were {unexpected}, and {too_fine}. It was "
                f"recorded by explicit override: a hexagon that small can vanish from "
                f"the tile, so a zero in this screen is NOT conclusive."
            )
        elif unexpected:
            fields["cell_warning"] = (
                f"This screen's hexagons were {unexpected}. The figures are still "
                f"upper bounds, but `cells` is not comparable with a screen read at "
                f"another resolution."
            )
    return fields


def generate_provider_screen_summary(conn, data_dir: str) -> dict[str, Any]:
    """
    Build and write ``provider_screen.json.gz`` (schema v1) — the standing
    growth screen for providers whose deployments are still arriving (#316).

    Panoramax is why this exists. Its US deployments are months old, not
    decades: Boise's entire corpus was three months old when phase 1 measured
    it. So unlike GSV there is nothing to backfill, and the only way a temporal
    series exists is to be watching before the imagery lands. This artifact is
    that watch, published: per city the latest upper bound and the date it first
    went non-zero, plus a catalog-level series per screen date.

    THE ARCHIVE'S OWN START DATE IS PUBLISHED WITH IT, and that is not
    decoration. A city positive at our first screen has ``first_positive_date``
    equal to that first screen, which records when WE started looking rather
    than when the imagery arrived; without ``first_screen_date`` beside it a
    reader cannot tell that case from a genuine arrival, and every city would
    look like it appeared the week the instrument shipped.

    Empty table → an empty ``providers`` object, with the file still written so
    the frontend fetch succeeds.

    Args:
        conn: open catalog connection (db.connect).
        data_dir: directory the artifact is written to (alongside cities.json.gz).

    Returns:
        The summary dict.
    """
    cities = {city.city_id: city for city in db.get_all_cities(conn)}

    providers: dict[str, Any] = {}
    for provider in db.get_screened_providers(conn):
        firsts = db.get_provider_screen_firsts(conn, provider)
        cells_by_date = db.get_provider_screen_cells(conn, provider)
        series = [dict(row) for row in db.get_provider_screen_series(conn, provider)]
        for point in series:
            # Per date, because `cells` is only comparable between two dates read
            # at one resolution. Null for a screen that predates the measurement.
            counts = cells_by_date.get(point["screen_date"])
            point["cell_resolutions"] = _screen_cell_list(counts) if counts is not None else None
        rows = []
        for row in db.get_latest_provider_screen(conn, provider):
            city = cities.get(row["city_id"])
            if city is None:
                # A screen row whose city was deleted from the catalog. Skipped
                # rather than published nameless: every consumer keys on the
                # city, and a row nothing can join to is noise in a file every
                # visitor downloads.
                continue
            record: dict[str, Any] = {
                "city_id": row["city_id"],
                "display_name": city.display_name,
                "country_name": city.country_name,
                "enabled": city.enabled,
                "screen_date": row["screen_date"],
                "cells": row["cells"],
                "pictures_upper_bound": row["pictures_upper_bound"],
                "pictures_360_upper_bound": row["pictures_360_upper_bound"],
                "pictures_flat_upper_bound": row["pictures_flat_upper_bound"],
            }
            # Absent, not null, for a city that has never screened positive —
            # the same absent-not-null convention the driving-plan artifact
            # uses, so `if (rec.first_positive_date)` is a sufficient test.
            if row["city_id"] in firsts:
                record["first_positive_date"] = firsts[row["city_id"]]
            rows.append(record)

        latest_screen_date = series[-1]["screen_date"] if series else None
        providers[provider] = {
            "instrument": {
                **_SCREEN_INSTRUMENTS.get(provider, {}),
                **_screen_cell_fields(cells_by_date, latest_screen_date),
            },
            "caveat": _SCREEN_CAVEAT,
            "first_screen_date": series[0]["screen_date"] if series else None,
            "latest_screen_date": latest_screen_date,
            "cities": rows,
            "series": series,
        }

    summary_doc = {
        "schema_version": 1,
        "generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "providers": providers,
    }

    output_path = os.path.join(data_dir, "provider_screen.json.gz")
    # create_parent, for the driving-plan summary's reason: the screen runs on
    # its own weekly timer and can legitimately be the FIRST thing a fresh
    # deployment writes, before any collection has created data/.
    _write_json_gz_atomic(output_path, summary_doc, create_parent=True)
    logger.info(
        "Wrote provider screen summary for "
        + (
            ", ".join(f"{p} ({len(v['cities'])} cities)" for p, v in providers.items())
            or "no providers"
        )
        + f" to {output_path}"
    )
    return summary_doc
