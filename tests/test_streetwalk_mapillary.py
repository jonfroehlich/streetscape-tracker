"""End-to-end tests for the MAPILLARY arm of the road-walk collector (#99).

Mapillary has no per-point metadata endpoint: a road walk reads the z14 tile
census once and joins it onto the same on-street sample points the GSV walk
uses. These tests drive the real `collect.run_collect` flow with the OSM fetch
and the tile census both served from memory, and assert the things that make
that join trustworthy:

  * one row per sample location, with the #116 status vocabulary
    (OK / FLAT_ONLY / ZERO_RESULTS) and the match-distance guard applied;
  * flat imagery raising the ANY-imagery number without touching the 360° one;
  * undated imagery (NO_DATE) covering the street while ageing nothing (#257),
    which is the arm the GSV-only unit tests structurally cannot reach;
  * a tile the fetch never got back publishing REQUEST_FAILED rather than
    ZERO_RESULTS, so an unmeasured hole is not republished as measured
    emptiness (#259) -- and only for the samples nothing matched;
  * requests metered under `mapillary_streets`, never `mapillary` or
    `gsv_streets`;
  * cost independent of sample spacing (the whole point of the tile census).
"""

import asyncio
import gzip
import json
import logging
import os
import re
from datetime import date

import aiohttp
import geopandas as gpd
import numpy as np
import pytest
import yarl
from multidict import CIMultiDict, CIMultiDictProxy
from shapely.geometry import LineString

from streetscape_metadata_tracker import db
from streetscape_metadata_tracker import download_gsv as dg
from streetscape_metadata_tracker import download_mapillary as dm
from streetscape_metadata_tracker.checkpointing import (
    CENSUS_CACHE_MARKER,
    CensusCache,
    census_cache_path_for,
    checkpoint_path_for,
)
from streetscape_metadata_tracker.download_common import grid_bbox
from streetscape_metadata_tracker.download_mapillary import (
    DEFAULT_TILE_REQUESTS_PER_MINUTE,
    TILE_ZOOM,
    _points_in_tiles,
    lonlat_to_tile_frac,
    records_to_census,
    tile_frac_to_lonlat,
)
from streetscape_metadata_tracker.naming import (
    generate_streetwalk_filename,
    streetwalk_coverage_filename,
)
from streetscape_street_analyzer import census_walk, collect
from streetscape_street_analyzer import collect_mapillary as cm
from tests.conftest import (
    EVENING_LOCAL_DATE,
    EVENING_UTC,
    EVENING_UTC_DATE,
    stamp_census_cache,
)
from tests.test_mapillary import _in_flight_tracker, _stub_fetch_tile, encode_tile

# ~222 m north-south edge, plus a short spur — same geometry as the GSV test.
LONG_EDGE = LineString([(-121.30, 44.05), (-121.30, 44.052)])
SHORT_EDGE = LineString([(-121.30, 44.052), (-121.30, 44.0525)])
CITY_QUERY = "Bend, Oregon, United States"
CITY_ID = "bend--oregon--united-states"
RUN_DATE = "2026-07-08"


def _host_spend(conn, provider):
    """What ``provider`` charged to the per-host rolling ledger (issue #385)."""
    return conn.execute(
        "SELECT COALESCE(SUM(requests), 0) FROM host_usage WHERE provider = ?", (provider,)
    ).fetchone()[0]


def _edges():
    return gpd.GeoDataFrame(
        {"edge_id": ["1_2", "2_3"], "highway": ["residential", "service"], "length": [222.0, 55.0]},
        geometry=[LONG_EDGE, SHORT_EDGE],
        crs="EPSG:4326",
    )


def _image(image_id, lat, lon, *, is_pano=True, captured_at_ms=1655000000000, creator_id=42):
    """One decoded Mapillary tile feature (decode_image_features' shape)."""
    return {
        "id": image_id,
        "lat": lat,
        "lon": lon,
        "is_pano": is_pano,
        "captured_at_ms": captured_at_ms,
        "creator_id": creator_id,
        "organization_id": None,
        "sequence_id": "seq-1",
        "on_foot": False,
        "quality_score": 0.9,
        "compass_angle": 12.5,
    }


def _setup(
    tmp_path,
    monkeypatch,
    images,
    *,
    api_requests=7,
    api_requests_total=None,
    census_fetched_by=None,
    census_fetched_at=None,
    census_reused=None,
    failed_tiles=None,
    edges=None,
    grid_m=200,
    stub_fetch=True,
):
    """Data dir + catalog with one city; edges and the tile census served locally.

    ``grid_m`` sizes the frozen grid, and only the reuse test moves it: at the
    default 200 m the bbox is a SINGLE z14 tile, which is fine while the census
    fetch is stubbed but leaves no second tile for a real crawl to succeed at.
    ``stub_fetch=False`` leaves the real ``fetch_city_images_async`` in place
    for the tests that have to drive the cache itself.
    """
    data_dir = str(tmp_path)
    conn = db.connect(db.get_default_db_path(data_dir))
    db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.30,
        grid_width_m=grid_m,
        grid_height_m=grid_m,
        step_m=20,
    )
    conn.close()
    walked = _edges() if edges is None else edges
    monkeypatch.setattr(collect, "fetch_street_edges", lambda *a, **k: walked)

    calls = {"n": 0}

    async def fake_fetch_images(city_name, bbox, access_token, **kwargs):
        assert access_token == "MLY|TESTTOKEN"  # the streets token, not the grid one
        calls["n"] += 1
        calls["checkpoint_path"] = kwargs.get("checkpoint_path")
        calls["checkpoint_channel"] = kwargs.get("checkpoint_channel")
        calls["checkpoint_variant"] = kwargs.get("checkpoint_variant")
        calls["max_requests"] = kwargs.get("max_requests")
        calls["connection_limit"] = kwargs.get("connection_limit")
        calls["deadline_monotonic"] = kwargs.get("deadline_monotonic")
        policy = kwargs.get("census_cache")
        calls["cache_path"] = policy.path if policy else None
        calls["reuse_census"] = policy.reuse if policy else None
        calls["run_date"] = policy.run_date if policy else None
        return {
            "census": records_to_census(images),
            # Per-process spend and the crawl's cumulative spend are different
            # numbers by design (#256): the first feeds the additive daily
            # ledger, the second the street_walks row. Equal here because this
            # fake never resumes; test_streetwalk_mapillary_resume drives them
            # apart.
            "api_requests": api_requests,
            "api_requests_total": (
                api_requests if api_requests_total is None else api_requests_total
            ),
            "checkpoint_path": kwargs.get("checkpoint_path"),
            # Tiles the fetch never got back. The real fetch refuses to
            # finalize past MAX_FAILED_TILE_FRACTION, so a live list is always
            # a small remainder; these tests hand it one on purpose (#259).
            "failed_tiles": list(failed_tiles or []),
            "tiles": 7,
            "raw_feature_count": len(images),
            # Census provenance (#290). Defaults mimic an ordinary fresh fetch:
            # this channel paid, and nothing was reused.
            "census_fetched_by": census_fetched_by or kwargs.get("checkpoint_channel"),
            "census_fetched_at": census_fetched_at,
            "census_reused": (
                bool(census_fetched_by and census_fetched_by != kwargs.get("checkpoint_channel"))
                if census_reused is None
                else census_reused
            ),
        }

    if stub_fetch:
        monkeypatch.setattr(cm, "fetch_city_images_async", fake_fetch_images)
    monkeypatch.setenv("MAPILLARY_STREETS_ACCESS_TOKEN", "MLY|TESTTOKEN")
    return data_dir, calls


def _args(data_dir, provider="mapillary", **overrides):
    """Parsed collector args; an override of None OMITS that flag, so
    ``**{"run-date": None}`` exercises the collector's own default date (#347)."""
    argv = [CITY_QUERY, "--provider", provider, "--data-dir", data_dir, "--spacing", "15"]
    if "run-date" not in overrides:
        argv += ["--run-date", RUN_DATE]
    for k, v in overrides.items():
        if v is None:
            continue
        argv += [f"--{k}", str(v)] if v is not True else [f"--{k}"]
    return collect.build_parser().parse_args(argv)


def _csv_name(spacing=15, provider="mapillary", run_date=RUN_DATE, grid_m=200):
    """Snapshot filename, via the real generator so the tests can't drift from
    the naming contract (the provider token is what keeps the two channels'
    artifacts from colliding)."""
    return (
        generate_streetwalk_filename(
            CITY_ID, grid_m, grid_m, 20, spacing, date.fromisoformat(run_date), provider=provider
        )
        + ".csv.gz"
    )


def _coverage(data_dir, spacing=15, provider="mapillary"):
    name = streetwalk_coverage_filename(_csv_name(spacing, provider))
    with gzip.open(os.path.join(data_dir, name), "rt") as fh:
        return json.load(fh)


# --- The join ---------------------------------------------------------------


def test_panos_along_the_edge_cover_it_and_meter_only_the_streets_channel(tmp_path, monkeypatch):
    # A pano every ~0.0002° of latitude (~22 m) down the long edge: dense
    # enough that every 15 m sample finds one within the 25 m match distance.
    images = [_image(f"p{i}", 44.05 + i * 0.0001, -121.30) for i in range(26)]
    data_dir, calls = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir)) == 0
    assert calls["n"] == 1  # the census is fetched exactly once

    totals = _coverage(data_dir)["properties"]["metadata"]["totals"]
    assert totals["coverage_pct_by_length"] > 90
    # No flat imagery in this census, so any-imagery adds nothing.
    assert totals["coverage_pct_by_length_any"] == totals["coverage_pct_by_length"]

    conn = db.connect(db.get_default_db_path(data_dir))
    walk = db.get_latest_street_walk(conn, CITY_ID, provider="mapillary")
    assert walk is not None
    assert walk["provider"] == "mapillary"
    assert walk["api_requests"] == 7  # tiles, not sample points
    d = date.fromisoformat(RUN_DATE)
    # Budget isolation: the streets channel only. The grid channels and the
    # GSV streets channel must be untouched.
    assert db.get_api_usage(conn, d, provider="mapillary_streets") == 7
    assert db.get_api_usage(conn, d, provider="mapillary") == 0
    assert db.get_api_usage(conn, d, provider="gsv_streets") == 0
    # The per-host rolling ledger (issue #385), under the channel name the walk
    # ledgers with -- read from STREET_BUDGET_CHANNELS, so renaming that entry
    # to something CHANNEL_METERED_HOST does not know is a red test rather than
    # a walk whose tiles silently stop counting against the tile CDN's window.
    assert _host_spend(conn, collect.STREET_BUDGET_CHANNELS["mapillary"]) == 7
    conn.close()


def test_imagery_beyond_the_match_distance_does_not_cover(tmp_path, monkeypatch):
    """The distance guard is what stops a pano on a parallel street from
    claiming this one. ~0.005° of longitude is ~400 m east of the edge."""
    images = [_image(f"p{i}", 44.05 + i * 0.0001, -121.295) for i in range(26)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir)) == 0
    totals = _coverage(data_dir)["properties"]["metadata"]["totals"]
    assert totals["coverage_pct_by_length"] == 0.0
    assert totals["coverage_pct_by_length_any"] == 0.0


def test_flat_imagery_raises_any_coverage_but_not_360_coverage(tmp_path, monkeypatch):
    """Issue #116's distinction, applied to streets: flat/perspective imagery
    is imagery of the street, but it is not a 360° pano and carries no usable
    date — so it must move the any-imagery number and ONLY that one."""
    images = [_image(f"f{i}", 44.05 + i * 0.0001, -121.30, is_pano=False) for i in range(26)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir)) == 0
    totals = _coverage(data_dir)["properties"]["metadata"]["totals"]
    assert totals["coverage_pct_by_length"] == 0.0
    assert totals["coverage_pct_by_length_any"] > 90

    # And the catalog carries both numbers.
    conn = db.connect(db.get_default_db_path(data_dir))
    walk = db.get_latest_street_walk(conn, CITY_ID, provider="mapillary")
    assert walk["coverage_pct_by_length"] == 0.0
    assert walk["coverage_pct_by_length_any"] > 90
    conn.close()


def test_a_pano_wins_over_a_flat_image_at_the_same_place(tmp_path, monkeypatch):
    """When both are in range the sample is 360°-covered: the FLAT_ONLY marker
    exists only for samples with NO pano nearby."""
    images = []
    for i in range(26):
        lat = 44.05 + i * 0.0001
        images.append(_image(f"p{i}", lat, -121.30))
        images.append(_image(f"f{i}", lat, -121.30, is_pano=False))
    data_dir, _ = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir)) == 0
    totals = _coverage(data_dir)["properties"]["metadata"]["totals"]
    assert totals["coverage_pct_by_length"] == totals["coverage_pct_by_length_any"] > 90


def test_flat_only_rows_carry_no_capture_date(tmp_path, monkeypatch):
    """A FLAT_ONLY row is a presence marker; a date on it would leak flat
    timestamps into age statistics."""
    images = [_image("f1", 44.0500, -121.30, is_pano=False)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir)) == 0
    from streetscape_metadata_tracker.fileutils import load_city_csv_file

    df = load_city_csv_file(os.path.join(data_dir, _csv_name()))
    flat_rows = df[df["status"] == "FLAT_ONLY"]
    assert len(flat_rows) >= 1
    assert flat_rows["capture_date"].isna().all()
    # Every sample location produced exactly one row.
    assert df["status"].isin(("OK", "NO_DATE", "FLAT_ONLY", "ZERO_RESULTS")).all()


def test_unusable_timestamp_becomes_no_date_not_a_bogus_year(tmp_path, monkeypatch):
    """An unusable contributor timestamp becomes NO_DATE rather than 1970 —
    and, since #257, that pano still COVERS the street it is standing on.

    This is the end-to-end half of the PRESENT-vocabulary contract that
    `tests/test_streetwalk_coverage.py` pins on `compute_streetwalk_coverage`
    directly. Those unit tests drive the scorer with `provider="gsv"`, the one
    provider whose NO_DATE population is empty in practice, so they cannot see
    a walk that produces NO_DATE rows for real. This one can: every image here
    is undated, so the whole artifact is the undated case, and it reads 0.0%
    against the pre-#257 `status == "OK"` filter and 100.0% after.
    """
    images = [_image(f"p{i}", 44.05 + i * 0.0001, -121.30, captured_at_ms=0) for i in range(26)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir)) == 0
    from streetscape_metadata_tracker.fileutils import load_city_csv_file

    df = load_city_csv_file(os.path.join(data_dir, _csv_name()))
    assert (df["status"] == "NO_DATE").any()
    assert not (df["capture_date"].fillna("") == "1970-01-01").any()

    # Undated panos on the street cover it, in the 360° number as well as _any.
    totals = _coverage(data_dir)["properties"]["metadata"]["totals"]
    assert totals["coverage_pct_by_length"] == 100.0
    assert totals["coverage_pct_by_length_any"] == 100.0
    # ...and age nothing, with the denominator recording exactly why: every
    # covered sample here is undated, so there is no age to take a median of.
    assert totals["median_covered_age_years"] is None
    assert totals["covered_samples"] > 0
    assert totals["covered_samples_dated"] == 0
    assert totals["dated_pct_of_covered"] == 0.0

    # The catalog carries the corrected number too, not just the artifact —
    # `streets.html` and the walk diffs both read the row, not the GeoJSON.
    conn = db.connect(db.get_default_db_path(data_dir))
    walk = db.get_latest_street_walk(conn, CITY_ID, provider="mapillary")
    assert walk["coverage_pct_by_length"] == 100.0
    assert walk["median_covered_age_years"] is None
    conn.close()


def test_empty_census_yields_zero_coverage_not_a_crash(tmp_path, monkeypatch):
    data_dir, _ = _setup(tmp_path, monkeypatch, [])

    assert collect.run_collect(_args(data_dir)) == 0
    totals = _coverage(data_dir)["properties"]["metadata"]["totals"]
    assert totals["coverage_pct_by_length"] == 0.0
    assert totals["edges"] == 2


# --- An unswept sample is not an empty one (issue #259) ---------------------

# The city's own edges sit wholly inside ONE z14 tile, so failing that tile
# would mask every sample or none and could not tell the two apart. These tests
# walk an edge laid ACROSS a real z14 seam instead -- the northern boundary of
# the tile the city sits in -- and fail only the tile on one side, so a single
# run carries both kinds at once. The seam is derived from the shipped tiling
# rather than hardcoded, so a zoom change moves the geometry with it instead of
# quietly making these tests vacuous.
CITY_TILE = tuple(int(v) for v in lonlat_to_tile_frac(-121.30, 44.05, TILE_ZOOM))
NORTH_TILE = (CITY_TILE[0], CITY_TILE[1] - 1)
# y grows southward, so a tile's own y index names its NORTHERN edge.
SEAM_LAT = tile_frac_to_lonlat(CITY_TILE[0] + 0.5, CITY_TILE[1], TILE_ZOOM)[1]


def _seam_edges():
    """One ~440 m north-south edge straddling the seam: half in each tile."""
    return gpd.GeoDataFrame(
        {"edge_id": ["s1"], "highway": ["residential"], "length": [440.0]},
        geometry=[LineString([(-121.30, SEAM_LAT - 0.002), (-121.30, SEAM_LAT + 0.002)])],
        crs="EPSG:4326",
    )


def _statuses(data_dir, spacing=15, **name):
    """(status, query_lat) for every published row of the walk snapshot."""
    with gzip.open(os.path.join(data_dir, _csv_name(spacing, **name)), "rt") as fh:
        header = fh.readline().rstrip("\n").split(",")
        si, li = header.index("status"), header.index("query_lat")
        return [(r.split(",")[si], float(r.split(",")[li])) for r in fh.read().splitlines() if r]


def test_a_failed_tile_publishes_request_failed_not_zero_results(tmp_path, monkeypatch):
    """
    A tile the fetch never got back leaves its samples UNKNOWN.

    Recording an unswept sample as ZERO_RESULTS publishes an absence we never
    observed into an immutable dated snapshot, and no later reader can tell it
    from a measured one. What that buys is a legible ROW and nothing more --
    REQUEST_FAILED sits in the same coverage denominator ZERO_RESULTS did, so
    no published percentage and no walk-diff counter moves either way, which is
    the same choice the grid path makes. The Mapillary GRID run has masked its
    holes this way since #168 and the KartaView walk since #258; this walk was
    the one that did not, which is #259.
    """
    data_dir, _ = _setup(tmp_path, monkeypatch, [], failed_tiles=[NORTH_TILE], edges=_seam_edges())

    assert collect.run_collect(_args(data_dir)) == 0
    rows = _statuses(data_dir)
    kinds = {s for s, _ in rows}
    assert kinds == {"REQUEST_FAILED", "ZERO_RESULTS"}, (
        f"the failed tile's half must read REQUEST_FAILED and the swept half "
        f"ZERO_RESULTS, got {kinds}"
    )
    # ...and the split follows the tile boundary rather than some other
    # accident: the unknown rows are exactly the ones north of the seam.
    assert all((s == "REQUEST_FAILED") == (lat > SEAM_LAT) for s, lat in rows)


def test_a_sample_matched_inside_a_failed_tile_stays_matched(tmp_path, monkeypatch):
    """
    The mask speaks only for samples that matched NOTHING.

    A sample that found imagery within the match distance was measured by
    construction, so overwriting it with REQUEST_FAILED would erase real
    coverage. The imagery here sits inside the failed tile's own bounds, which
    is exactly the case a mask applied before the join would get wrong.
    """
    # A pano every ~11 m up the northern (failed) half, dense enough that every
    # 15 m sample there is within the 25 m match distance of one.
    images = [_image(f"p{i}", SEAM_LAT + 0.0001 * i, -121.30) for i in range(1, 21)]
    data_dir, _ = _setup(
        tmp_path, monkeypatch, images, failed_tiles=[NORTH_TILE], edges=_seam_edges()
    )

    assert collect.run_collect(_args(data_dir)) == 0
    rows = _statuses(data_dir)
    kinds = {s for s, _ in rows}
    north = np.array([lat for _, lat in rows if lat > SEAM_LAT])
    # Stated rather than assumed, because it is the whole premise: these
    # samples really do lie inside the tile that failed, so a mask applied
    # before the join -- or to every sample rather than the unmatched ones --
    # would turn each of them into a hole.
    assert _points_in_tiles(north, np.full(north.shape, -121.30), [NORTH_TILE]).all()
    assert {s for s, lat in rows if lat > SEAM_LAT} == {"OK"}, (
        "a matched sample must stay matched even inside a failed tile's bounds"
    )
    # So this run publishes no unknown row at all, despite a failed tile being
    # in play: every sample inside it matched, and the mask speaks only for the
    # ones that did not. The southern half was swept and is mostly empty, so it
    # still reads as measured emptiness rather than as a hole.
    assert "REQUEST_FAILED" not in kinds
    assert "ZERO_RESULTS" in kinds


def test_a_clean_fetch_still_publishes_zero_results(tmp_path, monkeypatch):
    """
    The other half of the pair: with no failed tiles, an empty census is a
    MEASURED absence and must read ZERO_RESULTS.

    Without this, masking everything would satisfy the test above while
    destroying the ordinary case -- the coverage denominator depends on telling
    observed emptiness from unobserved ground.
    """
    data_dir, _ = _setup(tmp_path, monkeypatch, [], failed_tiles=[], edges=_seam_edges())

    assert collect.run_collect(_args(data_dir)) == 0
    assert {s for s, _ in _statuses(data_dir)} == {"ZERO_RESULTS"}


def test_a_degraded_walk_says_so_in_its_own_log(tmp_path, monkeypatch, caplog):
    """
    A walk that publishes holes must SAY so in the per-attempt log.

    That log is the only place an operator learns an artifact is partly
    unmeasured -- nothing in the catalog row or the coverage GeoJSON records
    it -- and it is also where the line STOPS. A tolerated hole is a SUCCESSFUL
    collection (the fetch stayed under MAX_FAILED_TILE_FRACTION, so the child
    exits 0), and `scheduler._run_collection` copies a child's tail into the
    scheduler log -- the one the [alerts] mail quotes -- only for a child that
    FAILED. So nothing mails anyone about this; somebody has to open
    logs/collect_{city}_{channel}_{date}.log.

    The reuse path (#290) makes that sharper: a walk reading its census from
    the cache inherits the crawl's failed tiles for zero requests, so no
    fetch-side "N/M tiles failed" warning fires either.

    The COUNT asserted is the relabelled subset, which is what the message
    claims -- see the wording note in `census_walk.build_streetwalk_rows`.
    """
    data_dir, _ = _setup(tmp_path, monkeypatch, [], failed_tiles=[NORTH_TILE], edges=_seam_edges())

    with caplog.at_level(logging.WARNING):
        assert collect.run_collect(_args(data_dir)) == 0
    degraded = sum(1 for s, _ in _statuses(data_dir) if s == "REQUEST_FAILED")
    warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(
        f"{degraded:,} walk samples" in m and "1 undownloaded tile(s)" in m for m in warnings
    ), f"the degraded sample count and what failed must both be in the log, got {warnings}"


def test_a_failed_tile_covering_no_sample_claims_no_degradation(tmp_path, monkeypatch, caplog):
    """
    The other side of that warning: it fires on DEGRADATION, not on a failure.

    A failed tile can legitimately cover no sample at all -- one over water, or
    a margin tile whose on-street points a neighbour already answered -- and a
    WARNING asserting damage that did not happen buries a real one in the ONE
    place either is ever read, since a tolerated hole mails nobody (see the
    test above).
    """
    far_away = (NORTH_TILE[0] + 40, NORTH_TILE[1] + 40)
    data_dir, _ = _setup(tmp_path, monkeypatch, [], failed_tiles=[far_away], edges=_seam_edges())

    with caplog.at_level(logging.WARNING):
        assert collect.run_collect(_args(data_dir)) == 0
    assert {s for s, _ in _statuses(data_dir)} == {"ZERO_RESULTS"}
    assert not [r for r in caplog.records if "matched no imagery" in r.message]


def test_a_mask_without_a_description_is_refused(tmp_path, monkeypatch):
    """
    The desc is what makes the warning above actionable, so the seam refuses a
    mask without one rather than logging an unattributed count -- the same
    contract `census.write_census_grid_run` enforces for the grid tail.
    """
    with pytest.raises(ValueError, match="unmeasured_desc"):
        cm.build_streetwalk_rows(
            [(44.05, -121.30, 0, 0)],
            records_to_census([]),
            25.0,
            "2026-07-08T00:00:00+00:00",
            unmeasured_mask=lambda lats, lons: np.zeros(len(lats), dtype=bool),
        )


def test_a_reused_census_carries_its_holes_into_the_walks_own_rows(
    tmp_path, monkeypatch, pacific_local_zone, frozen_utc_clock, frozen_local_calendar
):
    """
    The #290 reuse path, driven end to end rather than assumed.

    This is the case every other test here stubs past, and the one the rest of
    the rationale leans on: the walk spends ZERO requests, so no fetch-side
    "N/M tiles failed" warning ever fires for it, and the crawl's holes reach
    the artifact only if `marker["failed"]` survives all the way through
    `_reuse_cached_census` -> `fetched["failed_tiles"]` -> the mask. Each hop
    is pinned on its own (`test_mapillary_resume`'s
    `test_a_reuse_inherits_the_failed_tiles_rather_than_re_probing_them` for
    the first, the tests above for the last), which is exactly why the JOIN is
    worth a test: a rename on either side passes both halves and silently
    restores the silence #259 closed.

    So: a real grid crawl loses a tile and promotes; the walk then reuses that
    entry for nothing and must publish the same hole in its own rows.

    It runs at 17:30 PDT with the local zone pinned to America/Los_Angeles and
    the walk given NO --run-date (#347): the walk's default date must be the
    UTC day the crawl's marker is stamped on, or the entry is refused and the
    census is re-paid. A test that read `date.today()` for both sides could
    not fail, which is how #347 survived CI on UTC runners.

    BOTH calendars are frozen at the same instant -- the UTC one through the
    clock seam and the local one as `collect` reads it -- because freezing
    only UTC leaves `date.today()` on the real present, AFTER the marker, so a
    local-dated walk would still pass the reuse guard and `served == []` could
    not fail. Frozen together, the #347 regression is refused the entry and
    re-fetches both tiles, exactly as it did in production.
    """
    # A 1,400 m grid, the smallest here whose bbox spans TWO z14 tiles -- one
    # to fail and one to succeed. At the usual 200 m the bbox is a single tile,
    # so a real crawl could only fail everything or nothing.
    grid_m = 1400
    bbox = grid_bbox(44.05, -121.30, grid_m, grid_m, 20)
    tiles = dm.tiles_for_bbox(*bbox)
    assert sorted(tiles) == sorted([CITY_TILE, NORTH_TILE]), (
        "the fixture geometry moved; this test needs exactly the seam's two tiles"
    )
    # One of two tiles is 50%, which the real 2% tolerance would refuse to
    # finalize. Widened because what is under test is what a REUSER inherits,
    # not where the tolerance sits -- the same move, for the same reason, as
    # test_mapillary_resume's inheritance tests.
    monkeypatch.setattr(dm, "MAX_FAILED_TILE_FRACTION", 0.6)

    # A Pacific evening: the marker's UTC completed_at is 2026-09-01 while the
    # local calendar still reads 08-31. The walk below passes no --run-date, so
    # it must date itself by the UTC day for the entry to be reusable (#347).
    frozen_utc_clock(EVENING_UTC)
    frozen_local_calendar(collect, EVENING_UTC)
    assert collect.date.today() == EVENING_LOCAL_DATE, "the two calendars must disagree"
    run_date = EVENING_UTC_DATE.isoformat()
    data_dir, _ = _setup(
        tmp_path,
        monkeypatch,
        [],
        edges=_seam_edges(),
        grid_m=grid_m,
        stub_fetch=False,
    )
    cache_path = census_cache_path_for("mapillary", CITY_ID, bbox)

    served = []

    async def fake_fetch(session, url, timeout):
        m = re.search(r"/2/14/(\d+)/(\d+)\?access_token=", url)
        assert m, f"unexpected tile URL: {url}"
        xy = (int(m.group(1)), int(m.group(2)))
        served.append(xy)
        if xy == NORTH_TILE:
            raise aiohttp.ClientResponseError(
                request_info=aiohttp.RequestInfo(
                    url=yarl.URL(url),
                    method="GET",
                    headers=CIMultiDictProxy(CIMultiDict()),
                    real_url=yarl.URL(url),
                ),
                history=(),
                status=404,
                message="Not Found",
            )
        return encode_tile([], *xy)

    _stub_fetch_tile(monkeypatch, fake_fetch)
    crawl = asyncio.run(
        dm.fetch_city_images_async(
            "Bend",
            bbox,
            "MLY|grid|token",
            connection_limit=1,
            checkpoint_path=str(tmp_path / "cp-grid"),
            checkpoint_channel="mapillary",
            census_cache=CensusCache(cache_path, True, EVENING_UTC_DATE),
        )
    )
    assert crawl["failed_tiles"] == [NORTH_TILE]
    assert os.path.isdir(cache_path), "the crawl must have promoted, or there is nothing to reuse"
    with open(os.path.join(cache_path, CENSUS_CACHE_MARKER), encoding="utf-8") as f:
        marker = json.load(f)
    # The checkpoint's created_at (the marker's crawl_started_at) reads the same
    # frozen clock as completed_at; off it, the crawl "started" on the real
    # present, weeks after it finished.
    assert marker["crawl_started_at"] == marker["completed_at"] == EVENING_UTC.isoformat()

    # Anything the walk asks the network for is a bug: the whole point is that
    # it inherits, so a served tile here means it re-probed rather than reused.
    served.clear()
    assert collect.run_collect(_args(data_dir, **{"run-date": None})) == 0
    assert served == [], f"the walk must spend nothing, it asked for {served}"

    conn = db.connect(db.get_default_db_path(data_dir))
    row = db.get_latest_street_walk(conn, CITY_ID, provider="mapillary")
    conn.close()
    assert row["run_date"] == run_date, "the walk is dated the grid crawl's UTC day"
    assert row["api_requests"] == 0
    assert row["census_fetched_by"] == "mapillary", "the row still says who paid"

    rows = _statuses(data_dir, run_date=run_date, grid_m=grid_m)
    assert {s for s, _ in rows} == {"REQUEST_FAILED", "ZERO_RESULTS"}, (
        "a hole the walk never paid to discover still has to reach its rows"
    )
    assert all((s == "REQUEST_FAILED") == (lat > SEAM_LAT) for s, lat in rows)


def test_the_walks_default_run_date_is_the_grid_runs_utc_date(
    tmp_path, monkeypatch, pacific_local_zone, frozen_utc_clock
):
    """
    #347, on the cheap path: with no --run-date at 17:30 PDT the walk is dated
    the UTC day, and that date reaches the three places it matters -- the
    CensusCache handed to the fetch (the reuse guard's input), the artifact
    name, and the api_usage ledger day the next `run-due` reads.
    """
    frozen_utc_clock(EVENING_UTC)
    data_dir, calls = _setup(tmp_path, monkeypatch, [_image("p0", 44.05, -121.30)])

    assert collect.run_collect(_args(data_dir, **{"run-date": None})) == 0

    assert calls["run_date"] == EVENING_UTC_DATE
    assert os.path.exists(os.path.join(data_dir, _csv_name(run_date=EVENING_UTC_DATE.isoformat())))
    conn = db.connect(db.get_default_db_path(data_dir))
    try:
        assert db.get_api_usage(conn, EVENING_UTC_DATE, provider="mapillary_streets") == 7
        assert db.get_api_usage(conn, EVENING_LOCAL_DATE, provider="mapillary_streets") == 0
    finally:
        conn.close()


def test_a_wholly_unmeasured_walk_is_rejected_rather_than_cataloged(tmp_path, monkeypatch):
    """
    #259's interaction with the systemic-failure guard, pinned deliberately.

    REQUEST_FAILED is in SYSTEMIC_FAILURE_STATUSES and ZERO_RESULTS is not, so
    this change can only ever push a run's denied fraction UP -- it can newly
    trip the >=95% guard, never newly clear it. Tripping is the right outcome:
    a run that measured almost nothing carries no information about the city
    and must not become the diff baseline for its series. The alternative is
    what #259 describes -- publishing that same night as a confident "no
    imagery anywhere", which is silently worse than failing loudly.
    """
    data_dir, _ = _setup(
        tmp_path,
        monkeypatch,
        [],
        failed_tiles=[CITY_TILE, NORTH_TILE],
        edges=_seam_edges(),
    )

    assert collect.run_collect(_args(data_dir)) == 1
    assert not os.path.exists(os.path.join(data_dir, _csv_name()))
    assert os.path.exists(os.path.join(data_dir, _csv_name() + ".rejected"))
    conn = db.connect(db.get_default_db_path(data_dir))
    assert db.get_latest_street_walk(conn, CITY_ID, provider="mapillary") is None
    conn.close()


# --- Cost model -------------------------------------------------------------


def test_tile_cost_is_independent_of_sample_spacing(tmp_path, monkeypatch):
    """The reason Mapillary street coverage can be scheduled for every city:
    halving the spacing doubles the sample points but costs the same census.

    The two runs use different run dates because street_walks is UNIQUE on
    (city_id, provider, run_date) — a same-day re-collection replaces the row.
    """
    images = [_image(f"p{i}", 44.05 + i * 0.0001, -121.30) for i in range(26)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images)

    coarse_date, fine_date = "2026-07-08", "2026-07-09"
    assert collect.run_collect(_args(data_dir, spacing=30)) == 0
    fine_args = _args(data_dir, spacing=15)
    fine_args.run_date = fine_date
    assert collect.run_collect(fine_args) == 0

    conn = db.connect(db.get_default_db_path(data_dir))
    rows = conn.execute(
        "SELECT run_date, spacing_m, sample_points, api_requests FROM street_walks"
    ).fetchall()
    by_spacing = {int(r["spacing_m"]): r for r in rows}
    assert by_spacing[15]["run_date"] == fine_date
    assert by_spacing[30]["run_date"] == coarse_date
    # Twice the samples...
    assert by_spacing[15]["sample_points"] > by_spacing[30]["sample_points"]
    # ...for the same number of requests.
    assert by_spacing[15]["api_requests"] == by_spacing[30]["api_requests"] == 7
    conn.close()


def test_the_road_walk_forwards_the_tile_pace_to_the_census(tmp_path, monkeypatch):
    """The grid run and the road walk share fetch_city_images_async and share
    the per-IP tile limit (issue #198), so the walk must not be the unpaced way
    in. Driven through the real CLI: a signature check would not notice
    collect.py dropping the argument between argparse and the census."""
    data_dir, _ = _setup(tmp_path, monkeypatch, [_image("i-1", 44.0500, -121.3000)])
    census = cm.fetch_city_images_async  # the local stand-in installed by _setup
    seen = {}

    async def capture(city_name, bbox, access_token, **kwargs):
        seen.update(kwargs)
        return await census(city_name, bbox, access_token, **kwargs)

    monkeypatch.setattr(cm, "fetch_city_images_async", capture)

    args = _args(data_dir, **{"mapillary-max-requests-per-minute": 42})
    assert collect.run_collect(args) == 0
    assert seen["max_requests_per_minute"] == 42


def test_the_road_walk_jitter_reaches_the_census(tmp_path, monkeypatch):
    """Same seam as the rate above (issue #292): the walk pays for the census on
    an un-paired night, so its tile requests must carry the same jitter the grid
    run's do — otherwise the metronome survives on one of the two channels."""
    from streetscape_metadata_tracker.download_mapillary import DEFAULT_TILE_JITTER

    data_dir, _ = _setup(tmp_path, monkeypatch, [_image("i-1", 44.0500, -121.3000)])
    census = cm.fetch_city_images_async
    seen = []

    async def capture(city_name, bbox, access_token, **kwargs):
        seen.append(kwargs)
        return await census(city_name, bbox, access_token, **kwargs)

    monkeypatch.setattr(cm, "fetch_city_images_async", capture)

    assert collect.run_collect(_args(data_dir, **{"mapillary-jitter": 0.3})) == 0
    assert seen[-1]["jitter"] == pytest.approx(0.3)
    assert collect.run_collect(_args(data_dir, force=True)) == 0
    assert seen[-1]["jitter"] == DEFAULT_TILE_JITTER


def test_an_unset_road_walk_pace_still_paces(tmp_path, monkeypatch):
    """Unset must mean the collector's own conservative default, never unpaced
    and never the gsv_streets figure."""
    data_dir, _ = _setup(tmp_path, monkeypatch, [_image("i-1", 44.0500, -121.3000)])
    census = cm.fetch_city_images_async
    seen = {}

    async def capture(city_name, bbox, access_token, **kwargs):
        seen.update(kwargs)
        return await census(city_name, bbox, access_token, **kwargs)

    monkeypatch.setattr(cm, "fetch_city_images_async", capture)

    assert collect.run_collect(_args(data_dir)) == 0
    assert seen["max_requests_per_minute"] == DEFAULT_TILE_REQUESTS_PER_MINUTE


def test_estimate_reports_tiles_and_needs_no_token(tmp_path, monkeypatch, capsys):
    data_dir, calls = _setup(tmp_path, monkeypatch, [])
    monkeypatch.delenv("MAPILLARY_STREETS_ACCESS_TOKEN", raising=False)

    assert collect.run_collect(_args(data_dir, estimate=True)) == 0
    out = capsys.readouterr().out
    assert "Mapillary tile requests" in out
    assert calls["n"] == 0  # nothing fetched
    assert not os.path.exists(os.path.join(data_dir, _csv_name()))


# --- Both channels on one night ---------------------------------------------


def test_both_providers_can_walk_the_same_city_on_the_same_night(tmp_path, monkeypatch):
    """
    The scheduler runs a city's gsv_streets and mapillary_streets channels
    back-to-back with ONE run_date, so the two collections must not collide.

    They used to: the snapshot filename carried no provider token, so the
    second collection found the first's artifact already on disk, hit the
    immutable-per-date guard, and returned 0 — a *success* as far as the
    scheduler is concerned, which advanced last_success_at and meant the
    Mapillary arm never ran at all. Assert both artifacts and both catalog rows
    exist, and that the second run actually collected rather than skipping.
    """
    images = [_image(f"p{i}", 44.05 + i * 0.0001, -121.30) for i in range(26)]
    data_dir, census_calls = _setup(tmp_path, monkeypatch, images)
    monkeypatch.setenv("GMAPS_STREETS_API_KEY", "TESTKEY")

    gsv_calls = {"n": 0}

    async def fake_gsv(lat, lon, api_key, session, timeout, limiter=None):
        assert api_key == "TESTKEY"  # the gsv_streets key, not the grid one
        gsv_calls["n"] += 1
        return {
            "status": "OK",
            "location": {"lat": lat, "lng": lon},
            "pano_id": f"pano_{lat:.6f}_{lon:.6f}",
            "copyright": "© Google",
            "date": "2022-06",
        }

    monkeypatch.setattr(dg, "fetch_gsv_pano_metadata_async", fake_gsv)

    # Same city, same run date, in the order enabled_providers() dispatches.
    assert collect.run_collect(_args(data_dir, provider="gsv")) == 0
    assert collect.run_collect(_args(data_dir, provider="mapillary")) == 0

    # Neither channel short-circuited: each actually reached its imagery source.
    assert gsv_calls["n"] > 0
    assert census_calls["n"] == 1

    for provider in ("gsv", "mapillary"):
        csv_path = os.path.join(data_dir, _csv_name(provider=provider))
        assert os.path.exists(csv_path), f"{provider} snapshot missing"
        assert os.path.exists(
            os.path.join(data_dir, streetwalk_coverage_filename(_csv_name(provider=provider)))
        ), f"{provider} coverage artifact missing"
    assert _csv_name(provider="gsv") != _csv_name(provider="mapillary")

    conn = db.connect(db.get_default_db_path(data_dir))
    rows = conn.execute(
        "SELECT provider, csv_filename, coverage_filename FROM street_walks ORDER BY provider"
    ).fetchall()
    assert [r["provider"] for r in rows] == ["gsv", "mapillary"]
    # Each catalog row points at its own artifact, not a shared one.
    assert rows[0]["csv_filename"] != rows[1]["csv_filename"]
    assert rows[0]["coverage_filename"] != rows[1]["coverage_filename"]

    # Isolated ledgers: each channel metered only its own spend.
    d = date.fromisoformat(RUN_DATE)
    assert db.get_api_usage(conn, d, provider="gsv_streets") == gsv_calls["n"]
    assert db.get_api_usage(conn, d, provider="mapillary_streets") == 7
    assert db.get_api_usage(conn, d, provider="gsv") == 0
    assert db.get_api_usage(conn, d, provider="mapillary") == 0
    conn.close()


# --- The pure join helper ---------------------------------------------------
#
# The join moved to census_walk with #258 (it touches only lon/lat/is_pano, so
# it was already provider-agnostic) and is addressed there now. The tests stay
# here, driven by a real MAPILLARY census: the behaviours below -- closest of
# each kind, chunk-invariance, empty inputs -- are properties of the join, and
# exercising them against an actual provider census is what makes them evidence
# rather than a restatement of the implementation.


def _ids(census, positions):
    """Matched image ids per sample, with None where nothing was in range."""
    ids = census["id"].to_numpy(dtype=object)
    return [None if p < 0 else ids[p] for p in positions]


def test_nearest_images_to_samples_picks_the_closest_of_each_kind():
    samples = [(44.0500, -121.3000, 0, 0)]
    near_pano = _image("p_near", 44.05001, -121.3000)
    far_pano = _image("p_far", 44.05015, -121.3000)  # ~17 m away
    near_flat = _image("f_near", 44.050005, -121.3000, is_pano=False)
    census = records_to_census([far_pano, near_pano, near_flat])
    panos, flats = census_walk.nearest_images_to_samples(samples, census, 25.0)
    assert _ids(census, panos) == ["p_near"]
    assert _ids(census, flats) == ["f_near"]


def test_chunked_join_matches_a_single_shot_join(monkeypatch):
    """
    The join runs the samples through sjoin_nearest in blocks so a dense city's
    census can't materialize one enormous match set. Chunking is a memory knob
    only: the same samples must map to the same images at any block size,
    including a block boundary that falls mid-run.
    """
    samples = [(44.05 + i * 0.0001, -121.30, i, 0) for i in range(25)]
    # Imagery near only some samples, so the result has genuine gaps to preserve.
    images = [_image(f"p{i}", 44.05 + i * 0.0001, -121.30) for i in range(0, 25, 3)]
    images += [
        _image(f"f{i}", 44.05 + i * 0.0001, -121.3000, is_pano=False) for i in range(1, 25, 4)
    ]

    # A tight match distance against ~11 m sample spacing, so most samples have
    # nothing in range and the result has real gaps to preserve.
    match_dist = 5.0
    census = records_to_census(images)

    monkeypatch.setattr(census_walk, "_JOIN_CHUNK_SIZE", 10_000)  # one block
    whole_panos, whole_flats = census_walk.nearest_images_to_samples(samples, census, match_dist)

    monkeypatch.setattr(census_walk, "_JOIN_CHUNK_SIZE", 7)  # boundaries at 7, 14, 21
    chunked_panos, chunked_flats = census_walk.nearest_images_to_samples(
        samples, census, match_dist
    )

    assert _ids(census, chunked_panos) == _ids(census, whole_panos)
    assert _ids(census, chunked_flats) == _ids(census, whole_flats)
    matched = (whole_panos >= 0).sum()
    assert matched, "fixture should match at least some samples"
    # Samples out of range stay unmatched rather than being filled in.
    assert matched < len(samples)


def test_nearest_images_to_samples_handles_empty_inputs():
    one_image = records_to_census([_image("p", 44.05, -121.3)])
    no_samples = census_walk.nearest_images_to_samples([], one_image, 25.0)
    assert all(len(m) == 0 for m in no_samples)
    # An empty census leaves every sample unmatched rather than raising.
    no_images = census_walk.nearest_images_to_samples(
        [(44.05, -121.3, 0, 0)], records_to_census([]), 25.0
    )
    assert all(list(m) == [-1] for m in no_images)


# --- The census checkpoint (issue #256) -------------------------------------


def test_the_walk_checkpoints_under_its_own_channel_not_the_grid_runs(tmp_path, monkeypatch):
    """
    A walk and a grid run of one city sweep the IDENTICAL frozen bbox, so
    geometry alone cannot tell their checkpoints apart. The budget channel is
    what does — and it has to be the channel, not the provider, or the walk
    would resume the grid run's census and meter it into the wrong ledger under
    the wrong credential.

    The NETWORK TYPE is the other half, and the channel does not supply it: two
    walks of one city agree on the ledger, the credential and every geometric
    parameter, so without it the second would re-finalize the first's crawl for
    zero requests and inherit its `api_requests_total`.
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, calls = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir)) == 0

    city = db.resolve_city(db.connect(db.get_default_db_path(data_dir)), CITY_QUERY)
    bbox = grid_bbox(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    assert calls["checkpoint_channel"] == "mapillary_streets"
    assert calls["checkpoint_variant"] == "drive"
    assert calls["checkpoint_path"] == checkpoint_path_for(
        CITY_ID, bbox, "mapillary_streets", variant="drive"
    )
    assert calls["checkpoint_path"] != checkpoint_path_for(CITY_ID, bbox, "mapillary")
    assert calls["checkpoint_path"] != checkpoint_path_for(
        CITY_ID, bbox, "mapillary_streets", variant="all_public"
    )


def test_the_walk_row_takes_the_crawl_and_the_ledger_this_process(tmp_path, monkeypatch):
    """
    The #239/#256 split, on the walk path this time: street_walks.api_requests
    describes the walk, api_usage is additive and keyed by (date, provider).
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images, api_requests=4, api_requests_total=19)

    assert collect.run_collect(_args(data_dir)) == 0

    conn = db.connect(db.get_default_db_path(data_dir))
    walk = db.get_latest_street_walk(conn, CITY_ID, provider="mapillary")
    assert walk["api_requests"] == 19, "the row carries the whole crawl"
    assert db.get_api_usage(conn, date(2026, 7, 8), provider="mapillary_streets") == 4, (
        "the ledger carries only this process's spend"
    )


def test_a_walk_that_fails_to_catalog_keeps_its_checkpoint(tmp_path, monkeypatch):
    """
    The discard belongs AFTER register_street_walk. Before it, a catalog failure
    would cost the whole census again — the placement cli.py already reasons
    through, and the walk path had no discard at all until #256.
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, calls = _setup(tmp_path, monkeypatch, images)
    discarded = []
    monkeypatch.setattr(collect, "discard_checkpoint", discarded.append)

    def explode(*a, **k):
        raise RuntimeError("catalog write failed")

    monkeypatch.setattr(db, "register_street_walk", explode)
    with pytest.raises(RuntimeError):
        collect.run_collect(_args(data_dir))
    assert discarded == [], "a failed register must not spend the checkpoint"


def test_a_cataloged_walk_discards_its_checkpoint(tmp_path, monkeypatch):
    images = [_image("p1", 44.05, -121.30)]
    data_dir, calls = _setup(tmp_path, monkeypatch, images)
    discarded = []
    monkeypatch.setattr(collect, "discard_checkpoint", discarded.append)

    assert collect.run_collect(_args(data_dir)) == 0
    assert discarded == [calls["checkpoint_path"]]


def test_a_walk_whose_tail_dies_still_records_what_the_census_cost(tmp_path, monkeypatch):
    """
    The checkpoint is what makes this a permanent loss rather than a wasted
    night. Without one, a tail failure lost the spend with the process and a
    re-run bought the tiles again, so nothing went unrecorded. With one, the
    checkpoint survives COMPLETE and the next invocation re-finalizes it for
    zero requests — so a spend missed here would land in no `api_usage` row,
    ever. Same gap PR #251 closed for KartaView in the grid pipeline.
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images, api_requests=11)

    def explode(*a, **k):
        raise OSError("no space left on device")

    # After the census, before the CSV lands — not a DownloadError.
    monkeypatch.setattr(cm, "build_streetwalk_rows", explode)

    assert collect.run_collect(_args(data_dir)) == 1
    conn = db.connect(db.get_default_db_path(data_dir))
    assert db.get_api_usage(conn, date(2026, 7, 8), provider="mapillary_streets") == 11, (
        "the tiles were bought; the ledger has to know even though the walk failed"
    )
    # The failed-crawl arm meters the host too (issue #385).
    assert _host_spend(conn, collect.STREET_BUDGET_CHANNELS["mapillary"]) == 11


def test_a_throttled_walk_exits_the_throttled_code_and_records_its_spend(tmp_path, monkeypatch):
    """Issue #444: a backpressure stop in the walk's census is the throttled
    exit (87), not 1 -- which would count a consecutive_failure -- and not 75,
    which would record a refusal. Its spend still reaches both ledgers."""
    from streetscape_metadata_tracker.download_common import (
        HOST_MAPILLARY_TILES,
        HOST_THROTTLED_EXIT_CODES,
        HostThrottledError,
    )

    data_dir, _ = _setup(tmp_path, monkeypatch, [_image("i-1", 44.0500, -121.3000)])

    async def throttled(city_name, bbox, access_token, **kwargs):
        error = HostThrottledError("429s", host=HOST_MAPILLARY_TILES)
        error.api_requests = 3
        raise error

    monkeypatch.setattr(cm, "fetch_city_images_async", throttled)

    assert collect.run_collect(_args(data_dir)) == HOST_THROTTLED_EXIT_CODES[HOST_MAPILLARY_TILES]
    conn = db.connect(db.get_default_db_path(data_dir))
    assert db.get_api_usage(conn, date(2026, 7, 8), provider="mapillary_streets") == 3


# --- The shared census cache (issue #290) -----------------------------------
#
# A Mapillary walk and its city's grid run read the IDENTICAL z14 census over
# the IDENTICAL frozen bbox — that identity is stated a few tests up, as the
# reason the two need separate CHECKPOINTS. Here it is the point rather than the
# hazard: on a paired night the grid run pays and the walk reads its census for
# zero requests, and `--network-type all_public` becomes free rather than a
# third copy.


def test_the_walk_reaches_the_provider_keyed_cache_the_grid_run_writes(tmp_path, monkeypatch):
    """
    The two path builders, side by side, because both mistakes are silent. The
    CHECKPOINT path keys the channel and the network type (a shared one would
    let two crawls resume each other's spend into the wrong ledger); the CACHE
    path keys NEITHER (a channel-keyed one would never reuse anything, and every
    census would still be bought twice with nothing failing).
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, calls = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir)) == 0

    bbox = grid_bbox(44.05, -121.30, 200, 200, 20)
    assert calls["cache_path"] == census_cache_path_for("mapillary", CITY_ID, bbox)
    assert calls["cache_path"] == census_cache_path_for("mapillary", CITY_ID, bbox), (
        "and the grid run resolves to the very same entry"
    )
    assert calls["cache_path"] != calls["checkpoint_path"]
    assert calls["reuse_census"] is True
    # The snapshot date travels with the policy, so an entry observed after a
    # backdated --run-date is refused at the loader rather than published.
    assert calls["run_date"] == date.fromisoformat(RUN_DATE)


def test_a_reused_census_costs_the_street_ledger_nothing_and_says_who_paid(tmp_path, monkeypatch):
    """
    The zero has to be legible. `street_walks.api_requests = 0` on a fully
    walked city reads as a bug unless the row also records that the `mapillary`
    channel bought the census — which is what the v14 provenance columns are.
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, _ = _setup(
        tmp_path,
        monkeypatch,
        images,
        api_requests=0,
        api_requests_total=0,
        census_fetched_by="mapillary",
        census_fetched_at="2026-07-08T01:02:03+00:00",
    )

    assert collect.run_collect(_args(data_dir)) == 0

    conn = db.connect(db.get_default_db_path(data_dir))
    walk = db.get_latest_street_walk(conn, CITY_ID, provider="mapillary")
    assert walk["api_requests"] == 0
    assert walk["census_fetched_by"] == "mapillary"
    assert walk["census_fetched_at"] == "2026-07-08T01:02:03+00:00"
    assert db.get_api_usage(conn, date(2026, 7, 8), provider="mapillary_streets") == 0
    assert db.get_api_usage(conn, date(2026, 7, 8), provider="mapillary") == 0, (
        "and the walk must never charge the channel that actually paid"
    )


def test_a_reused_census_stamps_its_rows_with_when_mapillary_was_observed(tmp_path, monkeypatch):
    """
    Every row of a reused census was fetched by another collection, possibly on
    an earlier night, so stamping `query_timestamp` with this process's clock
    would record an observation that never happened — and json_summarizer reports
    the run's start/end from exactly that column.
    """
    images = [_image("p1", 44.05, -121.30)]
    observed = "2026-07-07T22:15:00+00:00"
    data_dir, _ = _setup(
        tmp_path, monkeypatch, images, census_fetched_by="mapillary", census_fetched_at=observed
    )

    assert collect.run_collect(_args(data_dir)) == 0
    with gzip.open(os.path.join(data_dir, _csv_name()), "rt") as fh:
        rows = fh.read()
    assert observed in rows


def test_a_freshly_fetched_census_keeps_this_processs_clock(tmp_path, monkeypatch):
    """
    The other side, and the reason the restamp is gated on REUSE rather than on
    the provenance being present at all: a fresh crawl's rows were observed now,
    and #256's byte-identity contract between an interrupted census and an
    uninterrupted one is written against `started_at`.
    """
    images = [_image("p1", 44.05, -121.30)]
    crawl_start = "2026-07-01T00:00:00+00:00"
    data_dir, _ = _setup(
        tmp_path,
        monkeypatch,
        images,
        census_fetched_by="mapillary_streets",
        census_fetched_at=crawl_start,
        census_reused=False,
    )

    assert collect.run_collect(_args(data_dir)) == 0
    with gzip.open(os.path.join(data_dir, _csv_name()), "rt") as fh:
        rows = fh.read()
    assert crawl_start not in rows


def test_refetch_census_tells_the_collector_not_to_reuse(tmp_path, monkeypatch):
    """
    Deliberately separate from --force, which is about this run date's
    artifacts: a walk whose tail died after writing its CSV is re-run with
    --force and must re-finalize for zero requests rather than re-pay a census
    it already bought.
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, calls = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir, **{"refetch-census": True})) == 0
    assert calls["reuse_census"] is False


def test_force_leaves_the_cache_alone(tmp_path, monkeypatch):
    images = [_image("p1", 44.05, -121.30)]
    data_dir, calls = _setup(tmp_path, monkeypatch, images)

    assert collect.run_collect(_args(data_dir)) == 0
    assert collect.run_collect(_args(data_dir, **{"force": True})) == 0
    assert calls["reuse_census"] is True, "--force is about artifacts, not observations"


def test_gsv_never_probes_the_cache(tmp_path, monkeypatch):
    """
    GSV queries per point; there is no census to share, so the probe must answer
    None rather than pricing a gsv_streets walk at zero off a Mapillary entry
    that happens to exist for the same city.
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images)
    conn = db.connect(db.get_default_db_path(data_dir))
    city = db.resolve_city(conn, CITY_QUERY)
    bbox = grid_bbox(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    _stamp_cache_entry(census_cache_path_for("mapillary", CITY_ID, bbox))

    assert collect._cached_census_marker(city, "gsv", _args(data_dir)) is None
    assert collect._cached_census_marker(city, "mapillary", _args(data_dir)) is not None
    # --refetch-census prices the fetch it is about to force, not the entry it
    # is about to ignore.
    forced = _args(data_dir, **{"refetch-census": True})
    assert collect._cached_census_marker(city, "mapillary", forced) is None


def test_estimate_prices_a_cached_census_at_zero(tmp_path, monkeypatch, capsys):
    """
    `--estimate` is how an operator decides whether to spend, so it has to know
    the walk is free. It reads the marker only — a planning pass must not become
    a disk sweep — which makes a hit a strong hint rather than a promise.
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images)
    conn = db.connect(db.get_default_db_path(data_dir))
    city = db.resolve_city(conn, CITY_QUERY)
    bbox = grid_bbox(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    _stamp_cache_entry(census_cache_path_for("mapillary", CITY_ID, bbox))

    assert collect.run_collect(_args(data_dir, estimate=True)) == 0
    out = capsys.readouterr().out
    assert "0 Mapillary tile requests" in out
    assert "cached census fetched by mapillary" in out


def test_the_budget_preflight_does_not_abort_a_free_walk(tmp_path, monkeypatch):
    """
    Without this the cheapest possible walk — one whose census the grid run
    already paid for — is exactly the one a nearly-spent street budget refuses,
    so the pairing the cache exists to exploit never happens on the nights it
    helps most.
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images, api_requests=0, api_requests_total=0)
    conn = db.connect(db.get_default_db_path(data_dir))
    city = db.resolve_city(conn, CITY_QUERY)
    bbox = grid_bbox(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    # A zero budget refuses any census at all, so an uncached walk aborts.
    uncached = collect.run_collect(_args(data_dir, **{"daily-budget": 0}))
    assert uncached == 1, "the guard still works when there is nothing to reuse"

    _stamp_cache_entry(census_cache_path_for("mapillary", CITY_ID, bbox))
    assert collect.run_collect(_args(data_dir, **{"daily-budget": 0})) == 0


def test_the_budget_preflight_does_not_abort_a_free_walk_over_an_overspent_ledger(
    tmp_path, monkeypatch
):
    """The ledger is legitimately OVER the budget when this walk is launched.

    A cap is a soft ceiling (#318): the tiles already in flight when it trips
    finish their retries, so a capped grid sweep ends up to
    `connection_limit * (TILE_MAX_TRIES - 1)` past the number it was given --
    20 at the grid's 5 sockets, since `cli.py` never forwards
    `--connection-limit` on the Mapillary arm (the walk has held the same 5
    since #361). The 200 below is deliberately LARGER than that residue: what
    is under test is the relaxation's shape, not the size of the overspend. The paired walk then runs against a ledger reading
    MORE than `--daily-budget`, and it is exactly the walk that costs nothing,
    because the sweep that overspent is the one that filled its census cache.

    Gating on `already + 0 > budget` refuses it with exit 1, a real
    consecutive_failure; five quarantine the channel for a 90-day cycle. The
    scheduler half floors a zero cap at 1 so the launch happens at all, so a
    child that then refuses it puts the two halves back in contradiction.
    """
    images = [_image("p1", 44.05, -121.30)]
    data_dir, _ = _setup(tmp_path, monkeypatch, images, api_requests=0, api_requests_total=0)
    conn = db.connect(db.get_default_db_path(data_dir))
    city = db.resolve_city(conn, CITY_QUERY)
    bbox = grid_bbox(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    # 200 over a budget of 1,750: ten times one capped night's residue at 5
    # sockets, so the relaxation cannot pass by the overspend being small.
    db.add_api_usage(conn, date.fromisoformat(RUN_DATE), 1950, provider="mapillary_streets")
    conn.close()

    # The gate is relaxed only for a walk that spends NOTHING, so the uncached
    # walk against that same overspent ledger is still refused.
    uncached = collect.run_collect(_args(data_dir, **{"daily-budget": 1750}))
    assert uncached == 1, "an overspent ledger still refuses a census that costs something"

    _stamp_cache_entry(census_cache_path_for("mapillary", CITY_ID, bbox))
    assert collect.run_collect(_args(data_dir, **{"daily-budget": 1750})) == 0


def test_the_walk_holds_the_grid_channels_5_sockets_on_the_tile_cdn(tmp_path, monkeypatch):
    """A walk with no flag reaches the census fetch at 5, and an explicit 3 at 3.

    Both Mapillary channels talk to one per-IP host, and the grid census holds
    5 sockets there because `cli.py` never forwards `--connection-limit` on its
    Mapillary arm. Until #361 this walk defaulted to 50 -- ten times the grid,
    on the host that has blocked this IP more than any other.

    Asserted at the call into `fetch_city_images_async` (a stub here), not at
    the table: the explicit 3 is what makes a DROPPED pass-through visible,
    since `collect_mapillary_street_samples_async`'s own default is also 5 and
    would otherwise satisfy the first assertion by accident. Where the sockets
    are actually opened -- the semaphore -- is measured by
    `test_the_walk_census_opens_at_most_its_socket_count_at_once` below.
    """
    data_dir, calls = _setup(tmp_path, monkeypatch, [_image("p1", 44.05, -121.30)])
    assert collect.run_collect(_args(data_dir)) == 0
    assert calls["connection_limit"] == collect.MAPILLARY_WALK_CONNECTION_LIMIT == 5

    data_dir2, calls2 = _setup(tmp_path / "b", monkeypatch, [_image("p1", 44.05, -121.30)])
    assert collect.run_collect(_args(data_dir2, **{"connection-limit": 3})) == 0
    assert calls2["connection_limit"] == 3, "an operator's explicit value is honoured"


@pytest.mark.parametrize("explicit", [None, 3])
def test_the_walk_census_opens_at_most_its_socket_count_at_once(tmp_path, monkeypatch, explicit):
    """The walk's real census fetch peaks at 5 tiles in flight, or at an explicit 3.

    The companion to the grid's `test_the_grid_census_opens_at_most_its_socket_count_at_once`:
    the whole walk path runs for real (`run_collect` -> `collect_mapillary` ->
    `fetch_city_images_async` -> the semaphore) with only the tile fetch
    stubbed, so a constant semaphore or a pass-through dropped anywhere along
    that chain changes the measured peak rather than a recorded kwarg.
    """
    grid_m = 8_000
    data_dir, _ = _setup(tmp_path, monkeypatch, [], grid_m=grid_m, stub_fetch=False)
    bbox = grid_bbox(44.05, -121.30, grid_m, grid_m, 20)
    assert len(dm.tiles_for_bbox(*bbox)) > 20, "the bbox must oversubscribe the pool"

    fetch, peak = _in_flight_tracker()
    _stub_fetch_tile(monkeypatch, fetch)
    overrides = {} if explicit is None else {"connection-limit": explicit}
    assert collect.run_collect(_args(data_dir, **overrides)) == 0
    assert peak[0] == (collect.MAPILLARY_WALK_CONNECTION_LIMIT if explicit is None else explicit)
    assert collect.MAPILLARY_WALK_CONNECTION_LIMIT == 5


def _stamp_cache_entry(cache_path, *, fetched_by="mapillary"):
    """A marker-only cache entry — what `census_cache_probe` reads."""
    return stamp_census_cache(cache_path, "mapillary", fetched_by=fetched_by)


# ── The request cap, on the walk's half of the census (issue #318) ──────────


def test_the_request_cap_reaches_the_census_rather_than_only_the_budget_gate(tmp_path, monkeypatch):
    """
    --daily-budget only GATES, and the two flags are not redundant.

    The walk's budget check is a pre-flight against a tile-count estimate; the
    cap is the only thing that bounds what the crawl then spends against a host
    that meters us by IP and answers a block with a 302 to a login page. A flag
    parsed and dropped bounds nothing, so this asserts the VALUE at the crawl --
    and a value that is not the default, so a call site that hardcoded the
    default or dropped the argument still fails.
    """
    data_dir, calls = _setup(tmp_path, monkeypatch, [_image("m1", 44.05, -121.30)])
    assert collect.run_collect(_args(data_dir, **{"mapillary-max-requests": 426})) == 0
    assert calls["max_requests"] == 426

    # ...and unset stays unset, rather than a cap nobody asked for silently
    # truncating a city's census into a permanent hole.
    data_dir2, calls2 = _setup(tmp_path / "b", monkeypatch, [_image("m1", 44.05, -121.30)])
    assert collect.run_collect(_args(data_dir2)) == 0
    assert calls2["max_requests"] is None


def test_the_walks_request_cap_refuses_nonpositive_values_like_the_grid_flag(tmp_path):
    """
    0 is not "off", it is a crawl that stops before committing a tile and then
    exits 83 telling the operator to re-run -- a loop the message encourages.
    Refused at parse time on both paths through download_common.positive_int,
    because a guard that is real on the grid flag and absent on the walk's copy
    is the shape a copied argument always takes (#273, and again here).
    """
    for bad in ("0", "-5"):
        with pytest.raises(SystemExit) as excinfo:
            _args(str(tmp_path), **{"mapillary-max-requests": bad})
        assert excinfo.value.code == 2


def test_a_capped_walk_is_gated_on_the_cap_rather_than_the_whole_censuss_geometry(
    tmp_path, monkeypatch
):
    """
    The two halves of #318 must not contradict each other.

    The scheduler stopped applying its `est > budget` gate to a resumable
    channel precisely so a city priced above the remainder is launched CAPPED
    instead of skipped -- and it hands the child both numbers. If the child then
    re-gated on the whole census's geometry it would refuse exactly those
    launches with exit 1: a real consecutive_failure, five of which quarantine
    the walk for a 90-day cycle. `min(estimate, cap)` is the upper bound on
    tonight's spend where the bare estimate is not.
    """
    data_dir, calls = _setup(tmp_path, monkeypatch, [_image("m1", 44.05, -121.30)])
    args = _args(data_dir, **{"daily-budget": 3, "mapillary-max-requests": 2})
    assert collect.run_collect(args) == 0, "gated on the 2 it can spend, not on the whole census"
    assert calls["max_requests"] == 2


def test_an_uncapped_over_budget_walk_is_still_refused(tmp_path, monkeypatch):
    """The gate is relaxed by the CAP, not removed.

    Without one there is nothing bounding the child, so the pre-flight estimate
    is the only guard there is and it must still refuse.
    """
    data_dir, _calls = _setup(tmp_path, monkeypatch, [_image("m1", 44.05, -121.30)])
    assert collect.run_collect(_args(data_dir, **{"daily-budget": 0})) == 1


def test_the_wall_clock_budget_reaches_the_crawl_as_a_deadline_from_process_start(
    tmp_path, monkeypatch
):
    """
    ``--mapillary-max-seconds N`` must reach the walk's crawl as
    ``deadline_monotonic = PROCESS_STARTED_MONOTONIC + N`` (issue #344).

    Pinned at the crawl rather than the parser, with a sibling provider's flag
    as the third case: three near-identical dispatch arms are exactly where one
    reads another's flag. Unset is None -- a manual walk has no clock stop.
    """
    from streetscape_metadata_tracker.download_common import PROCESS_STARTED_MONOTONIC

    data_dir, calls = _setup(tmp_path, monkeypatch, [_image("m1", 44.05, -121.30)])
    assert collect.run_collect(_args(data_dir, **{"mapillary-max-seconds": 30})) == 0
    assert calls["deadline_monotonic"] == PROCESS_STARTED_MONOTONIC + 30

    data_dir2, calls2 = _setup(tmp_path / "b", monkeypatch, [_image("m1", 44.05, -121.30)])
    assert collect.run_collect(_args(data_dir2)) == 0
    assert calls2["deadline_monotonic"] is None

    data_dir3, calls3 = _setup(tmp_path / "c", monkeypatch, [_image("m1", 44.05, -121.30)])
    assert collect.run_collect(_args(data_dir3, **{"kartaview-max-seconds": 30})) == 0
    assert calls3["deadline_monotonic"] is None


# --- Required-cache mode (#496) ----------------------------------------------
#
# The scheduler launches a PULLED walk (one not due tonight, pulled into its
# grid run's night) with --require-cached-census: it must reuse the grid's
# census or ask the provider nothing. These drive the real run_collect and the
# real tile fetch, with only the tile primitive served from memory, so the
# no-spend guarantee is pinned in the child rather than in a scheduler fake.

NOT_CACHED_EXIT = 91


def _recording_tiles(monkeypatch):
    served = []

    async def fake_fetch(session, url, timeout):
        m = re.search(r"/2/14/(\d+)/(\d+)\?access_token=", url)
        assert m, f"unexpected tile URL: {url}"
        xy = (int(m.group(1)), int(m.group(2)))
        served.append(xy)
        return encode_tile([], *xy)

    _stub_fetch_tile(monkeypatch, fake_fetch)
    return served


def _city_row(data_dir):
    conn = db.connect(db.get_default_db_path(data_dir))
    try:
        return db.resolve_city(conn, CITY_ID)
    finally:
        conn.close()


def _walk_spend(data_dir, day=RUN_DATE):
    conn = db.connect(db.get_default_db_path(data_dir))
    try:
        return db.get_api_usage(conn, date.fromisoformat(day), "mapillary_streets")
    finally:
        conn.close()


def _today():
    """Today's UTC snapshot date. The tests below reuse an entry a real crawl
    promoted moments ago, stamped from the real clock, and an entry observed
    after the walk's run date is refused by the loader -- which would make a
    refusal test pass for the wrong reason, and the reuse test fail."""
    from streetscape_metadata_tracker import clock

    return clock.snapshot_date_today().isoformat()


def test_required_mode_exits_91_with_no_census_even_over_budget(tmp_path, monkeypatch):
    """No marker at all, and the walk's daily budget already spent: the early
    refusal answers 91 BEFORE the budget arithmetic, which would otherwise
    turn "no census" into exit 1 -- a recorded consecutive_failure on a
    channel that was not even due. Kills dropping the early 91 check."""
    data_dir, _calls = _setup(tmp_path, monkeypatch, [], stub_fetch=False)
    conn = db.connect(db.get_default_db_path(data_dir))
    db.add_api_usage(conn, date.fromisoformat(RUN_DATE), 500, "mapillary_streets")
    conn.close()
    served = _recording_tiles(monkeypatch)

    rc = collect.run_collect(
        _args(data_dir, **{"require-cached-census": True, "daily-budget": 100})
    )

    assert rc == NOT_CACHED_EXIT
    assert served == []
    assert not os.path.exists(os.path.join(data_dir, _csv_name()))
    assert _walk_spend(data_dir) == 500, "nothing charged beyond what was already there"


def test_required_mode_with_no_census_asks_overpass_nothing_either(tmp_path, monkeypatch):
    """A hand run of `--require-cached-census` on a COLD network: with no
    census to reuse there is no walk to write, so the street network must not
    be fetched either (Overpass meters by IP). The scheduler only pulls walks
    on a frozen network; this pins the hand path (review 1 nit)."""
    data_dir, _calls = _setup(tmp_path, monkeypatch, [], stub_fetch=False)
    fetched = []
    monkeypatch.setattr(collect, "fetch_street_edges", lambda *a, **k: fetched.append(a) or [])
    served = _recording_tiles(monkeypatch)

    rc = collect.run_collect(_args(data_dir, **{"require-cached-census": True}))

    assert rc == NOT_CACHED_EXIT
    assert fetched == [], "the network was fetched before the census check"
    assert served == []


def test_estimate_with_required_mode_still_reports(tmp_path, monkeypatch, capsys):
    """`--estimate` is a report, never a refusal: the early 91 check skips it
    (review 2 nit -- before the check moved this held by position alone)."""
    data_dir, calls = _setup(tmp_path, monkeypatch, [])

    rc = collect.run_collect(_args(data_dir, estimate=True, **{"require-cached-census": True}))

    assert rc == 0
    assert "Mapillary tile requests" in capsys.readouterr().out
    assert calls["n"] == 0


def test_required_mode_exits_91_when_the_loader_refuses_a_marker_the_probe_accepts(
    tmp_path, monkeypatch, caplog
):
    """A marker with no store behind it (a missing part file): the collector's
    probe accepts it, so only the in-fetch refusal stops the crawl -- which is
    what pins `required` reaching `crawl_store_for`."""
    data_dir, _calls = _setup(tmp_path, monkeypatch, [], stub_fetch=False)
    city = _city_row(data_dir)
    from streetscape_metadata_tracker.checkpointing import frozen_bbox

    stamp_census_cache(
        census_cache_path_for("mapillary", CITY_ID, frozen_bbox(city)), fetched_by="mapillary"
    )
    served = _recording_tiles(monkeypatch)
    today = _today()

    with caplog.at_level(logging.WARNING):
        rc = collect.run_collect(
            _args(data_dir, **{"require-cached-census": True, "run-date": today})
        )

    assert rc == NOT_CACHED_EXIT
    assert served == []
    assert not os.path.exists(os.path.join(data_dir, _csv_name(run_date=today)))
    assert _walk_spend(data_dir, today) == 0
    # Refused for the missing store, not for its date.
    assert "after that date" not in caplog.text


def test_required_mode_exits_91_when_a_newer_own_checkpoint_outranks_the_entry(
    tmp_path, monkeypatch, caplog
):
    """A real promoted entry, and a walk checkpoint that started AFTER it: the
    loader accepts the entry, `reconcile_cache_hit` prefers the newer crawl --
    and required mode refuses that crawl rather than resuming it, leaving the
    checkpoint where it was for the walk's own due night."""
    from streetscape_metadata_tracker.checkpointing import crawl_store_for, frozen_bbox

    data_dir, _calls = _setup(tmp_path, monkeypatch, [], stub_fetch=False)
    city = _city_row(data_dir)
    bbox = frozen_bbox(city)
    served = _recording_tiles(monkeypatch)
    _grid_cp, grid_cache = crawl_store_for("mapillary", city, "mapillary")
    asyncio.run(
        dm.fetch_city_images_async(
            "Bend",
            bbox,
            "MLY|grid|token",
            connection_limit=1,
            checkpoint_path=_grid_cp,
            checkpoint_channel="mapillary",
            census_cache=grid_cache,
        )
    )
    assert served, "the grid run must really crawl and promote"
    assert os.path.exists(os.path.join(grid_cache.path, CENSUS_CACHE_MARKER))
    walk_cp, _ = crawl_store_for("mapillary", city, "mapillary_streets", variant="drive")
    os.makedirs(walk_cp, exist_ok=True)
    with open(os.path.join(walk_cp, "state.json"), "w") as fh:
        json.dump({"created_at": "2099-01-01T00:00:00+00:00"}, fh)
    served.clear()
    today = _today()

    with caplog.at_level(logging.INFO):
        rc = collect.run_collect(
            _args(data_dir, **{"require-cached-census": True, "run-date": today})
        )

    assert rc == NOT_CACHED_EXIT
    assert served == []
    assert os.path.exists(os.path.join(walk_cp, "state.json")), "left for its own night"
    assert _walk_spend(data_dir, today) == 0
    # Not vacuous: the loader ACCEPTED the entry and the newer checkpoint won.
    assert "it is the newer observation" in caplog.text


def test_required_mode_reuses_a_cached_census_and_writes_the_walk(tmp_path, monkeypatch):
    """The positive control through the same collector: with the grid's entry
    in place the required walk lands, for zero requests."""
    from streetscape_metadata_tracker.checkpointing import crawl_store_for, frozen_bbox

    data_dir, _calls = _setup(tmp_path, monkeypatch, [], stub_fetch=False)
    city = _city_row(data_dir)
    served = _recording_tiles(monkeypatch)
    grid_cp, grid_cache = crawl_store_for("mapillary", city, "mapillary")
    asyncio.run(
        dm.fetch_city_images_async(
            "Bend",
            frozen_bbox(city),
            "MLY|grid|token",
            connection_limit=1,
            checkpoint_path=grid_cp,
            checkpoint_channel="mapillary",
            census_cache=grid_cache,
        )
    )
    served.clear()
    today = _today()

    rc = collect.run_collect(_args(data_dir, **{"require-cached-census": True, "run-date": today}))

    assert rc == 0
    assert served == []
    assert os.path.exists(os.path.join(data_dir, _csv_name(run_date=today)))
    assert _walk_spend(data_dir, today) == 0


@pytest.mark.parametrize(
    "extra, names",
    [
        pytest.param(["--refetch-census"], "--refetch-census", id="with-refetch-census"),
        pytest.param(["--provider", "gsv"], "gsv", id="with-provider-gsv"),
    ],
)
def test_required_mode_refuses_contradictory_flags_at_parse(extra, names, capsys):
    """Refused by name, not as an unknown flag: the error names both halves."""
    argv = [CITY_QUERY, "--provider", "mapillary", "--require-cached-census", *extra]
    with pytest.raises(SystemExit) as excinfo:
        collect.main(argv)
    err = capsys.readouterr().err
    assert excinfo.value.code == 2
    assert "unrecognized" not in err
    assert "--require-cached-census" in err and names in err.split("error:", 1)[1]
