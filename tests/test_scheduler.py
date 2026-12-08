"""Scheduler logic tests — pure logic only, no network or subprocesses."""

import contextlib
import dataclasses
import gzip
import io
import json
import logging
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from streetscape_metadata_tracker import db
from streetscape_metadata_tracker import scheduler as _sched
from streetscape_metadata_tracker.alerting import AlertConfig
from streetscape_metadata_tracker.naming import (
    generate_streetwalk_filename,
    streetwalk_coverage_filename,
)
from streetscape_metadata_tracker.scheduler import (
    ProviderConfig,
    ResourceGuardConfig,
    SchedulerConfig,
    SystemPressure,
    _reconcile_orphaned_run,
    _reconcile_orphaned_walk,
    build_parser,
    cmd_fetch_driving_plan,
    cmd_reconcile_walks,
    estimate_requests,
    load_scheduler_config,
    plan_connection_limit,
)
from tests.conftest import make_city_df, write_city_csv_gz

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _reserve(cfg, max_cities=None):
    """The opt-in slot reservation a nightly run would resolve for ``cfg`` (#282).

    Tests call ``_collect_due`` directly, so they have to supply the reservation
    ``cmd_run_due`` computes. Routed through the production resolver rather than
    hardcoded, so a test cannot keep asserting the old unbounded behaviour by
    quietly passing its own number — the pass-through is the thing under test in
    ``test_the_opt_in_reservation_bounds_the_hoist``.

    ``max_cities`` mirrors ``cmd_run_due``'s ``--limit``: a test that drives
    ``_collect_due`` at a cap other than the config's has to resolve the
    reservation against the SAME window, or it reserves slots in a window the
    call under test never uses.
    """
    return _sched._opt_in_reservation(
        cfg, cfg.max_cities_per_day if max_cities is None else max_cities
    )


# The real nightly hooks, saved before conftest's autouse stubs replace them so
# the dedicated driving-plan / backup tests can exercise them.
_REAL_DRIVING_PLAN_HOOK = _sched._fetch_driving_plan_nightly
_REAL_WRITE_BACKUP = _sched.catalog_backup.write_backup
_REAL_BACKUP_HOOK = _sched._backup_catalog_nightly
_REAL_PLAN_SUMMARY = _sched.generate_driving_plan_summary
# The breaker re-check table (issue #341), saved before conftest's autouse
# `_no_host_recheck_probe` pins every entry to "still refusing".
_REAL_HOST_RECHECKS = dict(_sched.HOST_RECHECKS)


# The three autouse stubs these restore (driving-plan fetch, catalog backup,
# driving-plan summary) live in tests/conftest.py as `_no_nightly_side_effects`,
# suite-wide since the PR #411 review.


def _register(conn, name, width=5000, height=5000, step=20):
    return db.register_city(
        conn,
        city_name=name,
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.0,
        center_lon=-121.0,
        grid_width_m=width,
        grid_height_m=height,
        step_m=step,
    )


def _stub_collection(
    sched,
    monkeypatch,
    conn,
    ran,
    *,
    outcome=None,
    record_usage=False,
    slept=None,
):
    """
    Stand in for one collection subprocess plus the batch tail.

    Every ``cmd_run_due`` test needs the same five substitutions, so they live
    here rather than being copied per test — the copies had already drifted (some
    simulated the ledger write, some did not), which is how a ``--limit`` test
    ended up unable to exercise the budget guard.

    - ``ran`` collects ``(city_id, provider)`` in the order they were launched.
    - ``outcome(city, provider) -> bool`` fakes per-channel success; default True.
    - ``record_usage`` writes what the child would have spent to ``api_usage``,
      which is what the real pipeline does and what any budget assertion depends
      on. For a channel handed a REQUEST CAP that is ``min(estimate, cap)`` and
      not the estimate: a capped child stops at the cap and checkpoints the
      rest, so a stub that ledgered the whole estimate would report an overspend
      the real one cannot produce, and every budget assertion downstream of it
      would be pinning fiction (issue #318).
    - ``slept`` collects ``sleep_between_cities_s`` calls, for the tests that care
      whether a capped run pauses after its last city.
    """
    outcome = outcome or (lambda city, provider: True)
    conn_ = conn

    def fake_run(
        cfg,
        city,
        run_today,
        provider="gsv",
        connection_limit=None,
        daily_budget=0,
        conn=None,
        remaining_s=None,
        request_cap=None,
        **_,
    ):
        # The fixture connection from the CLOSURE, not the `conn` parameter: the
        # scheduler hands a lane worker `conn=None` on purpose, because
        # db.connect opens the catalog check_same_thread=True and only the main
        # thread may touch it (issue #240). The ledger write this fake stands in
        # for really is the child's own, and the child has its own handle.
        if record_usage:
            spend = sched.estimate_requests(city, provider)
            if request_cap is not None:
                spend = min(spend, request_cap)
            db.add_api_usage(conn_, run_today, spend, provider)
        ran.append((city.city_id, provider))
        return outcome(city, provider)

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(
        sched.time, "sleep", (lambda s: slept.append(s)) if slept is not None else (lambda s: None)
    )
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})


def test_run_one_city_command_defers_skip_policy_to_scheduler(conn, monkeypatch, tmp_path):
    """
    The scheduler already decided this city is due (cycle − grace), so the
    subprocess must run with --min-days-since-last-run 0: otherwise any
    config with cycle_days − grace_days ≤ the CLI default (80) makes every
    run "succeed" as a skip — stamping last_success_at while never
    collecting anything. The city name must also follow '--' so a display
    name starting with '-' can't be parsed as a flag.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend")
    city = db.resolve_city(conn, cid)

    captured = {}

    def fake_run(cmd, timeout=None, cwd=None, **kwargs):
        captured["cmd"] = cmd

        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(sched.subprocess, "run", fake_run)
    assert sched._run_one_city(
        SchedulerConfig(log_dir=str(tmp_path)), city, date(2026, 7, 1), "gsv"
    )

    cmd = captured["cmd"]
    i = cmd.index("--min-days-since-last-run")
    assert cmd[i + 1] == "0"
    # Client-side quota pacing must reach every subprocess.
    i = cmd.index("--max-requests-per-minute")
    assert cmd[i + 1] == "24000"
    assert cmd[cmd.index("--") + 1] == city.display_name
    assert cmd[-1] == city.display_name


def test_estimate_requests_matches_grid_math(conn):
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    assert estimate_requests(city) == 51 * 51  # (1000//20 + 1)^2


def test_estimate_requests_mapillary_counts_tiles(conn):
    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    tiles = estimate_requests(city, provider="mapillary")
    # A 5km grid is a handful of z14 tiles — three orders of magnitude
    # cheaper than GSV's per-point requests
    assert 4 <= tiles <= 25
    assert tiles < estimate_requests(city) / 100


def test_city_timeout_scales_with_grid_size(conn):
    """A huge GSV grid gets a timeout derived from points ÷ rate (so it is not
    SIGKILLed mid-run by the flat floor); a small city keeps the floor."""
    from streetscape_metadata_tracker.scheduler import (
        _ACHIEVED_RATE_FRACTION,
        _TIMEOUT_FIXED_SLACK_S,
        _TIMEOUT_HEADROOM,
        city_timeout_seconds,
    )

    cfg = SchedulerConfig(city_timeout_minutes=180, max_requests_per_minute=24_000)
    floor = 180 * 60

    small = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    assert city_timeout_seconds(cfg, small, "gsv") == floor  # 2601 pts, well under floor

    big = db.resolve_city(conn, _register(conn, "Metropolis", width=40000, height=40000, step=20))
    pts = estimate_requests(big)  # (40000//20 + 1)^2 = 4_004_001
    # The timeout budgets for the *achieved* rate, not the pacing ceiling: at
    # 24k/min the engine really sustains ~12k/min, so paced time roughly doubles
    # and must clear the flat floor with headroom for the diff/JSON tail.
    effective_rate = cfg.max_requests_per_minute * _ACHIEVED_RATE_FRACTION
    expected = int(pts / effective_rate * 60.0 * _TIMEOUT_HEADROOM + _TIMEOUT_FIXED_SLACK_S)
    assert city_timeout_seconds(cfg, big, "gsv") == expected
    assert expected > floor


def test_city_timeout_covers_observed_austin_download(conn):
    """Regression for the Austin timeout bug (#3599 investigation): at makelab2's
    real config (48k/min cap, ~24.6k achieved) an Austin-sized grid must derive a
    timeout well above the ~170-min download that used to eat the whole 180-min
    floor and get SIGKILLed during the diff/JSON tail."""
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    cfg = SchedulerConfig(city_timeout_minutes=180, max_requests_per_minute=48_000)
    austin = db.resolve_city(conn, _register(conn, "Austin", width=36189, height=46350, step=20))
    # Observed download was ~170 min; require comfortable margin over 240 min so
    # the whole pipeline (download + diff + JSON) fits.
    assert city_timeout_seconds(cfg, austin, "gsv") > 240 * 60


def test_city_timeout_floor_for_mapillary_and_disabled_pacing(conn):
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    big = db.resolve_city(conn, _register(conn, "Metropolis", width=40000, height=40000, step=20))
    floor = 180 * 60
    # A 40 km grid is ~550 z14 tiles: minutes even at the paced 60/min, so the
    # flat floor still covers it comfortably. (What does NOT is a grid several
    # times that — see the Anchorage-shaped case below.)
    assert city_timeout_seconds(SchedulerConfig(), big, "mapillary") == floor
    # No client-side pacing -> no basis to scale, keep the floor.
    assert city_timeout_seconds(SchedulerConfig(max_requests_per_minute=0), big, "gsv") == floor


def _register_at(conn, name, lat, lon, width, height, step=20):
    return db.register_city(
        conn,
        city_name=name,
        state_name=None,
        state_code=None,
        country_name="United States",
        country_code="US",
        center_lat=lat,
        center_lon=lon,
        grid_width_m=width,
        grid_height_m=height,
        step_m=step,
    )


@pytest.mark.parametrize("provider", ["mapillary", "mapillary_streets"])
def test_a_paced_tile_census_outgrows_the_flat_timeout(conn, provider):
    """Pacing (issue #198) made Mapillary wall-clock scale with tile count, so
    the timeout has to see it.

    Anchorage's frozen grid is 105 x 84 km at latitude 61, where a z14 tile is
    only ~1.2 km across: ~6,500 tiles, i.e. ~108 minutes of deliberate sleeping
    at 60/min before the decode/assignment/CSV tail even starts. The old flat
    180-minute floor left that a coin flip, and losing it costs the requests
    already spent AND counts a failure.

    Both channels, because they read the identical census — the road walk joins
    it onto sample points locally rather than issuing more requests.
    """
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    city = db.resolve_city(
        conn, _register_at(conn, "Anchorage", 61.2, -149.9, width=105588, height=83676)
    )
    cfg = SchedulerConfig(providers={provider: ProviderConfig(max_requests_per_minute=60)})
    floor = 180 * 60

    derived = city_timeout_seconds(cfg, city, provider)
    assert derived > floor, "a 6,500-tile census must not be squeezed into the flat floor"
    # And it must cover the pacing itself with room for the tail.
    paced_seconds = 6_480 / 60 * 60
    assert derived > paced_seconds


def test_a_paced_tile_census_uses_the_channels_own_rate(conn):
    """Halving the configured rate doubles the pacing, so the timeout must
    follow the channel's own figure rather than a constant."""
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    city = db.resolve_city(
        conn, _register_at(conn, "Anchorage", 61.2, -149.9, width=105588, height=83676)
    )
    fast = city_timeout_seconds(
        SchedulerConfig(providers={"mapillary": ProviderConfig(max_requests_per_minute=120)}),
        city,
        "mapillary",
    )
    slow = city_timeout_seconds(
        SchedulerConfig(providers={"mapillary": ProviderConfig(max_requests_per_minute=30)}),
        city,
        "mapillary",
    )
    assert slow > fast


def test_an_unpaced_mapillary_channel_keeps_the_flat_floor(conn):
    """0 disables pacing, which leaves nothing to derive a duration from."""
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    city = db.resolve_city(
        conn, _register_at(conn, "Anchorage", 61.2, -149.9, width=105588, height=83676)
    )
    cfg = SchedulerConfig(providers={"mapillary": ProviderConfig(max_requests_per_minute=0)})
    assert city_timeout_seconds(cfg, city, "mapillary") == 180 * 60


# ── KartaView: the sweep's own cost arms (issue #238) ──────────────────────
#
# The channel is still refused by UNWIRED_CHANNELS, so none of these run in a
# real night. They drive SchedulerConfig directly, which is what the config
# loader's refusal cannot reach and exactly how the Mapillary cases above work.


def _kv_cfg(rate=None, **overrides):
    """A config carrying a kartaview channel, bypassing the loader's refusal."""
    pc = ProviderConfig(enabled=True, daily_request_budget=20_000, max_requests_per_minute=rate)
    return SchedulerConfig(providers={"kartaview": pc}, **overrides)


def test_the_sweep_estimate_is_the_lattice_not_the_grid_formula(conn):
    """The fail-open arm this replaces: estimate_requests fell through to the
    GSV grid formula, pricing a bbox the sweep covers in a handful of circles
    as one request per 20 m grid point — wrong by three orders of magnitude,
    and wrong in BOTH directions since it also ignores the sweep's overhead."""
    from streetscape_metadata_tracker.download_kartaview import estimate_sweep_requests
    from streetscape_metadata_tracker.scheduler import _SWEEP_OVERHEAD_MULTIPLIER

    # Ithaca MI, the catalog's median city, sized to the study's 19.7 km2. The
    # study's own bbox is not square, so it lattices to 12 root circles where
    # this square one gives 16 — quote the fixture's number here, not the
    # study's, and note 16 is ALSO the study's observed cost for Ithaca, which
    # is a coincidence of this fixture and not agreement.
    city = db.resolve_city(conn, _register_at(conn, "Ithaca", 43.3, -84.6, 4440, 4440))

    lattice = estimate_sweep_requests(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    assert estimate_requests(city, "kartaview") == int(lattice * _SWEEP_OVERHEAD_MULTIPLIER)

    grid_points = estimate_requests(city, "gsv")
    assert grid_points > 40_000, "the geometry this used to be priced at"
    assert estimate_requests(city, "kartaview") < grid_points / 100


def test_the_sweep_estimate_carries_the_measured_overhead(conn):
    """The lattice is a FLOOR: it counts one page-1 per root circle and prices
    neither the extra pages, the backpressure retries nor the per-city
    calibration ladder. The study measured the real cost at a median 1.80x it
    (observed_over_root_cells.p50), and the guard has to carry that or it is
    systematically under on exactly the cities it exists to protect."""
    from streetscape_metadata_tracker.download_kartaview import estimate_sweep_requests
    from streetscape_metadata_tracker.scheduler import _SWEEP_OVERHEAD_MULTIPLIER

    # NOT observed_over_floor (1.54x): that is measured against a different
    # denominator — the study's floor counts cells PLUS pages 2+, where
    # estimate_sweep_requests counts cells alone.
    assert _SWEEP_OVERHEAD_MULTIPLIER == pytest.approx(1.80)

    # Milwaukee, the study's p95 city, sized to its 737.6 km2 — 400 root
    # circles as a square bbox, against 384 for the study's own shape. What is
    # being pinned is that 636 OBSERVED requests are covered; the bare lattice
    # (400) would not cover them and the multiplier is the whole difference.
    city = db.resolve_city(conn, _register_at(conn, "Milwaukee", 43.0, -87.9, 27160, 27160))
    assert estimate_requests(city, "kartaview") >= 636
    assert (
        estimate_sweep_requests(
            city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
        )
        < 636
    ), "the bare lattice must be the thing that falls short, or this pins nothing"


def test_a_prior_sweeps_observed_cost_beats_the_geometry(conn):
    """Radius is a 4x lever on the whole cost and the up-front lattice cannot
    see it: it must assume the default r=1000, while Singapore, New York and
    Manila all calibrate down to r=500. Nothing durable stores that radius —
    the checkpoint pins it for one sweep and cli.py discards it once the run is
    cataloged — but runs.api_requests already holds the sweep's OBSERVED total,
    which carries the radius, the pages, the retries and the ladder at once."""
    # Sized to the study's Singapore: 50.47 km square == 2,547 km2, which the
    # lattice covers in 1,296 circles at the default r=1000. The dimensions
    # matter — the ~4x this test is named for is only visible if the fixture
    # really is the city the study measured.
    cid = _register_at(conn, "Singapore", 1.35, 103.8, 50470, 50470)
    city = db.resolve_city(conn, cid)

    geometric = estimate_requests(city, "kartaview", conn=conn)
    # The ratio, not a round ceiling: 9,974 spent against ~2,332 estimated is
    # the r=1000-vs-r=500 lever itself, so pin it as such and let the test fail
    # if the geometry tier moves under it.
    assert 3.5 < 9_974 / geometric < 5.0, (
        f"r=1000 geometry should under-price this r=500 city ~4x; got {9_974 / geometric:.2f}x"
    )

    db.register_run(
        conn,
        city_id=cid,
        run_date=date(2026, 7, 1),
        csv_filename="s.csv.gz",
        provider="kartaview",
        api_requests=9_974,  # the study's measured Singapore sweep
    )
    assert estimate_requests(city, "kartaview", conn=conn) == 9_974
    # Without a connection there is no prior run to read, so it falls back.
    assert estimate_requests(city, "kartaview") == geometric


def test_a_prior_sweeps_cost_never_outranks_a_grid_that_grew_under_it(conn):
    """The prior describes the bbox as it was THEN, and this is the one channel
    whose cost tracks bbox AREA directly.

    Frozen geometry is mutable through two documented escape hatches
    (`resize_city.py --force`, `cap_oversized_grids.py --include-collected`),
    and every other arm of estimate_requests recomputes from today's geometry on
    every call — so a prior-run tier that ignored a resize would go on pricing a
    bbox that no longer exists. Under-pricing is the direction that costs: it
    hands the child a timeout derived from the smaller sweep, which is the
    SIGKILL-with-no-ledger-row that #238 exists to prevent, reached from inside
    the fix rather than by the old fall-through.

    Pinned as the max() rather than as either tier, because the prior still has
    to WIN wherever the grid did not grow — that is the whole point of tier 1.
    """
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    cid = _register_at(conn, "Smallville", 40.0, -80.0, 4440, 4440)
    small = db.resolve_city(conn, cid)
    db.register_run(
        conn,
        city_id=cid,
        run_date=date(2026, 7, 1),
        csv_filename="s.csv.gz",
        provider="kartaview",
        # Above this bbox's geometric tier, so tier 1 is genuinely in force.
        api_requests=60,
    )
    assert estimate_requests(small, "kartaview") < 60, "the premise: geometry is the lower one"
    assert estimate_requests(small, "kartaview", conn=conn) == 60

    # Same city, grid re-registered 100x larger in area.
    db.update_city_geometry(
        conn,
        city_id=cid,
        center_lat=40.0,
        center_lon=-80.0,
        grid_width_m=44_400,
        grid_height_m=44_400,
    )
    grown = db.resolve_city(conn, cid)

    geometry = estimate_requests(grown, "kartaview")
    assert geometry > 1_000, "a 100x bbox is worth three figures of circles"
    assert estimate_requests(grown, "kartaview", conn=conn) == geometry, (
        "the stale prior priced the OLD bbox and won, so the sweep is timed for a "
        "city 100x smaller than the one it will actually walk"
    )
    # And the consequence the estimate exists to prevent, end to end.
    assert city_timeout_seconds(_kv_cfg(), grown, "kartaview", conn=conn) > 180 * 60


def test_a_metro_sweep_outgrows_the_flat_timeout(conn):
    """The defect in #238: a sweep is paced at 16 req/min and SERIAL, so a
    metro is hours of deliberate waiting — Singapore's ~9,974 requests are
    ~10.4 h — and the flat 180-minute floor SIGKILLed it part-way through.
    That is worse than a plain failure twice over: a killed child records NO
    api_usage, so every request it already spent vanishes from the daily
    ledger, and it burns one of the five consecutive_failures that nothing but
    a success resets.

    Pinned at AUTH_SWEEP_REQUESTS_PER_MINUTE, the pace the premise was measured
    at; the default is the anonymous 1.5/min since #452, which the second half
    checks the derivation still covers."""
    from streetscape_metadata_tracker.download_kartaview import (
        AUTH_SWEEP_REQUESTS_PER_MINUTE,
        DEFAULT_SWEEP_REQUESTS_PER_MINUTE,
    )
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    cid = _register_at(conn, "Singapore", 1.35, 103.8, 50470, 50470)
    city = db.resolve_city(conn, cid)
    db.register_run(
        conn,
        city_id=cid,
        run_date=date(2026, 7, 1),
        csv_filename="s.csv.gz",
        provider="kartaview",
        api_requests=9_974,
    )
    floor = 180 * 60
    derived = city_timeout_seconds(
        _kv_cfg(rate=AUTH_SWEEP_REQUESTS_PER_MINUTE), city, "kartaview", conn=conn
    )

    assert derived > floor, "a ~10 h sweep must not be squeezed into the flat floor"
    # Pin both walls rather than the number: it must cover the sweep's own
    # paced wall-clock, and the premise must be re-measured if the pace moves.
    paced_seconds = 9_974 / AUTH_SWEEP_REQUESTS_PER_MINUTE * 60
    assert paced_seconds / 3600 < 11, "re-measure this test's premise, not just the constant"
    assert derived > paced_seconds
    # At the default anonymous pace (#452) the same city is ~111 h of pacing,
    # and the derivation must still cover it rather than fall back to a floor.
    default_derived = city_timeout_seconds(_kv_cfg(), city, "kartaview", conn=conn)
    assert default_derived > 9_974 / DEFAULT_SWEEP_REQUESTS_PER_MINUTE * 60


def test_the_sweep_child_is_timed_with_the_catalog_handle_not_without_it(
    conn, monkeypatch, tmp_path
):
    """`_run_one_city`'s grid arm has to pass `conn` down, and for KartaView
    that is load-bearing rather than cosmetic.

    The street arm has always passed it and the grid arm never did, which was
    harmless while `conn` was read only by the `gsv_streets` estimate. The
    KartaView tier that reads a previous sweep's observed cost changes that:
    without the handle the estimate silently drops to default-radius geometry,
    which under-prices an r=500 metro roughly fourfold — and the only symptom
    would be a SIGKILL months later.

    Asserted end-to-end through `_run_one_city` rather than on
    `city_timeout_seconds` directly, because the seam that can break is the
    argument-passing, not the derivation.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register_at(conn, "Singapore", 1.35, 103.8, 50470, 50470)
    city = db.resolve_city(conn, cid)
    db.register_run(
        conn,
        city_id=cid,
        run_date=date(2026, 7, 1),
        csv_filename="s.csv.gz",
        provider="kartaview",
        api_requests=9_974,
    )

    seen = {}

    def fake_run(cmd, timeout=None, cwd=None, **kwargs):
        seen["timeout"] = timeout

        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(sched.subprocess, "run", fake_run)
    cfg = dataclasses.replace(_kv_cfg(), log_dir=str(tmp_path))
    sched._run_one_city(cfg, city, date(2026, 7, 2), "kartaview", conn=conn)

    geometry_only = sched.city_timeout_seconds(cfg, city, "kartaview")
    assert seen["timeout"] > geometry_only, (
        "the child was timed from default-radius geometry, so the catalog handle "
        "never reached the derivation"
    )
    assert seen["timeout"] == sched.city_timeout_seconds(cfg, city, "kartaview", conn=conn)


def test_a_median_city_sweep_keeps_the_flat_floor(conn):
    """The derivation never drops below the configured floor, so the median
    catalog city — 12 circles, under a minute of fetching — is unaffected."""
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    city = db.resolve_city(conn, _register_at(conn, "Ithaca", 43.3, -84.6, 4440, 4440))
    assert city_timeout_seconds(_kv_cfg(), city, "kartaview", conn=conn) == 180 * 60


def test_a_sweep_timeout_uses_the_channels_own_rate(conn):
    """Halving the configured pace doubles the waiting, so the timeout has to
    follow the channel's own figure rather than a constant."""
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    city = db.resolve_city(conn, _register_at(conn, "Vegas", 36.2, -115.1, 49130, 49130))
    fast = city_timeout_seconds(_kv_cfg(rate=32), city, "kartaview", conn=conn)
    slow = city_timeout_seconds(_kv_cfg(rate=8), city, "kartaview", conn=conn)
    assert slow > fast


def test_an_unpaced_sweep_channel_keeps_the_flat_floor(conn):
    """0 disables pacing, which leaves nothing to derive a duration from —
    `is None`, not falsy, exactly as the Mapillary arm reads it."""
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    city = db.resolve_city(conn, _register_at(conn, "Vegas", 36.2, -115.1, 49130, 49130))
    assert city_timeout_seconds(_kv_cfg(rate=0), city, "kartaview", conn=conn) == 180 * 60


def test_the_sweep_budgets_a_lower_achieved_rate_than_the_tile_census(conn):
    """Deliberately BELOW the Mapillary fraction, which is the opposite of the
    intuition that a serial walk tracks its limiter more closely.

    The tile census is concurrent, so per-request latency hides behind other
    requests in flight and the limiter binds. The sweep is serial by design, so
    its wall-clock per request is max(pacing_interval, latency) with nothing to
    overlap — and at 16/min the interval is only 3.75 s against a page carrying
    up to 2,000 photo records, so latency can be the binding term instead."""
    from streetscape_metadata_tracker.scheduler import (
        _SWEEP_ACHIEVED_RATE_FRACTION,
        _TILE_ACHIEVED_RATE_FRACTION,
    )

    assert _SWEEP_ACHIEVED_RATE_FRACTION < _TILE_ACHIEVED_RATE_FRACTION


def test_the_sweep_channel_is_ordered_by_decision_not_by_the_rank_fallback():
    """`rank.get(p, 99)` used to place kartaview last by accident. It still
    sorts last, but now because the table says so.

    Deliberately pinned as the POSITION and not as a rationale for it: four
    rationales for this ordering have been wrong, and docs/scheduler.md holds
    them and what each got wrong. The durable rule is "most expensive first,
    except where truncation is cheapest to absorb" — a multi-hour sweep would
    otherwise consume the deadline and leave its cheap siblings clamped to
    `_MIN_CLAMPED_TIMEOUT_S`, and it is the one channel #239 checkpoints, so it
    is the one that can absorb being cut short."""
    cfg = SchedulerConfig(
        providers={
            "kartaview": ProviderConfig(enabled=True),
            "gsv": ProviderConfig(enabled=True),
            "mapillary": ProviderConfig(enabled=True),
        }
    )
    assert cfg.enabled_providers() == ["gsv", "mapillary", "kartaview"]

    # And it is the TABLE saying so, not the fallback: a name the table really
    # does not know still sorts after kartaview. Under the old rank.get(p, 99)
    # the two would have tied at 99 and fallen back to alphabetical order,
    # putting "aardvark" first.
    cfg.providers["aardvark"] = ProviderConfig(enabled=True)
    assert cfg.enabled_providers()[-1] == "aardvark"


def _orphan_run(conn, data_dir, *, run_date=date(2026, 4, 15), write_csv=True):
    """A cataloged run with json_filename=NULL, mimicking a subprocess killed in
    the pipeline tail after register_run committed. When write_csv is False the
    CSV is absent (the run is unrecoverable)."""
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    csv_filename = "bend--oregon--united-states_width_1000_height_1000_step_20_2026-04-15.csv.gz"
    if write_csv:
        df = make_city_df([("p1", "2020-06-15"), ("p2", "2024-01-10")], run_date=run_date)
        write_city_csv_gz(df, os.path.join(data_dir, csv_filename))
    run_id = db.register_run(
        conn,
        city_id=cid,
        run_date=run_date,
        csv_filename=csv_filename,
        provider="gsv",
        json_filename=None,  # the defect: tail was killed before JSON
        total_points=3,
        status_ok=2,
    )
    return db.resolve_city(conn, cid), run_id, run_date


def test_reconcile_rebuilds_missing_json_for_cataloged_run(conn, data_dir):
    """A subprocess 'failure' that nonetheless cataloged a valid run is salvaged:
    the missing per-run JSON is rebuilt from the CSV and the run counts as a
    success (the Austin bug, automated)."""
    cfg = SchedulerConfig(data_dir=data_dir)
    city, run_id, run_date = _orphan_run(conn, data_dir)

    assert _reconcile_orphaned_run(conn, cfg, city, "gsv", run_date) is True

    row = conn.execute("SELECT json_filename FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    assert row["json_filename"]  # now populated
    assert os.path.exists(os.path.join(data_dir, row["json_filename"]))


def test_reconcile_no_row_is_genuine_failure(conn, data_dir):
    """No run row for (city, provider, today) → nothing to salvage; the caller
    must record a real failure."""
    cfg = SchedulerConfig(data_dir=data_dir)
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    assert _reconcile_orphaned_run(conn, cfg, city, "gsv", date(2026, 4, 15)) is False


def test_reconcile_missing_csv_is_genuine_failure(conn, data_dir):
    """A run row exists but its CSV is gone → cannot rebuild JSON, so it is a
    real failure rather than a false success."""
    cfg = SchedulerConfig(data_dir=data_dir)
    city, run_id, run_date = _orphan_run(conn, data_dir, write_csv=False)
    assert _reconcile_orphaned_run(conn, cfg, city, "gsv", run_date) is False
    row = conn.execute("SELECT json_filename FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    assert not row["json_filename"]  # still unrepaired


def test_config_defaults_when_file_missing(tmp_path):
    cfg = load_scheduler_config(str(tmp_path / "nope.toml"))
    assert cfg.cycle_days == 90 and cfg.batch_size == 100
    assert cfg.max_requests_per_minute == 24_000
    assert cfg.db_path.endswith("streetscape_tracker.db")
    # No [providers] config → gsv-only with the legacy budget
    assert cfg.enabled_providers() == ["gsv"]
    assert cfg.providers["gsv"].daily_request_budget == 10_000_000


def test_config_parses_toml(tmp_path):
    p = tmp_path / "s.toml"
    p.write_text("""
[schedule]
cycle_days = 30
daily_request_budget = 1000
[download]
batch_size = 7
max_requests_per_minute = 48000
[publish]
enabled = true
""")
    cfg = load_scheduler_config(str(p))
    assert cfg.cycle_days == 30
    assert cfg.daily_request_budget == 1000
    assert cfg.batch_size == 7
    assert cfg.max_requests_per_minute == 48000
    assert cfg.publish_enabled
    # v1-style toml (no [providers]): gsv-only, legacy budget honored
    assert cfg.enabled_providers() == ["gsv"]
    assert cfg.providers["gsv"].daily_request_budget == 1000


def test_config_parses_provider_sections(tmp_path):
    p = tmp_path / "s.toml"
    p.write_text("""
[schedule]
cycle_days = 30
[providers.gsv]
daily_request_budget = 99000
[providers.mapillary]
enabled = true
daily_request_budget = 5000
[providers.bogus]
daily_request_budget = 1
""")
    cfg = load_scheduler_config(str(p))
    assert cfg.enabled_providers() == ["gsv", "mapillary"]  # gsv always first
    assert cfg.providers["gsv"].daily_request_budget == 99_000
    assert cfg.providers["mapillary"].daily_request_budget == 5000
    assert "bogus" not in cfg.providers  # unknown providers are ignored
    # jitter (issue #292) is None when absent — "use the collector's default" —
    # never 0, which would mean "restore the metronome".
    assert cfg.providers["mapillary"].jitter is None


def test_config_parses_mapillary_jitter(tmp_path):
    p = tmp_path / "s.toml"
    p.write_text("""
[providers.mapillary]
max_requests_per_minute = 40
jitter = 0.6
[providers.mapillary_streets]
jitter = 0
""")
    cfg = load_scheduler_config(str(p))
    assert cfg.providers["mapillary"].jitter == pytest.approx(0.6)
    assert cfg.providers["mapillary"].max_requests_per_minute == 40
    assert cfg.providers["mapillary_streets"].jitter == 0


@pytest.mark.parametrize("bad", ["1.5", "-0.2", '"banana"', "true"])
def test_config_refuses_an_out_of_range_jitter_instead_of_shipping_it(tmp_path, caplog, bad):
    """Same guard, and the same cost, as network_type's (issue #292).

    Out of [0, 1) or non-numeric, the value reaches `--mapillary-jitter` as an
    argparse type error, i.e. exit 2 on EVERY Mapillary run of EVERY due city.
    Exit 2 is not one of the amnestied families, so five such nights spend the
    city's whole `consecutive_failures` budget and drop it out of
    `get_due_cities` — where only a success can put it back, and no success is
    reachable while the config still says this. Falling back to None (the
    collector's own jittered default) and NOT to 0, which would silently
    restore the metronome the channel exists to avoid.
    """
    p = tmp_path / "s.toml"
    p.write_text(f"[providers.mapillary]\njitter = {bad}\n")
    with caplog.at_level(logging.WARNING):
        cfg = load_scheduler_config(str(p))
    assert cfg.providers["mapillary"].jitter is None
    assert "jitter" in caplog.text and "providers.mapillary" in caplog.text


def test_a_refused_jitter_leaves_no_flag_on_the_child(conn, monkeypatch, tmp_path):
    """The end of the same path: a rejected field must reach the child as an
    ABSENT flag, so the collector applies its own default and the night runs."""
    cfgfile = tmp_path / "s.toml"
    cfgfile.write_text("[providers.mapillary]\njitter = 9\n")
    cfg = load_scheduler_config(str(cfgfile))
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "mapillary", cfg)
    assert "--mapillary-jitter" not in cmd


def test_config_rejects_an_unknown_network_type(tmp_path):
    """A bad network_type must not reach the collector's argparse choices.

    `collect --network-type` validates its argument, so an unknown value (a
    typo, or the osmnx-1.x name 'all_private') exits 2 on EVERY street run of
    EVERY due city, night after night, with nothing in the scheduler's output
    naming the config as the cause. Fall back to the default series instead.
    """
    p = tmp_path / "s.toml"
    p.write_text("""
[providers.gsv_streets]
network_type = "all_private"
[providers.mapillary_streets]
network_type = "all_public"
""")
    cfg = load_scheduler_config(str(p))
    assert cfg.providers["gsv_streets"].network_type == "drive"
    # A valid non-default type still comes through untouched.
    assert cfg.providers["mapillary_streets"].network_type == "all_public"


def test_config_provider_can_be_disabled(tmp_path):
    p = tmp_path / "s.toml"
    p.write_text("""
[providers.gsv]
daily_request_budget = 99000
[providers.mapillary]
enabled = false
""")
    cfg = load_scheduler_config(str(p))
    assert cfg.enabled_providers() == ["gsv"]


def test_config_flag_accepted_on_either_side_of_subcommand():
    # --config is global; a prior systemd unit put it AFTER the subcommand, which
    # argparse rejected and would have failed the nightly service. It must now
    # parse on both sides. See build_parser / _add_global_flags.
    parser = build_parser()

    before = parser.parse_args(["--config", "/x.toml", "run-due", "--dry-run"])
    assert before.command == "run-due" and before.config == "/x.toml" and before.dry_run

    after = parser.parse_args(["run-due", "--config", "/x.toml", "--dry-run"])
    assert after.command == "run-due" and after.config == "/x.toml" and after.dry_run

    # Works for a plain subcommand after the flag too.
    assert parser.parse_args(["--config", "/y.toml", "status"]).config == "/y.toml"

    # Omitted entirely: SUPPRESS leaves the attr absent so main() falls back to None.
    assert getattr(parser.parse_args(["status"]), "config", None) is None


def test_regenerate_aggregate_parses_publish_flag():
    parser = build_parser()
    a = parser.parse_args(["regenerate-aggregate"])
    assert a.command == "regenerate-aggregate" and a.publish is False
    b = parser.parse_args(["--config", "/x.toml", "regenerate-aggregate", "--publish"])
    assert b.command == "regenerate-aggregate" and b.publish and b.config == "/x.toml"


def test_regenerate_aggregate_rebuilds_without_publish(conn, data_dir, monkeypatch):
    """regenerate-aggregate rebuilds the aggregate and, without --publish,
    never touches the publish script."""
    from streetscape_metadata_tracker import scheduler as sched

    calls = {"agg": 0, "publish": 0}
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(
        sched,
        "generate_aggregate_v2",
        lambda c, d: calls.__setitem__("agg", calls["agg"] + 1) or {"cities_count": 3},
    )
    monkeypatch.setattr(
        sched,
        "generate_streetwalk_manifest",
        lambda c, d: calls.__setitem__("manifest", calls.get("manifest", 0) + 1) or {"walks": []},
    )
    monkeypatch.setattr(sched, "_publish", lambda cfg, ctx: calls.__setitem__("publish", 1) or 0)

    rc = sched.cmd_regenerate(SchedulerConfig(publish_enabled=False, data_dir=data_dir))
    # The streetwalk manifest is rebuilt alongside the aggregate: both are
    # catalog-derived indexes the frontend fetches, and regenerate-aggregate is
    # the documented recovery path after a manual/killed run (issue #155).
    assert rc == 0 and calls == {"agg": 1, "manifest": 1, "publish": 0}


def test_regenerate_aggregate_publishes_on_flag(conn, data_dir, monkeypatch):
    """--publish runs the publish step even when [publish].enabled is false,
    and a publish failure surfaces as a nonzero exit."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: {"cities_count": 0})
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})

    published = []
    monkeypatch.setattr(sched, "_publish", lambda cfg, ctx: published.append(ctx) or 0)
    assert (
        sched.cmd_regenerate(
            SchedulerConfig(publish_enabled=False, data_dir=data_dir), publish=True
        )
        == 0
    )
    assert published  # publish ran despite publish_enabled=False

    monkeypatch.setattr(sched, "_publish", lambda cfg, ctx: 1)  # simulate rsync failure
    assert (
        sched.cmd_regenerate(
            SchedulerConfig(publish_enabled=False, data_dir=data_dir), publish=True
        )
        == 1
    )


def test_regenerate_aggregate_reports_a_failed_driving_plan_rebuild(
    conn, data_dir, monkeypatch, capsys
):
    """
    The driving-plan join is failure-guarded so an OSError there cannot cost the
    caller its publish (#167) — but rebuilding the published JSON is this
    command's whole job, so "two of three" must not exit 0 to a wrapper. It still
    publishes the two it did rebuild.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: {"cities_count": 3})
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    monkeypatch.setattr(
        sched,
        "generate_driving_plan_summary",
        lambda c, d: (_ for _ in ()).throw(OSError("disk full")),
    )
    published = []
    monkeypatch.setattr(sched, "_publish", lambda cfg, ctx: published.append(ctx) or 0)

    rc = sched.cmd_regenerate(
        SchedulerConfig(publish_enabled=False, data_dir=data_dir), publish=True
    )

    assert rc == 1
    assert published  # the two artifacts that DID rebuild still reach the site
    assert "driving_plan.json.gz NOT regenerated" in capsys.readouterr().out


def test_the_repo_default_config_declares_kartaview_as_an_opt_in_channel():
    """The flip, pinned in the file it actually lands in (issue #248).

    Two halves, and the second is the one that makes the first safe: the
    channel is declared, AND it is opt-in, so declaring it enrols nobody. A
    default-membership kartaview would put all 1,144 enabled cities in its
    nightly queue at ~186,000 requests a pass — the thing this whole issue
    exists to prevent — and nothing else in the config would say so.

    The budget is pinned exactly because it is not a round number: it clears
    the largest city the cost study measured (Singapore, ~9,974), and a city
    whose estimate exceeds the daily budget is skipped PERMANENTLY rather than
    deferred (issue #274).
    """
    # From the collector module rather than re-exported through the scheduler:
    # #335 dropped that re-export when `_enrolment_cost_note` stopped spelling
    # KartaView's rate out and started reading `_crawl_pricing`, which is the
    # one row both directions of the timeout derivation already share.
    from streetscape_metadata_tracker.download_kartaview import DEFAULT_SWEEP_REQUESTS_PER_MINUTE
    from streetscape_metadata_tracker.scheduler import is_opt_in_channel

    cfg = load_scheduler_config(os.path.join(_PROJECT_ROOT, "config", "scheduler.toml"))
    assert "kartaview" in cfg.enabled_providers()
    assert is_opt_in_channel("kartaview"), "declaring it must not enrol the catalog"
    assert cfg.providers["kartaview"].daily_request_budget == 10_000
    # _kartaview_timeout_seconds derives the per-city timeout from this rate,
    # so it is not only a pacing figure.
    assert cfg.providers["kartaview"].max_requests_per_minute == DEFAULT_SWEEP_REQUESTS_PER_MINUTE


def test_a_declared_kartaview_channel_still_collects_nothing_until_a_city_is_enrolled(
    conn, monkeypatch
):
    """The flip's whole safety property, end to end through a night.

    The config is enabled, the channel is priced, ranked and paced — and the
    nightly queue is empty, because membership defaults to off. This is what
    lets the repo default carry the block at all.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _run_loop_with(
        monkeypatch,
        conn,
        _sweep_cfg(publish_enabled=False),
        lambda city, provider: ran.append(provider) or True,
        today=date(2026, 7, 2),
    )
    assert "kartaview" not in ran
    assert sched.db.count_channel_members(conn, "kartaview", False) == 0


def test_production_panoramax_stage_one_derived_figures(conn, monkeypatch):
    """What #405 stage 1's 60/min and 8,000/day DERIVE to under prod's config.

    Pinned beside the raw values because the raise is two numbers that must
    move together: _sweep_requests_within_timeout prices a capped launch from
    the RATE, so a budget raised without its rate is a cap the child cannot
    reach inside the 180-minute floor (at 30/min that floor affords 4,080, about
    half of 8,000). And the derived timeout of the richest enrollable city
    (3,132 z15 tiles) falls UNDER that floor at 60/min -- ~108 min -- where at
    30/min it derived ~206 min, so the floor is what times every enrolled city
    today; a city over 5,440 tiles is where the derivation binds again
    (5,440 derives exactly the floor, 5,441 one second past it -- both pinned,
    so the threshold the comments quote is exact rather than approximate).
    """
    cfg = load_scheduler_config(os.path.join(_PROJECT_ROOT, "config", "scheduler.makelab1.toml"))
    floor_s = cfg.city_timeout_minutes * 60
    assert floor_s == 180 * 60
    city = db.resolve_city(conn, _register(conn, "Richest Panoramax"))
    for channel in ("panoramax", "panoramax_streets"):
        pc = cfg.providers[channel]
        affordable = _sched._sweep_requests_within_timeout(floor_s, channel, pc)
        # (10,800 - 600) s / 60 x 60/min x 0.8 achieved
        assert affordable == 8_160
        assert affordable >= pc.daily_request_budget, (
            f"{channel}: the floor timeout affords {affordable} requests at "
            f"{pc.max_requests_per_minute}/min, under the {pc.daily_request_budget} "
            f"budget -- the rate and the budget were not raised together"
        )
        for tiles, expected in (
            (3_132, floor_s),
            (5_440, floor_s),
            (5_441, floor_s + 1),
            (6_000, 11_850),
        ):
            monkeypatch.setattr(_sched, "estimate_requests", lambda *a, _t=tiles, **k: _t)
            assert _sched.city_timeout_seconds(cfg, city, channel, conn) == expected, (
                channel,
                tiles,
            )


def test_makelab1_production_config_is_wired():
    # Guard the checked-in production config the systemd unit points at.
    #
    # This file is what prod actually reads (config/scheduler.toml is the
    # annotated repo default and is NOT deployed), so enabling a channel in
    # scheduler.toml alone changes nothing in production — the two must be kept
    # in step deliberately, which is what this assertion is for.
    cfg = load_scheduler_config(os.path.join(_PROJECT_ROOT, "config", "scheduler.makelab1.toml"))
    # Order is canonical, not alphabetical: most expensive first, EXCEPT kartaview,
    # which ranks after the other two providers because a multi-hour sweep absorbs
    # deadline truncation most cheaply (#238); the panoramax pair came later still. Asserting the list therefore pins the launch order too.
    #
    # Both Mapillary channels were PAUSED 2026-08-28 (third per-IP block) and
    # RESUMED with #292's pacing: a slower mean rate and, the actual change
    # under test, jittered request gaps — rate and daily volume were both
    # falsified as the trigger, request regularity never was. Pinned so the
    # restart cannot silently ship at the old metronomic 60/min.
    #
    # Both KartaView channels were PAUSED 2026-10-23: kartaview.org stopped
    # routing the nearby-photos endpoint, and the api. hosts that still answer
    # report totalFilteredItems as 0, which would truncate every circle to one
    # page (docs/experiments/kartaview-endpoint-move.md). The collector fix
    # landed with #452 (api.kartaview.org, blind paging, exit 89), and both were
    # RESUMED 2026-11-09 by the deliberate config PR the resume plan names.
    assert cfg.enabled_providers() == [
        "gsv",
        "gsv_streets",
        "mapillary",
        "mapillary_streets",
        "kartaview",
        "kartaview_streets",
        "panoramax",
        "panoramax_streets",
    ]
    for channel in ("kartaview", "kartaview_streets"):
        assert cfg.providers[channel].enabled, f"{channel} resumed 2026-11-09"
        # The resume was priced against this window (37 requests a launch, six
        # launches before the checkpoint wall, so 222): prod sets no
        # max_city_minutes, so a drift in the code default or the rate would
        # silently move the figures the resume record quotes.
        window = _sched._ceiling_window(channel, cfg.providers[channel])
        assert (window.per_night, window.nights, window.total) == (37, 6, 222)
    for channel in ("mapillary", "mapillary_streets"):
        pc = cfg.providers[channel]
        assert pc.enabled, f"{channel} resumed under #292"
        assert pc.max_requests_per_minute == 40
        assert pc.jitter == pytest.approx(0.6)
    # The #292 restart was about the mechanism, not the sizing, and shipped at the
    # 1,750 both channels had carried since #241. The grid channel moved to 3,500 on
    # 2026-09-05, once the pre-registered jitter window closed — a 20-city budget
    # meeting the 40-city night #304 created, not a relaxation of the block posture.
    # The walk channel is unchanged: since #290 it spends 0 on a paired night.
    # #444 Stage 1 (2026-10-17) cut the grid channel 3,500 -> 1,500 after the
    # CDN began refusing this IP every second night; pacing stayed put.
    # #444's volume step 1 raised it 1,500 -> 1,750, strictly above the new
    # 1,500 pool (a tie would name the channel budget as the governing term).
    assert cfg.providers["mapillary"].daily_request_budget == 1_750
    assert cfg.providers["mapillary_streets"].daily_request_budget == 1_750
    # And the pool both of them draw from over a rolling 24 h (#385), added after
    # block 4, cut 3,000 -> 1,200 by #444 Stage 1 and raised to 1,500 by its
    # volume step 1 (+25%, one knob). Pinned exactly, with no
    # load error, so a prod change to the one guard that bounds the pair's
    # combined volume is a red test.
    assert cfg.host_budgets == {"mapillary_tiles": 1_500}
    assert cfg.host_budget_errors == []
    # kartaview was turned on in production on 2026-08-28, the separate deploy
    # decision this assertion previously withheld (#248). Enabling the CHANNEL
    # enrols nobody: it is the one opt-in channel, so the nightly queue is exactly
    # the cities `scheduler enroll-city` names, and the seed set is deliberately
    # two (Krabi, Yogyakarta) because a whole-catalog pass is ~186,000 requests.
    # The budget is a FLOOR to clear rather than a ceiling on the night's spend
    # (#273/#274) — a city whose estimate exceeds it is skipped permanently — so
    # this figure is pinned exactly, like the Mapillary ones below, and re-checked
    # before any metro is enrolled.
    assert cfg.providers["kartaview"].daily_request_budget == 10_000
    # Load-bearing beyond pacing: _kartaview_timeout_seconds derives every sweep's
    # per-city timeout from this rate, so lowering it shortens those timeouts too.
    # 1.5/min = 90/h, under the documented ANONYMOUS ceiling, since #452: the
    # authenticated tier is unverifiable on the host the route moved to.
    assert cfg.providers["kartaview"].max_requests_per_minute == 1.5
    # The KartaView ROAD WALK (#258), turned on 2026-08-31 as the sixth channel
    # and the second opt-in one. Same figures as the grid channel above and for
    # the same reason: one sweep of one bbox priced one way, so a walk that
    # misses its pairing pays exactly what the grid run would have. The rate
    # matches too — one host lock means the two never overlap, so these are not
    # additive — and _street_collect_cmd hands this value to the child, which is
    # what stops the derived timeout being measured against a rate the sweep
    # never used.
    assert cfg.providers["kartaview_streets"].daily_request_budget == 10_000
    assert cfg.providers["kartaview_streets"].max_requests_per_minute == 1.5
    # Walks the same sample points on the same network as the other two street
    # channels, or the three providers would not share a streets.html row.
    assert cfg.providers["kartaview_streets"].spacing_m == 15
    assert cfg.providers["kartaview_streets"].network_type == "drive"
    # The Panoramax pair (#335), the SEVENTH and EIGHTH channels and the third
    # and fourth opt-in ones. Declaring them enrols nobody, so shipping them
    # enabled is safe in exactly the way kartaview's was — and the budget is
    # pinned exactly for the opposite of kartaview's reason: it is a real per-
    # night CEILING that `_run_one_city` enforces as --panoramax-max-requests,
    # not a floor a city must clear, so raising it widens what a night may spend
    # against a host that documents no rate limit at all.
    #
    # Stage 1 of #405's staged raise (2026-10-01): 30 -> 60/min and 4,000 ->
    # 8,000/day, both channels together. Stage 2 (90/min, 12,000/day) is gated
    # on seven clean nights here, so moving these figures has to be a
    # deliberate edit to this test and that config together -- and a trip
    # reverts them to 30 / 4,000. The rate is pinned because two things read
    # it: the child paces at it, and _tile_census_timeout_seconds derives every
    # per-city timeout from it (see the derived-figure test below). The jitter
    # is pinned because a metronomic pattern is the shape three Mapillary
    # per-IP blocks put under suspicion (#292), and here there is no documented
    # limit to say we are inside.
    for channel in ("panoramax", "panoramax_streets"):
        pc = cfg.providers[channel]
        assert pc.enabled, f"{channel} declared in production"
        assert pc.daily_request_budget == 8_000
        assert pc.max_requests_per_minute == 60
        assert pc.jitter == pytest.approx(0.6)
        assert _sched.is_opt_in_channel(channel), "declaring it must not enrol the catalog"
    # And the walk walks the same sample points on the same network as the other
    # three street channels, for the same streets.html reason.
    assert cfg.providers["panoramax_streets"].spacing_m == 15
    assert cfg.providers["panoramax_streets"].network_type == "drive"
    # Channel concurrency went 1 -> 2 in production on 2026-09-21, both of
    # #240's deploy gates having been answered: #256 landed (resume for the
    # Mapillary tile census, so a stop that kills N children no longer re-spends
    # a whole census into a per-IP ceiling we have been blocked by twice), and a
    # console check that the two GSV keys live in separate Cloud projects, since
    # neither channel holds a per-IP lock.
    #
    # Still pinned exactly rather than asserted as a range, for the reason it
    # was pinned at 1: raising it has to be a deliberate edit to this test and
    # that config together.
    #
    # 2 and not 3 is a STAGING choice, not a claim that 3 is unusable — an
    # earlier version of this comment said the largest host-disjoint set was
    # three, which refutes itself, on evidence that turned out to be Panoramax's
    # 20 enrolled cities mistaken for the whole opt-in population. Measured on
    # prod 2026-09-21: kartaview and kartaview_streets 502 enrolled each, so the
    # live maximum is FOUR (gsv + an Overpass channel + mapillary + kartaview),
    # and five is unreachable because no city is enrolled in both kartaview and
    # panoramax. A bump belongs with the memory measurement the systemd unit
    # asks for, not with a loosened assertion here.
    assert cfg.max_concurrent_channels == 2
    # The two lines move together or not at all: `connection_limit` is a HOST
    # budget that _run_city_channels DIVIDES across lanes, so raising the knob
    # while leaving this at 50 would have halved the GSV grid child's socket
    # count — slowing the long pole this change exists to hide work underneath.
    #
    # NOT also asserted as `connection_limit // max_concurrent_channels == 50`.
    # Given the two exact pins above it, 100 // 2 == 50 has no discriminating
    # power, and the comment it carried ("either number alone can move without
    # breaking it, the ratio cannot") was backwards — either number moving alone
    # trips its own pin first and the ratio line is never reached. What that
    # assertion was reaching for is a claim about BEHAVIOUR, and behaviour is
    # pinned where behaviour lives: see
    # test_a_production_child_is_offered_the_divided_socket_share.
    assert cfg.connection_limit == 100
    # And the per-child ceiling that backstops the division, pinned as a LITERAL
    # rather than only through `sched.MAX_PER_CHILD_CONNECTION_LIMIT`. The lane
    # test asserts against the constant, so it follows the constant anywhere:
    # measured, setting it to 75 was green across all 393 tests in this file
    # while every one-lane child silently held 75 sockets. Values in (50, 100)
    # all slipped through -- which is exactly the accidental-raise direction the
    # constant exists to prevent.
    #
    # 50 is the socket count production ran at for the whole history the systemd
    # unit's 18.88 GiB measurement was taken over, so raising it is a deliberate
    # edit HERE as well as a memory measurement.
    assert _sched.MAX_PER_CHILD_CONNECTION_LIMIT == 50
    # Production leaves BOTH of the night's reservations UNSET, so the derived
    # shares are what actually run. Pinning the resolved numbers and not just
    # the Nones is the point: `is None` alone would still pass if a resolver's
    # share changed under it — and both derive a quarter of max_cities_per_day,
    # so the #304/#308 cap raise from 20 to 40 moved the opt-in reservation from
    # 5 to 10 without a line of #282's code changing. That figure is what paces
    # the KartaView widening: the enrolled set divided by it is how many nights
    # a full pass takes.
    #
    # 2026-09-25: the cap began a STAGED raise, 40 -> 80 first (Mapillary
    # per-IP volume must step up in stages, docs/provider-access.md), and both
    # reservations are now SET at 10 rather than derived, since a quarter would
    # move with every step. Pinning the resolved numbers is still the point.
    #
    # 2026-10-27 (#444): the opt-in reservation 10 -> 20, config only. The
    # Mapillary-due work had migrated into kind 2 of the hoist (due on
    # mapillary, not on gsv) and drained at three or four slots a night; see
    # test_a_mapillary_only_due_city_gets_at_least_six_hoist_slots_at_prods_reservation
    # for what the number buys and
    # test_raising_the_reservation_never_starves_the_plain_queue_at_prods_cap
    # for what it leaves the plain queue. refresh_slots stays at 10.
    assert cfg.max_cities_per_day == 80
    assert cfg.opt_in_cities_per_day == 20
    assert _sched._opt_in_reservation(cfg, cfg.max_cities_per_day) == 20
    assert cfg.refresh_slots == 10
    assert cfg.effective_refresh_slots(cfg.max_cities_per_day) == 10
    # The SUM is the number to read: 30 reserved slots lead the night (20 before
    # 2026-10-27), and the rest is the plain stalest-first queue until the
    # deadline stops it. Raising either share without this failing would be
    # raising it blind.
    assert (
        _sched._opt_in_reservation(cfg, cfg.max_cities_per_day)
        + cfg.effective_refresh_slots(cfg.max_cities_per_day)
        == 30
    )
    # The inter-city pause (issue #306). Pinned in production, not just at the
    # dataclass default, because this is a knob whose only symptom when wrong is
    # a night that is slower than it needs to be — nothing fails, nothing alerts,
    # and 60 s survived for months on a rationale ("spread load") that the
    # per-channel limiters and the host lock have since taken over properly.
    # Pinned as a RANGE rather than a value: 0 would remove the settle time this
    # deliberately keeps (one city's writeback, and any lag between a child
    # exiting and its host lock reading as free — a fail-fast busy-skip rather
    # than a wait), and anything above ~15 s is the old cost returning a nudge at
    # a time on nights that are already deadline-bound.
    assert 1 <= cfg.sleep_between_cities_s <= 15
    # The GRID channel's budget, pinned here for the first time (#339). It was
    # the ONE production budget with no guard at all: mutating it to 999 left
    # the whole suite green, while every other channel's figure in this function
    # is pinned exactly. 10M -> 15M on 2026-09-13, after three consecutive
    # nights spent 99.9% of 10M and deferred the gsv run of 20 / 14 / 16 cities
    # that still counted against max_cities_per_day.
    #
    # What this number buys is DURATION, not quota: metadata requests are free
    # and consume none (the Cloud console reports no daily limit on them at
    # all), so the only thing it spends is idle wall clock inside
    # max_batch_hours. That is why it is pinned beside a deadline rather than
    # beside a rate -- raising it again is a deliberate edit to this line and to
    # [schedule].max_batch_hours together.
    #
    # 15M -> 35M on 2026-09-25: just above 12 h x 48,000/min (34.56M), so the
    # deadline rather than the budget ends the night. Pinned as that RELATION
    # (issue #389) rather than as `max_batch_hours == 12`, which restated the
    # inherited constant: each GSV budget is the window's spend at the
    # channel's own pace, or just above it -- below it the budget, not the
    # deadline, ends the night; more than 5% above it and the number no longer
    # says what it is sized for. Fails from both sides: raise max_batch_hours
    # without the budgets, or set a budget to 60M.
    for channel in ("gsv", "gsv_streets"):
        pc = cfg.providers[channel]
        rate = pc.max_requests_per_minute or cfg.max_requests_per_minute
        window_spend = cfg.max_batch_hours * 60 * rate
        assert window_spend <= pc.daily_request_budget <= 1.05 * window_spend, (
            f"[providers.{channel}].daily_request_budget = {pc.daily_request_budget:,} is "
            f"not the {cfg.max_batch_hours:g} h window's spend at {rate:,}/min "
            f"({window_spend:,.0f}) or just above it; the GSV budgets are wall-clock "
            "proxies and move with [schedule].max_batch_hours (docs/scheduler.md)"
        )
    # The crossed timer-watchdog gate (issue #369): backup-status goes unhealthy
    # when the cron watchdog's heartbeat stops. Dropped from prod, the gate is
    # silently off and a dead cron is never reported.
    assert 24 < cfg.timer_watchdog_max_age_h <= 72
    assert cfg.providers["gsv"].daily_request_budget == 35_000_000
    # The street channels must keep their ISOLATED budgets: metered under their
    # own api_usage provider strings against separate keys, so a road crawl can
    # never eat the grid collectors' quota.
    # 3M -> 35M on 2026-09-25, same deadline-governs sizing as the grid.
    assert cfg.providers["gsv_streets"].daily_request_budget == 35_000_000
    # Paced by the STREETS key's own project quota, which as of 2026-09-21 is
    # numerically equal to [download].max_requests_per_minute -- and that
    # equality is a coincidence to be defended, not a duplication to be
    # removed. Google approved this project's "Metadata requests per minute"
    # raise from 30,000 to 60,000, so 48,000 is 80% of ITS ceiling exactly as
    # the grid's 48,000 is 80% of gsv-date-tracker's. Two different projects,
    # two independently revocable limits, which is the whole reason the keys
    # were split. Collapsing gsv_streets onto [download]'s knob because the
    # numbers now match would silently re-couple them, and the next time only
    # one project's quota moves, the wrong channel would pace to it.
    #
    # NOT also asserted as int(0.8 * 60_000): both operands would be literals
    # in this file, nothing here reads a project ceiling, and the pin above
    # trips first on any config change. That is 48000 == 48000 with extra
    # steps, which is worth less than the sentence above it.
    assert cfg.providers["gsv_streets"].max_requests_per_minute == 48_000
    # The Mapillary budgets are NOT derived from the documented 50,000/day
    # per-app cap — both blocks matched that limit in no attribute (per IP not
    # per app, at 21% and 10% of it, 302 not 4xx). #214's bet that the 60/min
    # pace was the real protection was FALSIFIED on 2026-08-20 (issue #241:
    # blocked while obeying it exactly, at 5,013/day the day after 5,753 ran
    # clean), and #241 read that as a rolling 2-3 day per-IP window fitting
    # both incidents (2-day threshold in (7,061, 10,766]). SUPERSEDED: block 3
    # retired that window and every other 1-8 day accumulation band (#286, and
    # see the note below) -- it is kept here as the derivation the numbers came
    # from, not as a live hypothesis. The EVEN split it chose (both channels
    # read the identical z14 tile census, so the budgets deplete in lockstep
    # and a heavy slate defers the same cities on both channels rather than
    # un-pairing them) is likewise history: #290 made the walk price at 0 on a
    # paired night, and 2026-09-05 made the split 2:1. Pinned exactly, not bounded
    # loosely: this is the sort of number that drifts upwards one "just a bit
    # more" at a time, and the whole point is that a change to it is a
    # decision someone made on purpose. Both exact pins live once, earlier
    # in this test (the grid channel: 3,500 -> 1,500 on 2026-10-17, #444
    # Stage 1, then 1,500 -> 1,750 at #444's volume step 1, to stay strictly
    # above the pool; the walk channel has stayed at 1,750); this block reads
    # the same values and pins what they must satisfy together.
    mly = cfg.providers["mapillary"].daily_request_budget
    mly_streets = cfg.providers["mapillary_streets"].daily_request_budget
    # The sum is still the figure that matters, because the block is per IP and
    # these are two tokens at one address. What changed on 2026-09-05 is the
    # BASIS for it, not the fact that it binds. #241 sized 1,750 + 1,750 so any
    # 2-day total stayed under 7,000; block 3 retired that window entirely
    # (#286), and #304 then doubled max_cities_per_day without the budget
    # following, so the grid channel pinned its cap on the first two 40-city
    # nights. Both ends are named in the MESSAGE rather than in a second
    # assertion: the un-paired sum is the only one of the two that this line
    # can actually constrain, because the paired figure IS the grid channel's
    # own budget (mly_streets prices at 0 under #290's census reuse) and is
    # already pinned at 1_750 earlier in this test. A second exact pin here
    # would restate that line while touching nothing about mly_streets, so it
    # is deliberately not written.
    #
    # Since #385 neither sum is what binds: both channels also draw on the
    # rolling-24h [hosts.mapillary_tiles] pool, 1,500 since #444's volume
    # step 1, which is below even the grid channel's own figure. Pinned as a
    # STRICT inequality beside the exact values so a later raise of the pool
    # cannot quietly tie or pass either channel: on a tie
    # `_combine_remainder` names the channel budget, not the pool, as the
    # governing term (docs/provider-access.md, "Volume step 1").
    assert mly + mly_streets == 3_500, (
        "an UN-PAIRED night is the worst case of the two daily budgets; moving "
        "EITHER channel's budget has to argue with both numbers (issues #286, "
        "#444, docs/provider-access.md)"
    )
    assert cfg.host_budgets["mapillary_tiles"] < min(mly, mly_streets), (
        "the rolling-24h host pool is the guard that binds (#385, #444); a "
        "channel budget under it would bind first, and one AT it would be named "
        "the governing term on the tie (_combine_remainder), so either way the "
        "pool would stop being the guard"
    )
    # The per-minute pace is still pinned — an unpaced burst (~370/min) is
    # confirmed harmful — but per #241 it is NOT sufficient on its own, and per
    # #292 it is a MEAN under jittered gaps rather than an exact cadence. Both
    # channels draw on one per-IP rate, so both carry the same figures (the
    # values themselves are pinned in test_makelab1_production_config_is_wired).
    assert (
        cfg.providers["mapillary"].max_requests_per_minute
        == cfg.providers["mapillary_streets"].max_requests_per_minute
    )
    assert cfg.providers["mapillary"].jitter == cfg.providers["mapillary_streets"].jitter
    assert cfg.publish_enabled
    assert cfg.publish_script.endswith("sync_data_to_server.sh")
    # smtp transport (not "mail"): the local mailer is blocked by the systemd
    # sandbox, so alerts go straight to the campus relay (issue #144).
    assert cfg.alerts.enabled and cfg.alerts.transport == "smtp" and cfg.alerts.recipient
    assert cfg.alerts.smtp_host and cfg.alerts.smtp_from
    # Data/DB live on lab storage (makelab2), not in the web docroot.
    assert "/projects/makeabilitylab/streetscape-tracker" in cfg.db_path
    assert "/cse/web/" not in cfg.db_path and "/cse/web/" not in cfg.data_dir
    # Shared-host resource guard is active in production.
    assert cfg.resource_guard.enabled
    # Nightly driving-plan snapshot (issue #176): on, and archived on lab
    # storage OUTSIDE data/ so the publish rsync never sees it.
    assert cfg.driving_plan.enabled
    assert "/archive/gsv_driving_plan" in cfg.driving_plan.archive_dir
    assert not cfg.driving_plan.archive_dir.startswith(cfg.data_dir)
    # The batch deadline against the unit's TimeoutStartSec is pinned, with its
    # tail, in-flight and margin terms, in tests/test_night_window.py (#389).


def test_run_one_city_honors_connection_limit_override(conn, monkeypatch, tmp_path):
    """The resource guard lowers concurrency by passing a connection_limit
    override, which must reach the subprocess as --connection-limit."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend")
    city = db.resolve_city(conn, cid)
    captured = {}

    def fake_run(cmd, timeout=None, cwd=None, **kwargs):
        captured["cmd"] = cmd

        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(sched.subprocess, "run", fake_run)
    assert sched._run_one_city(
        SchedulerConfig(log_dir=str(tmp_path)), city, date(2026, 7, 1), "gsv", connection_limit=7
    )
    cmd = captured["cmd"]
    assert cmd[cmd.index("--connection-limit") + 1] == "7"


def test_plan_connection_limit_no_pressure_keeps_base():
    # No /proc data (non-Linux, read failure) → never throttle.
    assert plan_connection_limit(50, None, ResourceGuardConfig()) == (50, None)


def test_plan_connection_limit_disabled_is_noop():
    cfg = ResourceGuardConfig(enabled=False)
    starved = SystemPressure(load5=999.0, ncpu=8, mem_available_gb=0.1)
    assert plan_connection_limit(50, starved, cfg) == (50, None)


def test_plan_connection_limit_healthy_box_keeps_base():
    cfg = ResourceGuardConfig()
    healthy = SystemPressure(load5=1.0, ncpu=48, mem_available_gb=100.0)
    assert plan_connection_limit(50, healthy, cfg) == (50, None)


def test_plan_connection_limit_low_memory_drops_to_floor():
    cfg = ResourceGuardConfig(min_available_memory_gb=8.0, min_connection_limit=5)
    tight = SystemPressure(load5=0.0, ncpu=48, mem_available_gb=2.0)
    limit, reason = plan_connection_limit(50, tight, cfg)
    assert limit == 5
    assert "low memory" in reason


def test_plan_connection_limit_high_load_scales_proportionally():
    # ceiling = 0.9 * 10 = 9; load 18 is 2× over → half the base.
    cfg = ResourceGuardConfig(max_load_per_core=0.9, min_connection_limit=5)
    busy = SystemPressure(load5=18.0, ncpu=10, mem_available_gb=64.0)
    limit, reason = plan_connection_limit(50, busy, cfg)
    assert limit == 25  # int(50 * 9 / 18)
    assert "high load" in reason


def test_plan_connection_limit_never_below_floor():
    cfg = ResourceGuardConfig(min_connection_limit=5)
    extreme = SystemPressure(load5=10_000.0, ncpu=8, mem_available_gb=100.0)
    limit, _ = plan_connection_limit(50, extreme, cfg)
    assert limit == 5


def test_plan_connection_limit_no_reason_when_limit_unchanged():
    # base already <= floor: "throttling" can't lower it, so no reason/no-op log.
    cfg = ResourceGuardConfig(min_connection_limit=5)
    starved = SystemPressure(load5=9999.0, ncpu=8, mem_available_gb=0.1)
    assert plan_connection_limit(3, starved, cfg) == (3, None)


def test_read_system_pressure_returns_none_when_proc_unavailable(monkeypatch):
    import builtins

    from streetscape_metadata_tracker import scheduler as sched

    def boom(*a, **k):
        raise OSError("no /proc here")

    monkeypatch.setattr(builtins, "open", boom)
    assert sched.read_system_pressure() is None


def test_config_parses_resource_guard(tmp_path):
    p = tmp_path / "s.toml"
    p.write_text(
        "[resource_guard]\n"
        "enabled = true\n"
        "min_available_memory_gb = 12.0\n"
        "max_load_per_core = 0.5\n"
        "min_connection_limit = 3\n"
    )
    cfg = load_scheduler_config(str(p))
    assert cfg.resource_guard.enabled
    assert cfg.resource_guard.min_available_memory_gb == 12.0
    assert cfg.resource_guard.max_load_per_core == 0.5
    assert cfg.resource_guard.min_connection_limit == 3


def test_config_resource_guard_defaults_on(tmp_path):
    cfg = load_scheduler_config(str(tmp_path / "nope.toml"))
    assert cfg.resource_guard.enabled is True
    assert cfg.resource_guard.min_connection_limit == 5


def test_due_cities_stalest_first(conn):
    a = _register(conn, "Alpha")
    b = _register(conn, "Beta")
    c = _register(conn, "Gamma")
    db.assign_schedule(conn, 90)

    # Beta succeeded long ago; Gamma succeeded recently; Alpha never ran
    conn.execute(
        "UPDATE schedule_state SET last_success_at = '2025-01-01T00:00:00+00:00' WHERE city_id = ?",
        (b,),
    )
    conn.execute(
        "UPDATE schedule_state SET last_success_at = '2026-06-30T00:00:00+00:00' WHERE city_id = ?",
        (c,),
    )
    conn.commit()

    due = db.get_due_cities(
        conn,
        today=date(2026, 7, 2),
        cycle_days=90,
        grace_days=7,
        max_consecutive_failures=5,
        default_membership=True,
    )
    ids = [x.city_id for x in due]
    assert ids[0] == a  # never-run first (NULL last_success)
    assert ids[1] == b  # then stalest
    assert c not in ids  # fresh city not due


def test_disabled_city_never_due(conn):
    cid = _register(conn, "Alpha")
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE cities SET enabled = 0 WHERE city_id = ?", (cid,))
    conn.commit()
    due = db.get_due_cities(
        conn,
        today=date(2026, 7, 2),
        cycle_days=90,
        grace_days=7,
        max_consecutive_failures=5,
        default_membership=True,
    )
    assert due == []


def test_failure_cap_excludes_city(conn):
    cid = _register(conn, "Alpha")
    db.assign_schedule(conn, 90)
    for _ in range(5):
        db.record_attempt(conn, cid, success=False, error="x")
    due = db.get_due_cities(
        conn,
        today=date(2026, 7, 2),
        cycle_days=90,
        grace_days=7,
        max_consecutive_failures=5,
        default_membership=True,
    )
    assert due == []


def test_budget_ledger_defers_second_city_when_first_consumes_budget(conn, monkeypatch):
    """The remaining-budget check reads the LIVE api_usage ledger: after city
    A's run records its requests, city B (same size) no longer fits today and
    is deferred — not run over budget, and not marked as a failure."""
    from streetscape_metadata_tracker import scheduler as sched

    today = date(2026, 7, 2)
    # Each 1000x1000/20 city estimates (50+1)^2 = 2601 requests; a 4000
    # budget fits one such run but not two.
    a = _register(conn, "Alpha", width=1000, height=1000, step=20)
    b = _register(conn, "Beta", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")  # both due
    conn.commit()

    ran = []
    # record_usage: the real pipeline writes what it spent to api_usage, and the
    # remaining-budget check reads that ledger back.
    _stub_collection(sched, monkeypatch, conn, ran, record_usage=True)

    cfg = SchedulerConfig(daily_request_budget=4_000, publish_enabled=False)
    rc = sched.cmd_run_due(cfg, today=today)

    assert len(ran) == 1  # exactly one city fit the budget
    assert rc == 0  # a budget deferral is not a failure
    assert db.get_api_usage(conn, today, "gsv") == 2601  # B never spent requests
    # The deferred city is untouched: still due tomorrow, no failure recorded
    deferred = b if ran == [(a, "gsv")] else a
    row = conn.execute(
        "SELECT consecutive_failures, last_success_at FROM schedule_state "
        "WHERE city_id = ? AND provider = 'gsv'",
        (deferred,),
    ).fetchone()
    assert row["consecutive_failures"] == 0
    assert row["last_success_at"] is None


def test_oversized_city_does_not_starve_queue(conn, monkeypatch):
    """A city whose estimate exceeds the entire daily budget must be
    skipped (not break the loop), so smaller cities behind it still run.
    Regression: 82 real cities have grids too large for any daily budget;
    stalest-first ordering would otherwise block collection forever."""
    from streetscape_metadata_tracker import scheduler as sched

    huge = _register(conn, "Huge", width=200_000, height=200_000, step=20)
    small = _register(conn, "Small", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    # Make Huge the stalest (never run) — both are due
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    cfg = SchedulerConfig(daily_request_budget=10_000, publish_enabled=False)
    rc = sched.cmd_run_due(cfg, today=date(2026, 7, 2))

    ran_cities = [city_id for city_id, _ in ran]
    assert huge not in ran_cities  # skipped: never fits any budget
    assert small in ran_cities  # not starved by the huge city ahead of it
    assert rc == 0


def test_run_due_pairs_providers_per_city(conn, monkeypatch):
    """A city due for both providers runs both back-to-back with the same
    run date, each within its own budget ledger and failure tracking."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.scheduler import ProviderConfig

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)

    ran = []
    _stub_collection(
        sched, monkeypatch, conn, ran, outcome=lambda city, provider: provider == "gsv"
    )

    cfg = SchedulerConfig(
        publish_enabled=False,
        providers={
            "gsv": ProviderConfig(daily_request_budget=10_000),
            "mapillary": ProviderConfig(daily_request_budget=1_000),
        },
    )
    rc = sched.cmd_run_due(cfg, today=date(2026, 7, 2))

    assert ran == [(cid, "gsv"), (cid, "mapillary")]  # paired, gsv first
    assert rc == 1  # the (simulated) mapillary failure surfaces in the exit code

    # Success/failure recorded independently per provider
    rows = {
        r["provider"]: r
        for r in conn.execute(
            "SELECT provider, last_success_at, consecutive_failures "
            "FROM schedule_state WHERE city_id = ?",
            (cid,),
        )
    }
    assert rows["gsv"]["last_success_at"] is not None
    assert rows["gsv"]["consecutive_failures"] == 0
    assert rows["mapillary"]["last_success_at"] is None
    assert rows["mapillary"]["consecutive_failures"] == 1


def test_run_due_provider_budgets_are_independent(conn, monkeypatch):
    """Exhausting one provider's budget must not block the other."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.scheduler import ProviderConfig

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    today = date(2026, 7, 2)  # pinned; must match the cmd_run_due call below
    # gsv's ledger is already full for today; mapillary's is untouched
    db.add_api_usage(conn, today, 10_000, provider="gsv")

    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    cfg = SchedulerConfig(
        publish_enabled=False,
        providers={
            "gsv": ProviderConfig(daily_request_budget=10_000),
            "mapillary": ProviderConfig(daily_request_budget=1_000),
        },
    )
    sched.cmd_run_due(cfg, today=date(2026, 7, 2))

    assert ran == [(cid, "mapillary")]  # gsv deferred, mapillary still ran


# ---------------------------------------------------------------------------
# run-due --provider / --limit (issue #214): the on-demand catch-up path.
#
# The point of routing a bulk Mapillary catch-up through the scheduler rather
# than a script is that it inherits the budget ledger, the host lock, the
# breaker, failure counting and the publish tail — the detached script that had
# none of those is what got this host per-IP banned on 2026-08-14.
# ---------------------------------------------------------------------------


def _mly_cfg(**overrides):
    """gsv + mapillary both enabled, budgets generous enough not to interfere."""
    base = dict(
        publish_enabled=False,
        providers={
            "gsv": ProviderConfig(daily_request_budget=10_000_000),
            "mapillary": ProviderConfig(daily_request_budget=10_000),
        },
    )
    base.update(overrides)
    return SchedulerConfig(**base)


def test_run_due_parses_the_provider_filter():
    """--provider is repeatable and collects into args.providers; absent, it is
    None (which means "every enabled channel", not "no channels")."""
    args = build_parser().parse_args(
        ["run-due", "--provider", "mapillary", "--provider", "mapillary_streets", "--limit", "40"]
    )
    assert args.providers == ["mapillary", "mapillary_streets"]
    assert args.limit == 40
    assert build_parser().parse_args(["run-due"]).providers is None


def test_provider_filter_runs_only_the_named_channel(conn, monkeypatch):
    """The whole mechanism is _collect_due's filter: a channel left out of
    providers_for_city is never priced, budgeted or launched."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=["mapillary"])

    assert ran == [(cid, "mapillary")]  # gsv enabled but not requested
    assert rc == 0
    # ...and gsv's schedule_state is untouched, so it stays due for the nightly
    # batch. A catch-up must not consume another channel's turn.
    row = conn.execute(
        "SELECT last_success_at FROM schedule_state WHERE city_id = ? AND provider = 'gsv'",
        (cid,),
    ).fetchone()
    assert row["last_success_at"] is None


def test_provider_filter_accepts_a_comma_list(conn, monkeypatch):
    """`--provider a,b` is what an operator types; it must mean the same as the
    repeated form, and the result keeps the canonical gsv-first ordering rather
    than the order given on the command line."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=["mapillary,gsv"])

    assert ran == [(cid, "gsv"), (cid, "mapillary")]


def test_provider_filter_rejects_an_unknown_channel(conn, monkeypatch):
    """A typo exits USAGE_EXIT_CODE WITHOUT opening the catalog. Returning (not
    raising) is deliberate: main()'s run-due branch emails an alert on an
    exception, and an operator typo is not a nightly crash."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=["mapilary"])

    assert rc == sched.USAGE_EXIT_CODE
    assert connected == []


def test_provider_filter_rejects_a_disabled_channel(conn, monkeypatch):
    """The prod-shaped case: while the Mapillary channels are switched off after
    a per-IP block, `--provider mapillary` must say so rather than run a zero-due
    night — which would still fire the publish tail and read as a success."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)

    cfg = _mly_cfg(
        providers={
            "gsv": ProviderConfig(daily_request_budget=10_000_000),
            "mapillary": ProviderConfig(enabled=False, daily_request_budget=10_000),
        }
    )
    rc = sched.cmd_run_due(cfg, today=date(2026, 7, 2), requested_providers=["mapillary"])

    assert rc == sched.USAGE_EXIT_CODE
    assert connected == []


@pytest.mark.parametrize("value", ["", ",", "  ,  "])
def test_provider_filter_rejects_a_value_naming_no_channel(conn, monkeypatch, value):
    """
    `--provider ""` and `--provider ,` both parse (argparse takes any string) and
    both name nothing. They must be refused for the same reason a typo is: an
    empty channel list is a zero-due night that still runs the whole publish tail
    and exits 0.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=[value])

    assert rc == sched.USAGE_EXIT_CODE
    assert connected == []


# ── A second run-due on a GSV key (issue #412) ───────────────────────────────

# Bound at import, BEFORE conftest's autouse fixture replaces the scheduler's
# bindings for every test: the detector's own tests need the real functions.
_REAL_SCAN = _sched._scan_run_due_processes
_REAL_IS_NIGHTLY = _sched._is_nightly_unit

# The nightly's command line is READ from the unit file it runs from, with %h
# substituted as systemd would, never hand-copied: a copy is what lets the unit
# change while every test here keeps matching the old line.
_NIGHTLY_UNIT_PATH = Path(_PROJECT_ROOT, "deploy", "systemd", _sched.NIGHTLY_UNIT)
_UNIT_HOME = "/homes/gws/jonf"


def _nightly_exec_start() -> str:
    text = _NIGHTLY_UNIT_PATH.read_text()
    (line,) = re.findall(r"^ExecStart=(.+)$", text, re.M)
    return line.replace("%h", _UNIT_HOME)


_NIGHTLY_ARGS = _nightly_exec_start()
_PY = _NIGHTLY_ARGS.split()[0]
_HAND = f"{_PY} -m streetscape_metadata_tracker.scheduler run-due"


def _proc(pid, args):
    return _sched.RunDueProcess(pid=pid, args=args, argv=tuple(_sched._split_ps_args(args)))


def _others(monkeypatch, *procs):
    """Make the scan report these (pid, args) processes; returns the ask counter."""
    asked = []
    found = [_proc(pid, args) for pid, args in procs]
    monkeypatch.setattr(_sched, "_scan_run_due_processes", lambda: asked.append(1) or found)
    return asked


@pytest.mark.parametrize("requested", [None, ["gsv"], ["mapillary,gsv"]])
def test_a_hand_gsv_run_due_is_refused_beside_the_nightly(conn, monkeypatch, requested):
    """
    Two processes on one GSV key present ~96,000/min against a 60,000/min
    quota, and nothing else serializes GSV across processes. Covers the GSV
    channel named explicitly and reached through the default channel set; the
    refusal precedes the catalog, so nothing is launched OR written.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)
    _others(monkeypatch, (4242, _NIGHTLY_ARGS))

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=requested)

    assert rc == sched.USAGE_EXIT_CODE
    assert ran == []
    assert connected == []


def test_the_gsv_refusal_names_the_other_process_and_the_shared_key(conn, monkeypatch, caplog):
    """The operator has to be able to act on it: which process, which key."""
    from streetscape_metadata_tracker import scheduler as sched

    _others(monkeypatch, (4242, _NIGHTLY_ARGS))
    with caplog.at_level(logging.ERROR):
        sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=["gsv"])

    assert "pid 4242 (shared key: gsv)" in caplog.text
    assert "scheduler.makelab1.toml run-due" in caplog.text
    assert "--force" in caplog.text
    # The other run-due may be past its GSV lanes already; the operator is
    # told where to look and what to do then, not just to wait ~12 h.
    assert "may already be past its GSV channels" in caplog.text
    assert "still on gsv/gsv_streets" in caplog.text
    assert "re-run with --force" in caplog.text


def test_a_refused_run_due_says_it_was_not_identified_as_the_nightly(
    conn, monkeypatch, tmp_path, caplog
):
    """
    A misidentified NIGHTLY is refused like a hand run and loses the night, so
    the refusal must explain itself: it says the process was not identified as
    the nightly unit, and prints both signals as read.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cgroup = tmp_path / "cgroup"
    cgroup.write_text("0::/user.slice/user-1000.slice/session-7.scope\n")
    monkeypatch.setattr(sched, "_PROC_CGROUP", str(cgroup))
    monkeypatch.delenv(sched.NIGHTLY_ENV_VAR, raising=False)
    _others(monkeypatch, (4242, _NIGHTLY_ARGS))
    with caplog.at_level(logging.ERROR):
        rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=["gsv"])

    assert rc == sched.USAGE_EXIT_CODE
    assert f"NOT identified as the nightly unit ({sched.NIGHTLY_UNIT})" in caplog.text
    assert f"{sched.NIGHTLY_ENV_VAR}=None" in caplog.text
    assert "/user.slice/user-1000.slice/session-7.scope" in caplog.text


def test_the_nightly_evidence_names_an_unreadable_cgroup(monkeypatch, tmp_path):
    """No /proc (or a permission error) is shown as the OSError, not as silence."""
    monkeypatch.setattr(_sched, "_PROC_CGROUP", str(tmp_path / "missing"))
    monkeypatch.setenv(_sched.NIGHTLY_ENV_VAR, "0")
    is_nightly, evidence = _sched._nightly_unit_signals()
    assert is_nightly is False
    assert f"{_sched.NIGHTLY_ENV_VAR}='0'" in evidence
    assert "unreadable" in evidence and "No such file" in evidence


def test_force_runs_a_hand_gsv_run_due_past_an_overlap(conn, monkeypatch):
    """--force is the way past a `ps` match known not to be collecting."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)
    _others(monkeypatch, (4242, _NIGHTLY_ARGS))

    rc = sched.cmd_run_due(
        _mly_cfg(), today=date(2026, 7, 2), requested_providers=["gsv"], force=True
    )

    assert rc == 0
    assert ran == [(cid, "gsv")]


def test_the_nightly_is_never_refused_and_alerts_instead(conn, monkeypatch):
    """
    THE acceptance criterion: refusing the nightly would lose every channel's
    night to protect one key. It proceeds on all channels, and the overlap it
    cannot prevent goes to [alerts], naming the other process so someone can
    stop it.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)
    _others(monkeypatch, (5151, f"{_HAND} --provider gsv --limit 40"))
    monkeypatch.setattr(sched, "_is_nightly_unit", lambda: True)
    sent = []
    monkeypatch.setattr(
        sched, "send_alert", lambda cfg, subject, body: sent.append((subject, body))
    )

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2))

    assert rc == 0
    assert ran == [(cid, "gsv"), (cid, "mapillary")]
    overlap = [(s, b) for s, b in sent if "overlaps another GSV run" in s]
    assert len(overlap) == 1
    assert "pid 5151 (shared key: gsv)" in overlap[0][1]
    assert "--provider gsv --limit 40" in overlap[0][1]


def test_a_mapillary_catch_up_never_reads_ps(conn, monkeypatch):
    """
    host_lock already serializes the per-IP hosts, so refusing here would block
    the supported catch-up path (#214) for nothing. The scan must not even be
    ASKED: a run holding no GSV key has no reason to read `ps`.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)
    asked = _others(monkeypatch, (4242, _NIGHTLY_ARGS))

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=["mapillary"])

    assert rc == 0
    assert ran == [(cid, "mapillary")]
    assert asked == []


def test_a_gsv_run_due_with_no_other_run_due_proceeds(conn, monkeypatch):
    """With the scan empty, a bare run-due asks it and collects every channel."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)
    asked = _others(monkeypatch)

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2))

    assert rc == 0
    assert ran == [(cid, "gsv"), (cid, "mapillary")]
    assert asked == [1]


def test_a_gsv_dry_run_is_never_checked(conn, monkeypatch):
    """A preview collects nothing, so it spends no quota; it is how an operator
    sizes a catch-up mid-batch, and refusing it would only hide the answer."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    asked = _others(monkeypatch, (4242, _NIGHTLY_ARGS))

    rc = sched.cmd_run_due(
        _mly_cfg(), today=date(2026, 7, 2), requested_providers=["gsv"], dry_run=True
    )

    assert rc == 0
    assert asked == []


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(f"{_HAND} --provider mapillary --limit 5", id="mapillary-only"),
        pytest.param(f"{_HAND} --provider=gsv_streets", id="other-gsv-key"),
        pytest.param(f"{_HAND} --dry-run", id="dry-run"),
        pytest.param(f"{_HAND} --provider kartaview,panoramax", id="comma-no-gsv"),
    ],
)
def test_a_hand_gsv_run_is_not_refused_without_a_shared_key(conn, monkeypatch, other):
    """
    Only a real GSV-key intersection refuses. gsv and gsv_streets are separate
    keys in separate projects, a dry run holds none, and a per-IP catch-up
    holds none -- refusing on any of these would block work for nothing.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)
    _others(monkeypatch, (4242, other))

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=["gsv"])

    assert rc == 0
    assert ran == [(cid, "gsv")]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        pytest.param(["run-due"], {"gsv", "mapillary"}, id="bare-is-the-default-set"),
        pytest.param(["run-due", "--provider", "gsv"], {"gsv"}, id="space"),
        pytest.param(["run-due", "--provider=gsv_streets"], {"gsv_streets"}, id="equals"),
        pytest.param(
            ["run-due", "--provider", "mapillary", "--provider=gsv"],
            {"mapillary", "gsv"},
            id="repeated",
        ),
        pytest.param(["run-due", "--provider", "gsv, mapillary"], {"gsv", "mapillary"}, id="comma"),
        pytest.param(["run-due", "--provider", "gsv", "--dry-run"], set(), id="dry-run"),
    ],
)
def test_another_run_dues_channels_are_read_from_its_argv(argv, expected):
    assert _sched._run_due_collecting_channels(argv, ["gsv", "mapillary"]) == expected


def test_both_gsv_keys_are_guarded_and_no_other_channel_is():
    """gsv_streets spends its OWN key, and a hand walk overlapping the nightly
    walk oversubscribes that key exactly as the grid channel does. Every other
    channel has a per-IP host lock (CHANNEL_HOSTS) instead."""
    assert _sched.GSV_KEY_CHANNELS == {"gsv", "gsv_streets"}
    assert _sched.GSV_KEY_CHANNELS <= set(_sched.CHANNEL_HOSTS)
    for channel in sorted(set(_sched.CHANNEL_HOSTS) - _sched.GSV_KEY_CHANNELS):
        assert _sched.CHANNEL_HOSTS[channel], f"{channel} has no host lock and no GSV guard"


def test_the_overlap_is_reported_per_key(monkeypatch):
    """A gsv_streets hand walk beside the bare nightly shares gsv_streets only."""
    cfg = _mly_cfg(
        providers={
            "gsv": ProviderConfig(daily_request_budget=10_000_000),
            "gsv_streets": ProviderConfig(daily_request_budget=10_000_000),
        }
    )
    _others(monkeypatch, (4242, _NIGHTLY_ARGS), (5151, f"{_HAND} --provider gsv"))

    overlaps = _sched._gsv_key_overlaps(cfg, ["gsv_streets", "mapillary_streets"])

    assert [(proc.pid, shared) for proc, shared in overlaps] == [(4242, ["gsv_streets"])]


@pytest.mark.parametrize("command", ["run-due", "assess-city"])
def test_force_reaches_its_command(monkeypatch, command):
    """The flag is only worth anything if main() forwards it."""
    cfg = _mly_cfg()
    monkeypatch.setattr(_sched, "load_scheduler_config", lambda path: cfg)
    monkeypatch.setattr(_sched, "setup_logging", lambda cfg, verbose=False: None)
    seen = []
    target = "cmd_run_due" if command == "run-due" else "cmd_assess_city"
    monkeypatch.setattr(_sched, target, lambda cfg, *a, **kw: seen.append(kw) or 0)
    base = [command] if command == "run-due" else [command, "Bend, OR"]

    for extra, expected in (([], False), (["--force"], True)):
        monkeypatch.setattr(_sched.sys, "argv", ["scheduler", "--config", "x.toml", *base, *extra])
        assert _sched.main() == 0
        assert seen[-1]["force"] is expected


def _fake_ps(monkeypatch, rows):
    """rows: (pid, ppid, args). Returns the argv the scan called ps with."""
    out = "".join(f"{pid:>7} {ppid:>7} {args}\n" for pid, ppid, args in rows)
    calls = []

    def run(cmd, *a, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(_sched.subprocess, "run", run)
    return calls


def test_the_scan_matches_only_real_run_due_processes(monkeypatch):
    """
    Every line here but 4242, 4244 and 58 must be ignored. The substring test
    this replaced matched a pgrep loop, a tail of a log named after the
    subcommand, a pytest `-k run-due`, a wrapper AND its child (one batch
    counted twice), and its own ancestors. `timer-status` never held `run-due`
    at all, so it pins only "another subcommand"; the `--config run-due.toml
    status` line is the one that tells a token from a substring of the argv.
    """
    me, parent = os.getpid(), os.getppid()
    calls = _fake_ps(
        monkeypatch,
        [
            # this process, its parent (a python run-due), and a grand-parent
            # wrapper that is itself a python run-due line: ancestors, not batches
            (me, parent, _HAND + " --provider gsv"),
            (parent, 900, _HAND + " --provider gsv"),
            (900, 1, _HAND + " --provider gsv_streets"),
            (4242, 1, _NIGHTLY_ARGS),
            (4243, 4242, f"{_PY} streetscape_tracker.py Bend --provider gsv"),
            # a macOS framework build re-execs as a capitalized `Python`
            (
                4244,
                1,
                "/opt/x/Python.app/Contents/MacOS/Python -m "
                + _sched.SCHEDULER_MODULE
                + " run-due",
            ),
            (
                51,
                1,
                f"{_PY} -m streetscape_metadata_tracker.scheduler --config x timer-status --rearm",
            ),
            (
                59,
                1,
                f"{_PY} -m streetscape_metadata_tracker.scheduler --config run-due.toml status",
            ),
            (52, 1, "tail -f logs/run-due.log"),
            (53, 1, "bash -c while pgrep -af '[s]cheduler .*run-due'; do sleep 60; done"),
            (54, 1, "pgrep -af scheduler .*run-due"),
            (55, 1, f"{_PY} -m pytest tests -k run-due"),
            (56, 1, f"{_PY} -m streetscape_street_analyzer.collect run-due"),
            (57, 1, f"timeout 3h {_HAND} --provider mapillary"),
            (58, 57, f"{_HAND} --provider mapillary"),
        ],
    )

    found = _REAL_SCAN()

    assert [p.pid for p in found] == [4242, 4244, 58]
    assert calls[0][:3] == ["ps", "-ww", "-e"], "ww keeps a long line's --provider flags"


def test_the_overlap_ignores_dry_runs_and_other_providers(monkeypatch):
    """The scan finds every run-due; the overlap keeps only a shared GSV key."""
    _fake_ps(
        monkeypatch,
        [
            (4242, 1, _NIGHTLY_ARGS),
            (61, 1, f"{_HAND} --dry-run"),
            (62, 1, f"{_HAND} --provider mapillary --limit 5"),
            (63, 1, f"{_HAND} --provider=gsv_streets"),
        ],
    )
    monkeypatch.setattr(_sched, "_scan_run_due_processes", _REAL_SCAN)

    overlaps = _sched._gsv_key_overlaps(_mly_cfg(), ["gsv"])

    assert [(proc.pid, shared) for proc, shared in overlaps] == [(4242, ["gsv"])]


def test_the_scan_never_reports_this_process_or_its_ancestors(monkeypatch):
    """The nightly with nothing else running sees an empty list."""
    me, parent = os.getpid(), os.getppid()
    _fake_ps(
        monkeypatch,
        [(me, parent, _NIGHTLY_ARGS), (parent, 1, "/usr/lib/systemd/systemd --user")],
    )
    assert _REAL_SCAN() == []


def test_the_scan_reads_a_run_due_whose_argv_holds_apostrophes(monkeypatch):
    """
    ps quotes nothing, so a quote in a path or a city is literal. shlex read
    two apostrophes as one quoted span and swallowed the `run-due` token
    between them, so this live GSV batch went undetected.
    """
    args = (
        f"{_PY} -m streetscape_metadata_tracker.scheduler --config /homes/o'neil/c.toml "
        "run-due --city Coeur d'Alene, Idaho --provider gsv"
    )
    _fake_ps(monkeypatch, [(4242, 1, args)])
    monkeypatch.setattr(_sched, "_scan_run_due_processes", _REAL_SCAN)

    overlaps = _sched._gsv_key_overlaps(_mly_cfg(), ["gsv"])

    assert [(proc.pid, shared) for proc, shared in overlaps] == [(4242, ["gsv"])]


def test_the_scan_survives_an_argv_that_is_not_utf8(monkeypatch):
    """
    Any process's argv may hold bytes that are not UTF-8, and strict decoding
    raised UnicodeDecodeError out of the nightly's pre-flight. Run through the
    REAL subprocess.run (only the command is swapped), so the decoding
    arguments the scan passes are what is exercised; the batch on the next
    line must still be found, not dropped by a fail-open.
    """
    import sys as _sys

    real_run = subprocess.run
    payload = (
        b"     70      1 /usr/bin/caf\xe9 --x\n   4242      1 " + _NIGHTLY_ARGS.encode() + b"\n"
    )
    script = f"import sys; sys.stdout.buffer.write({payload!r})"

    def run(cmd, *a, **kw):
        return real_run([_sys.executable, "-c", script], *a, **kw)

    monkeypatch.setattr(_sched.subprocess, "run", run)
    assert [p.pid for p in _REAL_SCAN()] == [4242]


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["run-due", "--prov", "gsv"], id="provider"),
        pytest.param(["run-due", "--provider", "mapillary", "--dry"], id="dry-run"),
        pytest.param(["run-due", "--prov=gsv"], id="provider-equals"),
    ],
)
def test_run_due_refuses_an_abbreviated_option(argv):
    """
    The GSV-key guard reads another run-due's --provider and --dry-run from
    its argv by exact token. argparse would otherwise accept `--prov gsv`, and
    that live process would read as collecting the default set (or `--dry` as
    collecting at all) -- so run-due refuses abbreviations outright.
    """
    with pytest.raises(SystemExit) as exc:
        _sched.build_parser().parse_args(argv)
    assert exc.value.code == 2


def test_run_due_still_accepts_its_full_option_spellings():
    args = _sched.build_parser().parse_args(
        ["--config", "x.toml", "run-due", "--provider=gsv", "--provider", "mapillary", "--dry-run"]
    )
    assert args.providers == ["gsv", "mapillary"] and args.dry_run is True


def test_the_nightly_unit_file_is_what_the_guard_identifies():
    """
    NIGHTLY_UNIT names a real unit file, that unit's own ExecStart is a run-due
    the scan matches (a unit whose command line the scan cannot see would let
    a hand run start beside it unrefused), and the unit sets the environment
    signal that identifies it as the nightly.
    """
    assert _NIGHTLY_UNIT_PATH.is_file()
    assert _sched._is_run_due_argv(_sched._split_ps_args(_nightly_exec_start()))
    unit = _NIGHTLY_UNIT_PATH.read_text()
    assert re.search(rf"^Environment={_sched.NIGHTLY_ENV_VAR}=1$", unit, re.M)


def test_the_scan_fails_open_when_ps_is_unavailable(monkeypatch):
    """An advisory check must never fail the work it speaks for."""

    def no_ps(*a, **kw):
        raise FileNotFoundError("ps")

    monkeypatch.setattr(_sched.subprocess, "run", no_ps)
    assert _REAL_SCAN() == []


def test_run_due_in_flight_is_a_view_over_the_scan(monkeypatch):
    """import-bundle and the scripts keep their contract: any run-due counts."""
    _others(monkeypatch, (61, f"{_HAND} --dry-run"))
    assert _sched._run_due_in_flight() == f"pid 61: {_HAND} --dry-run"
    _others(monkeypatch)
    assert _sched._run_due_in_flight() is None


@pytest.mark.skipif(shutil.which("ps") is None, reason="needs a real ps")
def test_the_real_scan_finds_a_real_run_due_shaped_process():
    """
    End to end against the real process table: a sleeping python whose argv
    carries the scheduler module and the subcommand must be reported by pid.
    The fake-ps tests cannot see a ps whose flags or columns differ by platform.
    """
    import sys as _sys

    child = subprocess.Popen(
        [
            _sys.executable,
            "-c",
            "import time; time.sleep(60)",
            "-m",
            "streetscape_metadata_tracker.scheduler",
            "--config",
            "x.toml",
            "run-due",
            "--provider",
            "gsv",
        ]
    )
    try:
        deadline = time.monotonic() + 10
        pids: list[int] = []
        while time.monotonic() < deadline:
            pids = [p.pid for p in _REAL_SCAN()]
            if child.pid in pids:
                break
            time.sleep(0.1)
        assert child.pid in pids
        assert os.getpid() not in pids
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/streetscape-tracker.service\n",
            True,
            id="the-nightly-unit",
        ),
        pytest.param(
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/streetscape-prefreeze.service\n",
            False,
            id="another-unit",
        ),
        pytest.param(
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/run-u42.service\n",
            False,
            id="systemd-run-hand-catch-up",
        ),
        pytest.param("0::/user.slice/user-1000.slice/session-7.scope\n", False, id="ssh-shell"),
        # The OnFailure notify instance carries the nightly's name inside its
        # own: only a path-component SUFFIX match tells the two apart.
        pytest.param(
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
            "streetscape-tracker-notify@streetscape-tracker.service.service\n",
            False,
            id="the-notify-unit",
        ),
    ],
)
def test_the_nightly_is_identified_by_its_cgroup(monkeypatch, tmp_path, content, expected):
    path = tmp_path / "cgroup"
    path.write_text(content)
    monkeypatch.setattr(_sched, "_PROC_CGROUP", str(path))
    monkeypatch.delenv(_sched.NIGHTLY_ENV_VAR, raising=False)
    assert _REAL_IS_NIGHTLY() is expected


def test_no_proc_is_never_the_nightly(monkeypatch, tmp_path):
    """macOS has no /proc: fail closed to "not nightly", i.e. the hand-run path."""
    monkeypatch.setattr(_sched, "_PROC_CGROUP", str(tmp_path / "missing"))
    monkeypatch.delenv(_sched.NIGHTLY_ENV_VAR, raising=False)
    assert _REAL_IS_NIGHTLY() is False


@pytest.mark.parametrize(("value", "expected"), [("1", True), ("0", False), ("", False)])
def test_the_nightly_is_identified_by_its_environment_alone(monkeypatch, tmp_path, value, expected):
    """
    The second, independent signal: the unit sets STREETSCAPE_NIGHTLY=1, so a
    cgroup layout nobody verified on prod (here: none at all) cannot by itself
    refuse the night.
    """
    monkeypatch.setattr(_sched, "_PROC_CGROUP", str(tmp_path / "missing"))
    monkeypatch.setenv(_sched.NIGHTLY_ENV_VAR, value)
    assert _REAL_IS_NIGHTLY() is expected


def test_select_providers_never_hands_back_a_none_sentinel():
    """
    A rejected channel must raise, not return None — because None means the
    OPPOSITE thing one call away: _collect_due's `providers` used to default to
    None-means-every-enabled-channel. Forwarding an error sentinel into that would
    turn `--provider mapilary` from a refusal into a full unfiltered night, GSV
    included. The signature check is half the guard: no fail-open default exists
    for a future caller to hit.
    """
    import inspect

    from streetscape_metadata_tracker import scheduler as sched

    with pytest.raises(sched._UsageError):
        sched._select_providers(_mly_cfg(), ["nope"])

    providers_param = inspect.signature(sched._collect_due).parameters["providers"]
    assert providers_param.default is inspect.Parameter.empty, (
        "_collect_due must require an explicit channel list; a None default "
        "silently means 'every channel' and fails open"
    )


def test_usage_exit_code_is_distinct_from_every_other_status():
    """
    Exit statuses are an interface for whatever wraps the on-demand catch-up, so
    the usage code has to be its own number. 2 is taken twice over (argparse's
    parse errors and main()'s unknown-subcommand catch-all), and 0/1 are the
    night's own verdicts.
    """
    from streetscape_metadata_tracker import download_common
    from streetscape_metadata_tracker import scheduler as sched

    assert sched.USAGE_EXIT_CODE == 64  # sysexits.h EX_USAGE
    assert sched.USAGE_EXIT_CODE not in {0, 1, 2}
    assert sched.USAGE_EXIT_CODE not in set(download_common.HOST_EXIT_CODES.values())
    assert sched.USAGE_EXIT_CODE not in set(download_common.HOST_BUSY_EXIT_CODES.values())


@pytest.mark.parametrize("bad", [0, -1])
def test_limit_below_one_is_refused_rather_than_collecting_nothing(conn, monkeypatch, bad):
    """
    `--limit 0`/`-1` used to make `processed >= max_cities` true on the first
    iteration: zero cities, no publish, exit 0. That is the same "a night that did
    nothing reads as a success" failure the channel check refuses, reached through
    the sibling flag — so it is refused before the catalog is even opened.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), limit=bad)

    assert rc == sched.USAGE_EXIT_CODE
    assert connected == []


def test_limit_overrides_the_daily_city_cap(conn, monkeypatch):
    """An explicit --limit IS the cap for that run. Without this the config's
    max_cities_per_day silently wins and `--limit 40` quietly does 20, which
    leaves a Mapillary catch-up at the nightly cap's ~61 nights per pass rather
    than the ~5 the daily budget allows."""
    from streetscape_metadata_tracker import scheduler as sched

    for i in range(5):
        _register(conn, f"City{i}", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    rc = sched.cmd_run_due(
        _mly_cfg(max_cities_per_day=2),
        today=date(2026, 7, 2),
        limit=5,
        requested_providers=["mapillary"],
    )

    assert len(ran) == 5
    assert rc == 0


def test_limit_reaches_n_cities_even_when_candidates_are_skipped(conn, monkeypatch):
    """
    THE regression this flag exists to prevent, one layer down. `--limit N` used
    to also slice the *candidate* list to N — but the loop's cap counts cities it
    actually PROCESSED, and a candidate can be skipped without processing (budget
    guard, host breaker, busy lock). So the loop ran out of list below N and
    reported a clean night: `--limit 40` quietly doing 30 again.

    Here two of the five candidates can never fit any budget, so a pre-truncated
    list of 3 would collect 1. The loop must instead walk past them and reach 3.

    DRIVEN ON gsv, AND THAT IS THE POINT OF THE CHANNEL CHOICE. The skip this
    test needs is the `est > budget` permanent one, and since #318 that arm no
    longer applies to Mapillary: a resumable channel launches an over-budget
    city CAPPED rather than skipping it, so on mapillary all five candidates now
    process and there is nothing to walk past. gsv is all-or-nothing -- a partial
    grid is not a run -- so it still produces a candidate the loop must step over
    without counting, which is the shape this regression lives in.
    """
    from streetscape_metadata_tracker import scheduler as sched

    # Interleave unfittable cities among fittable ones, and make the unfittable
    # pair the stalest so stalest-first ordering puts them at the front.
    ids = []
    for i in range(5):
        oversized = i in (0, 1)
        ids.append(
            _register(
                conn,
                f"City{i}",
                width=400_000 if oversized else 1000,
                height=400_000 if oversized else 1000,
                step=20,
            )
        )
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    rc = sched.cmd_run_due(
        _mly_cfg(
            max_cities_per_day=2,
            providers={
                # Sized so the two 400 km grids cannot fit it and the three
                # 1 km ones can, which is what makes the first two skips.
                "gsv": ProviderConfig(daily_request_budget=10_000_000),
                "mapillary": ProviderConfig(daily_request_budget=10_000),
            },
        ),
        today=date(2026, 7, 2),
        limit=3,
        requested_providers=["gsv"],
    )

    assert [city_id for city_id, _ in ran] == ids[2:5], (
        "the two over-budget candidates must be walked past, not counted against "
        "--limit; pre-slicing the candidate list is what made this collect 1"
    )
    assert rc == 0


def test_limit_still_respects_the_daily_request_budget(conn, monkeypatch):
    """
    The safety property that makes overriding the city cap acceptable: a widened
    run is still bounded by the channel's daily budget ledger, which is the whole
    reason a catch-up goes through the scheduler instead of a script.

    HOW that bound is enforced changed in #318 and the property got TIGHTER, not
    looser. Mapillary used to skip the city that did not fit the remainder, so a
    night stopped somewhere under its budget -- here at 3.0 of 3.5 cities' worth,
    with the last half-city's allowance simply unspent. It is resumable now, so
    the fourth city launches with that remainder as its cap, pauses, and finishes
    tomorrow: the night spends its budget EXACTLY, and the city that used to be
    skipped is collected. The fifth is still refused, because what is left after
    that cannot fund one tile's retries.
    """
    from streetscape_metadata_tracker import scheduler as sched

    ids = [_register(conn, f"City{i}", width=40_000, height=40_000, step=20) for i in range(10)]
    ran = []
    # record_usage is what makes this test mean anything: without the ledger
    # write, `used + est > budget` never trips and the guard is never exercised.
    _stub_collection(sched, monkeypatch, conn, ran, record_usage=True)

    # Size the budget to fit exactly three of these cities. Read the estimate back
    # rather than hard-coding it: a z14 tile count depends on the grid's latitude,
    # so a literal would pin this test to the fixture's coordinates.
    per_city = sched.estimate_requests(db.resolve_city(conn, ids[0]), "mapillary", conn=conn)
    budget = 3 * per_city + per_city // 2
    cfg = _mly_cfg(
        max_cities_per_day=100,
        providers={
            "gsv": ProviderConfig(daily_request_budget=10_000_000),
            "mapillary": ProviderConfig(daily_request_budget=budget),
        },
    )
    rc = sched.cmd_run_due(
        cfg, today=date(2026, 7, 2), limit=100, requested_providers=["mapillary"]
    )

    assert len(ran) == 4, "the city that does not fit the remainder is capped, not skipped"
    spent = db.get_api_usage(conn, date(2026, 7, 2), "mapillary")
    assert spent == budget, "three whole cities plus the remainder the fourth was capped at"
    # The budget, not the city list, is what stopped it: a FIFTH city had nothing
    # left to be capped at, and there were six more candidates waiting.
    assert spent + per_city > budget
    assert len(ids) == 10
    assert rc == 0  # a budget deferral is not a failure
    # The budget-deferred cities recorded no failure, so they stay due and lead
    # tomorrow's stalest-first queue (the #208 posture, unchanged by --limit).
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM schedule_state WHERE provider = 'mapillary' "
            "AND consecutive_failures > 0"
        ).fetchone()[0]
        == 0
    )


def test_limit_below_the_cap_still_narrows(conn, monkeypatch):
    """The pre-#214 meaning of --limit is unchanged: it may narrow as well as
    widen, so `--limit 1` is still a one-city smoke test — and it must not pause
    for sleep_between_cities_s afterwards, now that the candidate list is no
    longer truncated to the limit."""
    from streetscape_metadata_tracker import scheduler as sched

    for i in range(5):
        _register(conn, f"City{i}", width=1000, height=1000, step=20)
    ran, slept = [], []
    _stub_collection(sched, monkeypatch, conn, ran, slept=slept)

    sched.cmd_run_due(
        _mly_cfg(max_cities_per_day=20),
        today=date(2026, 7, 2),
        limit=1,
        requested_providers=["mapillary"],
    )

    assert len(ran) == 1
    assert slept == [], "a capped run must not sleep after the last city it will run"


def test_the_inter_city_pause_is_the_configured_one_and_not_a_constant(conn, monkeypatch):
    """
    Issue #306 cut `sleep_between_cities_s` from 60 s to 5 s, and the only way
    that lands is if the loop reads the config rather than a literal.

    Asserted against a value that is neither the new default nor the old one, so
    a call site that hard-codes either passes nothing here. This is the same
    failure shape as every other pass-through in this file: a knob pinned only
    at its default lets the code ignore the knob.

    The count matters as much as the value — one pause per gap, not per channel
    — so this runs TWO channels over two cities. One channel could not tell the
    two placements apart by more than the trailing-sleep suppression; with two,
    a sleep moved inside `_run_city_channels` is four rather than one, which is
    the multiplication that quietly turns a 5 s settle time into a 20 s one on a
    four-channel night.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    _register(conn, "Cody", width=1000, height=1000, step=20)
    ran, slept = [], []
    _stub_collection(sched, monkeypatch, conn, ran, slept=slept)

    sched.cmd_run_due(
        _mly_cfg(sleep_between_cities_s=7),
        today=date(2026, 7, 2),
        requested_providers=["gsv", "mapillary"],
    )

    assert len(ran) == 4, "two cities x two channels, so a per-channel sleep has room to show"
    assert slept == [7], "one configured pause per city GAP, and the config's value"


def test_the_inter_city_pause_defaults_to_a_settle_time_not_a_rate_limiter(tmp_path):
    """
    5 s in both places a default can come from, and both are asserted because
    they disagree silently: a config file that omits the key takes
    `load_scheduler_config`'s literal, while `SchedulerConfig()` takes the
    dataclass field, and the two drifted apart is how a "default" ends up
    meaning two different nights.

    The value is bounded rather than spelled twice, for the reason the
    production pin gives: 0 removes the settle time this deliberately keeps, and
    creeping back up is the failure mode a fixed assertion invites arguing with.
    """
    cfg_path = tmp_path / "scheduler.toml"
    cfg_path.write_text("[download]\nbatch_size = 100\n")

    for cfg in (SchedulerConfig(), load_scheduler_config(str(cfg_path))):
        assert 1 <= cfg.sleep_between_cities_s <= 15


def test_a_negative_inter_city_pause_is_clamped_rather_than_carried_into_the_loop(tmp_path):
    """
    The knob is small enough now to be edited casually, and a negative reaches
    `time.sleep()` inside the city loop -- where `ValueError` is swallowed by the
    loop's broad `except Exception` and converted into `_STOP_REASON_ERROR`.

    That costs the whole night after one city and reports it as "City loop
    aborted by an unexpected error", which sends the operator reading the loop
    rather than the two characters they typed. Clamped at load, where the value
    came from.
    """
    cfg_path = tmp_path / "scheduler.toml"
    cfg_path.write_text("[download]\nsleep_between_cities_s = -5\n")

    assert load_scheduler_config(str(cfg_path)).sleep_between_cities_s == 0


def test_the_summary_reports_elapsed_time_and_the_active_filter(conn, monkeypatch):
    """
    The summary is what the [alerts] email carries, so it is where an operator
    reads a night off. Two things have to be in it. The **filter**, or a
    single-channel catch-up is indistinguishable from a nightly run that collected
    one channel. And **elapsed time**, because the Mapillary block may have a
    sustained-load component and nothing else records time-under-load: peak rate
    is a config value and `api_usage` is a daily total, so without this the
    documented falsifier ("was it too much, or too long?") is unanswerable after
    the fact.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    _stub_collection(sched, monkeypatch, conn, [])
    seen = {}

    def capture(cfg, c, summary, *args, **kwargs):
        seen["summary"] = summary
        return 0

    monkeypatch.setattr(sched, "_finish_batch", capture)

    sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=["mapillary"])

    assert "[--provider mapillary]" in seen["summary"]
    assert re.search(r"in \d+\.\d\d h", seen["summary"]), seen["summary"]


def test_a_filtered_run_desyncs_that_citys_paired_snapshots(conn, monkeypatch):
    """
    Documenting the cost of a single-channel catch-up, because nothing downstream
    will. `get_due_cities` derives dueness from `schedule_state.last_success_at`
    alone and never reads `day_of_cycle`, so a city's channels sharing a run date
    is a CONSEQUENCE of their clocks being in lockstep, not a constraint the
    scheduler maintains. Advancing one channel alone therefore un-pairs the city
    until the cadences happen to re-converge — which is precisely what catching a
    channel up means, and is why the run logs a warning saying so.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)
    today = date(2026, 7, 2)

    sched.cmd_run_due(_mly_cfg(), today=today, requested_providers=["mapillary"])

    assert ran == [(cid, "mapillary")]
    clocks = {
        r["provider"]: r["last_success_at"]
        for r in conn.execute(
            "SELECT provider, last_success_at FROM schedule_state WHERE city_id = ?", (cid,)
        )
    }
    assert clocks["mapillary"] is not None
    assert clocks["gsv"] is None
    # Concretely: gsv is still due while mapillary now is not. They will not land
    # on one run date again by themselves.
    still_due = {
        p: [
            c.city_id
            for c in db.get_due_cities(
                conn,
                today=today,
                cycle_days=90,
                grace_days=7,
                max_consecutive_failures=5,
                default_membership=True,
                provider=p,
            )
        ]
        for p in ("gsv", "mapillary")
    }
    assert still_due["gsv"] == [cid]
    assert still_due["mapillary"] == []


def test_run_due_without_a_filter_still_runs_every_enabled_channel(conn, monkeypatch):
    """The nightly path (no --provider, no --limit) is untouched by #214."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2))

    assert ran == [(cid, "gsv"), (cid, "mapillary")]


# ---------------------------------------------------------------------------
# run-due --city: a targeted retry that keeps every guard. It narrows the DUE
# list and never forces, so a named city that is not due is reported, not run.
# ---------------------------------------------------------------------------


def test_run_due_parses_the_city_filter():
    """--city is repeatable (never comma-split: queries carry commas) and is None
    when absent, which means "every due city", the nightly behaviour."""
    args = build_parser().parse_args(
        ["run-due", "--city", "Detroit, Michigan", "--city", "Fresno, California"]
    )
    assert args.cities == ["Detroit, Michigan", "Fresno, California"]
    assert build_parser().parse_args(["run-due"]).cities is None


def test_city_filter_runs_only_the_named_city(conn, monkeypatch):
    """The other due cities are neither launched nor have their clocks moved."""
    from streetscape_metadata_tracker import scheduler as sched

    bend = _register(conn, "Bend", width=1000, height=1000, step=20)
    salem = _register(conn, "Salem", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    rc = sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_cities=[salem])

    assert rc == 0
    assert ran == [(salem, "gsv"), (salem, "mapillary")]
    touched = conn.execute(
        "SELECT COUNT(*) FROM schedule_state WHERE city_id = ? AND last_attempt_at IS NOT NULL",
        (bend,),
    ).fetchone()[0]
    assert touched == 0


def test_city_filter_composes_with_the_provider_filter(conn, monkeypatch):
    """The prod use: retry one channel's walk for a few named cities."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    salem = _register(conn, "Salem", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    sched.cmd_run_due(
        _mly_cfg(),
        today=date(2026, 7, 2),
        requested_providers=["mapillary"],
        requested_cities=[salem],
    )

    assert ran == [(salem, "mapillary")]


def test_city_filter_resolves_a_query_and_a_city_id_to_one_city(conn, monkeypatch):
    """Both spellings resolve through db.resolve_city to the same city. (That it
    then runs once is the union loop's existing de-duplication, not --city's.)"""
    from streetscape_metadata_tracker import scheduler as sched

    salem = _register(conn, "Salem", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    sched.cmd_run_due(
        _mly_cfg(),
        today=date(2026, 7, 2),
        requested_providers=["mapillary"],
        requested_cities=["Salem, Oregon, United States", salem],
    )

    assert ran == [(salem, "mapillary")]


def test_city_filter_runs_every_named_city_and_only_those(conn, monkeypatch):
    """The prod use names dozens of cities: every one runs, the unnamed one does not."""
    from streetscape_metadata_tracker import scheduler as sched

    bend = _register(conn, "Bend", width=1000, height=1000, step=20)
    salem = _register(conn, "Salem", width=1000, height=1000, step=20)
    eugene = _register(conn, "Eugene", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    sched.cmd_run_due(
        _mly_cfg(),
        today=date(2026, 7, 2),
        requested_providers=["mapillary"],
        requested_cities=[salem, eugene],
    )

    assert sorted(ran) == sorted([(salem, "mapillary"), (eugene, "mapillary")])
    assert (bend, "mapillary") not in ran


def test_city_filter_is_not_truncated_by_the_nightly_city_cap(conn, monkeypatch):
    """Naming more cities than max_cities_per_day runs them all: the list is the
    cap, or the tail of a long --city list would be dropped with no name."""
    from streetscape_metadata_tracker import scheduler as sched

    salem = _register(conn, "Salem", width=1000, height=1000, step=20)
    eugene = _register(conn, "Eugene", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    sched.cmd_run_due(
        _mly_cfg(max_cities_per_day=1),
        today=date(2026, 7, 2),
        requested_providers=["mapillary"],
        requested_cities=[salem, eugene],
    )

    assert sorted(ran) == sorted([(salem, "mapillary"), (eugene, "mapillary")])


def test_city_filter_names_the_cities_an_explicit_limit_leaves_out(conn, monkeypatch, caplog):
    """An explicit --limit still caps the run, and the named cities past it are
    listed by name rather than left to "city cap reached"."""
    from streetscape_metadata_tracker import scheduler as sched

    salem = _register(conn, "Salem", width=1000, height=1000, step=20)
    eugene = _register(conn, "Eugene", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    with caplog.at_level("WARNING"):
        sched.cmd_run_due(
            _mly_cfg(),
            today=date(2026, 7, 2),
            requested_providers=["mapillary"],
            requested_cities=[salem, eugene],
            limit=1,
        )

    assert len(ran) == 1
    (left_out,) = {salem, eugene} - {c for c, _ in ran}
    assert any("--limit is 1" in r.message and left_out in r.message for r in caplog.records)


def test_city_filter_skips_and_reports_a_named_city_that_is_not_due(conn, monkeypatch, caplog):
    """--city never forces: a city whose clock is fresh stays uncollected, and
    says so, because a named city that silently did nothing reads as a success."""
    from streetscape_metadata_tracker import scheduler as sched

    salem = _register(conn, "Salem", width=1000, height=1000, step=20)
    conn.execute(
        "INSERT INTO schedule_state (city_id, provider, day_of_cycle, last_success_at) "
        "VALUES (?, 'mapillary', 0, '2026-07-01T00:00:00+00:00')",
        (salem,),
    )
    conn.commit()
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)

    with caplog.at_level("WARNING"):
        rc = sched.cmd_run_due(
            _mly_cfg(),
            today=date(2026, 7, 2),
            requested_providers=["mapillary"],
            requested_cities=[salem],
        )

    assert rc == 0
    assert ran == []
    assert any(salem in r.message and "not due" in r.message for r in caplog.records)


def test_city_filter_rejects_an_unknown_city_before_any_write(conn, monkeypatch):
    """A typo exits USAGE_EXIT_CODE having launched nothing and written no
    schedule row -- the stagger assignment runs after the resolution."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Salem", width=1000, height=1000, step=20)
    ran = []
    _stub_collection(sched, monkeypatch, conn, ran)
    assigned = []
    monkeypatch.setattr(sched.db, "assign_schedule", lambda *a, **k: assigned.append(a))

    rc = sched.cmd_run_due(
        _mly_cfg(), today=date(2026, 7, 2), requested_cities=["Salem", "Nowhereville, Oregon"]
    )

    assert rc == sched.USAGE_EXIT_CODE
    assert ran == []
    assert assigned == []


def test_provider_filter_still_registers_stagger_for_every_channel(conn, monkeypatch):
    """assign_schedule runs over the FULL enabled set even under a filter: a
    Mapillary-only catch-up must not leave a newly registered city without a gsv
    stagger row, which would silently delay its first grid collection."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    _stub_collection(sched, monkeypatch, conn, [])

    sched.cmd_run_due(_mly_cfg(), today=date(2026, 7, 2), requested_providers=["mapillary"])

    providers = {
        r["provider"]
        for r in conn.execute("SELECT provider FROM schedule_state WHERE city_id = ?", (cid,))
    }
    assert providers == {"gsv", "mapillary"}


def test_run_due_refreshes_the_manifest_only_after_a_success(conn, monkeypatch):
    """
    The nightly rebuild of the catalog-derived indexes is gated on ≥1 successful
    city: a night where nothing collected leaves both `cities.json.gz` and
    `streetwalks.json.gz` untouched (no needless republish), and a night with a
    success refreshes both together (issue #155).
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")  # due
    conn.commit()

    calls = {"agg": 0, "manifest": 0}
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        sched, "generate_aggregate_v2", lambda c, d: calls.__setitem__("agg", calls["agg"] + 1)
    )
    monkeypatch.setattr(
        sched,
        "generate_streetwalk_manifest",
        lambda c, d: calls.__setitem__("manifest", calls["manifest"] + 1) or {"walks": []},
    )

    # A night where the city's run fails: neither index is rebuilt.
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            False
        ),
    )
    sched.cmd_run_due(SchedulerConfig(publish_enabled=False), today=date(2026, 7, 2))
    assert calls == {"agg": 0, "manifest": 0}

    # A night with a success: both, exactly once each.
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            True
        ),
    )
    sched.cmd_run_due(SchedulerConfig(publish_enabled=False), today=date(2026, 7, 3))
    assert calls == {"agg": 1, "manifest": 1}


def test_regenerate_writes_both_indexes_to_the_configured_data_dir(conn, data_dir, monkeypatch):
    """
    End-to-end (no stubbed generators): `regenerate-aggregate` must leave BOTH
    published indexes on disk in the configured data dir. This is the documented
    recovery path after a killed run, so a missing `streetwalks.json.gz` here
    means the city page silently loses every road-walk overlay.
    """
    import gzip
    import json

    from streetscape_metadata_tracker import scheduler as sched

    city_id = _register(conn, "Bend", width=1000, height=1000, step=20)
    db.register_street_walk(
        conn,
        city_id=city_id,
        run_date=date(2026, 7, 17),
        csv_filename="bend_streetwalk_sp15_2026-07-17.csv.gz",
        coverage_filename="bend_streetwalk_sp15_2026-07-17_coverage.json.gz",
        coverage_pct_by_length=88.0,
    )
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    rc = sched.cmd_regenerate(SchedulerConfig(data_dir=data_dir, publish_enabled=False))

    assert rc == 0
    assert os.path.exists(os.path.join(data_dir, "cities.json.gz"))
    manifest_path = os.path.join(data_dir, "streetwalks.json.gz")
    assert os.path.exists(manifest_path)
    with gzip.open(manifest_path, "rt") as fh:
        walks = json.load(fh)["walks"]
    assert [w["city_id"] for w in walks] == [city_id]


# ── Street-coverage channels (issue #99) ────────────────────────────────────


def _street_cfg(**overrides):
    """A config with both street channels enabled alongside the grid ones."""
    from streetscape_metadata_tracker.scheduler import ProviderConfig

    providers = {
        "gsv": ProviderConfig(enabled=True, daily_request_budget=10_000_000),
        "gsv_streets": ProviderConfig(
            enabled=True, daily_request_budget=2_000_000, max_requests_per_minute=24_000
        ),
        "mapillary": ProviderConfig(enabled=True, daily_request_budget=40_000),
        "mapillary_streets": ProviderConfig(enabled=True, daily_request_budget=5_000),
    }
    return SchedulerConfig(providers=providers, **overrides)


def test_street_channels_parse_as_real_providers(tmp_path):
    """They used to be skipped outright by the config loader, which made the
    [providers.gsv_streets] block inert."""
    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text(
        "[providers.gsv]\nenabled = true\n\n"
        "[providers.gsv_streets]\nenabled = true\ndaily_request_budget = 2000000\n"
        "max_requests_per_minute = 24000\nspacing_m = 20\n\n"
        "[providers.mapillary_streets]\nenabled = true\ndaily_request_budget = 5000\n"
    )
    cfg = load_scheduler_config(str(cfg_path))
    assert set(cfg.enabled_providers()) == {"gsv", "gsv_streets", "mapillary_streets"}
    assert cfg.providers["gsv_streets"].daily_request_budget == 2_000_000
    assert cfg.providers["gsv_streets"].max_requests_per_minute == 24_000
    assert cfg.providers["gsv_streets"].spacing_m == 20


def test_enabled_providers_orders_expensive_channels_first():
    """The canonical order is stable, which is what other things are read against.

    Pinned for what the order actually decides rather than for a budget story:
    it is the submit order, so it picks which channels have FINISHED when a
    SIGTERM wind-down stops the city (#206 — a submit gate, but `KillMode`
    defaults to control-group, so a real `systemctl stop` takes the in-flight
    children with it), which claim a lane first when a city has more channels
    than lanes, and — the mechanical case for expensive channels leading — how
    much of the batch deadline each child's timeout clamp is allowed to see,
    since `remaining_s` is read fresh at every launch. That last one is pinned
    in its own right by
    test_the_deadline_is_a_submit_gate_and_every_lane_child_gets_its_own_remaining_s.

    It decides nothing about budgets, which are per-channel, and nothing about
    what a batch deadline DROPS, which is a between-cities check. docs/scheduler.md
    records why both of those read as established for a while, along with the two
    later rationales that were also wrong.
    """
    assert _street_cfg().enabled_providers() == [
        "gsv",
        "gsv_streets",
        "mapillary",
        "mapillary_streets",
    ]


def test_unknown_provider_still_warned_and_dropped(tmp_path):
    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text("[providers.gsv]\nenabled = true\n\n[providers.bogus]\nenabled = true\n")
    cfg = load_scheduler_config(str(cfg_path))
    assert "bogus" not in cfg.providers


# The refusal mechanism outlived the channel it was written for: kartaview is a
# real channel since #248, so these drive a SYNTHETIC entry via monkeypatch
# rather than being deleted. Keeping them is the point — the record/drop/
# don't-raise asymmetry is what the NEXT unwired channel inherits, and the four
# fail-open arms #225 phase 3b left behind are what it exists to catch.
_UNWIRED_FIXTURE = "gsv_streets"


@pytest.fixture
def unwired(monkeypatch):
    """Make a real, otherwise-runnable channel temporarily unwired."""
    from streetscape_metadata_tracker.scheduler import UNWIRED_CHANNELS

    monkeypatch.setitem(UNWIRED_CHANNELS, _UNWIRED_FIXTURE, "a synthetic test reason")
    return _UNWIRED_FIXTURE


def test_a_known_but_unwired_channel_is_recorded_and_dropped(tmp_path, unwired):
    """
    RECORDED and dropped, not silently skipped like the unknown name above and
    not raised either -- a three-way asymmetry, each arm load-bearing.

    #225 phase 3b put "kartaview" in KNOWN_PROVIDERS so the CLI could collect a
    city by hand, and this loader gates on that same tuple -- so
    [providers.kartaview] started PARSING while city_timeout_seconds,
    estimate_requests and enabled_providers' rank all stayed fail-open for it.
    Dropping the block keeps every check after this point from pricing or
    launching it; recording the error lets the channel-running commands refuse
    rather than quietly run a night AROUND a channel the config asks for; and
    NOT raising keeps backup-status and restore-backup -- the incident-time
    handles -- working under a config only run-due could ever act on.
    """
    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text(
        f"[providers.gsv]\nenabled = true\n\n[providers.{unwired}]\nenabled = true\n"
    )
    cfg = load_scheduler_config(str(cfg_path))
    assert unwired not in cfg.providers, "dropped, so nothing downstream can run it"
    assert "gsv" in cfg.providers, "the runnable channel beside it is untouched"
    assert unwired not in cfg.enabled_providers()
    assert len(cfg.unwired_channel_errors) == 1
    assert unwired in cfg.unwired_channel_errors[0]


def test_disabling_an_unwired_channel_does_not_make_it_acceptable(tmp_path, unwired):
    """
    `enabled = false` is not a way to keep the block around "for later".

    The refusal is about the block EXISTING, because the next person to flip
    that flag gets a channel the scheduler cannot run and no error saying so.
    """
    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text(f"[providers.{unwired}]\nenabled = false\n")
    cfg = load_scheduler_config(str(cfg_path))
    assert unwired not in cfg.providers
    assert cfg.unwired_channel_errors


def test_run_due_refuses_an_unwired_channel_before_opening_the_catalog(
    conn, monkeypatch, tmp_path, unwired
):
    """
    The channel-running half of the split. A night that silently ran AROUND a
    channel the config asks for would read as a success while collecting
    nothing on it -- the same shape as the unknown-channel refusal, one layer
    down. Refused with USAGE_EXIT_CODE before the catalog is opened.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text(
        f"[providers.gsv]\nenabled = true\n\n[providers.{unwired}]\nenabled = true\n"
    )
    cfg = load_scheduler_config(str(cfg_path))
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)

    assert sched.cmd_run_due(cfg, today=date(2026, 7, 2)) == sched.USAGE_EXIT_CODE
    assert connected == []


def test_assess_city_refuses_an_unwired_channel_before_geocoding(
    conn, monkeypatch, tmp_path, unwired
):
    """assess-city launches channels too, so it refuses on the same guard --
    before the catalog is opened and before the Nominatim pre-flight spends a
    request on a city that will not be collected.

    The fixture channel is in ASSESS_CHANNELS on purpose: otherwise this would
    pass on the "not an assess channel" refusal instead and stop testing the
    guard it names.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text(f"[providers.{unwired}]\nenabled = true\n")
    cfg = load_scheduler_config(str(cfg_path))
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)

    assert sched.cmd_assess_city(cfg, "Bend, OR") == sched.USAGE_EXIT_CODE
    assert connected == []


def test_backup_status_still_works_with_a_stray_unwired_block(conn, monkeypatch, tmp_path, unwired):
    """
    The read-only half of the split, and the reason the loader stopped raising:
    backup-status is an incident-time handle, and a load-time ValueError took
    it down over a config block it could never act on -- on exactly the kind of
    bad day it exists for.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text(
        f'[paths]\ndata_dir = "{tmp_path / "data"}"\n'
        f'backup_dir = "{tmp_path / "backups"}"\n\n'
        f"[providers.{unwired}]\nenabled = true\n"
    )
    cfg = load_scheduler_config(str(cfg_path))
    assert cfg.unwired_channel_errors, "the stray block must be what this test exercises"
    cfg.driving_plan.archive_dir = str(tmp_path / "archive" / "gsv_driving_plan")
    os.makedirs(cfg.driving_plan.archive_dir)
    sched.catalog_backup.write_backup(conn, cfg.backup_dir, date(2026, 8, 7), source_db=cfg.db_path)

    assert sched.cmd_backup_status(cfg) == 0, "read-only subcommands keep working"


def test_every_unwired_channel_is_a_real_provider_token(tmp_path):
    """
    A guard keyed on a name nothing can configure is a guard that never fires.

    If a token is removed from KNOWN_PROVIDERS (or misspelled here), the branch
    above becomes unreachable and the config it was written to refuse starts
    being silently dropped by the unknown-provider branch instead -- which reads
    as working, because the channel still does not run.
    """
    from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS
    from streetscape_metadata_tracker.scheduler import STREET_CHANNELS, UNWIRED_CHANNELS

    if not UNWIRED_CHANNELS:
        # `set() - ... == []` is vacuously true, and a guard that passes by
        # being empty is the one outcome worth refusing outright: it reads as
        # "checked" in a green run. Skipping says so out loud instead. Every
        # channel is wired since #248; this fires again for the next one.
        pytest.skip("UNWIRED_CHANNELS is empty — every known channel is wired")

    unreachable = sorted(set(UNWIRED_CHANNELS) - set(KNOWN_PROVIDERS) - set(STREET_CHANNELS))
    assert unreachable == [], f"UNWIRED_CHANNELS names nothing configurable: {unreachable}"


# ---------------------------------------------------------------------------
# Per-(city, channel) membership and the opt-in hoist (issue #248).
#
# Membership scopes a channel to an explicit set of cities; the hoist is what
# makes that set actually REACHED, because _collect_due's union is ordered by
# first appearance and _run_city_loop truncates at max_cities_per_day. The two
# halves are tested separately because either one alone is a channel that is
# configured and collects nothing.
# ---------------------------------------------------------------------------


def test_every_scheduled_channel_declares_its_default_membership():
    """Set EQUALITY, so a provider token cannot land without a membership decision.

    A `.get(p, True)`, or a set of opt-in names tested with `in`, would classify
    a NEWLY ADDED provider as "every enabled city, immediately" — which is
    exactly how #225 phase 3b created this bug: adding a token to
    KNOWN_PROVIDERS made a channel configurable and four fail-open arms then did
    the wrong thing silently. A missing entry must be a KeyError here.
    """
    from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS
    from streetscape_metadata_tracker.scheduler import (
        CHANNEL_DEFAULT_MEMBERSHIP,
        STREET_CHANNELS,
    )

    assert set(CHANNEL_DEFAULT_MEMBERSHIP) == set(KNOWN_PROVIDERS) | set(STREET_CHANNELS)
    with pytest.raises(KeyError):
        CHANNEL_DEFAULT_MEMBERSHIP["a_channel_nobody_decided_about"]


def test_get_due_cities_has_no_default_membership_default():
    """The fail-open direction here costs a 186-hour nightly queue.

    Same guard as _collect_due's `providers` and _run_city_loop's `max_cities`:
    a `= True` would make "the caller forgot" and "every enabled city" the same
    value, and the symptom is only visible as a night that never ends.
    """
    import inspect

    from streetscape_metadata_tracker import db as sdb

    param = inspect.signature(sdb.get_due_cities).parameters["default_membership"]
    assert param.default is inspect.Parameter.empty, (
        "get_due_cities must require an explicit default_membership; a True "
        "default fails open into the whole catalog"
    )
    assert param.kind is inspect.Parameter.KEYWORD_ONLY


def test_the_opt_in_channels_today_are_the_kartaview_and_panoramax_pairs():
    """Pins the actual policy, not just its shape — the four remaining channels
    (the GSV pair and the Mapillary pair) are cheap enough per city that
    catalog-wide membership is right for them, and flipping one of them to
    opt-in would silently empty its nightly queue.

    Both KartaView channels are opt-in for one reason counted twice: they read
    the SAME radius sweep, and one whole-catalog pass of it is ~186,000 requests
    (docs/experiments/kartaview-sweep-cost.md). The walk gets its own entry
    rather than inheriting the grid channel's, so enrolling a city in street
    coverage stays a separate decision from enrolling it in grid coverage and
    schedule_state.member keeps exactly one meaning for NULL (#258).

    The panoramax PAIR is opt-in on a different argument, and the difference is
    worth keeping visible: the KartaView pair is opt-in because a whole-catalog
    pass is unaffordable, while panoramax is opt-in because 730 of 1,144 enabled
    cities were MEASURED to hold no Panoramax imagery at all and a screened zero
    is conclusive (issue #316 phase 1). Cost and emptiness are different
    reasons, and a later provider that is cheap AND widely covered would belong
    on the other side of this line.

    panoramax_streets (#335) gets its OWN entry rather than inheriting the grid
    channel's, for the reason kartaview_streets does — and note that the
    emptiness argument would in fact carry over, which is what makes it worth
    saying that it is not the reason. A walk enrolled because its grid sibling
    was would give schedule_state.member's NULL a third meaning, "whatever the
    sibling says", so the row is a decision even where it is a foregone one.
    """
    from streetscape_metadata_tracker.scheduler import CHANNEL_DEFAULT_MEMBERSHIP

    opt_in = sorted(c for c, default in CHANNEL_DEFAULT_MEMBERSHIP.items() if not default)
    assert opt_in == ["kartaview", "kartaview_streets", "panoramax", "panoramax_streets"]


def test_the_hoist_is_the_identity_permutation_without_an_opt_in_channel(conn):
    """PR A's inertness, asserted as element-wise list identity rather than
    "looks the same".

    With every CHANNEL_DEFAULT_MEMBERSHIP value True and no city excluded from
    gsv, NOTHING IS STRANDED — every city is due on rank 0 — so every sort key
    is 1 and a stable sort on a constant key changes nothing. (It used to be
    explained by `opt_in` being empty, which was a gate the #301 key change
    deleted; the test still holds, for the reason stated here.) This pins that
    against the pre-change union order for a multi-city, multi-channel slate —
    the shape where a reorder would actually show.
    """
    from streetscape_metadata_tracker import scheduler as sched

    ids = [
        _register(conn, n, width=1000, height=1000, step=20)
        for n in ("Bend", "Corvallis", "Eugene")
    ]
    db.assign_schedule(conn, 90, providers=("gsv", "mapillary"))
    # Stagger the clocks so the order is a real stalest-first ordering rather
    # than the city_id tiebreak.
    for i, cid in enumerate(ids):
        conn.execute(
            "UPDATE schedule_state SET last_success_at = ? WHERE city_id = ? AND provider = 'gsv'",
            (f"2026-0{i + 1}-01T00:00:00+00:00", cid),
        )
    conn.commit()

    cfg = _mly_cfg()
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "mapillary"],
        max_opt_in=_reserve(cfg),
        max_cities=cfg.max_cities_per_day,
    )
    ordered, providers_for_city, hoisted = slate.cities, slate.providers_for_city, slate.hoisted
    expected = [
        c.city_id
        for c in db.get_due_cities(
            conn,
            today=date(2026, 7, 2),
            cycle_days=cfg.cycle_days,
            grace_days=cfg.grace_days,
            max_consecutive_failures=cfg.max_consecutive_failures,
            default_membership=True,
            provider="gsv",
        )
    ]
    assert [c.city_id for c in ordered] == expected
    assert hoisted == 0
    assert all(providers_for_city[c] == ["gsv", "mapillary"] for c in expected)


def test_a_gsv_excluded_city_is_hoisted_rather_than_starved_forever(conn):
    """Issue #301's population starves WORSE than #248's, and nothing pinned it.

    A city excluded from `gsv`/`gsv_streets` never enters gsv's due list, so the
    first-appearance union appends it behind every gsv-due city and the cap
    truncates it. Neither other reservation reaches it: the hoist's original key
    (`all(p in opt_in ...)`) is False because `mapillary` is a default-membership
    channel, and `_reserve_refresh_slots` needs a non-NULL `last_success_at`
    which a never-collected city does not have.

    That makes it strictly worse than the opt-in stall it resembles. An ordinary
    mapillary-only-due city eventually becomes gsv-due and is pulled to the
    union head beside its sibling; a PERMANENTLY excluded city never enters
    gsv's list at all, so it can never re-enter the head. Measured before the
    key changed: ten such cities behind 45 gsv-due ones sat at union positions
    45-54 and collected 0 of 10 at prod's 40-city cap, indefinitely, with
    `consecutive_failures` at 0 and no alert.

    Pinned against the guard it relaxes rather than the happy path: the assert
    is on the cities INSIDE the cap, so restoring the old `all(p in opt_in ...)`
    key fails it.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for i in range(6):
        _register(conn, f"Ord{i:02d}", width=1000, height=1000, step=20)
    excluded = _register(conn, "Zmapillaryonly", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "gsv_streets", "mapillary"))
    # Exactly the #301 rollout: exclude from both GSV channels, leave mapillary.
    for channel in ("gsv", "gsv_streets"):
        db.set_channel_membership(conn, excluded, channel, False, cycle_days=90)

    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=2)
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "gsv_streets", "mapillary"],
        max_opt_in=2,
        max_cities=3,
    )
    ordered = [c.city_id for c in slate.cities]

    assert excluded in ordered[:3], (
        "a gsv-excluded city must reach a capped night; behind the gsv block it never does"
    )
    assert ordered[0] == excluded, "it is stranded by the union order, so it leads the slate"
    assert "mapillary" in slate.providers_for_city[excluded]
    assert "gsv" not in slate.providers_for_city[excluded]


def test_the_reservation_is_shared_across_stranded_populations(conn):
    """Widening the key merged two populations into one reservation, and taken
    in union order the larger one takes every slot.

    Measured when the key first widened: a catalog carrying a large
    mapillary-only-due population alongside a KartaView widening filled ALL of
    prod's ten reserved slots with the former -- they sort earlier inside
    mapillary's own due list -- so the widening that used to own those slots
    collected nothing. That is the same starvation one level up, so the
    reservation round-robins between the groups instead.

    Pinned as "both groups are represented", not as an exact split, because the
    split moves with the reserve and the point is that neither group can be
    zeroed by the other.
    """
    from streetscape_metadata_tracker import scheduler as sched

    # Due only on kartaview: every default channel already succeeded.
    optin = [_register(conn, f"Aopt{i}", width=1000, height=1000, step=20) for i in range(4)]
    # Due only on mapillary: excluded from both GSV channels, sorts EARLIER
    # than the opt-in ids inside the union so it wins a naive union-order take.
    excluded = [_register(conn, f"Aexc{i}", width=1000, height=1000, step=20) for i in range(4)]
    db.assign_schedule(conn, 90, providers=("gsv", "gsv_streets", "mapillary", "kartaview"))
    for cid in optin:
        db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
        for channel in ("gsv", "gsv_streets", "mapillary"):
            db.record_attempt(conn, cid, success=True, provider=channel)
    for cid in excluded:
        for channel in ("gsv", "gsv_streets"):
            db.set_channel_membership(conn, cid, channel, False, cycle_days=90)

    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=2)
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "gsv_streets", "mapillary", "kartaview"],
        max_opt_in=2,
        max_cities=2,
    )
    head = [c.city_id for c in slate.cities][:2]
    assert any(c in optin for c in head), "the opt-in widening must not be zeroed"
    assert any(c in excluded for c in head), "the gsv-excluded population must not be zeroed"


def test_a_third_stranded_population_cannot_squeeze_out_the_excluded_one(conn):
    """The gap the first round of this fix left, and the reason it needed a third key.

    Grouping on "opt-in or not" put the gsv-EXCLUDED cities (#301) in the same
    bucket as the merely-not-due-on-gsv ones -- prod's documented ~121-city
    mapillary-only-due population -- and inside a bucket the order is the
    union's, which for an all-NULL block is alphabetical. So the #301 cities
    lost the same lottery they lost before the key widened: measured 0 of 10 on
    a prod-shaped slate, decided by where a city_id sorts.

    The distinction the reservation has to make is whether WAITING fixes it. A
    fresh gsv clock expires; an explicit `member = 0` never does. `Zzz` sorts
    last on purpose -- under the two-key version it is the last city reached,
    not the first.
    """
    from streetscape_metadata_tracker import scheduler as sched

    # Not due on gsv because its clock is fresh -- transient, recovers by itself.
    transient = [_register(conn, f"Atrans{i}", width=1000, height=1000, step=20) for i in range(6)]
    # Not due on gsv because it is EXCLUDED -- permanent, and sorts LAST.
    excluded = [_register(conn, f"Zzz{i}", width=1000, height=1000, step=20) for i in range(6)]
    db.assign_schedule(conn, 90, providers=("gsv", "gsv_streets", "mapillary"))
    for cid in transient:
        for channel in ("gsv", "gsv_streets"):
            db.record_attempt(conn, cid, success=True, provider=channel)
    for cid in excluded:
        for channel in ("gsv", "gsv_streets"):
            db.set_channel_membership(conn, cid, channel, False, cycle_days=90)

    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=2)
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "gsv_streets", "mapillary"],
        max_opt_in=2,
        max_cities=2,
    )
    head = [c.city_id for c in slate.cities][:2]
    assert any(c in excluded for c in head), (
        "a permanently excluded city must not lose its slot to a transiently stalled one"
    )


def test_resumers_cannot_take_the_whole_reservation(conn, monkeypatch):
    """The global resumer take has to be BOUNDED, or it re-zeroes a group.

    Taken at `max_opt_in`, checkpointed cities in one group consume the whole
    reservation: measured on a prod-shaped slate they displaced one-for-one,
    and at ten stranded resumers in one group both other groups went to zero —
    the same failure class the three-way key exists to remove. Reachable rather
    than theoretical: a paused sweep records no success, so a city whose gsv
    succeeded the same night is stranded-with-a-live-checkpoint the next one,
    and a checkpoint lives seven days.

    Leaving one slot per OTHER non-empty group costs nothing where it matters —
    see the max_opt_in = 1 case in the next test, where the floor keeps the
    resumer's guarantee intact.
    """
    from streetscape_metadata_tracker import scheduler as sched

    # Group 2 (transient): fresh gsv clock, all carrying live checkpoints.
    transient = [_register(conn, f"Atr{i}", width=1000, height=1000, step=20) for i in range(4)]
    # Group 0 (permanent): excluded from gsv, no checkpoint, sorts LAST.
    excluded = [_register(conn, f"Zex{i}", width=1000, height=1000, step=20) for i in range(4)]
    db.assign_schedule(conn, 90, providers=("gsv", "gsv_streets", "mapillary"))
    for cid in transient:
        for channel in ("gsv", "gsv_streets"):
            db.record_attempt(conn, cid, success=True, provider=channel)
    for cid in excluded:
        for channel in ("gsv", "gsv_streets"):
            db.set_channel_membership(conn, cid, channel, False, cycle_days=90)

    monkeypatch.setattr(
        sched,
        "_sweep_checkpoint_progress",
        lambda cfg, city, channel: {"age_s": 1.0} if city.city_id in transient else None,
    )
    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=2)
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "gsv_streets", "mapillary"],
        max_opt_in=2,
        max_cities=2,
    )
    head = [c.city_id for c in slate.cities][:2]
    assert any(c in excluded for c in head), (
        "four resumers in one group must not consume a two-slot reservation outright"
    )


_KIND_PREFIX = {0: "Aex", 1: "Bopt", 2: "Ctr"}
_KIND_CHANNELS = ["gsv", "gsv_streets", "mapillary", "kartaview"]


def _stranded_kind_slate(conn, monkeypatch, sizes, resumers_per_kind):
    """Register `sizes[k]` stranded cities of each kind k (the `_stranded_kind`
    numbering) beside two ordinary gsv-due cities, and give the first
    `resumers_per_kind[k]` cities of kind k a live checkpoint.

    Kind 0 is excluded from both GSV channels (#301), kind 1 is due only on
    kartaview (#248), kind 2 has a fresh gsv clock and is due on mapillary.
    Returns {kind: [city_id, ...]} in registration order.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for i in range(2):
        _register(conn, f"Plain{i}", width=1000, height=1000, step=20)
    by_kind = {
        k: [
            _register(conn, f"{_KIND_PREFIX[k]}{i}", width=1000, height=1000, step=20)
            for i in range(n)
        ]
        for k, n in sizes.items()
    }
    db.assign_schedule(conn, 90, providers=tuple(_KIND_CHANNELS))
    for cid in by_kind.get(0, []):
        for channel in ("gsv", "gsv_streets"):
            db.set_channel_membership(conn, cid, channel, False, cycle_days=90)
    for cid in by_kind.get(1, []):
        db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
        for channel in ("gsv", "gsv_streets", "mapillary"):
            db.record_attempt(conn, cid, success=True, provider=channel)
    for cid in by_kind.get(2, []):
        for channel in ("gsv", "gsv_streets"):
            db.record_attempt(conn, cid, success=True, provider=channel)

    live = {cid for k, n in resumers_per_kind.items() for cid in by_kind[k][:n]}
    monkeypatch.setattr(
        sched,
        "_sweep_checkpoint_progress",
        lambda cfg, city, channel: {"age_s": 1.0} if city.city_id in live else None,
    )
    return by_kind


def _stranded_head_kinds(conn, by_kind, max_opt_in):
    """The kinds represented in the reserved head, after asserting the head is
    exactly min(max_opt_in, |stranded|) stranded cities."""
    from streetscape_metadata_tracker import scheduler as sched

    kind_of = {cid: k for k, ids in by_kind.items() for cid in ids}
    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=max_opt_in)
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        list(_KIND_CHANNELS),
        max_opt_in=max_opt_in,
        max_cities=100,
    )
    ordered = [c.city_id for c in slate.cities]
    assert set(kind_of) <= set(ordered), "every stranded city must still be on the slate"
    n_head = min(max_opt_in, len(kind_of))
    head = ordered[:n_head]
    assert all(cid in kind_of for cid in head), (
        f"the reserved head must be {n_head} stranded cities, got {head}"
    )
    # The two ordinary gsv-due cities lead what follows, so a stranded city
    # right after the head would mean the reservation took more than its share.
    assert not any(cid in kind_of for cid in ordered[n_head : n_head + 2]), (
        "exactly min(max_opt_in, |stranded|) cities are hoisted, no more"
    )
    return {kind_of[cid] for cid in head}


@pytest.mark.parametrize("resumer_kind", [0, 1])
def test_a_resumer_is_its_kinds_turn_so_every_kind_gets_a_slot(conn, monkeypatch, resumer_kind):
    """Issue #393: at max_opt_in = the number of kinds, no kind may be zeroed.

    The floor takes max(1, 3 - 2) = 1 resumer; the rotation used to restart at
    kind 0 regardless of which kind that resumer came from, so the two slots
    left went to kinds 0 and 1 and kind 2 got nothing. The kind-1 case is the
    trap in the obvious fix: starting the rotation at the first kind no resumer
    came from runs 0, 1, 2 with a kind-1 resumer, and zeroes kind 2 the same way.
    """
    by_kind = _stranded_kind_slate(
        conn, monkeypatch, sizes={0: 3, 1: 3, 2: 3}, resumers_per_kind={resumer_kind: 1}
    )
    assert _stranded_head_kinds(conn, by_kind, max_opt_in=3) == {0, 1, 2}


def test_a_resumer_the_floor_cut_has_not_served_its_kind(conn, monkeypatch):
    """`served` must be read from the CHOSEN resumers, not all of them (#393).

    Resumers in kinds 0 and 2 with a take of 1: the kind-0 one is chosen and the
    kind-2 one is cut. Marking kind 2 served anyway would queue it last, behind
    kind 0, and the two remaining slots would go to kinds 1 and 0.
    """
    by_kind = _stranded_kind_slate(
        conn, monkeypatch, sizes={0: 3, 1: 3, 2: 3}, resumers_per_kind={0: 1, 2: 1}
    )
    assert _stranded_head_kinds(conn, by_kind, max_opt_in=3) == {0, 1, 2}


def test_below_the_kind_count_served_kinds_have_had_their_turn_and_the_rest_fill_in_order(
    conn, monkeypatch
):
    """The documented limitation at max_opt_in < G, pinned rather than only described.

    Three non-empty kinds and max_opt_in = 2: the floor takes the one kind-2
    resumer, which is kind 2's turn, and the single slot left goes to the
    lowest-numbered UNSERVED kind, 0. Kind 1 waits this night -- nothing carries
    state between nights to rotate which kind that is (#393 scopes it out).
    """
    by_kind = _stranded_kind_slate(
        conn, monkeypatch, sizes={0: 3, 1: 3, 2: 3}, resumers_per_kind={2: 1}
    )
    assert _stranded_head_kinds(conn, by_kind, max_opt_in=2) == {0, 2}


def _kind_resumer_cases():
    """Every non-empty kind subset x every resumer-kind subset of it x 1-2
    resumers per resumer kind: 63 cases."""
    import itertools

    cases = []
    for r in (1, 2, 3):
        for kinds in itertools.combinations((0, 1, 2), r):
            for rs in range(len(kinds) + 1):
                for rkinds in itertools.combinations(kinds, rs):
                    for counts in itertools.product((1, 2), repeat=len(rkinds)):
                        cases.append((kinds, dict(zip(rkinds, counts, strict=True))))
    return cases


@pytest.mark.parametrize(("kinds", "resumers"), _kind_resumer_cases())
def test_every_non_empty_kind_gets_a_slot_once_max_opt_in_reaches_the_kind_count(
    conn, monkeypatch, kinds, resumers
):
    """The per-night guarantee #393 restores, swept through the real _collect_due.

    With G non-empty stranded kinds and max_opt_in >= G, every kind reaches the
    head, whichever kinds the resumers sit in and however many there are --
    including more resumers in one kind than the reservation has slots, which
    is what the (sub-queues - 1) floor exists for. Kind 1 here is one channel,
    so sub-queues and kinds coincide; the multi-channel case is
    test_kartaview_resumers_leave_every_stranded_channel_a_take.
    """
    by_kind = _stranded_kind_slate(
        conn, monkeypatch, sizes=dict.fromkeys(kinds, 3), resumers_per_kind=resumers
    )
    for max_opt_in in range(len(kinds), len(kinds) + 3):
        assert _stranded_head_kinds(conn, by_kind, max_opt_in) == set(kinds), (
            f"max_opt_in={max_opt_in}"
        )


def test_a_live_checkpoint_outranks_the_rotation_across_groups(conn, monkeypatch):
    """The #239 guarantee has to hold ACROSS stranded groups, not inside one.

    Confined to its group it stops being a guarantee: at a reservation of 1 with
    two groups non-empty, a round-robin hands the slot to whichever group sorts
    first regardless of whether the other group's head is a checkpointed
    resumer -- and #239's five nights stop being CONSECUTIVE, which is the
    property the whole amnesty design rests on. So resumers are taken first,
    in union order, before the rotation runs at all.
    """
    from streetscape_metadata_tracker import scheduler as sched

    excluded = _register(conn, "Aexcluded", width=1000, height=1000, step=20)
    resumer = _register(conn, "Zresumer", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "gsv_streets", "mapillary", "kartaview"))
    for channel in ("gsv", "gsv_streets"):
        db.set_channel_membership(conn, excluded, channel, False, cycle_days=90)
    db.set_channel_membership(conn, resumer, "kartaview", True, cycle_days=90)
    for channel in ("gsv", "gsv_streets", "mapillary"):
        db.record_attempt(conn, resumer, success=True, provider=channel)

    monkeypatch.setattr(
        sched,
        "_sweep_checkpoint_progress",
        lambda cfg, city, channel: {"age_s": 1.0} if city.city_id == resumer else None,
    )
    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=1)
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "gsv_streets", "mapillary", "kartaview"],
        max_opt_in=1,
        max_cities=1,
    )
    assert [c.city_id for c in slate.cities][0] == resumer, (
        "the single reserved slot belongs to the live checkpoint, whatever group it is in"
    )


# The opt-in-only group rotates across CHANNELS, not just across groups (#348).
_OPT_IN_SLATE = ["gsv", "kartaview", "kartaview_streets", "panoramax", "panoramax_streets"]


def _opt_in_only(conn, name, channels):
    """Register a city due ONLY on ``channels``: enrolled there, gsv fresh."""
    cid = _register(conn, name, width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=tuple(_OPT_IN_SLATE))
    for channel in channels:
        db.set_channel_membership(conn, cid, channel, True, cycle_days=90)
    db.record_attempt(conn, cid, success=True, provider="gsv")
    return cid


def _opt_in_slate(conn, monkeypatch, *, max_opt_in, max_cities=40):
    from streetscape_metadata_tracker import scheduler as sched

    # No live checkpoints anywhere: the resumer take must not be what decides.
    monkeypatch.setattr(sched, "_sweep_checkpoint_progress", lambda cfg, city, channel: None)
    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=max_opt_in)
    return sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        list(_OPT_IN_SLATE),
        max_opt_in=max_opt_in,
        max_cities=max_cities,
    )


def test_opt_in_reservation_rotates_across_channels_inside_the_opt_in_only_group(conn, monkeypatch):
    """Issue #348: the prod slate of 2026-09-21, reduced to its shape.

    The union is first appearance over `providers`, so a city due only on
    `panoramax` (rank 6 on prod) sorts behind EVERY city due only on
    `kartaview` (rank 4) inside the opt-in-only group, and the group was filled
    from its head. Measured: Des Moines at position 51 of 51 (kartaview 50,
    panoramax 1), never collected. The Panoramax city is named to sort FIRST
    alphabetically, so only the channel rank can put it last.

    Pinned exactly on both sides: the Panoramax city takes one slot and
    KartaView keeps the other nine -- the rotation shares, it does not invert.
    """
    kartaview = [
        _opt_in_only(conn, f"Kv{i:02d}", ("kartaview", "kartaview_streets")) for i in range(50)
    ]
    panoramax = _opt_in_only(conn, "Aaapanoramax", ("panoramax", "panoramax_streets"))

    slate = _opt_in_slate(conn, monkeypatch, max_opt_in=10)
    head = [c.city_id for c in slate.cities][:10]

    assert panoramax in head, "the lowest-ranked opt-in channel must not be last by construction"
    assert sum(1 for c in head if c in kartaview) == 9
    assert slate.providers_for_city[panoramax] == ["panoramax", "panoramax_streets"]


def test_a_walk_only_straggler_is_its_own_sub_queue_in_the_rotation(conn, monkeypatch):
    """The sub-queue key is the LEADING due channel, not the provider family.

    A city due only on `kartaview_streets` (its grid run already succeeded) is
    the population that otherwise waits behind its own grid channel's queue,
    so it rotates as its own channel. 50 + 3 + 1 stranded at a reservation of 3
    must give exactly one slot to each.
    """
    grid = [_opt_in_only(conn, f"Kv{i:02d}", ("kartaview", "kartaview_streets")) for i in range(50)]
    walk_only = []
    for i in range(3):
        cid = _opt_in_only(conn, f"Kw{i}", ("kartaview", "kartaview_streets"))
        db.record_attempt(conn, cid, success=True, provider="kartaview")
        walk_only.append(cid)
    panoramax = _opt_in_only(conn, "Pmx", ("panoramax",))

    slate = _opt_in_slate(conn, monkeypatch, max_opt_in=3)
    head = [c.city_id for c in slate.cities][:3]

    assert all(slate.providers_for_city[c] == ["kartaview_streets"] for c in walk_only)
    assert sum(1 for c in head if c in grid) == 1
    assert sum(1 for c in head if c in walk_only) == 1
    assert sum(1 for c in head if c == panoramax) == 1


def test_one_stranded_opt_in_channel_takes_the_reservation_in_union_order(conn, monkeypatch):
    """With a single opt-in channel stranded the rotation is the straight take.

    Pinned against the ordering the reservation produced before #348: the
    chosen cities are the first `max_opt_in` of kartaview's own due list, they
    lead the slate in that order, and every other city keeps its union place.
    """
    gsv_due = [_register(conn, f"G{i}", width=1000, height=1000, step=20) for i in range(3)]
    stranded = [
        _opt_in_only(conn, f"Kv{i:02d}", ("kartaview", "kartaview_streets")) for i in range(8)
    ]

    slate = _opt_in_slate(conn, monkeypatch, max_opt_in=5)
    ordered = [c.city_id for c in slate.cities]

    # Union order: gsv's due list first, then kartaview's -- stranded in id order.
    assert ordered == stranded[:5] + gsv_due + stranded[5:]
    assert slate.hoisted == 5


_PROD_SLATE = [
    "gsv",
    "mapillary",
    "kartaview",
    "kartaview_streets",
    "panoramax",
    "panoramax_streets",
]
_OPT_IN_CHANNELS = _PROD_SLATE[2:]


_PROD_SHAPE = {
    "kind0": 10,
    "kind2": 10,
    "kartaview": 10,
    "kartaview_streets": 3,
    "panoramax": 3,
    "panoramax_streets": 3,
}


def _prod_shaped_stranded_slate(conn, counts=_PROD_SHAPE):
    """Every stranded kind non-empty, and four stranded opt-in channels.

    ``counts`` maps each label to how many cities carry it (absent = 0); the
    default is the review's prod shape. Returns ``{city_id: label}``, where the
    label is ``"kind0"``, ``"kind2"`` or the city's leading opt-in channel.
    """
    labels = {}
    for i in range(counts.get("kind0", 0)):
        labels[_register(conn, f"Exc{i}", width=1000, height=1000, step=20)] = "kind0"
    for i in range(counts.get("kind2", 0)):
        labels[_register(conn, f"Mly{i}", width=1000, height=1000, step=20)] = "kind2"
    shapes = [
        ("Kv", "kartaview", ("kartaview", "kartaview_streets")),
        ("Kw", "kartaview_streets", ("kartaview", "kartaview_streets")),
        ("Pg", "panoramax", ("panoramax", "panoramax_streets")),
        ("Pw", "panoramax_streets", ("panoramax", "panoramax_streets")),
    ]
    for prefix, leading, _ in shapes:
        n = counts.get(leading, 0)
        for i in range(n):
            labels[_register(conn, f"{prefix}{i}", width=1000, height=1000, step=20)] = leading
    db.assign_schedule(conn, 90, providers=tuple(_PROD_SLATE))
    for cid, label in labels.items():
        if label == "kind0":
            db.set_channel_membership(conn, cid, "gsv", False, cycle_days=90)
            continue
        db.record_attempt(conn, cid, success=True, provider="gsv")
        if label == "kind2":
            continue
        db.record_attempt(conn, cid, success=True, provider="mapillary")
        enrolled = next(ch for _, lead, ch in shapes if lead == label)
        for channel in enrolled:
            db.set_channel_membership(conn, cid, channel, True, cycle_days=90)
        if label.endswith("_streets"):
            # A walk-only straggler: its grid sibling already succeeded.
            db.record_attempt(conn, cid, success=True, provider=label.removesuffix("_streets"))
    return labels


def _chosen_labels(conn, monkeypatch, labels, today, providers, max_opt_in):
    from collections import Counter

    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "_sweep_checkpoint_progress", lambda cfg, city, channel: None)
    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=max_opt_in)
    slate = sched._collect_due(
        conn, cfg, today, list(providers), max_opt_in=max_opt_in, max_cities=60
    )
    return Counter(labels[c.city_id] for c in slate.cities[:max_opt_in])


def test_the_channel_rotation_reaches_every_stranded_channel_across_nights(conn, monkeypatch):
    """Review of #348: a rotation starting at rank order's head every night
    starves the LAST sub-queue whenever group 1 gets fewer slots than it has
    channels, which on prod it does.

    At max_opt_in = 10 with all three groups non-empty the outer round-robin
    gives group 0 four slots, groups 1 and 2 three each; with four stranded
    opt-in channels, a fixed start handed panoramax_streets 0 every night. The
    start moves with the run date's ordinal, so over four consecutive nights
    every channel is chosen, and each night skips exactly the channel just
    before that night's start.
    """
    labels = _prod_shaped_stranded_slate(conn)
    reached = set()
    for day in range(4):
        today = date(2026, 7, 2) + timedelta(days=day)
        got = _chosen_labels(conn, monkeypatch, labels, today, _PROD_SLATE, 10)
        start = today.toordinal() % 4
        skipped = _OPT_IN_CHANNELS[(start - 1) % 4]
        expected = {"kind0": 4, "kind2": 3} | {ch: 1 for ch in _OPT_IN_CHANNELS if ch != skipped}
        assert dict(got) == expected, f"night {today}"
        reached |= {ch for ch in _OPT_IN_CHANNELS if got[ch]}
    assert reached == set(_OPT_IN_CHANNELS), "every stranded channel within four nights"


@pytest.mark.parametrize("n_resumers", range(11))
def test_kartaview_resumers_leave_every_stranded_channel_a_take(conn, monkeypatch, n_resumers):
    """The resumer floor counts each opt-in CHANNEL as its own sub-queue (#397).

    Resumers reach the opt-in-only kind without passing through its channel
    rotation. Counted per KIND, the floor on #348's prod-shaped slate (six
    sub-queues: kinds 0 and 2, four opt-in channels) let 8 live KartaView
    checkpoints take 8 of 10 slots, kinds 0 and 2 one each, and
    kartaview_streets, panoramax and panoramax_streets 0 on every night those
    checkpoints stayed live -- up to seven days. Counted per sub-queue the take
    is at most 10 - (6 - 1) = 5, which pins the cost as well as the cure.

    Swept over every resumer count the KartaView queue can hold, across one
    full rotation period (four nights for four channels): each night takes
    exactly min(r, 5) resumers and gives the opt-in-only kind at least one slot
    BEYOND them, and every kind and every stranded channel is reached. At
    r >= 8 the old per-kind floor fails the per-night half on night one.
    """
    from collections import Counter

    from streetscape_metadata_tracker import scheduler as sched

    labels = _prod_shaped_stranded_slate(conn)
    live = [cid for cid, label in labels.items() if label == "kartaview"][:n_resumers]
    monkeypatch.setattr(
        sched,
        "_sweep_checkpoint_progress",
        lambda cfg, city, channel: {"age_s": 1.0} if city.city_id in live else None,
    )
    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=10)
    reached = set()
    for day in range(4):
        today = date(2026, 7, 2) + timedelta(days=day)
        slate = sched._collect_due(
            conn, cfg, today, list(_PROD_SLATE), max_opt_in=10, max_cities=60
        )
        head = [c.city_id for c in slate.cities[:10]]
        # The floor's take: the first min(r, 5) resumers in union order. A
        # resumer it cut stays in the kartaview sub-queue, and the rotation may
        # still reach it as that channel's ordinary turn.
        floor_take = live[: min(n_resumers, 5)]
        assert set(floor_take) <= set(head), f"night {today}"
        beyond = Counter(labels[c] for c in head if c not in floor_take)
        assert beyond["kind0"] and beyond["kind2"], f"night {today}: {dict(beyond)}"
        assert sum(beyond[ch] for ch in _OPT_IN_CHANNELS) >= 1, (
            f"night {today}: the opt-in-only kind got no slot beyond its resumers"
        )
        reached |= {labels[c] for c in head}
    assert reached == {"kind0", "kind2", *_OPT_IN_CHANNELS}


def test_a_kind_with_an_unserved_channel_is_not_served_below_the_sub_queue_count(conn, monkeypatch):
    """A resumer serves its own CHANNEL sub-queue, not its whole kind (#397).

    Kinds 0 and 2 plus kartaview and kartaview_streets: four sub-queues, a
    reservation of 3. The floor takes max(1, 3 - 3) = 1 resumer, from
    kartaview. kartaview_streets has had no turn, so kind 1 stays in the front
    half and the two remaining slots go to kinds 0 and 1 in kind order; kind 2
    waits. Pinned like the below-G case: it is the documented below-S order,
    and treating a partly served kind as served would hand kind 2 the slot.
    """
    from collections import Counter

    from streetscape_metadata_tracker import scheduler as sched

    labels = _prod_shaped_stranded_slate(
        conn, {"kind0": 2, "kind2": 2, "kartaview": 2, "kartaview_streets": 2}
    )
    resumer = next(cid for cid, label in labels.items() if label == "kartaview")
    monkeypatch.setattr(
        sched,
        "_sweep_checkpoint_progress",
        lambda cfg, city, channel: {"age_s": 1.0} if city.city_id == resumer else None,
    )
    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=3)
    slate = sched._collect_due(
        conn, cfg, date(2026, 7, 2), list(_PROD_SLATE), max_opt_in=3, max_cities=60
    )
    head = [c.city_id for c in slate.cities[:3]]
    assert resumer in head
    kinds = Counter("kind1" if labels[c].startswith("kartaview") else labels[c] for c in head)
    assert kinds == {"kind0": 1, "kind1": 2}


@pytest.mark.parametrize("day", range(2))
def test_a_transient_kind_is_one_sub_queue_whatever_its_leading_channel(conn, monkeypatch, day):
    """Only kind 1 splits by channel; kind 2 is ONE sub-queue in the floor (#397).

    Two kind-2 cities lead on gsv_streets (only gsv succeeded) and three lead on
    mapillary (both GSV channels succeeded) and carry live checkpoints; one
    kind-1 city is due only on kartaview. That is S = 2 sub-queues, so at a
    reservation of 3 the floor takes 3 - 1 = 2 resumers, kind 2 is served, and
    the last slot goes to kind 1. Keying kind 2 by its leading channel too makes
    S = 3 and the take 1, and then kind 2 -- still holding an "unserved"
    gsv_streets sub-queue -- takes a front-half slot that is not a resumer's.
    Run on two consecutive dates so either rotation offset is exercised.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for i in range(2):
        _register(conn, f"Plain{i}", width=1000, height=1000, step=20)
    walk_led = [_register(conn, f"Ctw{i}", width=1000, height=1000, step=20) for i in range(2)]
    resumers = [_register(conn, f"Ctm{i}", width=1000, height=1000, step=20) for i in range(3)]
    opt_in = _register(conn, "Bopt0", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=tuple(_KIND_CHANNELS))
    for cid in walk_led:
        db.record_attempt(conn, cid, success=True, provider="gsv")
    for cid in resumers:
        for channel in ("gsv", "gsv_streets"):
            db.record_attempt(conn, cid, success=True, provider=channel)
    db.set_channel_membership(conn, opt_in, "kartaview", True, cycle_days=90)
    for channel in ("gsv", "gsv_streets", "mapillary"):
        db.record_attempt(conn, opt_in, success=True, provider=channel)
    monkeypatch.setattr(
        sched,
        "_sweep_checkpoint_progress",
        lambda cfg, city, channel: {"age_s": 1.0} if city.city_id in resumers else None,
    )

    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=3)
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2) + timedelta(days=day),
        list(_KIND_CHANNELS),
        max_opt_in=3,
        max_cities=100,
    )
    head = [c.city_id for c in slate.cities[:3]]
    assert set(head) == {*resumers[:2], opt_in}, head


def test_a_reservation_of_zero_hoists_no_resumer(conn, monkeypatch):
    """`max_opt_in = 0` switches promotion OFF, live checkpoints included.

    `_opt_in_reservation` documents 0 as off, and `run-due --limit 3` derives
    it (3 // 4). The floor was a bare max(1, ...), so it still hoisted one
    resumer ahead of the gsv-due cities on a night that reserved nothing.
    """
    from streetscape_metadata_tracker import scheduler as sched

    by_kind = _stranded_kind_slate(
        conn, monkeypatch, sizes={0: 2, 1: 2}, resumers_per_kind={0: 1, 1: 1}
    )

    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=0)
    slate = sched._collect_due(
        conn, cfg, date(2026, 7, 2), list(_KIND_CHANNELS), max_opt_in=0, max_cities=100
    )
    stranded = {cid for ids in by_kind.values() for cid in ids}
    # Union order puts the two gsv-due cities first; nothing may move ahead.
    assert not any(c.city_id in stranded for c in slate.cities[:2])
    assert slate.hoisted == 0


def test_the_channel_rotation_does_not_skip_past_an_emptied_sub_queue(conn, monkeypatch):
    """A size-1 sub-queue in the MIDDLE empties on its first take; the cursor
    must then land on the NEXT sub-queue, not the one after it.

    Sub-queues [kartaview x2], [kartaview_streets x1], [panoramax x2], on a date
    whose ordinal starts the rotation at kartaview, at a reservation of 3: one
    each. Advancing the cursor past the deleted slot would take a second
    kartaview and starve panoramax.
    """
    kv = [_opt_in_only(conn, f"Kv{i}", ("kartaview", "kartaview_streets")) for i in range(2)]
    walk = _opt_in_only(conn, "Kw0", ("kartaview", "kartaview_streets"))
    db.record_attempt(conn, walk, success=True, provider="kartaview")
    pmx = [_opt_in_only(conn, f"Pg{i}", ("panoramax",)) for i in range(2)]
    labels = dict.fromkeys(kv, "kartaview") | {walk: "kartaview_streets"}
    labels |= dict.fromkeys(pmx, "panoramax")

    today = date(2026, 7, 2)
    today += timedelta(days=-today.toordinal() % 3)
    assert today.toordinal() % 3 == 0
    got = _chosen_labels(conn, monkeypatch, labels, today, _OPT_IN_SLATE, 3)
    assert dict(got) == {"kartaview": 1, "kartaview_streets": 1, "panoramax": 1}


def test_the_channel_rotation_starts_in_rank_order_on_a_fixed_date(conn, monkeypatch):
    """Pins WHICH channel a given night starts at, so the sub-queues are known
    to rotate in `providers` rank order rather than any other.

    Three sub-queues and a reservation of 1: a date whose ordinal is 0 mod 3
    starts at kartaview, one that is 2 mod 3 at panoramax. Position 1 is not
    asked, since it is kartaview_streets in either direction.
    """
    kv = _opt_in_only(conn, "Kv0", ("kartaview", "kartaview_streets"))
    walk = _opt_in_only(conn, "Kw0", ("kartaview", "kartaview_streets"))
    db.record_attempt(conn, walk, success=True, provider="kartaview")
    pmx = _opt_in_only(conn, "Pg0", ("panoramax",))
    labels = {kv: "kartaview", walk: "kartaview_streets", pmx: "panoramax"}

    for residue, leading in ((0, "kartaview"), (2, "panoramax")):
        today = date(2026, 7, 2)
        today += timedelta(days=(residue - today.toordinal()) % 3)
        assert today.toordinal() % 3 == residue
        got = _chosen_labels(conn, monkeypatch, labels, today, _OPT_IN_SLATE, 1)
        assert dict(got) == {leading: 1}, f"ordinal {residue} mod 3"


# The prod reservation, sized for the Mapillary-only-due kind (issue #444).
#
# Since #444 Stage 1 the Mapillary work that is due migrates OUT of the
# gsv-ordered slate: a rest night, a pool deferral or a block leaves a city's
# gsv clock advanced and its Mapillary clock behind, so it is due on mapillary
# and not on gsv -- kind 2 of the bounded hoist -- and it shares
# `opt_in_cities_per_day` with gsv-excluded cities (kind 0) and the Panoramax
# tranche's opt-in enrolments (kind 1). These two tests pin the REASON for the
# prod number rather than the number: what it buys kind 2, and what it leaves
# the plain queue.
#
# The channel list is READ from prod, never restated: the KartaView pause
# (#452) is temporary, and re-enabling it must not be a test-editing event
# here. What the slate needs is only that gsv is rank 0 (what makes kind 2
# stranded) and that the Mapillary and Panoramax pairs are enabled (kinds 2
# and 1); an extra opt-in channel adds an empty sub-queue to kind 1 and does
# not move kind 2's share, since the rotation is across KINDS.
_SLATE_NEEDS = {
    "gsv",
    "gsv_streets",
    "mapillary",
    "mapillary_streets",
    "panoramax",
    "panoramax_streets",
}


def _prod_reservation():
    """``(max_cities, max_opt_in, channels)`` exactly as a nightly run on prod resolves them."""
    from streetscape_metadata_tracker import scheduler as sched

    prod = load_scheduler_config(os.path.join(_PROJECT_ROOT, "config", "scheduler.makelab1.toml"))
    channels = list(prod.enabled_providers())
    assert channels[0] == "gsv", "kind 2 is 'not due on rank 0'; re-derive the slate"
    assert _SLATE_NEEDS <= set(channels), f"re-derive the slate below: {channels}"
    cap = prod.max_cities_per_day
    return cap, sched._opt_in_reservation(prod, cap), channels


def _mapillary_backlog_slate(conn, channels, *, kind0, kind1, kind2, panoramax_resumers, gsv_due=0):
    """A prod-shaped stranded population. Returns ``({city_id: label}, live)``.

    kind0: excluded from gsv. kind1: due only on the Panoramax pair (every
    default channel fresh). kind2: due on the Mapillary pair and not on gsv
    (both GSV channels fresh) -- the Mapillary-only-due backlog. ``gsv_due``
    cities are due on everything: the plain queue.
    """
    labels = {}
    for i in range(gsv_due):
        labels[_register(conn, f"Plain{i:03d}", width=1000, height=1000, step=20)] = "plain"
    for i in range(kind0):
        labels[_register(conn, f"Exc{i:03d}", width=1000, height=1000, step=20)] = "kind0"
    for i in range(kind1):
        labels[_register(conn, f"Pmx{i:03d}", width=1000, height=1000, step=20)] = "kind1"
    for i in range(kind2):
        labels[_register(conn, f"Mly{i:03d}", width=1000, height=1000, step=20)] = "kind2"
    db.assign_schedule(conn, 90, providers=tuple(channels))
    for cid, label in labels.items():
        if label == "kind0":
            db.set_channel_membership(conn, cid, "gsv", False, cycle_days=90)
        elif label in ("kind1", "kind2"):
            fresh = ("gsv", "gsv_streets")
            if label == "kind1":
                fresh += ("mapillary", "mapillary_streets")
                for channel in ("panoramax", "panoramax_streets"):
                    db.set_channel_membership(conn, cid, channel, True, cycle_days=90)
            for channel in fresh:
                db.record_attempt(conn, cid, success=True, provider=channel)
    live = [cid for cid, label in labels.items() if label == "kind1"][:panoramax_resumers]
    return labels, live


def _mapillary_backlog_cfg(max_opt_in, channels):
    from streetscape_metadata_tracker.scheduler import ProviderConfig

    cfg = _street_cfg(publish_enabled=False, opt_in_cities_per_day=max_opt_in)
    for channel in channels:
        if channel not in cfg.providers:
            cfg.providers[channel] = ProviderConfig(enabled=True, daily_request_budget=8_000)
    return cfg


def test_a_mapillary_only_due_city_gets_at_least_six_hoist_slots_at_prods_reservation(
    conn, monkeypatch
):
    """The Mapillary-only-due kind's share of the prod reservation (issue #444).

    The prod slate of late October 2026, reduced to its shape: 10 gsv-excluded
    cities, 440 Panoramax-only-due (the tranche-2 enrolments: 442 on prod), 60
    Mapillary-only-due (an ASSUMED figure -- the pull did not hold the
    population, and scripts/mapillary_night_report.py is what measures it), 2
    live Panoramax checkpoints. At the 10 the nights ran with, the three-kind
    rotation hands kind 2 three or four slots; the reservation prod reads must
    give it at least six on each of three consecutive nights, or the backlog
    drains at the rate that left 10-24's 80-city slate with 6 Mapillary-due
    cities.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cap, max_opt_in, channels = _prod_reservation()
    labels, live = _mapillary_backlog_slate(
        conn, channels, kind0=10, kind1=440, kind2=60, panoramax_resumers=2
    )
    monkeypatch.setattr(
        sched,
        "_sweep_checkpoint_progress",
        lambda cfg, city, channel: {"age_s": 1.0} if city.city_id in live else None,
    )
    cfg = _mapillary_backlog_cfg(max_opt_in, channels)
    for day in range(3):
        today = date(2026, 10, 27) + timedelta(days=day)
        slate = sched._collect_due(
            conn, cfg, today, list(channels), max_opt_in=max_opt_in, max_cities=cap
        )
        head_ids = {c.city_id for c in slate.cities[:max_opt_in]}
        head = Counter(labels[cid] for cid in head_ids)
        assert set(live) <= head_ids, f"night {today}: a live checkpoint lost its slot"
        assert head["kind2"] >= 6, f"night {today}: {dict(head)} at max_opt_in={max_opt_in}"
        assert head["kind0"] and head["kind1"], f"night {today}: {dict(head)}"


def test_raising_the_reservation_never_starves_the_plain_queue_at_prods_cap(conn, monkeypatch):
    """What the raised reservation leaves the plain stalest-first queue (issue #444).

    It is the SUM of the two reservations that bounds how much of a night the
    plain queue still governs. With 50 gsv-due cities behind a stranded
    population larger than the reservation, at least 30 of them must still be
    inside prod's cap -- the backstop the starvation WARNING names, pinned so a
    reservation raised toward the cap is a red test rather than a quiet night
    with no gsv collection.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cap, max_opt_in, channels = _prod_reservation()
    labels, _live = _mapillary_backlog_slate(
        conn, channels, kind0=10, kind1=60, kind2=60, panoramax_resumers=0, gsv_due=50
    )
    monkeypatch.setattr(sched, "_sweep_checkpoint_progress", lambda cfg, city, channel: None)
    cfg = _mapillary_backlog_cfg(max_opt_in, channels)
    slate = sched._collect_due(
        conn, cfg, date(2026, 10, 27), list(channels), max_opt_in=max_opt_in, max_cities=cap
    )
    inside = Counter(labels[c.city_id] for c in slate.cities[:cap])
    assert inside["plain"] >= 30, f"{dict(inside)} at cap={cap}, max_opt_in={max_opt_in}"
    assert slate.hoisted == max_opt_in


def test_a_city_due_only_on_an_opt_in_channel_is_hoisted_ahead_of_the_gsv_block(conn):
    """Without this the channel is scoped but never REACHED.

    The union is ordered by first appearance, so gsv (rank 0) dictates city
    order and an opt-in channel only ever appends. A city whose gsv run
    succeeded — so gsv will not surface it for ~83 days — but whose sweep
    checkpointed sits at the tail of ~949 cities and is truncated by the
    20-city cap, every night. That is what makes docs/scheduler.md's "leads
    tomorrow's stalest-first queue" true of the channel's own list and false of
    the union, and what would spend #239's five-night budget over a whole cycle.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for name in ("Bend", "Corvallis", "Eugene"):
        _register(conn, name, width=1000, height=1000, step=20)
    krabi = _register(conn, "Krabi", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    db.set_channel_membership(conn, krabi, "kartaview", True, cycle_days=90)
    # Krabi's gsv clock is fresh, so gsv does not surface it; its sweep is due.
    db.record_attempt(conn, krabi, success=True, provider="gsv")

    cfg = _sweep_cfg(publish_enabled=False)
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "kartaview"],
        max_opt_in=_reserve(cfg),
        max_cities=cfg.max_cities_per_day,
    )
    ordered, providers_for_city, hoisted = slate.cities, slate.providers_for_city, slate.hoisted

    assert [c.city_id for c in ordered][0] == krabi
    assert providers_for_city[krabi] == ["kartaview"]
    assert hoisted == 1


def test_a_city_due_on_gsv_too_keeps_its_exact_union_position(conn):
    """`all`, not `any` — and the choice is the blast radius.

    A city due on gsv as well needs no hoist: the union already places it in
    gsv's stalest-first list and both channels run the same night, and below the
    city cap it is truncated on both channels TOGETHER, which pairs fine. An
    `any` key would hoist it anyway, displacing the stalest gsv-only city from a
    capped night every time a member city comes due — negligible at two seed
    cities, a queue-jump per member city per cycle once the set widens.
    """
    from streetscape_metadata_tracker import scheduler as sched

    ids = [_register(conn, n, width=1000, height=1000, step=20) for n in ("Bend", "Corvallis")]
    krabi = _register(conn, "Krabi", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    db.set_channel_membership(conn, krabi, "kartaview", True, cycle_days=90)
    # Every city is due on gsv, and Krabi is LAST in gsv's stalest-first order.
    for i, cid in enumerate([*ids, krabi]):
        conn.execute(
            "UPDATE schedule_state SET last_success_at = ? WHERE city_id = ? AND provider = 'gsv'",
            (f"2026-0{i + 1}-01T00:00:00+00:00", cid),
        )
    conn.commit()

    cfg = _sweep_cfg(publish_enabled=False)
    slate = sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "kartaview"],
        max_opt_in=_reserve(cfg),
        max_cities=cfg.max_cities_per_day,
    )
    ordered, providers_for_city, hoisted = slate.cities, slate.providers_for_city, slate.hoisted

    assert [c.city_id for c in ordered][-1] == krabi, "not hoisted: it is due on gsv too"
    assert providers_for_city[krabi] == ["gsv", "kartaview"]
    assert hoisted == 0


def test_a_paused_sweep_leads_the_next_nights_slate_within_the_city_cap(conn, monkeypatch):
    """The claim docs/scheduler.md makes, end to end through the loop.

    Not just "still returned by get_due_cities" — the amnesty already gives that
    (test_a_multi_night_sweep_is_never_quarantined_before_it_can_finish) — but
    that it REACHES _run_city_loop inside max_cities_per_day. Without the hoist
    a paused city sits behind every gsv-due city and the cap decides, so a
    checkpointed sweep would resume months later rather than tomorrow, and #239's
    five-night budget would be spent over a whole cycle having finished nothing.
    """

    for name in ("Bend", "Corvallis", "Eugene"):
        _register(conn, name, width=1000, height=1000, step=20)
    krabi = _register(conn, "Krabi", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=tuple(_street_cfg().enabled_providers()))
    db.set_channel_membership(conn, krabi, "kartaview", True, cycle_days=90)
    # Krabi is fresh on every default-membership channel — the stranded shape:
    # due ONLY on the opt-in channel, so `all(...)` holds and it hoists.
    for channel in _street_cfg().enabled_providers():
        db.record_attempt(conn, krabi, success=True, provider=channel)

    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        return _paused_sweep_outcome() if provider == "kartaview" else True

    # A cap of ONE city: whichever city heads the slate is the one the night
    # reaches, so this asserts ORDERING rather than mere presence.
    cfg = _sweep_cfg(publish_enabled=False, max_cities_per_day=1)
    _run_loop_with(monkeypatch, conn, cfg, run_one, today=date(2026, 7, 2))

    assert ran[0] == (krabi, "kartaview"), "the paused sweep leads the slate"
    # And the pause did not consume the cap: the amnesty `continue`s BEFORE
    # `attempted` is counted, so `processed` never incremented and the night
    # went on to the next city. Pinned here because that placement is what
    # keeps a checkpointed sweep from costing a capped night its whole slate —
    # move the amnesty below the counter and this line goes red.
    assert any(cid != krabi for cid, _ in ran)


def test_a_sweep_killed_by_its_timeout_leads_the_next_slate_but_costs_the_night_a_slot(
    conn, monkeypatch
):
    """The arm a nightly batch actually takes today, which the pause case above
    does NOT cover.

    `_run_one_city` passes no `--kartaview-max-requests` (#273), and
    `download_kartaview` sets its `stop_reason` only from that guard — so exit
    83, its amnesty, and its "consumes no slot" property are all unreachable
    from run-due for now. What actually ends an unfinished sweep is a timeout
    SIGKILL, and it differs in both halves: it counts a consecutive_failure,
    and it DOES consume a city-cap slot, because the failure path increments
    `attempted`.

    The half the hoist is for survives either way: nothing stamps
    last_success_at, so the city is still due ONLY on the opt-in channel and
    still leads tomorrow's slate instead of falling to the tail of the union.
    Pinned so that if #273 lands and flips which arm is common, this stays the
    record of what the other one does.
    """
    for name in ("Bend", "Corvallis", "Eugene"):
        _register(conn, name, width=1000, height=1000, step=20)
    krabi = _register(conn, "Krabi", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=tuple(_street_cfg().enabled_providers()))
    db.set_channel_membership(conn, krabi, "kartaview", True, cycle_days=90)
    for channel in _street_cfg().enabled_providers():
        db.record_attempt(conn, krabi, success=True, provider=channel)

    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        # A SIGKILL surfaces as a plain failure carrying no exit code at all:
        # nothing here can tell it from a sweep that made no progress, which is
        # the whole reason it is charged a failure.
        return False if provider == "kartaview" else True

    cfg = _sweep_cfg(publish_enabled=False, max_cities_per_day=1)
    _run_loop_with(monkeypatch, conn, cfg, run_one, today=date(2026, 7, 2))

    assert ran[0] == (krabi, "kartaview"), "the killed sweep still leads the slate"
    # And unlike the amnestied pause, it COST the night its only slot.
    assert [cid for cid, _ in ran] == [krabi]

    row = conn.execute(
        "SELECT consecutive_failures, last_success_at FROM schedule_state "
        "WHERE city_id = ? AND provider = 'kartaview'",
        (krabi,),
    ).fetchone()
    assert row["consecutive_failures"] == 1
    assert row["last_success_at"] is None

    slate = _sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 3),
        list(cfg.enabled_providers()),
        max_opt_in=_reserve(cfg),
        max_cities=cfg.max_cities_per_day,
    )
    ordered, providers_for_city, hoisted = slate.cities, slate.providers_for_city, slate.hoisted
    assert ordered[0].city_id == krabi, "still hoisted tomorrow, which is what bounds it at five"
    assert providers_for_city[krabi] == ["kartaview"]
    assert hoisted == 1


def test_a_single_opt_in_channel_run_reports_no_hoist(conn):
    """`--provider kartaview` makes EVERY due city opt-in-only, so every sort
    key is 0 and the reorder is the identity permutation — the same trivial
    case as no opt-in channel configured, reached from the other end.

    Counting it would put `hoisted=<the whole slate>` on the opening line of
    every catch-up, which reads as "N cities were moved ahead of something"
    when nothing was moved and there is nothing to be ahead of.
    """
    krabi = _register(conn, "Krabi", width=1000, height=1000, step=20)
    bend = _register(conn, "Bend", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    for cid in (krabi, bend):
        db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)

    cfg = _sweep_cfg(publish_enabled=False)
    slate = _sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["kartaview"],
        max_opt_in=_reserve(cfg),
        max_cities=cfg.max_cities_per_day,
    )
    ordered, providers_for_city, hoisted = slate.cities, slate.providers_for_city, slate.hoisted
    assert {c.city_id for c in ordered} == {krabi, bend}, "both are still collected"
    assert all(providers_for_city[c.city_id] == ["kartaview"] for c in ordered)
    assert hoisted == 0


def test_a_bounded_all_opt_in_slate_still_reports_no_hoist(conn):
    """The case the bound broke, and the reason `hoisted` counts MOVEMENT.

    The test above passes only because its two cities sit under the default
    reservation. Once an all-opt-in slate is LARGER than the reservation the
    keys split into promoted (0) and unpromoted (1) — so the old
    `0 in keys and 1 in keys` guard passes, and the night reported
    `hoisted=<reservation>` having reordered nothing at all, because the keys
    were already sorted and the stable sort is the identity permutation.

    `run-due --provider kartaview --limit N` is exactly that slate, and
    `scripts/night_length_analyze.py` reads the number off the opening line.
    """
    ids = [_register(conn, f"City{i:02d}", width=1000, height=1000, step=20) for i in range(6)]
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    for cid in ids:
        db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)

    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=2)
    slate = _sched._collect_due(
        conn, cfg, date(2026, 7, 2), ["kartaview"], max_opt_in=2, max_cities=6
    )
    ordered, hoisted = slate.cities, slate.hoisted
    assert [c.city_id for c in ordered] == ids, "identity permutation: nothing moved"
    assert hoisted == 0, "2 were promoted, but promotion is not movement"


def test_a_live_checkpoint_takes_a_reserved_slot_first(conn, monkeypatch):
    """The invariant the bound would otherwise have retired silently.

    `get_due_cities` orders `last_success_at ASC NULLS FIRST, city_id ASC`, and
    a city SIGKILLed mid-sweep still has NULL there — it never succeeded — so
    filling the reservation in union order sorts it ALPHABETICALLY among every
    never-run enrolled city, which during a widening is the whole enrolled set.
    At a reservation of 1 and a late-sorting name it is not reached for as many
    nights as there are cities ahead of it, far past CHECKPOINT_MAX_AGE_S — its
    checkpoint is discarded, `_SWEEP_SKIP_AGE_WALL` records a real
    consecutive_failure, and the partial sweep is re-paid every cycle.

    That is the "five nights must be CONSECUTIVE" property docs/scheduler.md
    rests the whole amnesty design on, so the reservation prefers a live
    checkpoint over a city never swept. `zlast` is deliberately last
    alphabetically: without the preference it is the LAST city promoted, not
    the first.
    """
    ids = [_register(conn, n, width=1000, height=1000, step=20) for n in ("Aone", "Btwo", "Zlast")]
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    for cid in ids:
        db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
    zlast = ids[-1]

    monkeypatch.setattr(
        _sched,
        "_sweep_checkpoint_progress",
        lambda cfg, city, channel: {"age_s": 1.0} if city.city_id == zlast else None,
    )
    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=1)
    ordered = _sched._collect_due(
        conn, cfg, date(2026, 7, 2), ["kartaview"], max_opt_in=1, max_cities=3
    ).cities
    assert ordered[0].city_id == zlast, (
        "the resumable city leads, not the alphabetically-first never-swept one"
    )
    # The other two keep their stalest-first order behind it, so the preference
    # is a promotion rather than a reshuffle.
    assert [c.city_id for c in ordered[1:]] == ids[:2]


def test_the_checkpoint_probe_is_skipped_when_the_reservation_does_not_choose(conn, monkeypatch):
    """No filesystem reads at today's enrolled set.

    The probe exists for the widening, and its cost should arrive with the
    problem rather than before it: when every opt-in-only city fits inside the
    reservation there is nothing to choose between, so nothing is probed.
    """
    calls = []
    krabi = _register(conn, "Krabi", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    db.set_channel_membership(conn, krabi, "kartaview", True, cycle_days=90)
    db.record_attempt(conn, krabi, success=True, provider="gsv")
    monkeypatch.setattr(
        _sched,
        "_sweep_checkpoint_progress",
        lambda cfg, city, channel: calls.append(city.city_id),
    )

    cfg = _sweep_cfg(publish_enabled=False)
    _sched._collect_due(
        conn, cfg, date(2026, 7, 2), ["gsv", "kartaview"], max_opt_in=5, max_cities=20
    )
    assert calls == []


def _starvation_slate(conn):
    """Two opt-in-only cities and one gsv-only city — the shape #282 is about.

    Both enrolled cities are fresh on every default-membership channel, so they
    are due ONLY on kartaview: the stranded shape the hoist exists to rescue,
    and, at enough of them, the shape that starves everything else.
    """
    enrolled = [_register(conn, n, width=1000, height=1000, step=20) for n in ("Krabi", "Hue")]
    bend = _register(conn, "Bend", width=1000, height=1000, step=20)
    channels = _street_cfg().enabled_providers()
    db.assign_schedule(conn, 90, providers=tuple(channels))
    for cid in enrolled:
        db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
        for channel in channels:
            db.record_attempt(conn, cid, success=True, provider=channel)
    return enrolled, bend


def test_the_opt_in_reservation_leaves_slots_for_the_default_channels(conn, monkeypatch):
    """Issue #282: the hoist is BOUNDED, so a wide enrolled set cannot starve gsv.

    This is the case that used to warn and now simply does not happen. Two
    opt-in-only cities against a two-city cap: unbounded, both hoist and Bend —
    the stalest gsv city — collects nothing. With the derived reservation
    (max(1, 2 // 4) = 1) exactly one is promoted and Bend keeps the other slot.

    The assertion that matters is `bend in ran`: the reservation is not about
    how many opt-in cities run, it is about the ones that DON'T get displaced.
    """
    enrolled, bend = _starvation_slate(conn)

    ran = []
    cfg = _sweep_cfg(publish_enabled=False, max_cities_per_day=len(enrolled))
    assert _reserve(cfg) == 1, "derived reservation is a quarter of the cap, floored at 1"
    _run_loop_with(
        monkeypatch,
        conn,
        cfg,
        lambda c, p: ran.append((c.city_id, p)) or True,
        today=date(2026, 7, 2),
    )

    collected = {cid for cid, _ in ran}
    assert bend in collected, "the reserved share must not take the whole cap"
    assert len(collected & set(enrolled)) == 1, "exactly the reservation, not both"


def test_the_night_still_warns_if_the_reservation_is_set_to_the_whole_cap(
    conn, monkeypatch, caplog
):
    """The starvation warning is kept as a backstop, not deleted by #282.

    The derived reservation cannot reach the cap, so the only way back into a
    starved night is an operator setting `opt_in_cities_per_day` equal to
    `max_cities_per_day` — re-creating the unbounded hoist by hand. That is a
    legal configuration, so the warning still has to fire and still has to name
    the starved channels.
    """
    import logging

    enrolled, bend = _starvation_slate(conn)

    ran = []
    cfg = _sweep_cfg(
        publish_enabled=False,
        max_cities_per_day=len(enrolled),
        opt_in_cities_per_day=len(enrolled),
    )
    with caplog.at_level(logging.WARNING, logger="streetscape_scheduler"):
        _run_loop_with(
            monkeypatch,
            conn,
            cfg,
            lambda c, p: ran.append((c.city_id, p)) or True,
            today=date(2026, 7, 2),
        )

    assert f"fill the city cap ({len(enrolled)})" in caplog.text
    assert "gsv" in caplog.text and "nothing tonight" in caplog.text
    assert "opt_in_cities_per_day" in caplog.text, "the warning must name the knob that did it"
    # The warning is not merely pessimistic: Bend really did not collect.
    assert {cid for cid, _ in ran} == set(enrolled)
    assert bend not in {cid for cid, _ in ran}


def test_the_starvation_warning_is_silent_when_every_channel_is_opt_in(conn, monkeypatch, caplog):
    """Nothing to starve on `run-due --provider kartaview`, so nothing is said.

    The message names the channels that will collect nothing by filtering
    `providers` down to the non-opt-in ones, which is EMPTY when every
    requested channel is itself opt-in — rendering "so  will collect nothing
    tonight" about no channel at all. The reservation made that reachable by
    splitting an all-opt-in slate into promoted and unpromoted keys, which the
    old promotion-based `hoisted` then reported as a hoist.

    Counting MOVEMENT instead closes it at the source: `starved` is empty only
    when every requested provider is opt-in, which makes every due city
    opt-in-only, which makes every key 0, which is the identity permutation and
    `hoisted == 0`. The `starved` guard in `cmd_run_due` is therefore
    belt-and-braces on the same claim rather than the fix — kept because it
    states the intent locally, where the next edit to either half will be read.

    What this pins is the operator-visible property both halves exist for: a
    single-opt-in-channel catch-up never emits a starvation warning, whatever
    the reservation is set to.
    """
    import logging

    enrolled, _bend = _starvation_slate(conn)
    cfg = _sweep_cfg(
        publish_enabled=False,
        max_cities_per_day=len(enrolled),
        opt_in_cities_per_day=len(enrolled),
    )
    with caplog.at_level(logging.WARNING, logger="streetscape_scheduler"):
        _run_loop_with(
            monkeypatch,
            conn,
            cfg,
            lambda c, p: True,
            today=date(2026, 7, 2),
            providers=["kartaview"],
        )
    assert "fill the city cap" not in caplog.text
    assert "will collect" not in caplog.text


def test_waiting_is_measured_against_the_city_cap_not_the_reservation(conn, monkeypatch, caplog):
    """ "N wait for a later night" has to be true of the night it is logged on.

    An unpromoted opt-in-only city keeps its union position rather than being
    dropped, so it is deferred only if it falls outside `max_cities`. Counted
    off the reservation instead, `run-due --provider kartaview --limit 6` with
    6 due cities logged "2 ... take tonight's reserved slots; 4 wait for a
    later night" and then collected all 6 — the one number an operator widening
    the channel is reading.
    """
    import logging

    ids = [_register(conn, f"City{i:02d}", width=1000, height=1000, step=20) for i in range(6)]
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    for cid in ids:
        db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)

    cfg = _sweep_cfg(publish_enabled=False, opt_in_cities_per_day=2)
    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        _sched._collect_due(conn, cfg, date(2026, 7, 2), ["kartaview"], max_opt_in=2, max_cities=6)
    assert "wait for a later night" not in caplog.text, "all six are inside the cap"
    # ...but the line is still logged: with a cap far above a night's reach
    # nothing falls outside it, and a line gated on `waiting` went silent.
    assert "6 of 6 opt-in-only cities are inside tonight's 6-city cap" in caplog.text
    assert "the deadline decides how many run" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        _sched._collect_due(conn, cfg, date(2026, 7, 2), ["kartaview"], max_opt_in=2, max_cities=4)
    assert "4 of 6 opt-in-only cities are inside tonight's 4-city cap" in caplog.text
    assert "2 wait for a later night" in caplog.text


def test_the_opt_in_reservation_is_resolved_in_one_place(conn):
    """`_opt_in_reservation` is the only place `None` becomes a number (#282).

    Pins the three behaviours a call site must not re-derive for itself: the
    derived share, an explicit override, and the clamp that stops an override
    larger than the cap from being the unbounded hoist spelled differently.
    A test asserting only the DEFAULT would let a call site hardcode its own
    figure, so the override and the clamp are pinned here too.
    """
    assert _sched._opt_in_reservation(_sweep_cfg(), 20) == 5
    assert _sched._opt_in_reservation(_sweep_cfg(), 2) == 1, "floored at 1, never 0 by rounding"
    assert _sched._opt_in_reservation(_sweep_cfg(opt_in_cities_per_day=7), 20) == 7
    assert _sched._opt_in_reservation(_sweep_cfg(opt_in_cities_per_day=99), 20) == 20, "clamped"
    assert _sched._opt_in_reservation(_sweep_cfg(opt_in_cities_per_day=0), 20) == 0, (
        "0 switches the promotion off without un-enrolling anybody"
    )


def test_an_explicit_reservation_scales_with_limit_instead_of_saturating_it():
    """A narrowed run must not hand its WHOLE night to the opt-in channel.

    `max_cities` is the `--limit` override, so a bare `min(configured,
    max_cities)` saturates: at the `opt_in_cities_per_day = 5` the shipped
    config comments show an operator uncommenting, `run-due --limit 4` clamped
    the reservation to 4 and gsv/gsv_streets/mapillary/mapillary_streets
    collected nothing — this key's own starvation case, reached through the
    flag meant to NARROW a run.

    An explicit value is therefore scaled by the ratio the cap moved, exactly
    as the derived path already scaled. Asserted at the identity too, since a
    scaling that also moved the nightly number would be a different bug.
    """
    cfg = _sweep_cfg(max_cities_per_day=20, opt_in_cities_per_day=5)
    assert _sched._opt_in_reservation(cfg, 20) == 5, "a nightly run is unchanged"
    assert _sched._opt_in_reservation(cfg, 4) == 1, "a quarter of a quarter, not the whole night"
    assert _sched._opt_in_reservation(cfg, 8) == 2
    # Rounds DOWN, so narrowing a run never buys the opt-in channel a LARGER
    # share of it than the standing config asks for.
    assert _sched._opt_in_reservation(cfg, 6) == 1
    # A --limit above the standing cap is not scaled up: the configured number
    # is a reservation, not a ratio the operator asked to preserve.
    assert _sched._opt_in_reservation(cfg, 40) == 5


def test_an_explicit_reservation_against_a_ceiling_cap_still_hoists_on_limit():
    """A cap set far above a night's reach must not round `--limit` to zero.

    Prod's cap went 40 -> 400 (2026-09-25) so the deadline governs, with the
    reservation set explicitly at 10. Scaled by the ratio alone, `--limit 20`
    gave 10 * 20 // 400 = 0, so the filtered catch-up this reservation exists
    for (`run-due --provider kartaview|panoramax --limit N`) hoisted nobody.
    The floor is the derived quarter of the narrowed run, never above the
    configured value.
    """
    cfg = _sweep_cfg(max_cities_per_day=400, opt_in_cities_per_day=10)
    assert _sched._opt_in_reservation(cfg, 20) == 5
    assert _sched._opt_in_reservation(cfg, 40) == 10
    assert _sched._opt_in_reservation(cfg, 80) == 10, "never above the configured value"
    assert _sched._opt_in_reservation(cfg, 400) == 10
    assert _sched._opt_in_reservation(cfg, 3) == 0, "a quarter of 3 rounds to 0, never the night"
    # 0 still switches the promotion off at every size.
    off = _sweep_cfg(max_cities_per_day=400, opt_in_cities_per_day=0)
    assert _sched._opt_in_reservation(off, 20) == 0


def test_the_hoist_count_is_on_the_nights_own_record(conn, monkeypatch, caplog):
    """Same reason as max_concurrent_channels: which cities a capped night
    reached must be recoverable from the night's own log, not from an
    operator's memory of when a city was enrolled. Absent entirely when nothing
    was hoisted, so nightly lines stay byte-identical to today's.
    """
    import logging

    krabi = _register(conn, "Krabi", width=1000, height=1000, step=20)
    # A second city, due on gsv, so the hoist has something to be AHEAD of: the
    # count means "moved past N cities", and an all-opt-in slate is the identity
    # permutation with nothing to report (see
    # test_a_single_opt_in_channel_run_reports_no_hoist).
    _register(conn, "Bend", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=tuple(_street_cfg().enabled_providers()))
    db.set_channel_membership(conn, krabi, "kartaview", True, cycle_days=90)
    for channel in _street_cfg().enabled_providers():
        db.record_attempt(conn, krabi, success=True, provider=channel)

    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        _run_loop_with(
            monkeypatch,
            conn,
            _sweep_cfg(publish_enabled=False),
            lambda c, p: True,
            today=date(2026, 7, 2),
        )
    assert "hoisted=1 opt-in-only cities" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        _run_loop_with(monkeypatch, conn, _mly_cfg(), lambda c, p: True, today=date(2026, 7, 2))
    assert "hoisted=" not in caplog.text


# ---------------------------------------------------------------------------
# The refresh reserve: what a CAPPED night spends its slots on (issue #308)
#
# `db.get_due_cities` orders `last_success_at ASC NULLS FIRST`, so every
# never-collected city precedes every refresh and the all-NULL block drains
# alphabetically. These pin the reserve that makes that policy stated and
# movable rather than an unstated consequence of a tiebreak — and, first among
# them, that it can never refresh a city EARLY.
# ---------------------------------------------------------------------------


def _slate_conn(conn, *, never: int, refreshes: list[str], provider: str = "gsv"):
    """A slate of never-collected cities plus dated refreshes, stalest-first.

    ``refreshes`` are ISO dates for `last_success_at`, oldest first. Names are
    chosen so the never-collected block sorts BEFORE the refreshes by city_id
    too, which is what makes a promotion visible rather than indistinguishable
    from the alphabetical tiebreak.
    """
    never_ids = [
        _register(conn, f"Anever{i:02d}", width=1000, height=1000, step=20) for i in range(never)
    ]
    refresh_ids = [
        _register(conn, f"Zold{i:02d}", width=1000, height=1000, step=20)
        for i in range(len(refreshes))
    ]
    db.assign_schedule(conn, 90, providers=(provider,))
    for cid, when in zip(refresh_ids, refreshes, strict=True):
        conn.execute(
            "UPDATE schedule_state SET last_success_at = ? WHERE city_id = ? AND provider = ?",
            (when, cid, provider),
        )
    conn.commit()
    return never_ids, refresh_ids


def test_refresh_slots_zero_is_the_identity_permutation(conn):
    """Inertness asserted as element-wise list identity, not "looks the same".

    `refresh_slots = 0` must reproduce the pure breadth-first order
    `get_due_cities`' NULLS FIRST tiebreak produces on its own — the same
    property `max_concurrent_channels = 1` keeps for #240, and the thing that
    makes rolling this policy back a TOML edit rather than a revert.
    """
    never_ids, refresh_ids = _slate_conn(conn, never=4, refreshes=["2026-01-01T00:00:00+00:00"])

    cfg = SchedulerConfig(publish_enabled=False, refresh_slots=0, max_cities_per_day=2)
    slate = _sched._collect_due(
        conn, cfg, date(2026, 7, 2), ["gsv"], max_opt_in=_reserve(cfg, 2), max_cities=2
    )

    assert [c.city_id for c in slate.cities] == never_ids + refresh_ids
    assert slate.promoted == 0


def test_the_reserve_promotes_the_stalest_refreshes_into_the_window(conn):
    """Two of a four-city window go to refreshes, stalest-first.

    The refreshes sit LAST in the union (NULLS FIRST puts four never-collected
    cities ahead of them) and are beyond a window of 4 until promoted, so this
    is the exact shape that leaves a project with 497 uncollected cities unable
    to gain a second dated interval for weeks.
    """
    never_ids, refresh_ids = _slate_conn(
        conn,
        never=4,
        refreshes=[
            "2026-01-01T00:00:00+00:00",  # stalest
            "2026-02-01T00:00:00+00:00",
            "2026-03-01T00:00:00+00:00",
        ],
    )

    cfg = SchedulerConfig(publish_enabled=False, refresh_slots=2, max_cities_per_day=4)
    slate = _sched._collect_due(
        conn, cfg, date(2026, 7, 2), ["gsv"], max_opt_in=_reserve(cfg, 4), max_cities=4
    )

    ids = [c.city_id for c in slate.cities]
    assert slate.promoted == 2
    # The two stalest refreshes are IN the window and LEAD it, so they run
    # whether the cap or the max_batch_hours deadline ends the night; the third
    # stays out.
    assert ids[:4] == refresh_ids[:2] + never_ids[:2]
    # The displaced never-collected cities keep their relative order immediately
    # after the window, so they lead TOMORROW rather than falling to the tail.
    assert ids[4:6] == never_ids[2:4]
    assert ids[6:] == refresh_ids[2:]


def test_the_reserve_leads_the_slate_when_the_deadline_not_the_cap_ends_the_night(conn):
    """A cap far above what a night reaches must not turn the reserve off.

    With `max_cities_per_day` set so the 12 h deadline is what stops a night,
    the whole due slate fits inside the window. The reserve used to return
    early there (nothing beyond the window to promote from), leaving every
    refresh behind the NULLS FIRST block — and, when it did promote, it put
    them at the END of the window, which is exactly where the deadline cuts.
    Either way a night stopped by the clock ran zero refreshes, silently.
    """
    never_ids, refresh_ids = _slate_conn(
        conn,
        never=6,
        refreshes=["2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00"],
    )

    cfg = SchedulerConfig(publish_enabled=False, refresh_slots=1, max_cities_per_day=400)
    slate = _sched._collect_due(
        conn, cfg, date(2026, 7, 2), ["gsv"], max_opt_in=_reserve(cfg, 400), max_cities=400
    )

    ids = [c.city_id for c in slate.cities]
    # A deadline that stops after ANY number of cities still reaches the
    # stalest refresh first; the other refresh keeps its stalest-first place.
    assert ids == [refresh_ids[0]] + never_ids + [refresh_ids[1]]
    assert slate.promoted == 1


def test_promoted_counts_only_refreshes_that_moved():
    """`promoted` means MOVED, the definition `hoisted` uses, not "chosen".

    A refresh already at the head is chosen and not moved, so it must not be
    counted: a night that reordered nothing has to read `promoted=0`, and
    `len(chosen)` in place of the moved count survived the whole suite until
    this pinned it.
    """
    from types import SimpleNamespace

    slate = [SimpleNamespace(city_id=c) for c in ("R1", "N1", "R2", "N2", "R3")]
    refresh = {"R1", "R2", "R3"}

    same, promoted = _sched._reserve_refresh_slots(slate, {"R1"}, window=3, reserved=1)
    assert same is slate and promoted == 0, "already at the head: chosen, not moved"

    out, promoted = _sched._reserve_refresh_slots(slate, refresh, window=3, reserved=2)
    assert [c.city_id for c in out] == ["R1", "R2", "N1", "N2", "R3"]
    assert promoted == 1, "R1 stayed put; only R2 moved"


def test_a_promoted_city_is_never_refreshed_early(conn):
    """The reserve cannot pull a city forward past its cadence, and the reason
    is that it never sees one: `ordered` comes from `get_due_cities`, which
    returns nothing whose last success is under `cycle_days - grace_days`.

    Asserted THROUGH the real query rather than by construction, because "the
    reserve only reorders what dueness already returned" is exactly the kind of
    invariant that survives a refactor in prose and not in code.
    """
    fresh = _register(conn, "Zfresh", width=1000, height=1000, step=20)
    _slate_conn(conn, never=3, refreshes=["2026-01-01T00:00:00+00:00"])
    db.assign_schedule(conn, 90, providers=("gsv",))
    # 30 days old: collected, but nowhere near the 83-day wall.
    conn.execute(
        "UPDATE schedule_state SET last_success_at = ? WHERE city_id = ? AND provider = 'gsv'",
        ("2026-06-02T00:00:00+00:00", fresh),
    )
    conn.commit()

    cfg = SchedulerConfig(publish_enabled=False, refresh_slots=3, max_cities_per_day=2)
    slate = _sched._collect_due(
        conn, cfg, date(2026, 7, 2), ["gsv"], max_opt_in=_reserve(cfg, 2), max_cities=2
    )

    assert fresh not in {c.city_id for c in slate.cities}, (
        "a city 30 days past its last success is not due at all, so no reserve can promote it"
    )


def test_a_refresh_is_any_due_channel_with_a_prior_success(conn):
    """`any`, not `all`, and the difference is what the reserve buys.

    A city due on gsv (one prior run) and mapillary (never) yields one second
    gsv interval — exactly the outcome being accumulated — so requiring EVERY
    due channel to have a prior would exclude it for having a newly enabled
    sibling, which is the common case right after a channel is turned on.
    """
    never_ids, _ = _slate_conn(conn, never=4, refreshes=[], provider="gsv")
    mixed = _register(conn, "Zmixed", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "mapillary"))
    conn.execute(
        "UPDATE schedule_state SET last_success_at = ? WHERE city_id = ? AND provider = 'gsv'",
        ("2026-01-01T00:00:00+00:00", mixed),
    )
    conn.commit()

    cfg = _mly_cfg(refresh_slots=1, max_cities_per_day=2)
    slate = _sched._collect_due(
        conn, cfg, date(2026, 7, 2), ["gsv", "mapillary"], max_opt_in=_reserve(cfg, 2), max_cities=2
    )

    assert slate.promoted == 1
    assert [c.city_id for c in slate.cities][:2] == [mixed, never_ids[0]]
    assert slate.providers_for_city[mixed] == ["gsv", "mapillary"]


def test_the_hoist_leads_the_slate_without_evicting_the_reserve(conn):
    """The two reservations compose: the hoist owns the head, the reserve owns
    what is left, and BOTH land inside the cap.

    This is the pairing #308 shipped the other way round. Applied
    reserve-then-hoist, `_reserve_refresh_slots` promoted its refreshes to the
    END of the window and the hoist then displaced the window's LAST cities —
    the same cities — so on prod's derived pair (10 opt-in + 10 refresh of 40)
    the refresh reserve cancelled itself on exactly the nights a KartaView
    widening made the hoist do anything, while still reporting `promoted=10`.

    Bounding the hoist (#282) is what makes this order available: its head is a
    known prefix now, so the reserve can be handed the remainder instead of
    being run first and evicted out of it.
    """
    never_ids, refresh_ids = _slate_conn(conn, never=2, refreshes=["2026-01-01T00:00:00+00:00"])
    krabi = _register(conn, "Krabi", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    db.set_channel_membership(conn, krabi, "kartaview", True, cycle_days=90)
    # Krabi's gsv clock is fresh, so it is due ONLY on the opt-in channel.
    db.record_attempt(conn, krabi, success=True, provider="gsv")

    # A two-city night, one slot to each reservation.
    cfg = _sweep_cfg(publish_enabled=False, refresh_slots=1, max_cities_per_day=2)
    slate = _sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "kartaview"],
        max_opt_in=_reserve(cfg, 2),
        max_cities=2,
    )

    ids = [c.city_id for c in slate.cities]
    assert ids[0] == krabi, "the hoist still owns index 0"
    assert slate.hoisted == 1
    # The refresh is INSIDE the cap, not merely counted. Under reserve-then-hoist
    # this assertion is the one that failed while `promoted` still said 1.
    assert ids[1] == refresh_ids[0]
    assert slate.promoted == 1
    # And what the pair displaced is a never-collected city, which keeps its
    # relative order at the head of the remainder and so leads tomorrow.
    assert ids[2] == never_ids[0]


def test_the_reserve_cannot_promote_into_a_window_the_hoist_filled(conn):
    """The degenerate end of the same composition, stated so it is not read as
    a lost promotion.

    At a one-city cap the hoist takes the only slot, so the refresh reserve has
    a window of zero and reports `promoted=0` — the honest count. The old
    ordering reported 1 here for a refresh the night would never reach.
    """
    _never_ids, refresh_ids = _slate_conn(conn, never=2, refreshes=["2026-01-01T00:00:00+00:00"])
    krabi = _register(conn, "Krabi", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    db.set_channel_membership(conn, krabi, "kartaview", True, cycle_days=90)
    db.record_attempt(conn, krabi, success=True, provider="gsv")

    cfg = _sweep_cfg(publish_enabled=False, refresh_slots=1, max_cities_per_day=1)
    slate = _sched._collect_due(
        conn,
        cfg,
        date(2026, 7, 2),
        ["gsv", "kartaview"],
        max_opt_in=_reserve(cfg, 1),
        max_cities=1,
    )

    ids = [c.city_id for c in slate.cities]
    assert ids[0] == krabi, "the hoist is bounded, but one slot is within its bound"
    assert slate.hoisted == 1
    assert slate.promoted == 0, "no window left to promote into, and it says so"
    assert refresh_ids[0] in ids[1:], "the refresh is still due, just not tonight"


def test_refresh_slots_derives_from_the_city_cap_and_clamps_to_the_window():
    """Unset derives `max_cities_per_day // 4` so the split follows the cap
    from ONE place; an explicit value overrides, 0 included; and the result is
    clamped to the run's actual window so `--limit` cannot be over-reserved.

    No floor on the derivation, deliberately: at a cap of 3 it derives 0,
    because a reserve of 1 out of 3 is not a share, it is a third of the night.
    """
    assert SchedulerConfig(max_cities_per_day=20).effective_refresh_slots(20) == 5
    assert SchedulerConfig(max_cities_per_day=40).effective_refresh_slots(40) == 10
    assert SchedulerConfig(max_cities_per_day=3).effective_refresh_slots(3) == 0
    assert SchedulerConfig(max_cities_per_day=20, refresh_slots=0).effective_refresh_slots(20) == 0
    assert SchedulerConfig(max_cities_per_day=20, refresh_slots=99).effective_refresh_slots(4) == 4
    # Derived from the CONFIG cap, not the window, so a one-off --limit does
    # not silently redefine the standing policy.
    assert SchedulerConfig(max_cities_per_day=40).effective_refresh_slots(100) == 10


def test_a_bad_refresh_slots_key_derives_rather_than_disabling(tmp_path, caplog):
    """Warn-and-fall-back like `_lane_count`, but NOT to 0.

    0 is a meaningful value here (pure breadth-first), so falling back to it
    would make a typo indistinguishable from a deliberate policy choice — on
    the one knob whose whole point is that the policy be stated. TOML booleans
    are Python ints, so `false` is excluded explicitly; it is also exactly what
    someone means by 0, which is why it must not silently land there.
    """
    import logging

    for value in ("false", '"five"', "-1"):
        path = tmp_path / f"cfg_{abs(hash(value))}.toml"
        path.write_text(f"[schedule]\nmax_cities_per_day = 20\nrefresh_slots = {value}\n")
        with caplog.at_level(logging.WARNING, logger="streetscape_scheduler"):
            cfg = load_scheduler_config(str(path))
        assert cfg.refresh_slots is None, value
        assert cfg.effective_refresh_slots(20) == 5, value
        assert "refresh_slots" in caplog.text

    path = tmp_path / "good.toml"
    path.write_text("[schedule]\nmax_cities_per_day = 20\nrefresh_slots = 0\n")
    assert load_scheduler_config(str(path)).refresh_slots == 0


def test_collect_due_has_no_max_cities_default():
    """The same refusal `providers` and `_run_city_loop`'s `max_cities` carry.

    The reserve decides which cities fall INSIDE the cap, so a caller that
    inherited a default here would be reserving slots against a window the loop
    never uses — and the symptom is a slate that looks right and collects the
    wrong cities.
    """
    import inspect

    param = inspect.signature(_sched._collect_due).parameters["max_cities"]
    assert param.default is inspect.Parameter.empty
    assert param.kind is inspect.Parameter.KEYWORD_ONLY


def test_the_reserve_is_on_the_nights_own_record(conn, monkeypatch, caplog):
    """Logged UNCONDITIONALLY, unlike the hoist clause.

    The reserve is live by default and its derived value follows
    `max_cities_per_day`, so which policy a night ran under is not recoverable
    from the config file alone once either knob has moved.
    """
    import logging

    _slate_conn(conn, never=2, refreshes=["2026-01-01T00:00:00+00:00"])

    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        _run_loop_with(
            monkeypatch,
            conn,
            _mly_cfg(refresh_slots=1, max_cities_per_day=2),
            lambda c, p: True,
            today=date(2026, 7, 2),
        )
    assert "refresh_slots=1 (1 promoted)" in caplog.text


# ── enroll-city (issue #248) ────────────────────────────────────────────────


def _enroll_cfg(tmp_path, conn, monkeypatch, **overrides):
    from streetscape_metadata_tracker import scheduler as sched

    cfg = _sweep_cfg(publish_enabled=False, **overrides)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    return cfg


def test_enroll_city_enrolls_and_reports_the_cost_before_it_is_spent(
    conn, monkeypatch, tmp_path, capsys
):
    """ "I typed a slug" has to become "I saw the number".

    Risk 1 of this design is that a hoisted opt-in city can consume essentially
    a whole night, and the mitigation is keeping the enrolled set to cities
    whose estimate is well under one — a decision only possible if the estimate
    is printed at enrolment time.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=10000, height=10000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    assert sched.cmd_enroll_city(cfg, cid, channel="kartaview") == 0
    out = capsys.readouterr().out
    assert "-> MEMBER" in out
    assert "requests" in out and "km" in out
    assert "1 of 1 enabled cities opted in" in out
    assert db.get_channel_membership(conn, cid, "kartaview") == 1


def test_enroll_city_refuses_a_default_membership_channel(conn, monkeypatch, tmp_path):
    """ENROLLING on a default-membership channel is the no-op direction: every
    enabled city is already a member, so a bare enrol cannot make one more of
    one. Only the exclusion direction is a real write there (see the --remove
    tests below), and it pays for itself with the footer's visibility."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    assert sched.cmd_enroll_city(cfg, cid, channel="gsv") == sched.USAGE_EXIT_CODE
    assert sched.cmd_enroll_city(cfg, cid, channel="nope") == sched.USAGE_EXIT_CODE
    assert conn.execute("SELECT COUNT(*) FROM schedule_state").fetchone()[0] == 0


def test_enroll_city_refuses_an_unresolvable_or_disabled_city(conn, monkeypatch, tmp_path):
    """Both are the silent zero-row success this command exists to prevent: a
    typo'd slug matches nothing, and a disabled city can never be due on ANY
    channel because get_due_cities still requires cities.enabled = 1.

    Scoped to the ENROL direction only. Pre-setting an exclusion on a disabled
    city is durable and is the safe rollout order, so --remove/--clear are
    allowed there — pinned separately below."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    assert sched.cmd_enroll_city(cfg, "krabi", channel="kartaview") == sched.USAGE_EXIT_CODE

    conn.execute("UPDATE cities SET enabled = 0 WHERE city_id = ?", (cid,))
    conn.commit()
    assert sched.cmd_enroll_city(cfg, cid, channel="kartaview") == sched.USAGE_EXIT_CODE
    assert db.get_channel_membership(conn, cid, "kartaview") is None


def test_enroll_city_excludes_from_a_default_membership_channel(
    conn, monkeypatch, tmp_path, capsys
):
    """The exclusion direction IS allowed on gsv, which is what makes a city
    collectable on one channel and not another.

    `cities.enabled` is all-or-nothing across all four default-membership
    channels, so without this there is no way to say "collect this city on
    Mapillary now, add GSV later" — and for a 40 km-clamped city GSV is 4M grid
    points, more than a third of a night, against Mapillary's ~500 tiles.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    assert sched.cmd_enroll_city(cfg, cid, channel="gsv", remove=True) == 0
    assert db.get_channel_membership(conn, cid, "gsv") == 0
    assert "explicitly excluded" in capsys.readouterr().out

    # The behaviour the exclusion is FOR: not due on gsv, still due on its
    # sibling default-membership channel. tests/test_db.py pins the query half;
    # this pins that the CLI actually reaches it.
    kw = dict(today=date.today(), cycle_days=90, grace_days=7, max_consecutive_failures=5)
    assert db.get_due_cities(conn, default_membership=True, provider="gsv", **kw) == []
    assert [
        c.city_id
        for c in db.get_due_cities(conn, default_membership=True, provider="mapillary", **kw)
    ] == [cid]

    assert sched.cmd_enroll_city(cfg, cid, channel="gsv", clear=True) == 0
    assert db.get_channel_membership(conn, cid, "gsv") is None


def test_enroll_city_pre_sets_an_exclusion_while_the_city_is_still_disabled(
    conn, monkeypatch, tmp_path, capsys
):
    """Enable-then-exclude is a race against the 02:00 timer; exclude-then-enable
    is not, so the disabled-city refusal is scoped to the enrol direction.

    A city has no schedule_state rows before it is enabled, so it goes straight
    to the head of the stalest-due ordering the first night — which is exactly
    the night a 4M-grid-point city must not be collected on gsv. Pre-setting the
    exclusion writes the row that keeps it out of gsv's list entirely.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    conn.execute("UPDATE cities SET enabled = 0 WHERE city_id = ?", (cid,))
    conn.commit()

    assert sched.cmd_enroll_city(cfg, cid, channel="gsv", remove=True) == 0
    assert db.get_channel_membership(conn, cid, "gsv") == 0
    out = capsys.readouterr().out
    assert "NOTE" in out and "pre-set" in out, "silence here reads as the write having failed"
    # The count must not be scoped to enabled cities: derived as
    # `n_enabled - n_member` it reads "0 explicitly excluded" on the very line
    # confirming an exclusion, because the excluded city is not in n_enabled.
    assert "1 explicitly excluded" in out
    assert db.count_channel_exclusions(conn, "gsv") == 1
    # ...and because the two counts are over DIFFERENT populations, the line has
    # to say so. Unqualified it read "N of N enabled cities collect this
    # channel; 1 explicitly excluded" during exactly this rollout, which reads
    # as the write not having taken -- the confusion the line exists to end.
    assert "1 of them not yet enabled" in out, "the two counts' scopes must be reconciled"
    assert db.count_channel_exclusions(conn, "gsv", enabled_only=True) == 0

    # ... and it binds the moment the city is enabled, with no second command.
    conn.execute("UPDATE cities SET enabled = 1 WHERE city_id = ?", (cid,))
    conn.commit()
    kw = dict(today=date.today(), cycle_days=90, grace_days=7, max_consecutive_failures=5)
    assert db.get_due_cities(conn, default_membership=True, provider="gsv", **kw) == []
    assert [
        c.city_id
        for c in db.get_due_cities(conn, default_membership=True, provider="mapillary", **kw)
    ] == [cid]


def test_enroll_city_flags_reach_cmd_enroll_city_from_the_parser(conn, monkeypatch, tmp_path):
    """Pin the PASS-THROUGH, not just the default (a recurring miss in this repo).

    Every other `--excluded` test calls `cmd_enroll_city(..., excluded=True)`
    directly, so deleting `excluded=args.excluded` in `main()` leaves the whole
    suite green while `--list --excluded` silently lists the MEMBERS instead --
    the wrong answer, silently, which is the failure `--excluded`'s own guard
    exists to prevent. Asserted through `build_parser()` so the wiring is what
    is under test rather than the callee's signature.
    """
    from streetscape_metadata_tracker import scheduler as sched

    parser = sched.build_parser()
    ns = parser.parse_args(["enroll-city", "--channel", "gsv", "--list", "--excluded"])
    assert ns.excluded is True and ns.list_only is True
    assert parser.parse_args(["enroll-city", "X", "--channel", "gsv", "--remove"]).excluded is False

    # And end to end through main(), which is where the kwarg is actually
    # passed: the parser can be perfect and the dispatch still drop it.
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    monkeypatch.setattr(sched, "load_scheduler_config", lambda path: cfg)
    monkeypatch.setattr(sched, "setup_logging", lambda cfg, verbose=False: None)
    seen = {}
    monkeypatch.setattr(sched, "cmd_enroll_city", lambda cfg, *a, **kw: seen.update(kw) or 0)
    monkeypatch.setattr(
        sched.sys,
        "argv",
        [
            "scheduler",
            "--config",
            "x.toml",
            "enroll-city",
            "--channel",
            "gsv",
            "--list",
            "--excluded",
        ],
    )
    assert sched.main() == 0
    assert seen.get("excluded") is True, "--excluded must reach cmd_enroll_city"
    assert seen.get("list_only") is True


def test_enroll_all_refuses_a_default_membership_channel(conn, monkeypatch, tmp_path):
    """--all reaches _bulk_candidates AFTER the write guard, and that helper
    computes effective membership correctly for default_member=True — so
    relaxing --remove without this would silently open `--all --remove --channel
    gsv` against the whole catalog, one keystroke from the kartaview form."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    for kwargs in ({"remove": True}, {"clear": True}, {}):
        assert (
            sched.cmd_enroll_city(cfg, None, channel="gsv", all_cities=True, **kwargs)
            == sched.USAGE_EXIT_CODE
        )
    assert conn.execute("SELECT COUNT(*) FROM schedule_state").fetchone()[0] == 0


def test_enroll_city_excluded_lists_the_explicit_zeroes_and_needs_list(
    conn, monkeypatch, tmp_path, capsys
):
    """Without a way to enumerate exclusions they are invisible: `status` has no
    city filter and prints the whole catalog, and a plain --list on gsv prints
    every member while saying nothing about who is missing.

    It lists the EXPLICIT zeroes, not everyone the membership clause omits: on
    an opt-in channel those are different sets, and only the first records a
    decision somebody made.
    """
    from streetscape_metadata_tracker import scheduler as sched

    kept = _register(conn, "Bend", width=1000, height=1000, step=20)
    dropped = _register(conn, "Krabi", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    # Give BOTH cities a gsv row, as the nightly `assign` does. Without this the
    # only city with a row is the excluded one, and a listing that filtered on
    # "has a row" rather than "member = 0" would look correct.
    db.assign_schedule(conn, 90, providers=("gsv", "mapillary"))

    # On an OPT-IN channel, so the only guard that can refuse it is --excluded's
    # own. Asking this on gsv would be refused by the bare-enrol guard instead
    # and the assertion would pass with the --excluded check deleted.
    assert (
        sched.cmd_enroll_city(cfg, kept, channel="kartaview", excluded=True)
        == sched.USAGE_EXIT_CODE
    ), "--excluded without --list would list the members instead: the wrong answer, silently"

    sched.cmd_enroll_city(cfg, dropped, channel="gsv", remove=True)
    capsys.readouterr()

    assert sched.cmd_enroll_city(cfg, None, channel="gsv", list_only=True, excluded=True) == 0
    out = capsys.readouterr().out
    assert dropped in out
    assert kept not in out, (
        "a city with a NULL member has a schedule_state row but no decision "
        "behind it; it is not an exclusion"
    )
    assert "1 cities explicitly excluded" in out


def test_status_says_excluded_rather_than_not_enrolled_for_an_explicit_zero(
    conn, monkeypatch, tmp_path, capsys
):
    """Two ways of not being a member, two different fixes. A NULL on an opt-in
    channel is "nobody opted this in yet"; an explicit 0 is "somebody took this
    out on purpose", and reading it as the former sends an operator looking for
    an enrolment that was never missing."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    sched.cmd_enroll_city(cfg, cid, channel="gsv", remove=True)
    capsys.readouterr()

    assert sched.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert "excluded" in out
    assert "not enrolled" not in out, "nobody failed to enrol this city; it was taken out"
    # The footer is the visibility that pays for allowing the exclusion at all.
    assert "explicitly excluded" in out


def test_the_membership_footer_stays_silent_without_an_exclusion(
    conn, monkeypatch, tmp_path, capsys
):
    """The property the footer's docstring has always claimed and nothing pinned:
    status/assign output is unchanged until an opt-in channel is enabled OR a
    default-membership channel carries an exclusion. Widening it to print for
    gsv must not make it print for every gsv."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    assert sched.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert "explicitly excluded" not in out
    assert "collect this channel" not in out


def test_enroll_city_remove_and_clear_are_kept_apart(conn, monkeypatch, tmp_path):
    """Indistinguishable to dueness today, deliberately kept apart anyway: an
    explicit 0 persists as an exclusion if this channel's default membership
    ever flips to True (the plausible end-state of "widen after"), while NULL
    flips with it. Collapsing them would put that out of reach of everything but
    hand-SQL."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    sched.cmd_enroll_city(cfg, cid, channel="kartaview")
    assert sched.cmd_enroll_city(cfg, cid, channel="kartaview", remove=True) == 0
    assert db.get_channel_membership(conn, cid, "kartaview") == 0
    assert sched.cmd_enroll_city(cfg, cid, channel="kartaview", clear=True) == 0
    assert db.get_channel_membership(conn, cid, "kartaview") is None


def test_enroll_city_works_before_the_config_block_exists_and_says_so(
    conn, monkeypatch, tmp_path, capsys
):
    """It deliberately does NOT refuse on unwired_channel_errors: enrolment has
    to work BEFORE the channel is runnable or the rollout order is impossible.
    "Nothing collected overnight" is the EXPECTED outcome at that point, so it
    is stated rather than discovered."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=1000, height=1000, step=20)
    cfg = _mly_cfg(publish_enabled=False)  # no kartaview channel configured at all
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    assert sched.cmd_enroll_city(cfg, cid, channel="kartaview") == 0
    assert "NOTE" in capsys.readouterr().out
    assert db.get_channel_membership(conn, cid, "kartaview") == 1


def test_enroll_city_list_reports_the_channels_members(conn, monkeypatch, tmp_path, capsys):
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=1000, height=1000, step=20)
    _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    sched.cmd_enroll_city(cfg, cid, channel="kartaview")
    capsys.readouterr()

    assert sched.cmd_enroll_city(cfg, None, channel="kartaview", list_only=True) == 0
    out = capsys.readouterr().out
    assert cid in out
    assert "1 of 2 enabled cities opted in" in out


def test_enroll_city_list_refuses_a_write_flag_and_accepts_any_channel(
    conn, monkeypatch, tmp_path, capsys
):
    """`--list` is read-only, so it is scoped the OPPOSITE way from the write
    path on one axis and stricter on the other.

    Stricter: argparse's mutually exclusive group covers --remove/--clear but
    not --list, and `list_only` short-circuits the write path — so `--list
    --remove` would otherwise be accepted, ignored and exit 0. That is the
    silent no-op this whole command exists to prevent, shipped by the command
    itself.

    Looser: refusing to LIST a default-membership channel would be a refusal
    with no hazard behind it. The answer there is "every enabled city", which
    is true and occasionally the thing being checked. Only WRITING to one is
    refused, because per-city exclusion there is cities.enabled.
    """
    cid = _register(conn, "Krabi", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    for flag in ("remove", "clear"):
        assert (
            _sched.cmd_enroll_city(cfg, None, channel="kartaview", list_only=True, **{flag: True})
            == _sched.USAGE_EXIT_CODE
        )

    capsys.readouterr()
    assert _sched.cmd_enroll_city(cfg, None, channel="gsv", list_only=True) == 0
    out = capsys.readouterr().out
    assert cid in out, "every enabled city is a member of a default-membership channel"
    assert "1 of 1 enabled cities opted in" in out

    # Writing to one is still refused, and an unknown channel on either path.
    assert _sched.cmd_enroll_city(cfg, cid, channel="gsv") == _sched.USAGE_EXIT_CODE
    assert (
        _sched.cmd_enroll_city(cfg, None, channel="nope", list_only=True) == _sched.USAGE_EXIT_CODE
    )


def test_enroll_all_is_a_dry_run_until_execute(conn, monkeypatch, tmp_path, capsys):
    """`--all` reports and writes NOTHING without `--execute` (issue #282).

    The single-city path has always written immediately and still does; the
    confirmation step is scoped to `--all`, whose blast radius is the whole
    catalog and which is one keystroke from `--all --remove`. This follows the
    `scripts/` convention rather than the rest of this command, deliberately.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for name in ("Krabi", "Bend", "Hue"):
        _register(conn, name, width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    assert sched.cmd_enroll_city(cfg, None, channel="kartaview", all_cities=True) == 0
    out = capsys.readouterr().out
    assert "WOULD ENROL 3 cities" in out
    assert "DRY RUN" in out
    assert sched.db.count_channel_members(conn, "kartaview", False) == 0, "nothing written"


def test_enroll_all_execute_takes_the_cheapest_limit_and_skips_existing_members(
    conn, monkeypatch, tmp_path, capsys
):
    """A tranche is `--limit N` cheapest-first, counted in cities CHANGED.

    Two properties in one case because they are the same claim from both ends.
    Cheapest-first is what keeps a tranche inside one night: a city that
    completes its sweep in a night never writes a checkpoint, so it never meets
    CHECKPOINT_MAX_AGE_S. And already-correct cities are excluded rather than
    re-written, so `--limit 2` means two NEW members — otherwise a tranche could
    silently be a no-op an operator cannot see.
    """
    from streetscape_metadata_tracker import scheduler as sched

    big = _register(conn, "Bigtown", width=8000, height=8000, step=20)
    small = _register(conn, "Smalltown", width=1000, height=1000, step=20)
    mid = _register(conn, "Midtown", width=3000, height=3000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    # Already a member: it must not consume one of the two slots.
    sched.cmd_enroll_city(cfg, small, channel="kartaview")
    capsys.readouterr()

    assert (
        sched.cmd_enroll_city(
            cfg, None, channel="kartaview", all_cities=True, limit=2, execute=True
        )
        == 0
    )
    out = capsys.readouterr().out

    members = {
        r["city_id"]
        for r in conn.execute(
            "SELECT city_id FROM schedule_state WHERE provider = 'kartaview' AND member = 1"
        )
    }
    assert members == {small, mid, big}, "the two remaining cities, not two rows re-touched"
    assert out.index(mid) < out.index(big), "cheapest first"
    assert "FLOOR" in out, "the printed total must never read as a budget"


def test_enroll_all_reports_how_many_nights_the_reservation_needs(
    conn, monkeypatch, tmp_path, capsys
):
    """Enrolling N cities does not mean N collect tomorrow (issues #248/#282).

    The reservation paces the widening, so the enrolled count alone gives an
    operator the wrong model of the night. `--all --execute` says how many
    nights the set it just wrote will actually take.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for i in range(12):
        _register(conn, f"City{i}", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    assert _reserve(cfg) == 5

    sched.cmd_enroll_city(cfg, None, channel="kartaview", all_cities=True, execute=True)
    out = capsys.readouterr().out
    assert "opt_in_cities_per_day=5" in out
    assert "~3 nights" in out, "12 cities at 5 a night rounds UP, never down"


def test_enroll_all_remove_selects_the_members_not_the_whole_catalog(
    conn, monkeypatch, tmp_path, capsys
):
    """`--all --remove` un-enrols the MEMBERS, and nothing else.

    The selection asks whether a city already matches the target, and on an
    opt-in channel that has to mean the EFFECTIVE membership: `assign_schedule`
    leaves almost every row NULL, NULL means "not a member", and `None ==
    False` is False — so comparing the raw column selected all ~1,214 enabled
    cities for a channel with two members, printed `UN-ENROL 1,214 cities`, and
    stamped an explicit 0 across the catalog.

    Not merely a large no-op. It permanently destroys the NULL-vs-explicit-0
    distinction `cmd_enroll_city` keeps on purpose — an explicit 0 survives a
    future flip of the channel default while a NULL flips with it — and
    `--all --remove` is the natural way to undo a tranche.
    """
    from streetscape_metadata_tracker import scheduler as sched

    member = _register(conn, "Krabi", width=1000, height=1000, step=20)
    for name in ("Bend", "Corvallis", "Eugene"):
        _register(conn, name, width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    sched.cmd_enroll_city(cfg, member, channel="kartaview")
    capsys.readouterr()

    assert (
        sched.cmd_enroll_city(
            cfg, None, channel="kartaview", all_cities=True, remove=True, execute=True
        )
        == 0
    )
    assert "UN-ENROL 1 cities" in capsys.readouterr().out

    rows = dict(
        conn.execute("SELECT city_id, member FROM schedule_state WHERE provider = 'kartaview'")
    )
    assert rows[member] == 0, "the one member is now an explicit exclusion"
    assert all(v is None for k, v in rows.items() if k != member), (
        "every non-member keeps its NULL, which is what flips with the channel default"
    )


def test_enroll_all_clear_still_asks_about_the_stored_column(conn, monkeypatch, tmp_path, capsys):
    """`--clear` is the one direction that really is about the raw value.

    It restores NULL, so a row already NULL is unchanged whatever the channel
    default says, while an explicit 0 or 1 is not. Pinned beside the fix above
    because the fix routes `--all`/`--remove` through the EFFECTIVE membership,
    and applying that to `--clear` too would make clearing an explicit 0 on an
    opt-in channel look like a no-op.
    """
    from streetscape_metadata_tracker import scheduler as sched

    excluded = _register(conn, "Krabi", width=1000, height=1000, step=20)
    _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    sched.cmd_enroll_city(cfg, excluded, channel="kartaview", remove=True)
    capsys.readouterr()

    assert (
        sched.cmd_enroll_city(
            cfg, None, channel="kartaview", all_cities=True, clear=True, execute=True
        )
        == 0
    )
    assert "CLEAR 1 cities" in capsys.readouterr().out
    assert db.get_channel_membership(conn, excluded, "kartaview") is None


def test_a_bulk_tranche_is_one_transaction(conn, monkeypatch, tmp_path, capsys):
    """One commit for the tranche, not one per city.

    An interrupted per-city loop leaves an enrolment nobody can size from the
    catalog afterwards, while the command has already printed a count and a
    nights-to-work-through estimate for a set that was never fully written.
    Asserted by counting commits, since the end state is identical either way.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for i in range(5):
        _register(conn, f"City{i}", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    class _CountingConn:
        """Delegates everything, counts commits. `sqlite3.Connection.commit` is
        read-only, so it cannot be patched in place."""

        def __init__(self, inner):
            self._inner = inner
            self.commits = 0

        def commit(self):
            self.commits += 1
            return self._inner.commit()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    counting = _CountingConn(conn)
    monkeypatch.setattr(sched.db, "connect", lambda path: counting)

    sched.cmd_enroll_city(cfg, None, channel="kartaview", all_cities=True, execute=True)
    capsys.readouterr()
    assert counting.commits == 1, f"one commit for 5 cities, got {counting.commits}"
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM schedule_state WHERE provider = 'kartaview' AND member = 1"
        ).fetchone()[0]
        == 5
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"all_cities": True, "list_only": True},
        {"all_cities": True, "limit": 0},
        {"limit": 5},
        {"execute": True},
    ],
    ids=["all-with-list", "limit-below-one", "limit-without-all", "execute-without-all"],
)
def test_enroll_all_refuses_incoherent_flag_combinations(conn, monkeypatch, tmp_path, kwargs):
    """Every one of these would otherwise be accepted, ignored, and exit 0.

    That silent no-op is the exact failure this command exists to prevent, so
    it must not ship one of its own. `--execute` without `--all` is refused
    rather than treated as a harmless nudge, because accepting it would imply
    the single-city path had ever needed confirming.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    city = None if kwargs.get("all_cities") else cid
    assert sched.cmd_enroll_city(cfg, city, channel="kartaview", **kwargs) == sched.USAGE_EXIT_CODE
    assert sched.db.count_channel_members(conn, "kartaview", False) == 0, "no row written"


def test_enroll_all_refuses_a_city_argument(conn, monkeypatch, tmp_path):
    """`--all` plus CITY is ambiguous by the whole catalog, so it is refused
    rather than resolved by precedence."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    assert (
        sched.cmd_enroll_city(cfg, cid, channel="kartaview", all_cities=True)
        == sched.USAGE_EXIT_CODE
    )
    assert sched.db.count_channel_members(conn, "kartaview", False) == 0


# ── enable-city (issue #374) ────────────────────────────────────────────────

_OPT_IN = ("kartaview", "kartaview_streets", "panoramax", "panoramax_streets")


def _enable_setup(conn, monkeypatch, tmp_path, *, enabled=False, upper_bound=42):
    """A registered city, the catalog pinned to `conn`, and the screen's fetch answered."""
    from streetscape_metadata_tracker import panoramax_screen
    from tests.conftest import panoramax_screen_fetch

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    if not enabled:
        db.set_city_enabled(conn, cid, False)
    calls = []
    monkeypatch.setattr(
        panoramax_screen, "_fetch_tile", panoramax_screen_fetch(upper_bound, calls=calls)
    )
    return cid, _enroll_cfg(tmp_path, conn, monkeypatch), calls


def test_enable_city_enables_and_enrols_the_opt_in_channels(conn, monkeypatch, tmp_path, capsys):
    cid, cfg, calls = _enable_setup(conn, monkeypatch, tmp_path)

    assert _sched.cmd_enable_city(cfg, cid) == 0

    assert db.resolve_city(conn, cid).enabled
    assert {c: db.get_channel_membership(conn, cid, c) for c in _OPT_IN} == dict.fromkeys(
        _OPT_IN, 1
    )
    assert len(calls) == 1, "the one-city screen ran"
    assert "first nightly run" in capsys.readouterr().out


def test_enable_city_refuses_an_unknown_city(conn, monkeypatch, tmp_path):
    _cid, cfg, calls = _enable_setup(conn, monkeypatch, tmp_path)
    assert _sched.cmd_enable_city(cfg, "no-such-city") == _sched.USAGE_EXIT_CODE
    assert calls == []


def test_enable_city_refuses_an_already_enabled_city(conn, monkeypatch, tmp_path, caplog):
    """That path is enroll-city's; re-running the gates on it would be the backfill."""
    cid, cfg, calls = _enable_setup(conn, monkeypatch, tmp_path, enabled=True)
    assert _sched.cmd_enable_city(cfg, cid) == _sched.USAGE_EXIT_CODE
    assert "enroll-city" in caplog.text
    assert calls == []
    assert conn.execute("SELECT COUNT(*) FROM schedule_state").fetchone()[0] == 0


def test_enable_city_dry_run_writes_nothing(conn, monkeypatch, tmp_path, capsys):
    cid, cfg, calls = _enable_setup(conn, monkeypatch, tmp_path)

    assert _sched.cmd_enable_city(cfg, cid, dry_run=True) == 0

    assert not db.resolve_city(conn, cid).enabled
    assert conn.execute("SELECT COUNT(*) FROM schedule_state").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM provider_screen").fetchone()[0] == 0
    assert calls == []
    assert "WOULD ENABLE" in capsys.readouterr().out


def test_enable_city_no_opt_in_enables_without_enrolling(conn, monkeypatch, tmp_path):
    cid, cfg, calls = _enable_setup(conn, monkeypatch, tmp_path)

    assert _sched.cmd_enable_city(cfg, cid, opt_in=False) == 0

    assert db.resolve_city(conn, cid).enabled
    assert {c: db.get_channel_membership(conn, cid, c) for c in _OPT_IN} == dict.fromkeys(
        _OPT_IN, None
    )
    assert calls == []


def test_enable_city_enrols_before_it_enables(conn, monkeypatch, tmp_path):
    """
    The same ordering rule as a pre-set exclusion: the moment the city is
    enabled the 02:00 timer can reach it, so its opt-in pairs must already be set.
    """
    cid, cfg, _calls = _enable_setup(conn, monkeypatch, tmp_path)
    seen = []
    real_enable = db.set_city_enabled

    def spy(c, city_id, enabled):
        seen.append({ch: db.get_channel_membership(c, city_id, ch) for ch in _OPT_IN})
        real_enable(c, city_id, enabled)

    monkeypatch.setattr(_sched.db, "set_city_enabled", spy)

    assert _sched.cmd_enable_city(cfg, cid) == 0
    # Exactly one flip, and at that instant every pair is already set.
    assert seen == [dict.fromkeys(_OPT_IN, 1)]


def test_enable_city_assigns_the_default_channels_a_schedule_row(conn, monkeypatch, tmp_path):
    """`assign_schedule` runs, as after import-bundle, so `status` shows the city's stagger."""
    cid, cfg, _calls = _enable_setup(conn, monkeypatch, tmp_path)

    assert _sched.cmd_enable_city(cfg, cid) == 0

    rows = {
        r["provider"]
        for r in conn.execute("SELECT provider FROM schedule_state WHERE city_id = ?", (cid,))
    }
    assert "gsv" in rows


def _main_with(monkeypatch, argv, target):
    monkeypatch.setattr(_sched.sys, "argv", ["scheduler", *argv])
    monkeypatch.setattr(_sched, "load_scheduler_config", lambda path: _publishing_cfg())
    monkeypatch.setattr(_sched, "setup_logging", lambda cfg, verbose=False: None)
    seen = {}
    monkeypatch.setattr(_sched, target, lambda cfg, *a, **kw: seen.update(kw) or 0)
    assert _sched.main() == 0
    return seen


def test_main_forwards_enroll_kartaview_to_import_bundle(monkeypatch):
    seen = _main_with(
        monkeypatch, ["import-bundle", "d", "--enable", "--enroll-kartaview"], "cmd_import_bundle"
    )
    assert seen["enroll_kartaview"] is True
    assert seen["opt_in"] is True


def test_main_forwards_no_opt_in_to_assess_city(monkeypatch):
    seen = _main_with(monkeypatch, ["assess-city", "Bend, OR", "--no-opt-in"], "cmd_assess_city")
    assert seen["opt_in"] is False
    assert seen["enroll_kartaview"] is False


def test_enable_city_is_wired_into_the_parser():
    args = _sched.build_parser().parse_args(
        ["enable-city", "Bend", "--dry-run", "--no-opt-in", "--enroll-kartaview"]
    )
    assert (args.command, args.city, args.dry_run, args.no_opt_in, args.enroll_kartaview) == (
        "enable-city",
        "Bend",
        True,
        True,
        True,
    )


def test_the_enrolment_cost_note_says_when_it_is_the_geometry_tier(
    conn, monkeypatch, tmp_path, capsys
):
    """The estimate an operator enrols against is a FLOOR, and nothing
    downstream absorbs the miss.

    estimate_kartaview_requests' tier 2 must assume the default r=1000 because
    the working radius is a property of the location; an r=500 metro costs ~4x
    it. No city has a cataloged KartaView run, so tier 2 is what every
    enrolment prints today — and the daily budget guard is a pre-flight check
    against this same number while the child is handed no request cap at all
    (#273), which makes the operator reading this line the last gate.
    """
    cid = _register(conn, "Krabi", width=10000, height=10000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    assert _sched.cmd_enroll_city(cfg, cid, channel="kartaview") == 0
    assert "GEOMETRY estimate" in capsys.readouterr().out

    # A prior sweep is the observed tier, and the caveat goes away with it.
    db.register_run(
        conn,
        city_id=cid,
        run_date=date(2026, 6, 1),
        csv_filename="x.csv.gz",
        total_points=1,
        provider="kartaview",
        api_requests=5_000,
    )
    assert _sched.cmd_enroll_city(cfg, cid, channel="kartaview") == 0
    out = capsys.readouterr().out
    assert "GEOMETRY estimate" not in out
    assert "~5,000 requests" in out, "and the observed number is what it prices"


def test_status_marks_a_non_member_rather_than_printing_enabled_yes(
    conn, monkeypatch, tmp_path, capsys
):
    """`c.enabled` alone would print `yes` for a non-member whose DUE column
    stays permanently blank, which reads as "the scheduler is broken" rather
    than "this city is not enrolled in this channel" (issue #248, risk 3)."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    db.assign_schedule(conn, 90, providers=tuple(cfg.enabled_providers()))

    assert sched.cmd_status(cfg) == 0
    out = capsys.readouterr().out
    assert "not enrolled" in out
    assert "kartaview: 0 of 1 enabled cities opted in" in out


def test_street_estimate_prefers_a_prior_walk_and_rescales_for_spacing(conn):
    from streetscape_metadata_tracker.scheduler import estimate_street_samples

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    db.register_street_walk(
        conn,
        city_id=cid,
        run_date=date(2026, 7, 1),
        csv_filename="w.csv.gz",
        spacing_m=15.0,
        sample_points=1000,
    )
    # Same spacing → the exact prior count.
    assert estimate_street_samples(conn, city, 15) == 1000
    # Halving the spacing doubles the samples along a fixed network length.
    assert estimate_street_samples(conn, city, 30) == 500


def test_street_estimate_falls_back_to_frozen_network_then_area(conn):
    from streetscape_metadata_tracker.scheduler import estimate_street_samples

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)

    # No walk, no network → the area proxy (25 km² * 7.45 km/km² / 15 m).
    area_only = estimate_street_samples(conn, city, 15)
    assert 10_000 < area_only < 14_000

    conn.execute(
        """INSERT INTO street_networks (city_id, network_type, graphml_filename,
           node_count, edge_count, fetched_at)
           VALUES (?, 'drive', 'x.graphml', 100, 1000, '2026-07-01T00:00:00+00:00')""",
        (cid,),
    )
    conn.commit()
    # A frozen network is more specific than the area proxy, so it wins.
    assert estimate_street_samples(conn, city, 15) == int(1000 * 4.2)


def test_street_estimate_does_not_reuse_another_network_types_walk(conn):
    """A drive walk says nothing about how much work an all_public walk is.

    Reusing it would badly under-budget the night (all_public adds every
    footway, path, cycleway, alley and driveway), so each step of the estimate
    filters on network type. Falling through to the area proxy is scaled UP for
    a broad network, deliberately over-estimating so the guard defers rather
    than overruns.
    """
    from streetscape_metadata_tracker.scheduler import estimate_street_samples

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    db.register_street_walk(
        conn,
        city_id=cid,
        run_date=date(2026, 7, 1),
        csv_filename="w_drive.csv.gz",
        network_type="drive",
        spacing_m=15.0,
        sample_points=1000,
    )
    conn.execute(
        """INSERT INTO street_networks (city_id, network_type, graphml_filename,
           node_count, edge_count, fetched_at)
           VALUES (?, 'drive', 'x.graphml', 100, 1000, '2026-07-01T00:00:00+00:00')""",
        (cid,),
    )
    conn.commit()

    assert estimate_street_samples(conn, city, 15, "drive") == 1000
    broad = estimate_street_samples(conn, city, 15, "all_public")
    assert broad != 1000  # neither the drive walk nor the drive network leaked
    assert broad > 1000  # and the broad fallback over-estimates, never under

    # Once the city has its OWN broad walk, that exact count takes over.
    db.register_street_walk(
        conn,
        city_id=cid,
        run_date=date(2026, 7, 2),
        csv_filename="w_broad.csv.gz",
        network_type="all_public",
        spacing_m=15.0,
        sample_points=2600,
    )
    assert estimate_street_samples(conn, city, 15, "all_public") == 2600
    assert estimate_street_samples(conn, city, 15, "drive") == 1000


def test_street_channel_passes_its_network_type_to_the_collector(conn):
    """Each network type is its own series, so the configured type must reach
    the collector — otherwise the channel silently walks 'drive' forever."""
    from streetscape_metadata_tracker.scheduler import ProviderConfig, _street_collect_cmd

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = SchedulerConfig(providers={"gsv_streets": ProviderConfig(network_type="all_public")})
    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 8), "gsv_streets", 10, 100)
    assert "--network-type" in cmd
    assert cmd[cmd.index("--network-type") + 1] == "all_public"

    # Default config still walks the drive network.
    default_cmd = _street_collect_cmd(
        SchedulerConfig(providers={"gsv_streets": ProviderConfig()}),
        city,
        date(2026, 7, 8),
        "gsv_streets",
        10,
        100,
    )
    assert default_cmd[default_cmd.index("--network-type") + 1] == "drive"


def test_the_kartaview_walk_child_is_told_the_pace_its_timeout_assumes(conn):
    """#238's fourth fail-open arm, arriving at the walk channel (#258).

    `_kartaview_timeout_seconds` divides the sweep estimate by the CONFIGURED
    rate. A child left on the collector's own default would then be measured
    against a rate the sweep never used — and the failure is a SIGKILL
    mid-sweep, which records no `api_usage` (the spend vanishes from the daily
    ledger) and burns one of the five `consecutive_failures` that only a
    success resets.

    Pinned as a PASS-THROUGH, not a default: the configured value is mutated,
    because asserting the shipped 16 would pass just as well against a call
    site that hardcoded it.
    """
    from streetscape_metadata_tracker.scheduler import ProviderConfig, _street_collect_cmd

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)

    def rate_in_cmd(pc):
        cmd = _street_collect_cmd(
            SchedulerConfig(providers={"kartaview_streets": pc}),
            city,
            date(2026, 7, 8),
            "kartaview_streets",
            10,
            100,
        )
        if "--kartaview-max-requests-per-minute" not in cmd:
            return None
        return cmd[cmd.index("--kartaview-max-requests-per-minute") + 1]

    assert rate_in_cmd(ProviderConfig(max_requests_per_minute=16)) == "16"
    assert rate_in_cmd(ProviderConfig(max_requests_per_minute=7)) == "7"
    # Unset means the collector's own default, and the timeout derivation then
    # reads that same default — so the flag is omitted rather than guessed at.
    assert rate_in_cmd(ProviderConfig()) is None
    # Never the Mapillary flag: they pace different hosts at different rates.
    cmd = _street_collect_cmd(
        SchedulerConfig(
            providers={"kartaview_streets": ProviderConfig(max_requests_per_minute=16)}
        ),
        city,
        date(2026, 7, 8),
        "kartaview_streets",
        10,
        100,
    )
    assert "--mapillary-max-requests-per-minute" not in cmd
    # And the child walks the KartaView imagery series, from STREET_CHANNELS.
    assert cmd[cmd.index("--provider") + 1] == "kartaview"


def test_the_kartaview_walk_ranks_immediately_after_the_grid_sweep():
    """Adjacency is a COST decision (#258/#290), not tidiness.

    Both channels read one sweep of one bbox. Whichever launches first pays and
    promotes it into the shared census cache; the second then prices at 0
    through `_channel_estimate`. Anything ranked BETWEEN them is the ordering
    that is actually wrong — a night that reaches one but not the other pays
    full price on the next.
    """
    cfg = SchedulerConfig(
        providers={
            p: ProviderConfig()
            for p in (
                "gsv",
                "gsv_streets",
                "mapillary",
                "mapillary_streets",
                "kartaview",
                "kartaview_streets",
            )
        }
    )
    order = cfg.enabled_providers()
    assert order.index("kartaview_streets") == order.index("kartaview") + 1
    # The sweep pair stays LAST as a pair: #238's argument is that a multi-hour
    # sweep absorbs deadline truncation most cheaply, and it applies to both.
    assert order[-2:] == ["kartaview", "kartaview_streets"]


def test_mapillary_street_estimate_is_tiles_not_samples(conn):
    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    # The whole reason Mapillary streets can be scheduled everywhere: its cost
    # is the tile census, identical to the grid provider's and unrelated to
    # how many sample points get scored.
    assert estimate_requests(city, "mapillary_streets", conn=conn) == estimate_requests(
        city, "mapillary"
    )
    assert estimate_requests(city, "gsv_streets", conn=conn) > estimate_requests(
        city, "mapillary_streets", conn=conn
    )


def test_kartaview_street_estimate_is_the_sweep_not_the_grid_formula(conn):
    """The #238 fail-open shape, arriving at the walk channel (#258).

    An unlisted channel falls through `estimate_requests` to the GSV GRID
    formula — `(w/step + 1) * (h/step + 1)`, tens of thousands of "requests"
    for a bbox the sweep covers in a handful of circles — and that number
    feeds BOTH budget gates. Wrong in both directions: it defers a city that
    fits, and under #274 a city whose estimate exceeds the budget is skipped
    *permanently* rather than deferred.

    Asserted against the grid formula explicitly rather than as "small",
    because "smaller than GSV" is also true of the tile count and would not
    distinguish a walk that had silently inherited the wrong census.
    """
    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)

    # Same sweep as the grid channel, priced the same way: one observation,
    # two ledgers.
    assert estimate_requests(city, "kartaview_streets", conn=conn) == estimate_requests(
        city, "kartaview", conn=conn
    )
    grid_formula = (city.grid_width_m // city.step_m + 1) * (city.grid_height_m // city.step_m + 1)
    assert estimate_requests(city, "kartaview_streets", conn=conn) < grid_formula

    # And independent of spacing, which is what makes it schedulable at all:
    # there is no per-sample endpoint, the walk joins the census locally.
    assert estimate_requests(
        city, "kartaview_streets", conn=conn, spacing_m=15
    ) == estimate_requests(city, "kartaview_streets", conn=conn, spacing_m=30)
    assert estimate_requests(city, "gsv_streets", conn=conn) > estimate_requests(
        city, "kartaview_streets", conn=conn
    )


def test_the_kartaview_walk_is_timed_by_the_SWEEP_rate_fraction(conn, monkeypatch):
    """Without its arm in `city_timeout_seconds` the channel reaches the
    GENERIC per-point derivation instead of `_kartaview_timeout_seconds` (#238).

    Asserting "> the flat floor" or "== the grid channel's timeout" does NOT
    catch that, and both were tried: `_ACHIEVED_RATE_FRACTION` and
    `_SWEEP_ACHIEVED_RATE_FRACTION` are BOTH 0.5 today, and the estimate arm
    already routes this channel to the sweep count, so the two paths currently
    compute the identical number. Pinning that equality would pin a
    coincidence — the same trap as pinning `census => not hasCopyrightFilter`
    on the registry — and it would go on passing while the channel quietly took
    the wrong path.

    So pin the DERIVATION instead: move the sweep's own rate fraction and the
    walk's timeout must move with it. The two constants are documented as
    separate quantities (the sweep's is deliberately loose because per-request
    latency competes with a 16/min pacing interval), so they are free to part
    company, and on the day they do this channel must follow the sweep.
    """
    from streetscape_metadata_tracker import scheduler as sched

    floor_min = 180
    cfg = SchedulerConfig(
        city_timeout_minutes=floor_min,
        providers={
            "kartaview": ProviderConfig(max_requests_per_minute=16),
            "kartaview_streets": ProviderConfig(max_requests_per_minute=16),
        },
    )
    cid = _register(conn, "Metropolis", width=40000, height=40000, step=20)
    city = db.resolve_city(conn, cid)

    baseline = sched.city_timeout_seconds(cfg, city, "kartaview_streets", conn=conn)
    assert baseline > floor_min * 60, "fell through to the flat floor"

    # Halving the ACHIEVED fraction doubles the paced time, for both KartaView
    # channels and only for them.
    monkeypatch.setattr(sched, "_SWEEP_ACHIEVED_RATE_FRACTION", 0.25)
    slower = sched.city_timeout_seconds(cfg, city, "kartaview_streets", conn=conn)
    assert slower > baseline, "walk is not timed off the sweep's rate fraction"
    assert slower == sched.city_timeout_seconds(cfg, city, "kartaview", conn=conn)


def test_street_timeout_scales_like_gsv_not_the_flat_floor(conn):
    """A 247k-sample city (Seattle) must not inherit the flat floor and get
    SIGKILLed 20 minutes into its crawl."""
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    cfg = _street_cfg(city_timeout_minutes=180, max_requests_per_minute=24_000)
    floor = 180 * 60
    cid = _register(conn, "Metropolis", width=40000, height=40000, step=20)
    city = db.resolve_city(conn, cid)
    db.register_street_walk(
        conn,
        city_id=cid,
        run_date=date(2026, 7, 1),
        csv_filename="w.csv.gz",
        spacing_m=15.0,
        sample_points=2_000_000,
    )
    assert city_timeout_seconds(cfg, city, "gsv_streets", conn=conn) > floor
    # Mapillary streets reads a handful of tiles — the floor is plenty.
    assert city_timeout_seconds(cfg, city, "mapillary_streets", conn=conn) == floor


def test_street_channel_dispatches_to_the_road_walk_collector(conn, monkeypatch, tmp_path):
    """The scheduler must run the road-walk CLI for a street channel, with the
    imagery provider, the isolated daily budget, and the catalog path."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    captured = {}

    def fake_run(cmd, timeout=None, cwd=None, **kwargs):
        captured["cmd"] = cmd

        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(sched.subprocess, "run", fake_run)
    cfg = _street_cfg(db_path="/tmp/x.db", data_dir="/tmp/data", log_dir=str(tmp_path))
    assert sched._run_one_city(
        cfg, city, date(2026, 7, 1), "gsv_streets", daily_budget=12345, conn=conn
    )

    cmd = captured["cmd"]
    assert "streetscape_street_analyzer.collect" in cmd
    assert cmd[cmd.index("--provider") + 1] == "gsv"  # the imagery provider
    assert cmd[cmd.index("--daily-budget") + 1] == "12345"
    assert cmd[cmd.index("--db-path") + 1] == "/tmp/x.db"
    assert cmd[cmd.index("--spacing") + 1] == "15"
    assert cmd[cmd.index("--run-date") + 1] == "2026-07-01"
    assert cmd[cmd.index("--") + 1] == city.display_name


def test_mapillary_street_dispatch_omits_per_minute_pacing(conn, monkeypatch, tmp_path):
    """Pacing is meaningless for a tile census; passing it would imply the
    collector meters per-request like the GSV arm."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    captured = {}

    def fake_run(cmd, timeout=None, cwd=None, **kwargs):
        captured["cmd"] = cmd

        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(sched.subprocess, "run", fake_run)
    assert sched._run_one_city(
        _street_cfg(log_dir=str(tmp_path)), city, date(2026, 7, 1), "mapillary_streets", conn=conn
    )
    cmd = captured["cmd"]
    assert cmd[cmd.index("--provider") + 1] == "mapillary"
    assert "--max-requests-per-minute" not in cmd


def test_street_dispatch_passes_the_full_budget_not_the_remainder(conn, monkeypatch, data_dir):
    """
    ``--daily-budget`` is the channel's whole ceiling, because the collector
    re-reads the same api_usage ledger and subtracts today's spend itself.

    Passing ``budget - used`` made the child's guard ``2*used + est > budget``,
    so once a street channel was ~half spent every remaining city aborted with
    exit 1 — which the scheduler counts as a real failure, driving the city
    toward max_consecutive_failures and out of the due set entirely.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    cfg = _street_cfg(data_dir=data_dir, publish_enabled=False)
    budget = cfg.providers["gsv_streets"].daily_request_budget
    today = date(2026, 7, 2)
    # More than half of it already spent — the regime where the old arithmetic
    # started rejecting cities that comfortably fit.
    already = int(budget * 0.6)
    db.add_api_usage(conn, today, already, provider="gsv_streets")

    seen = {}
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            seen.setdefault(provider, daily_budget) is not None or True
        ),
    )
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})

    sched.cmd_run_due(cfg, today=today)

    assert seen["gsv_streets"] == budget
    assert seen["gsv_streets"] != budget - already  # the old, doubled-counting value


def test_street_channels_share_the_grid_stagger_day(conn):
    """Paired snapshots: a city's street walk lands the same night as its grid
    run, because day_of_cycle is hashed from city_id alone."""
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90, providers=("gsv", "gsv_streets", "mapillary_streets"))
    days = {
        r["provider"]: r["day_of_cycle"]
        for r in conn.execute(
            "SELECT provider, day_of_cycle FROM schedule_state WHERE city_id = ?", (cid,)
        ).fetchall()
    }
    assert len(set(days.values())) == 1
    assert set(days) == {"gsv", "gsv_streets", "mapillary_streets"}


WALK_DATE = date(2026, 7, 28)


def _orphan_walk(
    conn,
    data_dir,
    *,
    provider="gsv",
    network_type="drive",
    spacing=15,
    samples=4,
    with_network_type_key=True,
    corrupt=False,
    write_csv=True,
    coverage_by_highway=None,
    lengths=None,
):
    """A finished road walk with artifacts on disk but no catalog row — the
    Berlin shape: the crawl completed and both files were written, then the
    subprocess died before register_street_walk.

    ``with_network_type_key=False`` reproduces an artifact written before the
    network-type series existed (it carries no such key at all)."""
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    stem = generate_streetwalk_filename(
        city.city_id,
        city.grid_width_m,
        city.grid_height_m,
        city.step_m,
        spacing,
        WALK_DATE,
        provider=provider,
        network_type=network_type,
    )
    csv_name = stem + ".csv.gz"
    coverage_name = streetwalk_coverage_filename(csv_name)

    if write_csv:
        with gzip.open(os.path.join(data_dir, csv_name), "wt", encoding="utf-8") as fh:
            fh.write("query_lat,query_lon,status\n")
            for i in range(samples):
                fh.write(f"44.0{i},-121.0{i},OK\n")

    if corrupt:
        with gzip.open(os.path.join(data_dir, coverage_name), "wt", encoding="utf-8") as fh:
            fh.write('{"type": "FeatureCollection", "featur')  # truncated mid-write
    else:
        metadata = {
            "schema_version": 1,
            "kind": "streetwalk_coverage",
            "city_id": city.city_id,
            "provider": provider,
            "run_date": WALK_DATE.isoformat(),
            "spacing_m": spacing,
            "match_dist_m": 25.0,
            "source_csv": csv_name,
            "totals": {
                "edges": 120,
                "edges_fully_covered": 100,
                "mean_edge_coverage": 0.82,
                "coverage_pct_by_length": 82.2,
                "coverage_pct_by_length_any": 85.0,
            },
        }
        # Left out by default: the base totals block above reproduces an
        # artifact written BEFORE the v12 length keys existed, which the
        # salvage path must tolerate. Pass `lengths` for a current artifact.
        if lengths is not None:
            metadata["totals"].update(lengths)
        if with_network_type_key:
            metadata["network_type"] = network_type
        if coverage_by_highway is not None:
            metadata["coverage_by_highway"] = coverage_by_highway
        with gzip.open(os.path.join(data_dir, coverage_name), "wt", encoding="utf-8") as fh:
            json.dump(
                {"type": "FeatureCollection", "features": [], "properties": {"metadata": metadata}},
                fh,
            )

    return city, csv_name, coverage_name


def _walk_row(conn, city_id, provider="gsv", network_type="drive"):
    return conn.execute(
        "SELECT * FROM street_walks WHERE city_id = ? AND provider = ? "
        "AND network_type = ? AND run_date = ?",
        (city_id, provider, network_type, WALK_DATE.isoformat()),
    ).fetchone()


def test_reconcile_orphaned_walk_catalogs_a_finished_crawl(conn, data_dir, monkeypatch):
    """The Berlin regression: a walk that crawled, wrote both artifacts, then died
    before register_street_walk must be salvaged from those artifacts rather than
    re-crawled at full cost next cycle."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    city, csv_name, coverage_name = _orphan_walk(conn, data_dir, samples=4)
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is True

    row = _walk_row(conn, city.city_id)
    assert row is not None
    assert row["csv_filename"] == csv_name
    assert row["coverage_filename"] == coverage_name
    assert row["edges_total"] == 120
    assert row["coverage_pct_by_length"] == 82.2
    assert row["coverage_pct_by_length_any"] == 85.0
    assert row["match_dist_m"] == 25.0
    # sample_points is not in the artifact; it comes from the snapshot's rows,
    # and for GSV that row count is also the request count (one request each).
    assert row["sample_points"] == 4
    assert row["api_requests"] == 4


def test_reconcile_orphaned_walk_salvages_the_v12_lengths(conn, data_dir, monkeypatch):
    """A salvaged walk carries its street kilometres too. Without this the
    streets page would show the walk with a blank length forever: the backfill
    script only targets rows whose artifact it can still find, and nothing else
    ever revisits a salvaged row."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    city, _, _ = _orphan_walk(
        conn,
        data_dir,
        lengths={
            "length_km": 382.3,
            "length_km_covered": 314.25,
            "length_km_covered_any": 325.0,
            "median_covered_age_years": 1.75,
        },
    )
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is True

    row = _walk_row(conn, city.city_id)
    assert row["length_km"] == 382.3
    assert row["length_km_covered"] == 314.25
    assert row["length_km_covered_any"] == 325.0
    assert row["median_covered_age_years"] == 1.75


def test_reconcile_orphaned_walk_tolerates_an_artifact_without_lengths(conn, data_dir, monkeypatch):
    """The salvage path reads whatever artifact is on disk, including ones
    written before the v12 keys existed. Their absence must leave NULLs, not
    raise — a KeyError here would turn a recoverable walk into a re-crawl at
    full API cost, which is the whole thing the salvage exists to prevent."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    city, _, _ = _orphan_walk(conn, data_dir)  # no `lengths` → pre-v12 artifact
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is True

    row = _walk_row(conn, city.city_id)
    assert row["coverage_pct_by_length"] == 82.2  # the walk is still cataloged
    assert row["length_km"] is None
    assert row["median_covered_age_years"] is None


def test_reconcile_orphaned_walk_refreshes_the_manifest(conn, data_dir, monkeypatch):
    """A salvaged walk that isn't advertised is invisible: the city page finds
    streetwalk artifacts only through the sidecar manifest."""
    from streetscape_metadata_tracker import scheduler as sched

    regenerated = []
    monkeypatch.setattr(
        sched,
        "generate_streetwalk_manifest",
        lambda c, d: regenerated.append(d) or {"walks": []},
    )
    city, _, _ = _orphan_walk(conn, data_dir)
    cfg = _street_cfg(data_dir=data_dir)
    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE)
    assert regenerated == [cfg.data_dir]


def test_reconcile_orphaned_walk_without_artifacts_is_a_genuine_failure(conn, data_dir):
    """Nothing on disk → nothing to salvage; the caller records a real failure."""
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is False
    assert _walk_row(conn, city.city_id) is None


def test_reconcile_orphaned_walk_rejects_a_corrupt_artifact(conn, data_dir):
    """A truncated coverage file says nothing about coverage and must not become
    a catalog row — that would publish a walk with no numbers behind it."""
    city, _, _ = _orphan_walk(conn, data_dir, corrupt=True)
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is False
    assert _walk_row(conn, city.city_id) is None


def test_reconcile_orphaned_walk_takes_network_type_from_the_channel(conn, data_dir, monkeypatch):
    """Walks written before the network-type series carry no network_type key
    (Berlin's does not), so the channel's configured type is authoritative —
    and it is part of the street_walks key, so getting it wrong mis-files the row."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.scheduler import ProviderConfig

    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    city, csv_name, _ = _orphan_walk(
        conn, data_dir, network_type="all_public", with_network_type_key=False
    )
    cfg = _street_cfg(data_dir=data_dir)
    cfg.providers["gsv_streets"] = ProviderConfig(network_type="all_public")

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is True

    row = _walk_row(conn, city.city_id, network_type="all_public")
    assert row is not None
    assert "allpublic" in row["csv_filename"]  # the artifact it actually salvaged


def test_reconcile_orphaned_walk_leaves_mapillary_requests_null(conn, data_dir, monkeypatch):
    """Mapillary's cost is a z14 tile census independent of the sample count, and
    the artifacts don't record it. NULL means 'not measured' — writing the sample
    count there would invent a cost the walk never paid."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    city, _, _ = _orphan_walk(conn, data_dir, provider="mapillary", samples=6)
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "mapillary_streets", WALK_DATE) is True

    row = _walk_row(conn, city.city_id, provider="mapillary")
    assert row["sample_points"] == 6
    assert row["api_requests"] is None


def test_reconcile_salvages_coverage_by_highway(conn, data_dir, monkeypatch):
    """The per-bucket breakdown rides along in the artifact metadata (issue
    #101), so the salvage catalogs it like every other stat."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    breakdown = {"residential": {"edges": 80, "coverage_pct_by_length": 84.0}}
    city, _, _ = _orphan_walk(conn, data_dir, coverage_by_highway=breakdown)
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is True
    row = _walk_row(conn, city.city_id)
    assert json.loads(row["coverage_by_highway"]) == breakdown


def test_reconcile_tolerates_artifact_without_breakdown(conn, data_dir, monkeypatch):
    """A pre-#101 artifact carries no coverage_by_highway key; the column stays
    NULL and the salvage still succeeds — a missing breakdown must never cost
    a fully-paid-for crawl its catalog row."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    city, _, _ = _orphan_walk(conn, data_dir)  # default: no breakdown key
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is True
    assert _walk_row(conn, city.city_id)["coverage_by_highway"] is None


def test_reconcile_computes_diff_when_previous_walk_exists(conn, data_dir, monkeypatch):
    """The salvage path is exactly where the collect-side diff was lost (the
    crash landed in the tail), so reconcile computes it too (issue #101)."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.naming import generate_streetwalk_filename as gen_walk

    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    city, _, _ = _orphan_walk(conn, data_dir)

    # A prior cataloged walk of the same series and sample frame, with its
    # artifact on disk (empty feature list — the diff still records a row).
    prev_date = date(2026, 5, 1)
    prev_stem = gen_walk(
        city.city_id, city.grid_width_m, city.grid_height_m, city.step_m, 15, prev_date
    )
    prev_csv = prev_stem + ".csv.gz"
    prev_coverage = streetwalk_coverage_filename(prev_csv)
    with gzip.open(os.path.join(data_dir, prev_coverage), "wt", encoding="utf-8") as fh:
        json.dump(
            {
                "type": "FeatureCollection",
                "features": [],
                "properties": {"metadata": {"totals": {"coverage_pct_by_length": 80.0}}},
            },
            fh,
        )
    prev_walk_id = db.register_street_walk(
        conn,
        city_id=city.city_id,
        run_date=prev_date,
        csv_filename=prev_csv,
        coverage_filename=prev_coverage,
        spacing_m=15.0,
        match_dist_m=25.0,
    )
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is True

    salvaged = _walk_row(conn, city.city_id)
    diff_row = db.get_walk_diff_for_walk(conn, salvaged["walk_id"])
    assert diff_row is not None
    assert diff_row["from_walk_id"] == prev_walk_id
    assert diff_row["from_run_date"] == prev_date.isoformat()


def test_reconcile_diff_failure_still_salvages(conn, data_dir, monkeypatch):
    """A diff bug must never turn a successful salvage into a recorded failure
    — that would re-crawl the city at full cost, defeating the salvage."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})

    def boom(*a, **k):
        raise RuntimeError("diff exploded")

    monkeypatch.setattr(sched, "compute_and_record_walk_diff", boom)
    city, _, _ = _orphan_walk(conn, data_dir)
    cfg = _street_cfg(data_dir=data_dir)

    assert _reconcile_orphaned_walk(conn, cfg, city, "gsv_streets", WALK_DATE) is True
    assert _walk_row(conn, city.city_id) is not None


def test_run_due_salvages_a_finished_walk_instead_of_recording_failure(conn, monkeypatch, data_dir):
    """End-to-end: the collector subprocess reports failure but left a complete
    walk on disk. run-due must catalog it and count the channel a success, so the
    city isn't re-walked at full cost when it next comes due."""
    from streetscape_metadata_tracker import scheduler as sched

    city, _, _ = _orphan_walk(conn, data_dir)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            False
        ),
    )
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})

    sched.cmd_run_due(_street_cfg(data_dir=data_dir, publish_enabled=False), today=WALK_DATE)

    assert _walk_row(conn, city.city_id) is not None
    state = conn.execute(
        "SELECT last_success_at, consecutive_failures FROM schedule_state "
        "WHERE city_id = ? AND provider = 'gsv_streets'",
        (city.city_id,),
    ).fetchone()
    assert state["last_success_at"] is not None
    assert state["consecutive_failures"] == 0
    # The grid channel genuinely failed and must still be recorded as such.
    grid = conn.execute(
        "SELECT last_success_at FROM schedule_state WHERE city_id = ? AND provider = 'gsv'",
        (city.city_id,),
    ).fetchone()
    assert grid["last_success_at"] is None


def test_reconcile_walks_command_finds_and_catalogs_orphans(conn, monkeypatch, data_dir, capsys):
    """The operator handle for orphans run-due can't catch — a walk from the
    manual CLI, or one whose scheduler process itself died."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": [1]})
    city, _, coverage_name = _orphan_walk(conn, data_dir)
    cfg = _street_cfg(data_dir=data_dir)

    assert cmd_reconcile_walks(cfg, target_date=WALK_DATE, dry_run=True) == 0
    assert coverage_name in capsys.readouterr().out
    assert _walk_row(conn, city.city_id) is None  # dry run wrote nothing

    assert cmd_reconcile_walks(cfg, target_date=WALK_DATE) == 0
    assert _walk_row(conn, city.city_id) is not None

    # The salvage must also clear the recorded failure, or it is cosmetic: the
    # city would stay due and be re-crawled anyway, which is the whole cost the
    # reconcile exists to avoid.
    state = conn.execute(
        "SELECT last_success_at, consecutive_failures FROM schedule_state "
        "WHERE city_id = ? AND provider = 'gsv_streets'",
        (city.city_id,),
    ).fetchone()
    assert state["last_success_at"] is not None
    assert state["consecutive_failures"] == 0

    # Idempotent: a second pass sees the row and reports nothing to do.
    assert cmd_reconcile_walks(cfg, target_date=WALK_DATE) == 0
    assert "No orphaned walks found" in capsys.readouterr().out


def test_street_channel_failure_is_not_reconciled_as_an_orphan_run(conn, monkeypatch, data_dir):
    """Street channels write street_walks rows, not `runs` rows, so the
    orphaned-run salvage path must not be consulted for them (it would look up
    a run that can never exist and could mask a real failure). They get their own
    artifact-based salvage instead — see _reconcile_orphaned_walk."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    called = []
    monkeypatch.setattr(
        sched,
        "_reconcile_orphaned_run",
        lambda *a, **k: called.append(a[3]) or False,
    )
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            False
        ),
    )
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})

    sched.cmd_run_due(_street_cfg(data_dir=data_dir, publish_enabled=False), today=date(2026, 7, 2))

    assert "gsv" in called
    assert "gsv_streets" not in called
    assert "mapillary_streets" not in called


def test_failed_collection_captures_child_output_and_surfaces_the_tail(conn, tmp_path, caplog):
    """A child's traceback used to be thrown away: the collectors log to stderr,
    the scheduler inherited it, and under systemd that goes to a journal the
    service account cannot read — so every 'collection failed' line lost its
    cause. The output must land in a per-attempt log AND its tail must reach the
    scheduler log, which is what the [alerts] email actually sends."""
    import logging
    import sys

    from streetscape_metadata_tracker import scheduler as sched

    cfg = SchedulerConfig(log_dir=str(tmp_path))
    city = db.resolve_city(conn, _register(conn, "Bend"))
    cmd = [sys.executable, "-c", "import sys; print('TRACEBACK MARKER'); sys.exit(3)"]

    with caplog.at_level(logging.ERROR):
        ok = sched._run_collection_subprocess(cfg, cmd, 60, city, "gsv", date(2026, 7, 1))

    assert not ok, "a nonzero exit is a failed collection"
    # The reason rides back to the caller so it can reach schedule_state.
    assert "exited 3" in ok.reason and "collect_" in ok.reason
    log_path = tmp_path / f"collect_{city.city_id}_gsv_2026-07-01.log"
    assert "TRACEBACK MARKER" in log_path.read_text()
    assert "exited 3" in caplog.text
    assert str(log_path) in caplog.text  # operator is told where the full log is
    assert "TRACEBACK MARKER" in caplog.text  # and the cause travels to the alert


def test_collection_log_appends_rather_than_truncating_a_retry(conn, tmp_path):
    """Re-running the same city/channel/day must add to the record, not destroy
    the failure being diagnosed."""
    import sys

    from streetscape_metadata_tracker import scheduler as sched

    cfg = SchedulerConfig(log_dir=str(tmp_path))
    city = db.resolve_city(conn, _register(conn, "Bend"))
    today = date(2026, 7, 1)

    for marker in ("FIRST ATTEMPT", "SECOND ATTEMPT"):
        sched._run_collection_subprocess(
            cfg, [sys.executable, "-c", f"print('{marker}')"], 60, city, "gsv", today
        )

    text = (tmp_path / f"collect_{city.city_id}_gsv_2026-07-01.log").read_text()
    assert "FIRST ATTEMPT" in text and "SECOND ATTEMPT" in text


# ── Batch deadline / always-publish (issue #167) ───────────────────────────


def _publishing_cfg(**overrides):
    """A config whose tail is fully observable: publish on, alerts off."""
    base = dict(
        daily_request_budget=10_000_000,
        publish_enabled=True,
        max_cities_per_day=20,
    )
    base.update(overrides)
    return SchedulerConfig(**base)


def _stub_tail(monkeypatch, sched, conn, published):
    """Stub the batch tail so a test can assert it ran, without touching disk."""
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: published.append("aggregate"))
    monkeypatch.setattr(
        sched, "generate_streetwalk_manifest", lambda c, d: published.append("manifest") or {}
    )
    monkeypatch.setattr(
        sched, "_publish", lambda cfg, summary, **kw: published.append("publish") or 0
    )


class _WorkClock:
    """A fake ``time.monotonic`` that advances when WORK happens, not when read.

    The obvious spelling — an iterator stepping on every read — makes the
    batch's elapsed time a function of how many times the scheduler happens to
    call ``time.monotonic()``, which is not a contract anyone signed up to
    keep. #240 moved those reads (the deadline is now priced once per LAUNCHED
    channel rather than once per channel considered), and a read-counting clock
    would have failed for that reason alone while the deadline itself behaved
    perfectly.

    Advancing inside the fake collection instead ties the clock to the thing the
    deadline is actually about — time spent collecting — so these tests keep
    meaning what they say the next time a read moves.

    Never combine one with ``max_concurrent_channels > 1`` unless a single
    thread owns every advance: with real lanes the workers run concurrently and
    a hand-advanced clock stops being deterministic. The lane tests that do need
    a clock advance it from the launch path, which is main-thread by design.
    """

    def __init__(self, per_unit_s: float = 3600.0):
        self.t = 0.0
        self.per_unit_s = per_unit_s

    def __call__(self) -> float:
        return self.t

    def work(self, units: float = 1.0) -> None:
        self.t += self.per_unit_s * units


def test_batch_deadline_stops_the_loop_but_still_publishes(conn, monkeypatch):
    """The whole point of the deadline: a night that runs long stops STARTING
    cities and still regenerates + publishes. Before this, systemd's
    TimeoutStartSec SIGKILLed the loop and every city already collected stayed
    invisible on the public site (issue #167)."""
    from streetscape_metadata_tracker import scheduler as sched

    for name in ("Alpha", "Beta", "Gamma"):
        _register(conn, name, width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    ran, published = [], []
    clock = _WorkClock()
    monkeypatch.setattr(sched.time, "monotonic", clock)

    def fake_run(cfg, city, today, provider="gsv", **kwargs):
        ran.append(city.city_id)
        clock.work()  # each city "takes" an hour of the batch's wall clock
        return True

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    _stub_tail(monkeypatch, sched, conn, published)

    # 2 h of budget: the deadline bites well before the 3 due cities are done.
    rc = sched.cmd_run_due(_publishing_cfg(max_batch_hours=2), today=date(2026, 7, 2))

    assert len(ran) < 3, "deadline should have stopped the loop early"
    assert published == ["aggregate", "manifest", "publish"], (
        "a deadline-stopped night must still publish what it collected"
    )
    assert rc == 0, "stopping at the deadline is not a failure"


def test_sigterm_winds_the_batch_down_instead_of_killing_the_publish(conn, monkeypatch):
    """systemd stops the unit with SIGTERM. Under the default handler that lands
    mid-loop and the night publishes nothing; the handler turns it into a stop
    request checked between cities.

    This pins the OUTER (city-boundary) half and the handler restoration. Its
    inner-loop counterpart — a stop landing between a city's own channels — is
    test_sigterm_stops_the_city_mid_channel_… below (issue #206); the two are
    not duplicates, and this one cannot see that bug because _publishing_cfg is
    gsv-only."""
    from streetscape_metadata_tracker import scheduler as sched

    for name in ("Alpha", "Beta", "Gamma"):
        _register(conn, name, width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    ran, published = [], []

    def fake_run(cfg, city, today, provider="gsv", **kwargs):
        ran.append(city.city_id)
        os.kill(os.getpid(), signal.SIGTERM)  # as systemd would, mid-batch
        return True

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    _stub_tail(monkeypatch, sched, conn, published)

    rc = sched.cmd_run_due(_publishing_cfg(), today=date(2026, 7, 2))

    assert len(ran) == 1, "the loop should stop after the city that saw SIGTERM"
    assert published == ["aggregate", "manifest", "publish"]
    assert rc == 0
    # The handler must be uninstalled again, or a later SIGTERM is swallowed.
    assert signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, signal.default_int_handler)


# ── SIGTERM reaches a city's CHANNELS, not just its boundary (issue #206) ────
#
# None of these stub time.monotonic, deliberately. The rule, restated after #240
# moved the reads: stub the clock only with a work-advanced one (_WorkClock
# above), never with anything that steps on a read, and never at all in a test
# that runs more than one lane. _run_city_channels reads the clock once per
# LAUNCHED channel, so a per-read iterator would blow the batch deadline inside
# the first city and stop the loop for the wrong reason — the test would pass
# while asserting nothing about SIGTERM. max_batch_hours defaults to 10 h
# against the real clock, which is ample.


def _sigterm_cfg(**overrides):
    """A four-channel config whose publish tail is observable.

    _publishing_cfg is gsv-only, which is exactly why the pre-#206 SIGTERM test
    could not see the inner-loop defect: with one channel per city the inner loop
    never has a second provider to launch.
    """
    return _street_cfg(publish_enabled=True, max_cities_per_day=20, **overrides)


def test_sigterm_stops_the_city_mid_channel_instead_of_finishing_its_channels(
    conn, monkeypatch, caplog
):
    """A stop must not launch the rest of the in-flight city's channels.

    Before #206 it did: `sigterm_seen` was checked only in _run_city_loop's outer
    `for city in due`, so a stop during a city's first channel still ran the
    other three. With Mapillary enabled those are fired straight into a live
    per-IP tile block (#205) — the exact thing an operator typing `stop` is
    usually trying to prevent.

    The child here RETURNS before the signal reaches it, which is the uncommon
    shape: it exercises the top-of-loop exit. The common one — the child dying
    of the same cgroup SIGTERM — is
    test_a_child_killed_by_the_stop_… below, and both must name the channels
    they declined.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    for name in ("Alpha", "Beta"):
        _register(conn, name, width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    ran, published = [], []

    def fake_run(cfg, city, today, provider="gsv", **kwargs):
        ran.append((city.city_id, provider))
        if provider == "gsv":
            os.kill(os.getpid(), signal.SIGTERM)  # as systemd would, mid-city
        return True

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    _stub_tail(monkeypatch, sched, conn, published)

    with caplog.at_level(logging.INFO):
        rc = sched.cmd_run_due(_sigterm_cfg(), today=date(2026, 7, 2))

    assert [p for _, p in ran] == ["gsv"], (
        "the stop must land before the city's next channel is launched"
    )
    assert not [p for _, p in ran if p.startswith("mapillary")], (
        "a stop must never launch a Mapillary channel into a live tile block"
    )
    assert len({c for c, _ in ran}) == 1, "and no further city may be started"
    assert published == ["aggregate", "manifest", "publish"], (
        "a stopped night must still publish what it collected"
    )
    assert rc == 0, "an operator-requested stop is not an unhealthy night"
    assert "not starting gsv_streets, mapillary, mapillary_streets" in caplog.text, (
        "a wind-down must NAME the channels it declined: they are the ones an "
        "operator stopped the batch to keep away from a live tile block, and "
        "'nothing was collected' and 'three channels were declined' are "
        "different facts"
    )


def test_a_stop_skips_the_inter_city_sleep(conn, monkeypatch):
    """60 s of a 30-minute stop window (TimeoutStopSec) spent waiting to notice a
    flag that is already set — and PEP 475 makes time.sleep RESUME after the
    handler runs rather than returning early, so the whole interval is burned.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for name in ("Alpha", "Beta"):
        _register(conn, name, width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    slept = []

    def fake_run(cfg, city, today, provider="gsv", **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        return True

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    _stub_tail(monkeypatch, sched, conn, [])
    # After _stub_tail, which no-ops sleep wholesale.
    monkeypatch.setattr(sched.time, "sleep", lambda s: slept.append(s))

    sched.cmd_run_due(_sigterm_cfg(), today=date(2026, 7, 2))

    assert slept == [], "a wind-down must not pause between cities it will never start"


def test_a_stop_on_the_last_due_city_still_reports_the_night_was_cut_short(
    conn, monkeypatch, caplog
):
    """The outer check only runs at the TOP of an iteration, so a stop during the
    LAST due city would fall out of the `for` normally and summarize as a
    complete night — while that city's remaining channels went uncollected. A
    night that quietly did not collect is the shape of failure #145 exists to
    make impossible.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    def fake_run(cfg, city, today, provider="gsv", **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        return True

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    _stub_tail(monkeypatch, sched, conn, [])

    with caplog.at_level(logging.INFO):
        rc = sched.cmd_run_due(_sigterm_cfg(), today=date(2026, 7, 2))

    assert f"Stopped early: {sched._STOP_REASON_SIGTERM}" in caplog.text
    assert f"stopped early ({sched._STOP_REASON_SIGTERM})" in caplog.text, (
        "the Done: summary is what the [alerts] email carries; it must say the night was cut short"
    )
    assert rc == 0


def test_a_child_killed_by_the_stop_is_not_recorded_as_the_citys_failure(conn, monkeypatch, caplog):
    """KillMode defaults to control-group, so the stop that ends the batch also
    kills the in-flight child — the 2026-08-13 log shows it as `exited -15`, a
    code in neither HOST_BY_EXIT_CODE nor HOST_BY_BUSY_EXIT_CODE, i.e. an
    ordinary collection failure.

    Charging that to the city is wrong twice over, and both halves are the
    argument the blocked/busy branches next door already make (#208): it burns
    one of five `consecutive_failures` that ONLY a success ever resets, and it
    makes attempted > succeeded, so every deliberate `systemctl stop` would email
    a failure alert and end the unit red.

    This is also the exit a real stop TAKES — the child dies before the loop can
    come back around to the top-of-loop check — so it is the one that has to
    name the declined channels. While that message lived only at the top of the
    loop, the entire operator-visible record of a stopped four-channel night was
    "child was killed by the stop signal" and nothing about the three channels
    silently dropped with it.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    alerts = []

    def fake_run(cfg, city, today, provider="gsv", **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        # What _run_collection_subprocess builds for a cgroup-killed child.
        return sched.CollectionOutcome(False, "exited -15 (see collect_alpha_gsv.log)", -15)

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: alerts.append(a))
    _stub_tail(monkeypatch, sched, conn, [])

    with caplog.at_level(logging.INFO):
        rc = sched.cmd_run_due(_sigterm_cfg(), today=date(2026, 7, 2))

    assert rc == 0, "a child we killed on purpose is not an unhealthy night"
    assert alerts == [], "stopping the batch must not email a failure alert"
    assert "not starting gsv_streets, mapillary, mapillary_streets" in caplog.text, (
        "the exit a real stop takes must name the declined channels too — the "
        "killed child is reported on its own line, so this lists what comes "
        "AFTER it, not including it"
    )
    assert "not starting gsv," not in caplog.text, (
        "the killed channel was started; listing it as declined would misreport "
        "where the batch actually stopped"
    )
    failures = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE provider = 'gsv'"
    ).fetchone()[0]
    assert failures == 0, (
        "nothing resets consecutive_failures except a success, so a handful of "
        "stops would quarantine the city for a whole cycle"
    )


def test_a_stop_on_a_citys_last_channel_declines_nothing_out_loud(caplog):
    """The killed-child exit passes `providers[i + 1:]`, which is EMPTY when the
    stop lands on a city's last channel. A wind-down that logged "not starting"
    with an empty list would read as work skipped that never existed — the
    inverse of the bug this message exists to fix, and just as misleading in an
    incident.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    with caplog.at_level(logging.INFO):
        sched._log_stop_declined("alpha", [])
    assert "not starting" not in caplog.text

    with caplog.at_level(logging.INFO):
        sched._log_stop_declined("alpha", ["mapillary_streets"])
    assert "alpha: stop requested — not starting mapillary_streets" in caplog.text


def test_run_city_channels_requires_an_explicit_stop_signal():
    """Mirrors the _collect_due guard: no fail-open default may exist for a
    future caller to inherit. `stop_requested=None` means "nothing can ask this
    to stop", which is right for an operator's foreground run and wrong for a
    batch — and the difference is invisible until someone types `systemctl stop`.

    `batch_deadline` is asserted alongside it because its own docstring makes
    exactly this argument (#214/#167) while nothing pinned it.
    """
    import inspect

    from streetscape_metadata_tracker import scheduler as sched

    params = inspect.signature(sched._run_city_channels).parameters
    for name in ("stop_requested", "batch_deadline"):
        assert params[name].default is inspect.Parameter.empty, (
            f"_run_city_channels must require an explicit {name}; a None default "
            f"silently disables the guard and fails open"
        )


def test_loop_error_still_publishes_but_reports_an_unhealthy_night(conn, monkeypatch):
    """Publishing what was collected must not silence a real bug: the batch
    still exits nonzero and alerts."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    published, alerts = [], []

    def boom(cfg, city, today, provider="gsv", **kwargs):
        raise RuntimeError("something unexpected")

    monkeypatch.setattr(sched, "_run_one_city", boom)
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: alerts.append(a))
    _stub_tail(monkeypatch, sched, conn, published)

    rc = sched.cmd_run_due(_publishing_cfg(), today=date(2026, 7, 2))

    assert rc == 1, "a crashed loop is an unhealthy night even though it published"
    assert alerts, "the operator must still be told"


def test_city_timeout_is_clamped_to_the_remaining_batch_budget(conn):
    """A big city started just inside the deadline would otherwise run its full
    derived timeout and blow straight through it."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Huge", width=60_000, height=60_000, step=20))
    cfg = SchedulerConfig()

    unclamped = sched.city_timeout_seconds(cfg, city, "gsv")
    clamped = sched.city_timeout_seconds(cfg, city, "gsv", remaining_s=1800)

    assert unclamped > 1800, "this city is meant to want more than the remainder"
    assert clamped == 1800
    # Never clamp below the floor that lets a child reach its first request.
    assert sched.city_timeout_seconds(cfg, city, "gsv", remaining_s=1) == 300


def test_last_error_records_the_real_cause_not_a_generic_string(conn, tmp_path, monkeypatch):
    """Every failure in the catalog used to read "subprocess failed on <date>",
    so a bad night had to be re-derived from daily-rotated logs the next
    morning. The recorded cause must name what actually happened and which log
    to read (issue #169)."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda *a, **k: sched.CollectionOutcome(
            False, "timed out after 180 minutes (see collect_alpha_mapillary_2026-07-02.log)"
        ),
    )
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    monkeypatch.setattr(sched, "_reconcile_orphaned_run", lambda *a, **k: False)

    sched.cmd_run_due(
        SchedulerConfig(publish_enabled=False, log_dir=str(tmp_path)), today=date(2026, 7, 2)
    )

    recorded = conn.execute(
        "SELECT last_error FROM schedule_state WHERE provider = 'gsv'"
    ).fetchone()["last_error"]
    assert "timed out after 180 minutes" in recorded
    assert "collect_alpha_mapillary_2026-07-02.log" in recorded, "must name the log to read"
    assert "subprocess failed on" not in recorded


def test_a_plain_bool_from_run_one_city_still_works(conn, tmp_path, monkeypatch):
    """CollectionOutcome is deliberately bool-compatible; a caller returning a
    bare False must still record a failure rather than crash."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    monkeypatch.setattr(sched, "_run_one_city", lambda *a, **k: False)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    monkeypatch.setattr(sched, "_reconcile_orphaned_run", lambda *a, **k: False)

    sched.cmd_run_due(
        SchedulerConfig(publish_enabled=False, log_dir=str(tmp_path)), today=date(2026, 7, 2)
    )

    row = conn.execute(
        "SELECT consecutive_failures, last_error FROM schedule_state WHERE provider = 'gsv'"
    ).fetchone()
    assert row["consecutive_failures"] == 1
    assert "subprocess failed on 2026-07-02" in row["last_error"]  # the fallback


# ── Driving-plan feed snapshots (issue #176) ───────────────────────────────


_PLAN_RECORD = {
    "country": "United States",
    "code": "US",
    "svspc": "SV",
    "region": "Kentucky",
    "districts": "Jefferson, Bullitt",
    "publish": "Yes",
    "datestart": "2026-02-02T08:00:00.000Z",
    "dateend": "2026-12-31T08:00:00.000Z",
}


def test_config_parses_driving_plan_section(tmp_path):
    p = tmp_path / "s.toml"
    p.write_text(
        '[driving_plan]\nenabled = false\narchive_dir = "/somewhere/plans"\n'
        'url = "https://example.com/feed.json"\ntimeout_s = 10.0\n'
    )
    cfg = load_scheduler_config(str(p))
    assert not cfg.driving_plan.enabled
    assert cfg.driving_plan.archive_dir == "/somewhere/plans"
    assert cfg.driving_plan.url == "https://example.com/feed.json"
    assert cfg.driving_plan.timeout_s == 10.0


def test_config_driving_plan_defaults_when_section_missing(tmp_path):
    """No [driving_plan] section means ON with the repo-local archive dir, so
    prod picks the feature up on deploy without a config edit."""
    p = tmp_path / "s.toml"
    p.write_text("[schedule]\ncycle_days = 90\n")
    cfg = load_scheduler_config(str(p))
    assert cfg.driving_plan.enabled
    assert cfg.driving_plan.archive_dir.endswith(os.path.join("archive", "gsv_driving_plan"))


def test_run_due_snapshots_driving_plan_even_on_a_zero_due_night(conn, monkeypatch):
    """The hook sits BEFORE the city loop, so a night with nothing due still
    archives the feed — the whole point of a daily observation series."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "_fetch_driving_plan_nightly", _REAL_DRIVING_PLAN_HOOK)
    ingested = []
    monkeypatch.setattr(
        sched.driving_plan,
        "ingest",
        lambda c, **kw: ingested.append(kw["fetch_date"]) or _ingest_result(),
    )
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    rc = sched.cmd_run_due(SchedulerConfig(publish_enabled=False), today=date(2026, 7, 2))

    assert ingested == [date(2026, 7, 2)]
    assert rc == 0


def _ingest_result(**overrides):
    from streetscape_metadata_tracker.driving_plan import IngestResult

    base = dict(
        snapshot_id=1,
        fetch_date="2026-07-02",
        skipped=False,
        changed=False,
        record_count=1,
        entry_count=0,
    )
    base.update(overrides)
    return IngestResult(**base)


def test_driving_plan_failure_never_stops_the_night_but_does_report_it(conn, monkeypatch):
    """The feed is an undocumented asset with no uptime contract, so it breaking
    must not cost a night of collection (the issue #167 posture) — the loop runs,
    the indexes rebuild, the publish happens.

    It IS reported, though, and that is the half this test used to have
    backwards. Google overwrites the feed in place, so a night we fail to
    snapshot is a revision that no later run can recover — strictly worse than
    the plan *summary* rebuild beside it, which is regenerable from the catalog
    whenever we like and which already alerted and exited nonzero. Leaving the
    fetch silent and green meant a week of blocked fetches was a week of clean
    nights and seven snapshots gone for good.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    monkeypatch.setattr(sched, "_fetch_driving_plan_nightly", _REAL_DRIVING_PLAN_HOOK)

    def boom(c, **kw):
        raise RuntimeError("feed gone")

    monkeypatch.setattr(sched.driving_plan, "ingest", boom)
    ran, published = [], []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", **kw: ran.append(city.city_id) or True,
    )
    _stub_tail(monkeypatch, sched, conn, published)

    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    rc = sched.cmd_run_due(_publishing_cfg(), today=date(2026, 7, 2))

    assert len(ran) == 1, "the city loop must still run"
    assert published == ["aggregate", "manifest", "publish"], (
        "a missed snapshot must never withhold what the night collected"
    )
    assert rc == 1, "a permanently unrecoverable miss is an unhealthy night"
    assert len(alerts) == 1
    assert "DRIVING-PLAN FETCH FAILED" in alerts[0][0], (
        "the subject is often all that gets read; it has to name this"
    )
    assert "feed gone" in alerts[0][1], "the alert must carry the cause"


def test_a_failing_plan_summary_does_not_take_down_the_rest_of_the_tail(conn, monkeypatch):
    """
    The tail's plan-summary regeneration sits AHEAD of the tail catalog backup
    and the publish, and — unlike the aggregate and the manifest — is ungated,
    so it runs on every night including quiet ones. It also touches up to
    ~1,200 per-run JSONs on disk, which is real exposure to an OSError. Before
    the guard, one of those would have cost a completely healthy night its
    backup AND its publish: issue #167's exact failure mode, paid for the
    least important artifact in the tail.

    "Least important" bounds the BLAST RADIUS, not the reporting: the failure
    also alerts and exits nonzero. Logging and continuing silently — the
    original behavior — let a permanently broken plan page rot while every night
    still reported a clean success, which is the observability half of #145's
    lesson.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    def boom(c, data_dir):
        raise OSError("data_dir vanished mid-tail")

    monkeypatch.setattr(sched, "generate_driving_plan_summary", boom)

    backups = []
    monkeypatch.setattr(
        sched.catalog_backup,
        "write_backup",
        lambda conn, backup_dir, when, **kw: (
            backups.append(when)
            or sched.catalog_backup.BackupResult(
                ok=True, path=os.path.join(backup_dir, "stubbed.backup")
            )
        ),
    )

    ran, published = [], []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", **kw: ran.append(city.city_id) or True,
    )
    _stub_tail(monkeypatch, sched, conn, published)

    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    rc = sched.cmd_run_due(_publishing_cfg(), today=date(2026, 7, 2))

    assert len(ran) == 1
    assert published == ["aggregate", "manifest", "publish"], (
        "a stale plan page costs a day; an unpublished night costs the runs"
    )
    assert len(backups) == 2, "both the pre-flight and the TAIL backup must still happen"
    assert rc == 1, "a failed index is reported even though it cost the tail nothing"
    assert len(alerts) == 1
    assert "1 published index(es) FAILED" in alerts[0][0]
    assert "driving-plan summary failed" in alerts[0][1], "the alert must name WHICH index broke"
    assert "data_dir vanished mid-tail" in alerts[0][1]


def test_driving_plan_hook_respects_dry_run_and_enabled_flag(conn, monkeypatch, capsys):
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "_fetch_driving_plan_nightly", _REAL_DRIVING_PLAN_HOOK)
    ingested = []
    monkeypatch.setattr(
        sched.driving_plan, "ingest", lambda c, **kw: ingested.append(1) or _ingest_result()
    )
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    # Dry run: announced but not fetched.
    rc = sched.cmd_run_due(SchedulerConfig(), dry_run=True, today=date(2026, 7, 2))
    assert rc == 0 and not ingested
    assert "driving-plan" in capsys.readouterr().out

    # Disabled: not fetched, not announced.
    cfg = SchedulerConfig()
    cfg.driving_plan.enabled = False
    rc = sched.cmd_run_due(cfg, today=date(2026, 7, 2))
    assert rc == 0 and not ingested


def test_cmd_fetch_driving_plan_backfills_from_file(conn, monkeypatch, tmp_path, capsys):
    """--from-file + --date ingests an already-saved raw feed — the handle for
    cataloging the manual snapshot kept on prod before this existed."""
    from streetscape_metadata_tracker import scheduler as sched

    saved = tmp_path / "data.json"
    saved.write_text(json.dumps([_PLAN_RECORD]))
    archive = tmp_path / "archive"
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    cfg = SchedulerConfig()
    cfg.driving_plan.archive_dir = str(archive)

    rc = cmd_fetch_driving_plan(cfg, from_file=str(saved), target_date=date(2026, 7, 31))

    assert rc == 0
    assert "CHANGED" in capsys.readouterr().out
    row = conn.execute("SELECT * FROM driving_plan_snapshots").fetchone()
    assert row["fetch_date"] == "2026-07-31" and row["changed"] == 1
    assert (archive / "gsv_driving_plan_2026-07-31.json.gz").exists()
    districts = {r["district"] for r in conn.execute("SELECT district FROM driving_plan_entries")}
    assert districts == {"Jefferson", "Bullitt"}


# ───────────────────── catalog backup wiring (issue #145) ─────────────────────


def _real_backup_cfg(tmp_path, **overrides):
    """A config whose backup hooks write real files, into tmp_path."""
    base = dict(publish_enabled=False, backup_dir=str(tmp_path / "backups"))
    base.update(overrides)
    return SchedulerConfig(**base)


def test_backup_runs_before_the_city_loop(conn, monkeypatch, tmp_path):
    """
    The ordering IS the feature. _finish_batch runs after any loop-level failure
    (errored loop, deadline, SIGTERM — #167) but NOT after a SIGKILL, which is
    the documented OOM mode on the Mapillary post-decode path (#157). A
    tail-only backup is therefore missing on exactly the nights something went
    badly wrong, so the night's copy has to exist before the loop starts.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)

    order = []
    monkeypatch.setattr(
        sched,
        "_backup_catalog_nightly",
        lambda cfg, c, today: order.append("backup") or _REAL_BACKUP_HOOK(cfg, c, today),
    )
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", **kw: order.append("city") or True,
    )
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {})

    rc = sched.cmd_run_due(_real_backup_cfg(tmp_path), today=date(2026, 7, 2))

    assert rc == 0
    assert order[0] == "backup", f"backup must precede the city loop, got {order}"
    assert "city" in order
    assert (tmp_path / "backups" / "streetscape_tracker.db.2026-07-02.backup").exists()


def test_backup_happens_on_a_zero_due_night(conn, monkeypatch, tmp_path):
    """No cities due still means the catalog changed yesterday and is worth a
    dated copy — and the tail's aggregate step is skipped on such nights, so a
    tail-only backup would silently not happen."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    rc = sched.cmd_run_due(_real_backup_cfg(tmp_path), today=date(2026, 7, 2))

    assert rc == 0
    assert (tmp_path / "backups" / "streetscape_tracker.db.2026-07-02.backup").exists()


def test_driving_plan_summary_is_regenerated_on_a_zero_due_night(conn, monkeypatch, tmp_path):
    """
    The tail's aggregate and streetwalk manifest are gated on `succeeded > 0`
    because they describe the runs the night collected. The driving-plan
    summary must NOT be: it describes Google's feed, which the pre-loop hook
    refreshes independently and which changes roughly weekly regardless of
    whether any city was due. Gating it would leave the published plan stale on
    exactly the quiet nights, which are most of them.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched, "generate_driving_plan_summary", _REAL_PLAN_SUMMARY)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    data_dir = tmp_path / "data"
    rc = sched.cmd_run_due(
        _real_backup_cfg(tmp_path, data_dir=str(data_dir)), today=date(2026, 7, 2)
    )

    assert rc == 0
    artifact = data_dir / "driving_plan.json.gz"
    assert artifact.exists(), "a zero-due night must still refresh the published plan"
    with gzip.open(artifact, "rt", encoding="utf-8") as f:
        assert json.load(f)["schema_version"] == 1


def test_a_failed_backup_makes_the_night_unhealthy_but_still_publishes(conn, monkeypatch):
    """
    Two halves of the #145 lesson at once. A backup that fails silently is how
    /projects/makeabilitylab went unbacked-up for months, so it must alert and
    turn the unit red even when every city landed. But it must NOT withhold
    publishing — that is the #167 posture: never hide what the night collected.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    monkeypatch.setattr(
        sched.catalog_backup,
        "write_backup",
        lambda c, d, w, **kw: sched.catalog_backup.BackupResult(ok=False, error="disk full"),
    )
    ran, published = [], []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", **kw: ran.append(city.city_id) or True,
    )
    _stub_tail(monkeypatch, sched, conn, published)

    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))

    rc = sched.cmd_run_due(_publishing_cfg(), today=date(2026, 7, 2))

    assert len(ran) == 1, "the city loop must still run"
    assert published == ["aggregate", "manifest", "publish"], (
        "a backup failure must not withhold what the night collected"
    )
    assert rc == 1, "a failed backup is an unhealthy night"
    assert len(alerts) == 1
    assert "CATALOG BACKUP FAILED" in alerts[0][0]
    assert "disk full" in alerts[0][1]


def test_a_failed_aggregate_still_backs_up_and_publishes(conn, monkeypatch):
    """
    The aggregate rebuild is the FIRST statement of the tail, and until this
    guard it was unguarded — so a crash there skipped the streetwalk manifest,
    the plan summary, the tail catalog backup AND the publish. That happened on
    2026-08-17: a manual `run-due ... | tail -40` whose pipe reader had gone away
    collected 10/10 cities, then died on a BrokenPipeError out of the aggregate's
    progress bar and published none of them. #167's failure mode, relocated from
    the city loop into the tail.

    Continuing is safe because every index is written via
    _write_json_gz_atomic, so a failed rebuild leaves the PREVIOUS good file in
    place: the publish ships a stale-but-valid index, never a truncated one. A
    stale index costs a day and one `regenerate-aggregate`; an unpublished night
    costs every artifact the night collected plus its backup.

    The manifest must still be attempted — separate file, separate reader
    (streets.html) — which is why each rebuild is wrapped individually.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    backups = []
    monkeypatch.setattr(
        sched.catalog_backup,
        "write_backup",
        lambda conn, backup_dir, when, **kw: (
            backups.append(when)
            or sched.catalog_backup.BackupResult(
                ok=True, path=os.path.join(backup_dir, "stubbed.backup")
            )
        ),
    )

    ran, published = [], []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", **kw: ran.append(city.city_id) or True,
    )
    _stub_tail(monkeypatch, sched, conn, published)

    def boom(c, data_dir):
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(sched, "generate_aggregate_v2", boom)

    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    rc = sched.cmd_run_due(_publishing_cfg(), today=date(2026, 7, 2))

    assert len(ran) == 1, "the city loop must still run"
    assert published == ["manifest", "publish"], (
        "a broken aggregate must cost neither the manifest nor the publish"
    )
    assert len(backups) == 2, "both the pre-flight and the TAIL backup must still happen"
    assert rc == 1, "a failed index is an unhealthy night"
    assert len(alerts) == 1
    assert "1 published index(es) FAILED" in alerts[0][0]
    assert "aggregate index failed" in alerts[0][1]
    assert "BrokenPipeError" in alerts[0][1], "the alert must carry the cause, not just the label"


def _run_main_run_due_raising(monkeypatch, exc, argv):
    """Drive `main()`'s run-due dispatch with `cmd_run_due` raising `exc`.

    Returns the alerts `main()` sent, so each caller asserts on the one thing
    it is about rather than re-stating the four patches that get there.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.sys, "argv", argv)
    monkeypatch.setattr(sched, "load_scheduler_config", lambda path: _publishing_cfg())
    monkeypatch.setattr(sched, "setup_logging", lambda cfg, verbose=False: None)

    def boom(
        cfg,
        dry_run=False,
        limit=None,
        requested_providers=None,
        requested_cities=None,
        force=False,
        ignore_host_holds=False,
    ):
        raise exc

    monkeypatch.setattr(sched, "cmd_run_due", boom)

    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))
    return sched, alerts


def test_main_forwards_run_due_city_filter(monkeypatch):
    """--city must reach cmd_run_due: a dropped pass-through would silently run
    the whole due list, which is the opposite of a targeted retry."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(
        sched.sys,
        "argv",
        ["scheduler", "run-due", "--provider", "mapillary_streets", "--city", "Detroit, Michigan"],
    )
    monkeypatch.setattr(sched, "load_scheduler_config", lambda path: _publishing_cfg())
    monkeypatch.setattr(sched, "setup_logging", lambda cfg, verbose=False: None)
    seen = {}
    monkeypatch.setattr(sched, "cmd_run_due", lambda cfg, **kw: seen.update(kw) or 0)

    assert sched.main() == 0
    assert seen["requested_cities"] == ["Detroit, Michigan"]
    assert seen["requested_providers"] == ["mapillary_streets"]


def test_main_run_due_dry_run_broken_pipe_does_not_alert(monkeypatch):
    """A BrokenPipeError that escapes a `--dry-run` `cmd_run_due` means the
    reader on our stdout went away -- a preview piped into `head`, or a dropped
    SSH session -- and a preview collects nothing, so nothing was lost.
    2026-09-02 21:10 PDT: exactly this fired a "run-due CRASHED" alert email for
    a bare BrokenPipeError out of the dry-run preview's own `print()`.
    `main()`'s run-due dispatch must special-case it: no alert, but still a
    nonzero exit so a script piping run-due sees failure.
    """
    sched, alerts = _run_main_run_due_raising(
        monkeypatch, BrokenPipeError(32, "Broken pipe"), ["scheduler", "run-due", "--dry-run"]
    )

    # The ORDER is the point, not just that both happen: neutralizing after the
    # warning leaves handleError's "--- Logging error ---" traceback on the
    # operator's stderr, which is the noise this branch exists to replace. See
    # test_neutralize_broken_streams_makes_a_dead_stdout_writable.
    order = []
    monkeypatch.setattr(sched, "_neutralize_broken_streams", lambda: order.append("neutralize"))
    monkeypatch.setattr(sched.logger, "warning", lambda *a, **kw: order.append("warn"))

    rc = sched.main()

    assert rc == 1, "still nonzero so a wrapper piping run-due sees failure"
    assert alerts == [], "a dead stdout reader on a preview is not a scheduler crash"
    assert order == ["neutralize", "warn"], "the dead stream must be silenced BEFORE we log"


def test_main_run_due_broken_pipe_on_a_real_night_still_alerts(monkeypatch):
    """The carve-out is scoped to --dry-run, and this is the half that says why.

    On a real night the exceptions reaching this handler are the ones the tail's
    per-component isolation did NOT already convert into a scoped alert -- the
    pre-flight backup, the driving-plan fetch, the tail backup, _finish_batch's
    own body. A BrokenPipeError there is a night that collected and did not
    publish (the 2026-08-17 incident), and the email is the only way an operator
    learns of it. The supported manual catch-up
    (`run-due --provider mapillary --limit 40`) runs over SSH, so the
    dropped-session trigger is not dry-run-only.
    """
    sched, alerts = _run_main_run_due_raising(
        monkeypatch, BrokenPipeError(32, "Broken pipe"), ["scheduler", "run-due", "--limit", "5"]
    )

    with pytest.raises(BrokenPipeError):
        sched.main()

    assert len(alerts) == 1, "a real night's broken pipe must still page the operator"
    assert "run-due CRASHED" in alerts[0][0]
    assert "BrokenPipeError" in alerts[0][1], "the alert must carry the cause, not just the label"


def test_neutralize_broken_streams_makes_a_dead_stdout_writable(monkeypatch):
    """`main()`'s broken-pipe branch logs a warning, and logging to a broken
    stdout does not raise -- StreamHandler routes the failure to handleError --
    but handleError then writes "--- Logging error ---" and the whole traceback
    to stderr, which under `run-due --dry-run | head` is still the operator's
    live terminal. So the warning would arrive with the traceback it exists to
    replace stapled to it unless the dead stream is neutralized FIRST.

    Pinned with a real pipe whose reader is closed, not a fake stream: the whole
    mechanism is the dup2 onto a real fd, which a stand-in object cannot have.
    """
    from streetscape_metadata_tracker import scheduler as sched

    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    dead = os.fdopen(write_fd, "w")
    try:
        # Deliberately small and newline-free, so it stays in the TextIOWrapper's
        # buffer and the flush below is what discovers EPIPE. A write large
        # enough to overflow that buffer (or the ~64 KiB pipe) raises inside
        # `write` on Linux and not on macOS, which is a platform difference the
        # test has no business depending on.
        dead.write("still buffered, never written")
        monkeypatch.setattr(sched.sys, "stdout", dead)

        with pytest.raises(BrokenPipeError):
            dead.flush()

        sched._neutralize_broken_streams()

        dead.write("this must reach /dev/null without raising")
        dead.flush()
    finally:
        with contextlib.suppress(Exception):
            dead.close()


def test_main_run_due_other_exception_still_alerts_and_raises(monkeypatch):
    """The BrokenPipeError carve-out above must stay narrow in the other axis
    too: any other exception escaping `cmd_run_due` is still a genuine crash
    and must keep emailing the traceback and propagating, --dry-run included --
    hence the flag here, so the type test and the dry-run test are both load
    bearing."""
    sched, alerts = _run_main_run_due_raising(
        monkeypatch,
        RuntimeError("something actually broke"),
        ["scheduler", "run-due", "--dry-run"],
    )

    with pytest.raises(RuntimeError, match="something actually broke"):
        sched.main()

    assert len(alerts) == 1
    assert "run-due CRASHED" in alerts[0][0]
    assert "something actually broke" in alerts[0][1]


def test_backup_failure_alerts_even_below_the_failure_threshold(conn, monkeypatch):
    """The collection-failure threshold exists so one flaky city doesn't page
    every night. Backups get no such grace: there is no such thing as an
    acceptable number of nights without one."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(
        sched.catalog_backup,
        "write_backup",
        lambda c, d, w, **kw: sched.catalog_backup.BackupResult(ok=False, error="io error"),
    )
    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append(subj))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    # Zero attempted, zero failed — nothing here would alert on its own.
    rc = sched._finish_batch(
        _publishing_cfg(alerts=AlertConfig(enabled=True, recipient="x@y", failure_threshold=99)),
        conn,
        "summary",
        succeeded=0,
        attempted=0,
        today=date(2026, 7, 2),
        backup_error="catalog backup failed: io error",
    )

    assert rc == 1
    assert alerts and "CATALOG BACKUP FAILED" in alerts[0]


def test_tail_backup_captures_the_nights_runs(conn, monkeypatch, tmp_path):
    """Why the tail backs up a second time: the pre-flight copy proves a copy
    EXISTS, but it predates every run the night registered."""
    from streetscape_metadata_tracker import catalog_backup as cb
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {})
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")
    cfg = _real_backup_cfg(tmp_path)

    # Pre-flight copy of an empty-ish catalog.
    assert sched._backup_catalog_nightly(cfg, conn, date(2026, 7, 2)) is None
    before = cb.read_status(cfg.backup_dir)["row_counts"].get("cities", 0)

    # The "night" registers a city, then the tail runs.
    _register(conn, "Alpha", width=1000, height=1000, step=20)
    sched._finish_batch(cfg, conn, "summary", succeeded=1, attempted=1, today=date(2026, 7, 2))

    after = cb.read_status(cfg.backup_dir)["row_counts"].get("cities", 0)
    assert after == before + 1
    assert len(cb.list_backups(cfg.backup_dir)) == 1, "same date replaces, never accumulates"


def test_dry_run_announces_the_backup_without_writing_one(conn, monkeypatch, tmp_path, capsys):
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    cfg = _real_backup_cfg(tmp_path)

    rc = sched.cmd_run_due(cfg, dry_run=True, today=date(2026, 7, 2))

    assert rc == 0
    assert "back up the catalog" in capsys.readouterr().out
    assert not os.path.isdir(cfg.backup_dir), "a dry run must not write a backup"


def test_config_parses_backup_dir(tmp_path):
    p = tmp_path / "s.toml"
    p.write_text('[paths]\nbackup_dir = "/srv/backups"\n')
    assert load_scheduler_config(str(p)).backup_dir == "/srv/backups"


def test_backup_dir_defaults_beside_the_project_not_inside_data(tmp_path):
    """It must not live under data_dir: the publish rsync walks data/ and would
    ship catalog backups to the public web server."""
    p = tmp_path / "s.toml"
    p.write_text("[schedule]\ncycle_days = 90\n")
    cfg = load_scheduler_config(str(p))
    assert cfg.backup_dir.endswith("backups")
    assert not cfg.backup_dir.startswith(cfg.data_dir)


def test_cmd_backup_status_reports_and_exits_nonzero_when_missing(
    conn, monkeypatch, tmp_path, capsys
):
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    cfg = _real_backup_cfg(tmp_path, data_dir=str(tmp_path / "data"))
    cfg.driving_plan.archive_dir = str(tmp_path / "archive" / "gsv_driving_plan")

    # No backups yet → unhealthy.
    assert sched.cmd_backup_status(cfg) == 1
    out = capsys.readouterr().out
    assert "MISSING" in out or "EMPTY" in out

    # After a real backup → healthy, and the inventory is reported.
    os.makedirs(cfg.driving_plan.archive_dir)
    with open(
        os.path.join(cfg.driving_plan.archive_dir, "gsv_driving_plan_2026-08-01.json.gz"), "wb"
    ) as f:
        f.write(b"x" * 64)
    sched.catalog_backup.write_backup(conn, cfg.backup_dir, date(2026, 8, 7), source_db=cfg.db_path)

    assert sched.cmd_backup_status(cfg) == 0
    out = capsys.readouterr().out
    assert "streetscape_tracker.db.2026-08-07.backup" in out
    assert "driving-plan archive" in out
    assert "1 files" in out


def test_backup_status_exits_nonzero_when_the_newest_copy_is_stale(
    conn, monkeypatch, tmp_path, capsys
):
    """
    A monitor check has to catch "nothing has run in weeks", not just "the last
    thing we tried failed". The newest copy is never pruned, so an abandoned
    scheduler leaves one ancient file next to an ok status — #145's shape.
    """
    from streetscape_metadata_tracker import catalog_backup as cb
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    cfg = _real_backup_cfg(tmp_path, data_dir=str(tmp_path / "data"))
    cfg.driving_plan.archive_dir = str(tmp_path / "archive")
    result = sched.catalog_backup.write_backup(conn, cfg.backup_dir, date(2026, 8, 7))

    assert sched.cmd_backup_status(cfg) == 0
    capsys.readouterr()

    # Nothing changes but the file's age: same file, same successful status.
    old = time.time() - (cb.STALE_AFTER_HOURS + 2) * 3600
    os.utime(result.path, (old, old))

    assert sched.cmd_backup_status(cfg) == 1
    out = capsys.readouterr().out
    assert "STALE" in out
    assert "last attempt" in out and "FAILED" not in out


def test_backup_status_alert_fires_only_when_unhealthy(conn, monkeypatch, tmp_path, capsys):
    """
    The out-of-band monitor (issue #193). --alert must be silent on a healthy
    day — a daily mail nobody needs is a daily mail nobody reads — and must not
    change the exit status, which is what systemd and any external check use.
    """
    from streetscape_metadata_tracker import catalog_backup as cb
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(sched, "send_alert", lambda a, s, b: sent.append((s, b)) or True)

    cfg = _real_backup_cfg(tmp_path, data_dir=str(tmp_path / "data"))
    cfg.driving_plan.archive_dir = str(tmp_path / "archive")
    result = sched.catalog_backup.write_backup(conn, cfg.backup_dir, date(2026, 8, 7))

    assert sched.cmd_backup_status(cfg, alert=True) == 0
    assert sent == [], "a healthy check must not email"
    capsys.readouterr()

    # Age the copy past the staleness gate — the abandoned-scheduler shape.
    old = time.time() - (cb.STALE_AFTER_HOURS + 2) * 3600
    os.utime(result.path, (old, old))

    assert sched.cmd_backup_status(cfg, alert=True) == 1, "--alert must not change the exit status"
    assert len(sent) == 1
    subject, body = sent[0]
    # The subject has to carry the verdict: on a monitor mail, the subject line
    # is often the only part read, and "stale" (is the scheduler running?) and
    # "the copy failed" (why?) call for different first moves.
    assert "STALE" in subject
    # The body is the report itself, not a scheduler log tail.
    assert "Catalog backups:" in body and "STALE" in body


def test_backup_status_alert_names_the_reason_and_stays_opt_in(conn, monkeypatch, tmp_path, capsys):
    """Each unhealthy shape gets its own subject, and the default (no --alert)
    never sends — the plain CLI stays a plain CLI."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    sent: list[str] = []
    monkeypatch.setattr(sched, "send_alert", lambda a, s, b: sent.append(s) or True)

    cfg = _real_backup_cfg(tmp_path, data_dir=str(tmp_path / "data"))
    cfg.driving_plan.archive_dir = str(tmp_path / "archive")

    # Unhealthy, but not asked to alert: silent.
    assert sched.cmd_backup_status(cfg) == 1
    assert sent == []

    # No backups at all.
    assert sched.cmd_backup_status(cfg, alert=True) == 1
    assert "NO BACKUPS" in sent[-1]

    # A recorded failure, with a copy present: a different question entirely.
    sched.catalog_backup.write_backup(conn, cfg.backup_dir, date(2026, 8, 7))
    status_path = os.path.join(cfg.backup_dir, "backup_status.json")
    st = json.loads(Path(status_path).read_text())
    st["ok"] = False
    st["error"] = "integrity_check failed: page 3 is never used"
    Path(status_path).write_text(json.dumps(st))

    assert sched.cmd_backup_status(cfg, alert=True) == 1
    assert "last attempt FAILED" in sent[-1]
    capsys.readouterr()


def test_backup_check_unit_matches_the_collection_unit(tmp_path):
    """
    The monitor is only a monitor if it runs on the host that writes the
    backups and against the production config. These live in three files
    (two units + the toml) and only mean anything together — the same
    cross-file agreement the max_batch_hours/TimeoutStartSec test pins.
    """
    unit_dir = Path(_PROJECT_ROOT, "deploy", "systemd")
    check = (unit_dir / "streetscape-backup-check.service").read_text()
    collect = (unit_dir / "streetscape-tracker.service").read_text()
    timer = (unit_dir / "streetscape-backup-check.timer").read_text()

    # Same host pin: $HOME is shared NFS across both boxes, so without this the
    # check could report on a machine that never writes a backup.
    host = re.search(r"^ConditionHost=(.+)$", collect, re.M).group(1)
    assert re.search(rf"^ConditionHost={re.escape(host)}$", check, re.M), (
        "the check must be pinned to the same host as the collection unit"
    )
    # Same interpreter and same production config as the collection unit.
    for fragment in (".venv-makelab2/bin/python", "config/scheduler.makelab1.toml"):
        assert fragment in check and fragment in collect

    # Assert against the ExecStart line itself — the file's prose mentions
    # backup-status too, and a comment is not what systemd runs.
    exec_line = re.search(r"^ExecStart=(.+)$", check, re.M).group(1)
    # It must actually pass --alert; without it the timer runs a check whose
    # only output goes to a log nobody reads, which is the bug being fixed.
    assert "backup-status --alert" in exec_line
    # --config is a global arg: argparse rejects it after the subcommand.
    assert exec_line.index("--config") < exec_line.index("backup-status")
    assert "[Install]" in timer and "OnCalendar=" in timer


def _assert_unit_quotes(unit, rendered, constant):
    """Pin the two copies of a measurement to each other.

    The figures the resource directives are sized from live twice by design: as
    a constant here, which is what the test ENFORCES, and in the unit file's
    rationale block, which is what the next person re-sizing a directive
    actually READS. Nothing else stops those drifting, and the drift is silent
    and bad in a specific way — the cap ends up justified by one number and
    enforced against another, so an operator argues from a figure no test holds
    anyone to. Cheap to assert, so assert it.

    It is a SUBSTRING check, so it only pins the constant as tightly as the
    prose is unambiguous: if the unit spells a near-miss of the same quantity
    the same way — the unrounded product beside the rounded floor, both suffixed
    `GiB` — then lowering the constant to that near-miss still passes. Which is
    why the unit writes the product bare (`extrapolates to 15.1`) and reserves
    the unit suffix for the figure the caps are actually sized from. Keep it
    that way rather than making this matcher cleverer.
    """
    assert rendered in unit, (
        f"{constant} renders as {rendered!r}, which no longer appears in "
        f"deploy/systemd/streetscape-tracker.service. Update BOTH copies — the "
        f"constant is what this suite enforces, the unit's prose is what the "
        f"next operator reads before changing the directive."
    )


# Worst aggregate + streetwalk-manifest rebuild measured on prod: 7m15s on the
# 19-city night of 2026-08-18 (a small night is ~1.6 s). A named constant rather
# than a literal because it is a MEASUREMENT — the unit file quotes the same
# figure, and the next re-sizing of TimeoutStopSec has to argue from a number
# with a date on it. Re-measure from the scheduler log's own timestamps; the
# publish half of the tail is now the `Published in N.N s` line (issue #206).
_MEASURED_TAIL_AGGREGATE_S = 435


def test_stop_timeout_covers_the_publish_tail_it_waits_for():
    """
    `systemctl stop` is a wind-down that still runs the tail, so the unit's stop
    timeout and the tail's own bounds live in different files and only mean
    something together — the same cross-file agreement the
    max_batch_hours/TimeoutStartSec test pins. Without the directive systemd
    applies 90 s: measured 2026-08-13, SIGTERM 06:23:28 -> SIGKILL 06:24:58, no
    tail, and the night's runs left unpublished (issue #206).

    Asserted against the DIRECTIVE line, not the prose around it — a comment is
    not what systemd runs.

    It ALSO pins the unit's prose to `_MEASURED_TAIL_AGGREGATE_S` via
    `_assert_unit_quotes`, which the test name does not advertise: that constant
    has no other test, and a failure here can therefore be about the quoted
    figure rather than about TimeoutStopSec itself. The assertion message says
    which.
    """
    from streetscape_metadata_tracker import catalog_backup
    from streetscape_metadata_tracker import scheduler as sched

    unit = Path(_PROJECT_ROOT, "deploy", "systemd", "streetscape-tracker.service").read_text()
    # Parse systemd's suffixes rather than hard-coding `min`: the TimeoutStartSec
    # assertion above requires `\d+h` and would false-fail on a bare-seconds or
    # `30min` spelling. A bare integer is seconds in systemd.
    m = re.search(r"^TimeoutStopSec=(\d+)(s|min|h)?\s*$", unit, re.M)
    assert m, "the unit must set TimeoutStopSec explicitly; systemd's default is 90 s (#206)"
    stop_s = int(m.group(1)) * {None: 1, "s": 1, "min": 60, "h": 3600}[m.group(2)]
    _assert_unit_quotes(
        unit,
        f"{_MEASURED_TAIL_AGGREGATE_S // 60}m{_MEASURED_TAIL_AGGREGATE_S % 60:02d}s",
        "_MEASURED_TAIL_AGGREGATE_S",
    )
    _assert_unit_quotes(
        unit, f"PUBLISH_TIMEOUT_S ({sched.PUBLISH_TIMEOUT_S / 60:.0f} min)", "PUBLISH_TIMEOUT_S"
    )

    # The floor is the SUM of the tail's large known terms, not the largest of
    # them. Asserting only `> BACKUP_TIMEOUT_S` accepted 11min — which the very
    # sentence justifying that bound rules out, since the aggregate runs BEFORE
    # the backup and neither term substitutes for the other.
    #
    # PUBLISH_TIMEOUT_S is the third term (issue #230) and belongs in the sum for
    # exactly that reason: the publish runs AFTER both. A bound that merely sits
    # below TimeoutStopSec on its own — the weaker condition #230 asks for —
    # still lets the wind-down be SIGKILLed partway through backup + aggregate +
    # publish, which is the pre-#230 outcome reached one step later. Sizing the
    # publish bound and sizing this directive are one decision, so they are one
    # assertion, and it can fail from either side: see the message.
    floor_s = catalog_backup.BACKUP_TIMEOUT_S + _MEASURED_TAIL_AGGREGATE_S + sched.PUBLISH_TIMEOUT_S
    publish_ceiling_s = stop_s - catalog_backup.BACKUP_TIMEOUT_S - _MEASURED_TAIL_AGGREGATE_S
    assert stop_s > floor_s, (
        f"TimeoutStopSec={stop_s:.0f}s cannot survive its own tail: the catalog "
        f"backup is hard-bounded at {catalog_backup.BACKUP_TIMEOUT_S:.0f}s, "
        f"aggregate+manifest measured {_MEASURED_TAIL_AGGREGATE_S:.0f}s on the "
        f"19-city night of 2026-08-18, and the publish is bounded at "
        f"PUBLISH_TIMEOUT_S={sched.PUBLISH_TIMEOUT_S:.0f}s, so anything at or "
        f"below {floor_s:.0f}s SIGKILLs the wind-down partway through the very "
        f"steps this timeout exists to reach. This is why #206's suggested 10min "
        f"would have been wrong — and 11min would have been too. The other way "
        f"to break it is from the publish side: at this TimeoutStopSec, "
        f"PUBLISH_TIMEOUT_S cannot exceed ~{publish_ceiling_s:.0f}s, because a "
        f"publish bound that is itself SIGKILLed before it can report is the "
        f"pre-#230 behaviour under a different name."
    )
    cfg = load_scheduler_config(os.path.join(_PROJECT_ROOT, "config", "scheduler.makelab1.toml"))
    assert stop_s < cfg.max_batch_hours * 3600, (
        "a stop timeout at or above the batch's own deadline makes `systemctl "
        "stop` and host shutdown hang for longer than letting the night finish"
    )


# Extrapolated peak RSS of the largest city we track, in GiB. Both inputs are
# traceable, which matters because this figure is a floor the caps are sized
# against: the per-run JSON tail measured 4.81 GiB on Ho Chi Minh City's 5.26M-row
# census (2026-08-18), i.e. ~0.914 GiB per million rows, and the largest census
# in the catalog is Detroit's 16,569,307 rows —
#
#   sqlite3 data/streetscape_tracker.db \
#     "SELECT city_id, run_date, MAX(total_points) FROM runs WHERE provider='mapillary';"
#
# (runs.total_points IS the CSV row count for a Mapillary census: one row per
# pano plus the ZERO_RESULTS/FLAT_ONLY fill, and it sums the status columns
# exactly). 16.569M x 0.914 = 15.1 GiB, rounded UP to 15.3 here — a floor should
# err high, and the slope is one city's.
#
# WHY THE QUERY FILTERS ON PROVIDER, since dropping the filter finds a bigger
# number and the exclusion should be an argument rather than an omission: the
# slope is a property of the CSV row count, not of the provider, and
# analysis.calculate_run_stats writes total_points as len(df) for every one. Run
# it without the WHERE and the top row is juneau--alaska--united-states, gsv,
# 2025-01-08, 39,346,564 rows — 2.4x Detroit. Those are is_baseline=1 archival
# imports (issue #93) on pre-#166 geometry, and no future night re-collects at
# that size: the 40 km cap bounds a fresh gsv run at (40000/20)^2 = 4M points,
# hence 4M rows, hence ~3.7 GiB. A census has no such bound — its rows are
# imagery, not lattice points — which is why the largest live workload is a
# Mapillary one and why the filter belongs there.
#
# Also worth re-running on PROD rather than a dev checkout before trusting it as
# a catalog-wide maximum: a laptop catalog may hold only a handful of Mapillary
# runs, in which case the query returns the largest of those and not the largest
# we collect.
#
# A named constant for the same reason _MEASURED_TAIL_AGGREGATE_S is one: the
# unit file quotes this figure and the next re-sizing has to argue from it. NOTE
# it is an EXTRAPOLATION from one city's slope, not a measurement; replace it
# with a real MemoryPeak the first night a big city runs to completion.
_EXTRAPOLATED_LARGEST_CITY_PEAK_GIB = 15.3

# The instruction above ("replace it with a real MemoryPeak the first night a big
# city runs to completion") is what this constant is. 2026-09-01, read off the
# unit's own cgroup: MemoryPeak=20,267,974,656 = 18.88 GiB, whole unit, ORDINARY
# night -- one collection child at a time, nothing Detroit-scale in the slate.
#
# It is ABOVE the extrapolated worst-city figure, which is the finding and not a
# rounding difference: the ~0.914 GiB-per-million-rows slope underestimates
# because the baseline term dominates what it attributed to row count. So this,
# not 15.3, is the binding floor for both caps -- and the unit file's "not sized
# for a Detroit DIFF night" caveat is understated by more than it says.
#
# The two are kept side by side rather than one replacing the other: 15.3 is
# still the only figure anyone has for how peak scales WITH a city, and 18.88 is
# the only one measured. Neither answers the other's question.
_MEASURED_ORDINARY_NIGHT_PEAK_GIB = 18.88


def test_memory_high_is_a_throttle_below_the_hard_limit_and_clears_the_worst_city():
    """
    The two memory caps do different jobs and only mean something together.
    MemoryHigh is a THROTTLE: crossing it costs hours of silent reclaim that end
    in the scheduler's 180-min city timeout SIGKILLing a child that printed
    nothing (measured 2026-08-18, issue #157). MemoryMax is a hard limit, whose
    breach is a fast OOM kill an operator can actually read.

    So the hard limit must clear the largest city's peak no matter what, and IF
    a soft brake is configured it has to sit in the band where it is useful:
    strictly below MemoryMax (at or above it the brake is INERT — it never
    engages and every overrun becomes the hard kill) and above the largest
    city's peak (below it, the biggest nights throttle into the 180-min city
    timeout — the 2026-08-18 failure).

    "IF" is load-bearing: the unit file offers "no MemoryHigh at all" as a valid
    answer to a big-city hang, so this must not be the test that forbids the fix
    its own subject recommends. Absent — and systemd's `infinity` spelling of
    the same thing — is accepted, and the MemoryMax floor below is then the only
    thing standing between a big city and an OOM kill, which is why that
    assertion is unconditional rather than part of the MemoryHigh branch.

    Asserted against the directive lines, not the prose around them.
    """
    unit = Path(_PROJECT_ROOT, "deploy", "systemd", "streetscape-tracker.service").read_text()
    # The HIGHER of the two, because they are floors for the same caps and only
    # the binding one is a guard. Since 2026-09-01 that is the measurement, not
    # the extrapolation -- an ordinary night read above the extrapolated worst
    # city. Left as a max() rather than hard-coded to the measurement so a later,
    # larger extrapolation (a Detroit diff night is the named candidate) becomes
    # the floor by being written down, without anyone having to notice this line.
    floor = max(_EXTRAPOLATED_LARGEST_CITY_PEAK_GIB, _MEASURED_ORDINARY_NIGHT_PEAK_GIB) * 2**30
    _assert_unit_quotes(
        unit, f"{_EXTRAPOLATED_LARGEST_CITY_PEAK_GIB} GiB", "_EXTRAPOLATED_LARGEST_CITY_PEAK_GIB"
    )
    _assert_unit_quotes(
        unit, f"{_MEASURED_ORDINARY_NIGHT_PEAK_GIB} GiB", "_MEASURED_ORDINARY_NIGHT_PEAK_GIB"
    )

    def _raw(directive):
        # LAST match, not the first: systemd is last-wins for a repeated
        # directive, so a duplicated MemoryHigh= line would otherwise be
        # validated at the copy the kernel ignores — this test passing on a
        # value that is not in force is the one way it could mislead.
        found = re.findall(rf"^{directive}=(\S+)\s*$", unit, re.M)
        return found[-1] if found else None

    def _bytes(directive, value):
        # Decimal sizes are accepted because systemd accepts them and they are
        # still comparable. PERCENTAGES are not, and that is a requirement
        # rather than a parser limitation: the floor below is an absolute
        # measurement in GiB, so a percentage would silently re-scale both caps
        # with the host's RAM and make the comparison meaningless on any box but
        # the one it was written for. Say so, rather than failing as "cannot
        # interpret that spelling".
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", value)
        assert m, (
            f"{directive}={value} must be an absolute byte size (e.g. 20G). This "
            f"test compares the caps against a measured GiB floor, so a "
            f"percentage-of-RAM spelling cannot be checked and would mean a "
            f"different cap on every host the unit is copied to."
        )
        return (
            float(m.group(1)) * {"": 1, "K": 2**10, "M": 2**20, "G": 2**30, "T": 2**40}[m.group(2)]
        )

    hard_raw = _raw("MemoryMax")
    assert hard_raw and hard_raw != "infinity", (
        "the unit must set MemoryMax to a real ceiling: it is the only cap whose "
        "breach is a fast, legible OOM kill rather than silent reclaim"
    )
    hard = _bytes("MemoryMax", hard_raw)
    assert hard > floor, (
        f"MemoryMax={hard / 2**30:.1f}G is under the largest city's "
        f"~{_EXTRAPOLATED_LARGEST_CITY_PEAK_GIB}GiB extrapolated peak, so the "
        f"biggest nights are OOM-killed outright (issue #157)."
    )

    high_raw = _raw("MemoryHigh")
    if high_raw is None or high_raw == "infinity":
        return  # No soft brake by choice — see the docstring.
    high = _bytes("MemoryHigh", high_raw)

    assert high < hard, (
        f"MemoryHigh={high / 2**30:.1f}G is not below MemoryMax={hard / 2**30:.1f}G: "
        f"the soft brake can never engage, so every overrun skips the throttle and "
        f"becomes an OOM kill. If that is genuinely wanted, DROP MemoryHigh (or set "
        f"it to `infinity`) rather than raising it to meet MemoryMax, so the intent "
        f"is visible in the unit."
    )
    assert high > floor, (
        f"MemoryHigh={high / 2**30:.1f}G is under the largest city's "
        f"~{_EXTRAPOLATED_LARGEST_CITY_PEAK_GIB}GiB extrapolated peak, so the "
        f"biggest nights throttle into the 180-min city timeout instead of "
        f"finishing — the 2026-08-18 failure, which is what raising this cap "
        f"exists to prevent (issues #157/#206). If a real measurement lands above "
        f"MemoryMax={hard / 2**30:.1f}G, both caps have to move, not just this one."
    )


def test_restore_backup_subcommand_restores_and_then_refuses(conn, monkeypatch, tmp_path, capsys):
    """The incident-time handle. It must work, and it must refuse the second
    time — restoring onto a catalog that is already there would destroy the
    thing being recovered."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    cfg = _real_backup_cfg(tmp_path)
    result = sched.catalog_backup.write_backup(conn, cfg.backup_dir, date(2026, 8, 7))
    dest = str(tmp_path / "restored" / "streetscape_tracker.db")

    assert sched.cmd_restore_backup(cfg, result.path, dest) == 0
    assert os.path.exists(dest)

    rc = sched.cmd_restore_backup(cfg, result.path, dest)
    assert rc == 1
    assert "Restore refused" in capsys.readouterr().out


def test_alert_subject_names_both_the_backup_and_the_collection_failures(conn, monkeypatch):
    """A subject line is often all that gets read; a failed backup must not mask
    a failed night, or vice versa."""
    from streetscape_metadata_tracker import scheduler as sched

    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append(subj))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    sched._finish_batch(
        _publishing_cfg(),
        conn,
        "summary",
        succeeded=0,
        attempted=2,
        today=date(2026, 7, 2),
        errored=True,
        backup_error="catalog backup failed: io error",
    )

    assert len(alerts) == 1
    assert "CATALOG BACKUP FAILED" in alerts[0]
    assert "2 failed collection(s)" in alerts[0]


def _healthy_backups_cfg(conn, monkeypatch, tmp_path, **overrides):
    """A config whose backup series is healthy, logging into tmp_path."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.catalog_backup, "write_backup", _REAL_WRITE_BACKUP)
    cfg = _real_backup_cfg(
        tmp_path, data_dir=str(tmp_path / "data"), log_dir=str(tmp_path / "logs"), **overrides
    )
    cfg.driving_plan.archive_dir = str(tmp_path / "archive")
    return cfg


def test_backup_status_gates_on_the_timer_watchdog_heartbeat_when_configured(
    conn, monkeypatch, tmp_path, capsys
):
    """
    Issue #369: the #193 check's own timer came back inactive after a reboot
    with every other user timer. The cron watchdog re-arms them and writes a
    heartbeat; this check reports when THAT stops — the two cover each other.
    """
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker import user_timers as ut

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(sched, "send_alert", lambda a, s, b: sent.append((s, b)) or True)
    cfg = _healthy_backups_cfg(conn, monkeypatch, tmp_path, timer_watchdog_max_age_h=48)
    sched.catalog_backup.write_backup(conn, cfg.backup_dir, date.today())

    # Never ran.
    assert sched.cmd_backup_status(cfg, alert=True) == 1
    assert "timer watchdog NEVER RAN" in sent[-1][0]
    assert "Timer watchdog (issue #369): NEVER RAN" in sent[-1][1]

    # A fresh heartbeat: healthy, silent.
    now = datetime.now(UTC)
    ut.write_heartbeat(cfg.log_dir, ut.WatchdogResult(), host="makelab2", now=now)
    n = len(sent)
    assert sched.cmd_backup_status(cfg, alert=True) == 0
    assert len(sent) == n
    assert "— ok" in capsys.readouterr().out

    # 50 h old: stale, and the subject says so.
    ut.write_heartbeat(
        cfg.log_dir, ut.WatchdogResult(), host="makelab2", now=now - timedelta(hours=50)
    )
    assert sched.cmd_backup_status(cfg, alert=True) == 1
    assert "timer watchdog STALE (50 h)" in sent[-1][0]
    # A healthy backup series is not a "catalog backup" problem.
    assert "catalog backup unhealthy" not in sent[-1][0]


@pytest.mark.parametrize(
    "age_h,healthy",
    [(47.9, True), (48.0, True), (48.1, False)],
    ids=["under", "exactly-at", "over"],
)
def test_backup_status_watchdog_gate_is_inclusive_and_echoes_the_verdict(
    conn, monkeypatch, tmp_path, capsys, age_h, healthy
):
    """The limit is inclusive (`<=`), and the report echoes the heartbeat's own
    verdict: a stale heartbeat that last said REARMED reads differently from
    one that last said ok. The age is pinned through `heartbeat_age_hours`, so
    the exactly-at case is exact rather than a race with the clock."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker import user_timers as ut

    monkeypatch.setattr(sched, "send_alert", lambda a, s, b: True)
    cfg = _healthy_backups_cfg(conn, monkeypatch, tmp_path, timer_watchdog_max_age_h=48)
    sched.catalog_backup.write_backup(conn, cfg.backup_dir, date.today())
    result = ut.WatchdogResult(rearmed=["streetscape-tracker.timer"])
    ut.write_heartbeat(cfg.log_dir, result, host="makelab2", now=datetime.now(UTC))
    monkeypatch.setattr(ut, "heartbeat_age_hours", lambda log_dir, now: age_h)

    assert sched.cmd_backup_status(cfg) == (0 if healthy else 1)
    out = capsys.readouterr().out
    assert ("— ok" if healthy else "— STALE") in out
    assert "its verdict then: REARMED: streetscape-tracker.timer" in out


def test_backup_status_ignores_the_heartbeat_when_the_gate_is_off(
    conn, monkeypatch, tmp_path, capsys
):
    from streetscape_metadata_tracker import scheduler as sched

    cfg = _healthy_backups_cfg(conn, monkeypatch, tmp_path)
    assert cfg.timer_watchdog_max_age_h == 0.0
    sched.catalog_backup.write_backup(conn, cfg.backup_dir, date.today())
    assert sched.cmd_backup_status(cfg) == 0
    assert "Timer watchdog" not in capsys.readouterr().out


def test_a_stale_backup_outranks_a_stale_watchdog_in_the_subject(
    conn, monkeypatch, tmp_path, capsys
):
    from streetscape_metadata_tracker import catalog_backup as cb
    from streetscape_metadata_tracker import scheduler as sched

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(sched, "send_alert", lambda a, s, b: sent.append((s, b)) or True)
    cfg = _healthy_backups_cfg(conn, monkeypatch, tmp_path, timer_watchdog_max_age_h=48)
    result = sched.catalog_backup.write_backup(conn, cfg.backup_dir, date(2026, 8, 7))
    old = time.time() - (cb.STALE_AFTER_HOURS + 2) * 3600
    os.utime(result.path, (old, old))

    assert sched.cmd_backup_status(cfg, alert=True) == 1
    subject, body = sent[-1]
    assert "catalog backup unhealthy" in subject and "h old)" in subject
    assert "timer watchdog" not in subject
    assert "STALE" in body and "Timer watchdog (issue #369): NEVER RAN" in body


def test_timer_watchdog_max_age_round_trips_through_the_loader(tmp_path):
    p = tmp_path / "s.toml"
    p.write_text("[schedule]\ntimer_watchdog_max_age_h = 36\n")
    assert load_scheduler_config(str(p)).timer_watchdog_max_age_h == 36.0
    p.write_text("[schedule]\ncycle_days = 90\n")
    assert load_scheduler_config(str(p)).timer_watchdog_max_age_h == 0.0


def test_backup_status_subcommand_is_wired(capsys):
    args = build_parser().parse_args(["backup-status"])
    assert args.command == "backup-status"


def test_restore_backup_subcommand_is_wired():
    args = build_parser().parse_args(["restore-backup", "/b/x.backup", "--to", "/tmp/d.db"])
    assert (args.command, args.backup_path, args.dest) == (
        "restore-backup",
        "/b/x.backup",
        "/tmp/d.db",
    )


# ── Mapillary tile pacing reaches the children (issue #198) ────────────────


def _grid_cmd(monkeypatch, tmp_path, conn, provider, cfg, **kwargs):
    """Capture the argv the scheduler hands a grid subprocess.

    ``**kwargs`` reach ``_run_one_city`` unchanged, which is how a test pins a
    caller-supplied value like ``request_cap`` rather than only its default —
    a flag asserted at its default lets the call site hard-code anything.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    captured = {}

    def fake_run(cmd, timeout=None, cwd=None, **kwargs):
        captured["cmd"] = cmd

        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(sched.subprocess, "run", fake_run)
    cfg = dataclasses.replace(cfg, log_dir=str(tmp_path))
    assert sched._run_one_city(cfg, city, date(2026, 7, 1), provider, **kwargs)
    return captured["cmd"], city


def test_mapillary_grid_child_gets_the_tile_pace_not_the_gsv_one(conn, monkeypatch, tmp_path):
    """The --max-requests-per-minute already on the grid command is a GSV number
    ([download], 48k on prod) and the CLI applies it only to the GSV path.
    Mapillary's cap is a different KIND of limit — per IP on the tile CDN — and
    orders of magnitude smaller, so it needs its own flag."""
    cfg = SchedulerConfig(providers={"mapillary": ProviderConfig(max_requests_per_minute=60)})
    cmd, city = _grid_cmd(monkeypatch, tmp_path, conn, "mapillary", cfg)

    assert cmd[cmd.index("--mapillary-max-requests-per-minute") + 1] == "60"
    # The GSV flag is still passed and still untouched — the CLI ignores it for
    # this provider, and nothing here should change GSV's behaviour.
    assert cmd[cmd.index("--max-requests-per-minute") + 1] == str(cfg.max_requests_per_minute)
    # '--' terminator must stay last so a display name is never read as a flag.
    assert cmd[cmd.index("--") + 1] == city.display_name
    assert cmd[-1] == city.display_name


def test_an_unset_mapillary_pace_leaves_the_cli_default_in_force(conn, monkeypatch, tmp_path):
    """Omitting the flag is correct: the CLI's own default is conservative. The
    wrong fallback would be [download].max_requests_per_minute, a GSV figure
    that would disable pacing in practice."""
    cfg = SchedulerConfig(providers={"mapillary": ProviderConfig()})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "mapillary", cfg)
    assert "--mapillary-max-requests-per-minute" not in cmd


def test_a_gsv_grid_child_never_gets_the_mapillary_flag(conn, monkeypatch, tmp_path):
    cfg = SchedulerConfig(providers={"mapillary": ProviderConfig(max_requests_per_minute=60)})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "gsv", cfg)
    assert "--mapillary-max-requests-per-minute" not in cmd


def test_a_sweep_child_gets_the_configured_pace_the_timeout_was_derived_from(
    conn, monkeypatch, tmp_path
):
    """Same reason as the Mapillary flag above, plus one specific to this
    channel: the KartaView timeout is DERIVED from the configured rate (#238),
    so a child left on its own default would be timed against a rate it never
    honoured — and the disagreement would only show up as a SIGKILL."""
    cfg = SchedulerConfig(providers={"kartaview": ProviderConfig(max_requests_per_minute=8)})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "kartaview", cfg)
    assert cmd[cmd.index("--kartaview-max-requests-per-minute") + 1] == "8"


def test_an_unset_sweep_pace_leaves_the_cli_default_in_force(conn, monkeypatch, tmp_path):
    """Omitting the flag is correct here too: the CLI's default is the same
    conservative 16/min the timeout derivation assumes, so the two agree."""
    cfg = SchedulerConfig(providers={"kartaview": ProviderConfig()})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "kartaview", cfg)
    assert "--kartaview-max-requests-per-minute" not in cmd


def test_a_gsv_grid_child_never_gets_the_sweep_flag(conn, monkeypatch, tmp_path):
    cfg = SchedulerConfig(providers={"kartaview": ProviderConfig(max_requests_per_minute=8)})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "gsv", cfg)
    assert "--kartaview-max-requests-per-minute" not in cmd


def test_a_sweep_child_gets_the_nights_remaining_budget_as_a_hard_stop(conn, monkeypatch, tmp_path):
    """Issue #273. The budget guard is a PRE-FLIGHT check against an estimate,
    and kartaview is the only channel whose estimate is not exact — 1.80x is a
    median whose study max is 13.66x, on a p65 city — so before this the child
    could spend ~7.6x what the ledger said it could afford, against a host that
    meters by IP. The value is asserted, not just its presence: a flag pinned
    only at its default lets the call site hard-code the wrong number."""
    cfg = SchedulerConfig(providers={"kartaview": ProviderConfig()})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "kartaview", cfg, request_cap=7314)
    assert cmd[cmd.index("--kartaview-max-requests") + 1] == "7314"


def test_an_unset_request_cap_sweeps_to_completion(conn, monkeypatch, tmp_path):
    """Omitting the flag is the CLI's documented 'sweep to completion', which is
    what every direct caller and manual run still wants. It must not degrade to
    a 0 — the CLI's _positive_int refuses that at parse time, and a cap of 0
    would spend the whole calibration ladder and checkpoint nothing."""
    cfg = SchedulerConfig(providers={"kartaview": ProviderConfig()})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "kartaview", cfg)
    assert "--kartaview-max-requests" not in cmd


def test_a_gsv_grid_child_never_gets_the_request_cap(conn, monkeypatch, tmp_path):
    """gsv is not CHANNEL_RESUMABLE: it has no checkpoint, so a cap would turn a
    bounded overrun into a half-collected grid that fails outright."""
    cfg = SchedulerConfig(providers={"kartaview": ProviderConfig()})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "gsv", cfg, request_cap=500)
    assert "--kartaview-max-requests" not in cmd


def test_every_scheduled_channel_declares_whether_it_is_resumable():
    """Set EQUALITY against KNOWN_PROVIDERS, the same shape as the hosts and
    default-membership tables, so a new channel token cannot land without
    someone deciding this. Neither default is safe: False silently keeps a
    resumable channel on the permanent-skip arm (#274), and True hands a cap to
    a child that ignores it while the budget gate believes it is bounded."""
    from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS
    from streetscape_metadata_tracker.scheduler import CHANNEL_RESUMABLE, STREET_CHANNELS

    assert set(CHANNEL_RESUMABLE) == set(KNOWN_PROVIDERS) | set(STREET_CHANNELS)


def test_the_six_census_channels_are_the_resumable_ones():
    """The property is 'accepts a REQUEST CAP that pauses', not 'checkpoints'.

    Mapillary was False here for the whole of #256: it checkpointed its tile
    census, and so resumed after an interruption it did not CHOOSE, but
    download_mapillary took only max_requests_per_minute — a pacing knob, with
    no number it could stop itself at. #318 gave it one, and the walk flips
    beside the grid run because it reads the identical census.

    Panoramax was the interesting control for exactly one release: its
    downloader had the cap from #318 while nothing forwarded one, so what kept
    it False was the WIRING rather than the child. #335 supplied both halves —
    the grid arm in `_run_one_city`, and a `max_requests` parameter on
    `collect_panoramax_street_samples_async`, which had none at all — so the
    pair flips together the way the Mapillary pair does. Flipping only the grid
    channel would leave `_sweep_launch_plan`'s sibling arm unasked and let the
    walk re-crawl the identical z15 lattice every night the grid paused.

    GSV is now the only control, in both channels: a partial grid is not a run,
    so refusing to start is the honest answer and a cap would only produce
    artifacts nobody can publish.
    """
    from streetscape_metadata_tracker.scheduler import CHANNEL_RESUMABLE, is_resumable_channel

    assert sorted(c for c, v in CHANNEL_RESUMABLE.items() if v) == [
        "kartaview",
        "kartaview_streets",
        "mapillary",
        "mapillary_streets",
        "panoramax",
        "panoramax_streets",
    ]
    assert is_resumable_channel("kartaview")
    assert is_resumable_channel("mapillary")
    assert is_resumable_channel("mapillary_streets")
    assert is_resumable_channel("panoramax")
    assert is_resumable_channel("panoramax_streets")
    assert not is_resumable_channel("gsv")
    assert not is_resumable_channel("gsv_streets")


def test_the_walk_gets_the_request_cap_too_not_only_the_budget_gate(conn):
    """A True in CHANNEL_RESUMABLE that nothing reads downstream is the
    fail-open the table was written against: the launch site would compute a cap
    for this channel and _street_collect_cmd would drop it, while the budget
    gate believed the night was bounded.

    Both flags are passed, not one. They are a gate and a stop with opposite
    subtraction conventions — --daily-budget is the FULL ceiling because this
    collector subtracts today's spend itself, and the cap arrives already
    subtracted because nothing in the child can compute it.
    """
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    cid = _register(conn, "Krabi", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = _sweep_cfg()
    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 1), "kartaview_streets", 8, 9_000, 1_234)

    assert cmd[cmd.index("--kartaview-max-requests") + 1] == "1234"
    assert cmd[cmd.index("--daily-budget") + 1] == "9000"

    # Unset still means sweep-to-completion, for every direct caller and manual
    # run — and must never degrade to a 0 the CLI refuses.
    plain = _street_collect_cmd(cfg, city, date(2026, 7, 1), "kartaview_streets", 8, 9_000)
    assert "--kartaview-max-requests" not in plain


def test_a_mapillary_walk_gets_its_own_cap_and_never_kartaviews(conn):
    """The cap is scoped to the channel that can honour it, one flag per crawl.

    This test asserted the OPPOSITE until #318 -- "mapillary_streets reads a
    tile census with no request cap at all, so a flag here would be parsed and
    dropped while the gate believed it bounded the night". The census has a cap
    now, so the fail-open moved: the flag has to be here, spelled for THIS
    provider. Handing a Mapillary child `--kartaview-max-requests` would be an
    argparse error, and omitting the flag entirely would leave the budget gate
    believing a night is bounded by a stop nothing sends.

    Both flags together, as for kartaview_streets: --daily-budget is the full
    ceiling this collector subtracts today's spend from itself, and the cap
    arrives already subtracted.
    """
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    cmd = _street_collect_cmd(
        _sweep_cfg(), city, date(2026, 7, 1), "mapillary_streets", 8, 9_000, 1_234
    )
    assert cmd[cmd.index("--mapillary-max-requests") + 1] == "1234"
    assert cmd[cmd.index("--daily-budget") + 1] == "9000"
    assert "--kartaview-max-requests" not in cmd


def test_a_mapillary_grid_child_gets_the_nights_remaining_budget_as_a_hard_stop(
    conn, monkeypatch, tmp_path
):
    """Issue #318, and the value is asserted rather than the flag's presence.

    A flag pinned only at its default lets the call site hard-code the wrong
    number -- and the wrong number here is not cosmetic: the cap IS the budget
    remainder, so a call site passing anything else either overspends a per-IP
    ledger or pauses a city that could have finished.
    """
    cfg = SchedulerConfig(providers={"mapillary": ProviderConfig()})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "mapillary", cfg, request_cap=426)
    assert cmd[cmd.index("--mapillary-max-requests") + 1] == "426"
    assert "--kartaview-max-requests" not in cmd


def test_an_unset_cap_lets_a_mapillary_census_fetch_every_tile(conn, monkeypatch, tmp_path):
    """Omitting the flag is the CLI's documented 'fetch every tile'.

    Every direct caller and every manual run still wants that, and it must not
    degrade to a 0 -- the CLI's positive_int refuses that at parse time, and a
    cap of 0 would stop the crawl before it committed a tile and then tell the
    operator to re-run.
    """
    cfg = SchedulerConfig(providers={"mapillary": ProviderConfig()})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "mapillary", cfg)
    assert "--mapillary-max-requests" not in cmd


def test_a_mapillary_cap_is_sized_to_its_own_pace_not_the_radius_sweeps(conn):
    """The clock term reads the constants that TIME this channel, not KartaView's.

    `_sweep_requests_within_timeout` is the inverse of a timeout derivation, and
    there are two of them: the radius sweep is timed at
    DEFAULT_SWEEP_REQUESTS_PER_MINUTE x 0.5, a tile census at
    DEFAULT_TILE_REQUESTS_PER_MINUTE x 0.8. Inverting one channel's clock with
    the other's constants under-prices Mapillary's cap -- and a cap under the
    launch floor does not slow a channel down, it skips the city outright,
    every night, silently.

    BOTH BRANCHES ARE DRIVEN, and that is the point of the second half. A
    configured rate replaces the default on both sides, so a `ProviderConfig`
    shadows `_CRAWL_PRICING`'s `default_rate` entirely: with only the configured
    case here, the per-provider rate table was unpinned and the FULL SUITE
    passed with Mapillary's row set to KartaView's constant -- the exact defect
    this test is named for, surviving the test written to catch it. `pc=None` is
    not a hypothetical branch either: `_sweep_launch_plan` reaches this through
    `.get(channel)` precisely so a channel with no `[providers.*]` block still
    prices.

    Pinned as arithmetic literals ON PURPOSE, and it is the weaker half of the
    pair: retuning a fraction has to come here and edit these numbers, which is
    the point -- 0.8 and 0.5 are decisions, and a test that recomputed them
    from the constants would ratify whatever they became. The invariant that
    survives a retune untouched is the ROUND TRIP, pinned in
    `test_the_two_timeout_directions_round_trip_through_one_pricing_row`.
    """
    from streetscape_metadata_tracker.download_kartaview import (
        DEFAULT_SWEEP_REQUESTS_PER_MINUTE,
    )
    from streetscape_metadata_tracker.download_mapillary import (
        DEFAULT_TILE_REQUESTS_PER_MINUTE,
    )
    from streetscape_metadata_tracker.scheduler import (
        _TIMEOUT_FIXED_SLACK_S,
        _sweep_requests_within_timeout,
    )

    pc = ProviderConfig(max_requests_per_minute=40)
    timeout_s = _TIMEOUT_FIXED_SLACK_S + 3600  # an hour of actual fetching

    tiles = _sweep_requests_within_timeout(timeout_s, "mapillary", pc)
    sweeps = _sweep_requests_within_timeout(timeout_s, "kartaview", pc)
    assert tiles == 60 * 40 * 0.8, "the tile census's own achieved fraction"
    assert sweeps == 60 * 40 * 0.5, "the radius sweep's, at the same configured rate"
    # The walk is priced as its grid sibling, because it IS that crawl.
    assert _sweep_requests_within_timeout(timeout_s, "mapillary_streets", pc) == tiles

    # Unconfigured: now the DEFAULT RATE is live too, so each channel must reach
    # for its own. Imported under their module-qualified names rather than
    # compared to literals, because `download_panoramax` exports a
    # DEFAULT_TILE_REQUESTS_PER_MINUTE of its own with a different value.
    assert DEFAULT_TILE_REQUESTS_PER_MINUTE != DEFAULT_SWEEP_REQUESTS_PER_MINUTE, (
        "the two defaults must differ or this half of the test pins nothing"
    )
    assert (
        _sweep_requests_within_timeout(timeout_s, "mapillary", None)
        == 60 * DEFAULT_TILE_REQUESTS_PER_MINUTE * 0.8
    )
    assert (
        _sweep_requests_within_timeout(timeout_s, "kartaview", None)
        == 60 * DEFAULT_SWEEP_REQUESTS_PER_MINUTE * 0.5
    )
    assert (
        _sweep_requests_within_timeout(timeout_s, "mapillary_streets", None)
        == 60 * DEFAULT_TILE_REQUESTS_PER_MINUTE * 0.8
    )


def test_the_two_timeout_directions_round_trip_through_one_pricing_row(conn, monkeypatch):
    """Forward then inverse must return the request count they started from.

    `_tile_census_timeout_seconds` prices a wall-clock from a tile count;
    `_sweep_requests_within_timeout` prices a request cap back out of that
    wall-clock. Composing them cancels the rate and the fraction entirely, so
    what is left is `tiles x _TIMEOUT_HEADROOM` -- the headroom deliberately
    not divided out, because a cap already bounds retries.

    THE CANCELLATION IS THE TEST. It holds only while both directions read the
    same row, which is why retuning the fraction under the test must not move
    it: the row landed with only the INVERSE consulting it, and the forward
    functions spelling their own rate and fraction out, so the 1.6x divergence
    the row exists to remove could be reintroduced from the forward side with
    the entire suite green. Here that mutation breaks the identity.
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(
        conn, _register_at(conn, "Anchorage", 61.2, -149.9, width=105588, height=83676)
    )
    tiles = sched.estimate_requests(city, "mapillary")
    assert tiles > 0

    def round_trip(pc):
        timeout_s = sched._tile_census_timeout_seconds(city, "mapillary", pc, floor=0)
        return sched._sweep_requests_within_timeout(timeout_s, "mapillary", pc)

    expected = tiles * sched._TIMEOUT_HEADROOM
    assert round_trip(ProviderConfig(max_requests_per_minute=40)) == pytest.approx(
        expected, rel=0.001
    )
    # ...and unconfigured, where the row's own default_rate is the live term.
    assert round_trip(None) == pytest.approx(expected, rel=0.001)

    # Retune the fraction: a number BOTH directions read cancels out, so the
    # identity is untouched. A forward function holding its own copy fails here.
    monkeypatch.setattr(sched, "_TILE_ACHIEVED_RATE_FRACTION", 0.3)
    assert round_trip(ProviderConfig(max_requests_per_minute=40)) == pytest.approx(
        expected, rel=0.001
    )


def test_a_resumable_channel_with_no_pricing_row_is_a_keyerror(conn):
    """The same posture CHANNEL_RESUMABLE takes, one table along.

    A channel can only reach `_crawl_pricing` by having answered True in
    CHANNEL_RESUMABLE, so an unpriced one has been declared resumable without
    anybody deciding what pace it is timed at or what its launch floor buys.
    Inheriting KartaView's numbers is exactly how a Mapillary cap came to be
    sized at 16/min; a KeyError stops the build instead.
    """
    from streetscape_metadata_tracker.scheduler import _crawl_pricing

    with pytest.raises(KeyError):
        _crawl_pricing("gsv")


def test_a_mapillary_walk_defers_behind_its_grid_siblings_in_flight_crawl(
    conn, tmp_path, monkeypatch
):
    """The #290 saving, now that both Mapillary channels can pause (#318).

    A PAUSED grid census leaves a checkpoint, not a cache entry, so the walk
    prices at full -- and with the budget gates gone for a resumable channel it
    would crawl the identical z14 lattice a second time, against the same per-IP
    host, for an observation the cache hands it free the moment the grid
    finishes. It defers instead: no failure, no budget skip, its own counter.

    This arm was unreachable for Mapillary until both channels flipped, which is
    why the two flip together.
    """
    from streetscape_metadata_tracker.scheduler import _SWEEP_SKIP_SIBLING, _sweep_launch_plan

    city = _checkpointed_city(
        conn, tmp_path, monkeypatch, roots_done=3, root_count=8, days_old=0, channel="mapillary"
    )
    plan = _sweep_launch_plan(
        _sweep_cfg(),
        city,
        "mapillary_streets",
        conn,
        est=400,
        remaining=10_000,
        remaining_s=None,
        city_channels=["mapillary", "mapillary_streets"],
    )
    assert plan.skip == _SWEEP_SKIP_SIBLING
    assert "mapillary has an in-flight checkpoint" in plan.message


def test_an_aged_checkpoint_does_not_refuse_a_crawl_that_will_spend_nothing(
    conn, tmp_path, monkeypatch
):
    """The age wall is the one skip that RECORDS A FAILURE, so it is the one
    that must not fire on a free reuse.

    Three things have to be true at once, and #318 made all three ordinary. The
    census is in the shared cache, so `est` is 0 and the projection with it. The
    ledger is OVER its budget, because a capped crawl lets the tiles already in
    flight finish their retries -- so `remaining` is negative rather than 0.
    And the channel's own checkpoint is near the wall. `projected > request_cap`
    is then `0 > -200`: true, and the city takes a consecutive_failure for
    declining to spend anything. Five of those quarantine it for a 90-day cycle,
    and nothing about the night looks wrong.
    """
    from streetscape_metadata_tracker.scheduler import _SWEEP_SKIP_AGE_WALL, _sweep_launch_plan

    city = _checkpointed_city(
        conn, tmp_path, monkeypatch, roots_done=3, root_count=800, days_old=6.5, channel="mapillary"
    )
    plan = _sweep_launch_plan(
        _sweep_cfg(),
        city,
        "mapillary",
        conn,
        est=0,
        remaining=-200,
        remaining_s=None,
        city_channels=["mapillary"],
    )
    assert plan.skip != _SWEEP_SKIP_AGE_WALL, "a crawl priced at 0 cannot throw a night away"

    # ...and the arm still fires for the crawl it was written for: same aged
    # checkpoint, same negative remainder, a census that must actually be paid.
    refused = _sweep_launch_plan(
        _sweep_cfg(),
        city,
        "mapillary",
        conn,
        est=400,
        remaining=-200,
        remaining_s=None,
        city_channels=["mapillary"],
    )
    assert refused.skip == _SWEEP_SKIP_AGE_WALL


def test_an_unknown_channel_is_a_keyerror_not_a_default():
    """Read as CHANNEL_RESUMABLE[p], never .get(p, ...) — the same rule
    CHANNEL_DEFAULT_MEMBERSHIP states, for the same reason."""
    from streetscape_metadata_tracker.scheduler import is_resumable_channel

    with pytest.raises(KeyError):
        is_resumable_channel("nonesuch")


def test_an_explicit_zero_disables_gsv_street_pacing_instead_of_reverting(conn):
    """0 is documented as 'disables pacing'. A falsy `or` fallback silently
    promoted it to [download].max_requests_per_minute — a 24k/48k project
    figure, i.e. the opposite of what was asked for."""
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    city = db.resolve_city(conn, _register(conn, "Bend", width=5000, height=5000, step=20))
    cfg = SchedulerConfig(providers={"gsv_streets": ProviderConfig(max_requests_per_minute=0)})

    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 8), "gsv_streets", 10, 100)
    assert cmd[cmd.index("--max-requests-per-minute") + 1] == "0"


def test_an_unset_gsv_street_pace_falls_back_to_the_download_figure(conn):
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    city = db.resolve_city(conn, _register(conn, "Bend", width=5000, height=5000, step=20))
    cfg = SchedulerConfig(providers={"gsv_streets": ProviderConfig()})

    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 8), "gsv_streets", 10, 100)
    assert cmd[cmd.index("--max-requests-per-minute") + 1] == str(cfg.max_requests_per_minute)


def test_the_gsv_street_child_is_paced_by_its_own_key_not_the_download_knob(conn):
    """The child must read [providers.gsv_streets], not [download].

    This is the canary the 2026-09-21 raise removed from production BEHAVIOUR:
    the two knobs are both 48,000 now, so deleting the provider key is a silent
    no-op on prod rather than the visible 24k -> 48k doubling it used to be.
    They are 80% of two DIFFERENT projects' independently revocable limits,
    which is the whole reason the keys were split — so the day only one
    project's quota moves, collapsing this channel onto [download]'s knob would
    pace the wrong channel to the wrong ceiling.

    Deliberately uses two numbers that are neither equal nor prod's, so a
    fallback cannot pass by coincidence — `test_an_unset_gsv_street_pace_falls_
    back_to_the_download_figure` pins the other direction.
    """
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    city = db.resolve_city(conn, _register(conn, "Bend", width=5000, height=5000, step=20))
    cfg = SchedulerConfig(
        max_requests_per_minute=11_000,
        providers={"gsv_streets": ProviderConfig(max_requests_per_minute=22_000)},
    )

    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 8), "gsv_streets", 10, 100)
    assert cmd[cmd.index("--max-requests-per-minute") + 1] == "22000"


def test_mapillary_street_child_gets_the_tile_pace(conn):
    """The walk and the grid share one per-IP budget, so the walk must not be
    the unpaced way in."""
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = SchedulerConfig(
        providers={"mapillary_streets": ProviderConfig(max_requests_per_minute=60)}
    )

    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 8), "mapillary_streets", 10, 100)
    assert cmd[cmd.index("--mapillary-max-requests-per-minute") + 1] == "60"
    # gsv_streets' own pacing flag must not leak onto a Mapillary walk: its
    # value is a GSV-scale number the collector would apply to tile requests.
    assert "--max-requests-per-minute" not in cmd


def test_mapillary_children_get_the_configured_jitter(conn, monkeypatch, tmp_path):
    """Both Mapillary children pace the same per-IP CDN, so a jitter configured
    on a channel must reach that channel's collector (issue #292) — and a 0 must
    reach it too, since 0 means "restore the exact cadence", not "unset"."""
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    cfg = SchedulerConfig(
        providers={
            "mapillary": ProviderConfig(jitter=0.6),
            "mapillary_streets": ProviderConfig(jitter=0),
        }
    )
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "mapillary", cfg)
    assert cmd[cmd.index("--mapillary-jitter") + 1] == "0.6"
    # Jitter without a rate: the rate flag stays absent (collector default).
    assert "--mapillary-max-requests-per-minute" not in cmd

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 8), "mapillary_streets", 10, 100)
    assert cmd[cmd.index("--mapillary-jitter") + 1] == "0"


def test_an_unset_jitter_leaves_the_collector_default_in_force(conn, monkeypatch, tmp_path):
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    cfg = SchedulerConfig(
        providers={
            "mapillary": ProviderConfig(max_requests_per_minute=60),
            "mapillary_streets": ProviderConfig(max_requests_per_minute=60),
            "gsv": ProviderConfig(),
        }
    )
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "mapillary", cfg)
    assert "--mapillary-jitter" not in cmd
    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 8), "mapillary_streets", 10, 100)
    assert "--mapillary-jitter" not in cmd
    # And a GSV child never sees a Mapillary flag at all.
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "gsv", cfg)
    assert "--mapillary-jitter" not in cmd


# ---------------------------------------------------------------------------
# Per-IP host breaker (issue #208)
#
# A host that refuses this machine refuses it for every city, so the loop stops
# asking. The subtle requirement is that a breaker skip must NOT be recorded as
# a city failure: get_due_cities filters on consecutive_failures and nothing
# resets that counter except a success.
# ---------------------------------------------------------------------------


def _blocked_outcome(host):
    from streetscape_metadata_tracker.download_common import HOST_EXIT_CODES
    from streetscape_metadata_tracker.scheduler import CollectionOutcome

    return CollectionOutcome(
        False, f"exited {HOST_EXIT_CODES[host]} (blocked)", exit_code=HOST_EXIT_CODES[host]
    )


def _busy_outcome(host):
    from streetscape_metadata_tracker.download_common import HOST_BUSY_EXIT_CODES
    from streetscape_metadata_tracker.scheduler import CollectionOutcome

    return CollectionOutcome(
        False, f"exited {HOST_BUSY_EXIT_CODES[host]} (busy)", exit_code=HOST_BUSY_EXIT_CODES[host]
    )


def _run_loop_with(monkeypatch, conn, cfg, run_one, today=date(2026, 7, 2), providers=None):
    """Drive cmd_run_due with a fake _run_one_city, tail stubbed out.

    ``providers`` passes through to `--provider`, so a caller can drive the
    FILTERED path (an all-opt-in night, say) rather than only the nightly one.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            run_one(city, provider)
        ),
    )
    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    return sched.cmd_run_due(cfg, today=today, requested_providers=providers)


def test_a_blocked_host_skips_its_channels_for_the_rest_of_the_night(conn, monkeypatch):
    """One refusal is enough: asking again with the next city cannot produce a
    different answer, and every ask costs real requests into a blocked host."""
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    for name in ("Bend", "Corvallis", "Eugene"):
        _register(conn, name, width=1000, height=1000, step=20)

    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        if provider == "mapillary":
            return _blocked_outcome(HOST_MAPILLARY_TILES)
        return True

    _run_loop_with(monkeypatch, conn, _street_cfg(publish_enabled=False), run_one)

    mapillary_attempts = [p for _, p in ran if p == "mapillary"]
    assert len(mapillary_attempts) == 1, "must stop after the first refusal"
    # ...while the GSV channels, which do not use that host, run for every city.
    assert len([p for _, p in ran if p == "gsv"]) == 3


def test_a_blocked_host_is_not_recorded_as_a_city_failure(conn, monkeypatch):
    """
    The city did nothing wrong and we never reached its imagery. Recording a
    failure would burn one of its five consecutive_failures — and nothing in the
    codebase resets that counter except a success, so a run of blocked nights
    would quarantine the city for a whole cycle with no way back but hand SQL.
    """
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)

    def run_one(city, provider):
        return True if provider.startswith("gsv") else _blocked_outcome(HOST_MAPILLARY_TILES)

    _run_loop_with(monkeypatch, conn, _street_cfg(publish_enabled=False), run_one)

    rows = {
        r["provider"]: r
        for r in conn.execute(
            "SELECT provider, consecutive_failures, last_error FROM schedule_state "
            "WHERE city_id = ?",
            (cid,),
        )
    }
    for channel in ("mapillary", "mapillary_streets"):
        row = rows.get(channel)
        # Either no row at all, or a row that records no failure. Both are fine;
        # what must never happen is a counted failure.
        if row is not None:
            assert row["consecutive_failures"] == 0
            assert row["last_error"] is None


def test_repeated_blocked_nights_never_quarantine_a_city(conn, monkeypatch):
    """The regression this breaker exists to prevent, run end to end: five
    blocked nights in a row must leave the city as due as it started."""
    from streetscape_metadata_tracker import db as sdb
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _street_cfg(publish_enabled=False)

    def run_one(city, provider):
        return _blocked_outcome(HOST_MAPILLARY_TILES) if provider == "mapillary" else True

    for day in range(5):
        _run_loop_with(
            monkeypatch, conn, cfg, run_one, today=date(2026, 7, 2) + timedelta(days=day)
        )

    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
        (cid, "mapillary"),
    ).fetchone()
    assert row is None or row["consecutive_failures"] == 0

    # The real contract: it is still returned as due for that channel.
    due = sdb.get_due_cities(
        conn,
        today=date(2026, 7, 20),
        cycle_days=1,
        grace_days=0,
        max_consecutive_failures=5,
        default_membership=True,
        provider="mapillary",
    )
    assert cid in [c.city_id for c in due]


def test_only_the_channels_that_need_the_blocked_host_are_skipped(conn, monkeypatch):
    """Overpass blocks the two road-walk channels; the grid channels are
    untouched, because a grid run never asks OSM for anything."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    for name in ("Bend", "Corvallis"):
        _register(conn, name, width=1000, height=1000, step=20)

    ran = []

    def run_one(city, provider):
        ran.append(provider)
        return _blocked_outcome(HOST_OVERPASS) if provider == "gsv_streets" else True

    _run_loop_with(monkeypatch, conn, _street_cfg(publish_enabled=False), run_one)

    assert ran.count("gsv_streets") == 1
    assert ran.count("mapillary_streets") == 0, "also needs Overpass for the network"
    # Grid channels are per-project (gsv) or per-IP on a DIFFERENT host
    # (mapillary tiles), so neither is affected by an Overpass block.
    assert ran.count("gsv") == 2
    assert ran.count("mapillary") == 2


def test_a_blocked_night_alerts_unconditionally_exits_nonzero_and_still_publishes(
    conn, monkeypatch
):
    """
    The breaker records no failure, so without an explicit signal a night that
    collected zero Mapillary would look like a clean success. It must alert
    regardless of failure_threshold — same posture as a failed catalog backup —
    while still publishing what the GSV channels did collect (#167).
    """
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES
    from streetscape_metadata_tracker.scheduler import AlertConfig

    _register(conn, "Bend", width=1000, height=1000, step=20)

    published, alerts = [], []

    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            _blocked_outcome(HOST_MAPILLARY_TILES) if provider == "mapillary" else True
        ),
    )
    _stub_tail(monkeypatch, sched, conn, published)
    monkeypatch.setattr(
        sched, "send_alert", lambda cfg, subject, body: alerts.append((subject, body))
    )

    cfg = _street_cfg(
        publish_enabled=True,
        # A threshold high enough that ordinary failure counting would stay
        # silent — the alert here must come from the block, not the threshold.
        alerts=AlertConfig(enabled=True, failure_threshold=99),
    )
    rc = sched.cmd_run_due(cfg, today=date(2026, 7, 2))

    assert rc == 1, "a blocked host makes the night unhealthy"
    assert "publish" in published, "still publishes what was collected (#167)"
    assert len(alerts) == 1
    subject, body = alerts[0]
    assert "UNAVAILABLE" in subject
    assert "Mapillary" in body
    # The operator needs to know the cities were not blamed, or the obvious
    # next move is to go hunting for a per-city problem that does not exist.
    assert "NO city was marked failed" in body


# ---------------------------------------------------------------------------
# A LOCALLY busy host is not a blocked one (issue #208)
#
# The two conditions have opposite lifetimes. A refusal is durable; a lock held
# by another process on this box ends when that process does. Escalating the
# second to the night-wide breaker would let a two-minute manual run cost the
# batch every Mapillary city of the night — while leaving it silent would hide
# a city that did not collect, which is the #145 failure mode.
# ---------------------------------------------------------------------------


def test_a_busy_host_skips_only_that_channel_of_that_city(conn, monkeypatch):
    """The next city's Mapillary channel must still be attempted: by then the
    other process may well have finished."""
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    for name in ("Bend", "Corvallis", "Eugene"):
        _register(conn, name, width=1000, height=1000, step=20)

    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        # Busy only for the first city that asks; the holder then "finishes".
        if provider == "mapillary" and len([p for _, p in ran if p == "mapillary"]) == 1:
            return _busy_outcome(HOST_MAPILLARY_TILES)
        return True

    _run_loop_with(monkeypatch, conn, _street_cfg(publish_enabled=False), run_one)

    assert len([p for _, p in ran if p == "mapillary"]) == 3, (
        "a busy lock must not trip the night-wide breaker — that is a blocked host"
    )


def test_a_busy_host_is_not_recorded_as_a_city_failure(conn, monkeypatch):
    """Same reasoning as a blocked host: we never reached the city's imagery, so
    burning one of its five consecutive_failures would be blaming the wrong
    thing — and nothing but a success ever resets that counter."""
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)

    def run_one(city, provider):
        return True if provider.startswith("gsv") else _busy_outcome(HOST_MAPILLARY_TILES)

    _run_loop_with(monkeypatch, conn, _street_cfg(publish_enabled=False), run_one)

    for channel in ("mapillary", "mapillary_streets"):
        row = conn.execute(
            "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
            (cid, channel),
        ).fetchone()
        assert row is None or row["consecutive_failures"] == 0


def test_repeated_busy_nights_never_quarantine_a_city(conn, monkeypatch):
    """The corollary that matters operationally: an operator who runs manual
    Mapillary work every night must not silently retire a city."""
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _street_cfg(publish_enabled=False)

    for day in range(6):  # more than max_consecutive_failures (5)
        _run_loop_with(
            monkeypatch,
            conn,
            cfg,
            lambda city, provider: (
                True if provider.startswith("gsv") else _busy_outcome(HOST_MAPILLARY_TILES)
            ),
            today=date(2026, 7, 2) + timedelta(days=day),
        )

    due = db.get_due_cities(
        conn,
        today=date(2026, 7, 20),
        cycle_days=1,
        grace_days=0,
        max_consecutive_failures=5,
        default_membership=True,
        provider="mapillary",
    )
    assert cid in {c.city_id for c in due}


def _paused_sweep_outcome():
    from streetscape_metadata_tracker.download_common import SWEEP_INCOMPLETE_EXIT_CODE
    from streetscape_metadata_tracker.scheduler import CollectionOutcome

    return CollectionOutcome(
        False,
        f"exited {SWEEP_INCOMPLETE_EXIT_CODE} (paused)",
        exit_code=SWEEP_INCOMPLETE_EXIT_CODE,
    )


# A per-city ceiling no test night reaches (#452 review): a day, longer than
# any batch, so a case written about the budget or the deadline clamp keeps
# testing that term rather than the KartaView pair's 60-minute default.
_NO_CITY_CEILING_MIN = 24 * 60


def _sweep_cfg(**overrides):
    """_street_cfg plus a kartaview channel, bypassing UNWIRED_CHANNELS' refusal
    the same way the timeout cases above do."""
    cfg = _street_cfg(**overrides)
    cfg.providers["kartaview"] = ProviderConfig(enabled=True, daily_request_budget=20_000)
    return cfg


def _enroll_kartaview(conn, cid):
    """Opt a city into the kartaview channel (issue #248).

    Required for every sweep case below, and not boilerplate: kartaview's
    default membership is False, so without this the channel is configured,
    priced and ranked but its nightly queue is EMPTY — which is the mechanism
    under test in the dueness tests and a silent no-op in the amnesty ones.
    """
    db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)


def _write_sweep_checkpoint(city, channel, *, roots_done, root_count, days_old, variant=None):
    """Put a sweep checkpoint on disk for (city, channel), aged `days_old` days.

    The age is written into `created_at`, the FIRST commit, because that is what
    CHECKPOINT_MAX_AGE_S is enforced against (#272) — a resume moves
    `updated_at` and would otherwise look perpetually fresh. The caller must
    already have pointed STREETSCAPE_CHECKPOINT_DIR at a tmp_path.

    Goes through checkpoint_path_for rather than building the directory name,
    for the reason every per-(city, provider) artifact does: the channel and the
    variant are what keep a walk's store from being read as the grid run's.

    THE RECORD IS SHAPED FOR THE CHANNEL'S OWN CRAWL (issue #318). A radius
    sweep writes `roots_done`/`root_count`; a tile census writes `tile_count`
    and the `done_tiles` list the resume subtracts from the lattice. Writing the
    sweep's shape under a Mapillary channel would test `sweep_progress` against
    a record production never produces -- and reading only that shape is exactly
    the fail-quiet #318 had to fix, so a fixture that papered over the
    difference would have kept it invisible.
    """
    from streetscape_metadata_tracker.checkpointing import checkpoint_path_for, frozen_bbox
    from streetscape_metadata_tracker.scheduler import STREET_CHANNELS

    path = checkpoint_path_for(city.city_id, frozen_bbox(city), channel, variant)
    os.makedirs(path, exist_ok=True)
    started = datetime.now(UTC) - timedelta(days=days_old)
    provider = STREET_CHANNELS.get(channel, channel)
    if provider in ("mapillary", "panoramax"):
        # Tile coordinates are arbitrary here: only the COUNT is read back.
        record = {
            "tile_count": root_count,
            "done_tiles": [[x, 0, 1] for x in range(roots_done)],
            "created_at": started.isoformat(),
        }
    else:
        record = {
            "roots_done": roots_done,
            "root_count": root_count,
            "created_at": started.isoformat(),
        }
    with open(os.path.join(path, "state.json"), "w", encoding="utf-8") as f:
        json.dump(record, f)
    return path


def _checkpointed_city(
    conn,
    tmp_path,
    monkeypatch,
    *,
    roots_done,
    root_count,
    days_old,
    channel="kartaview",
    variant=None,
    name="Bend",
    width=1000,
    height=1000,
):
    """A registered city with one sweep checkpoint already on disk."""
    cid = _register(conn, name, width=width, height=height, step=20)
    city = db.resolve_city(conn, cid)
    monkeypatch.setenv("STREETSCAPE_CHECKPOINT_DIR", str(tmp_path))
    _write_sweep_checkpoint(
        city,
        channel,
        roots_done=roots_done,
        root_count=root_count,
        days_old=days_old,
        variant=variant,
    )
    return city


def _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls, today=date(2026, 7, 2)):
    """Like _run_loop_with, but keeps the kwargs the launch site handed down.

    _run_loop_with swallows them in **_, which is fine where the question is
    which channels ran — and useless where the question is what the budget gate
    decided to hand the child.
    """
    from streetscape_metadata_tracker import scheduler as sched

    def fake(cfg_, city, today_, provider="gsv", **kwargs):
        calls.append((city.city_id, provider, kwargs))
        return True

    monkeypatch.setattr(sched, "_run_one_city", fake)
    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    return sched.cmd_run_due(cfg, today=today)


def test_a_sweep_priced_over_the_whole_budget_is_capped_rather_than_skipped_forever(
    conn, monkeypatch
):
    """Issue #274, and the inversion is the point.

    `est > budget` is a PERMANENT skip: tomorrow's budget is the same size, so
    the city never runs. That is honest for every all-or-nothing channel, and
    exactly wrong for the one that checkpoints — the cities it skips forever
    (Singapore ~9,974 requests, New York ~12,355) are precisely the ones #239's
    checkpoint was built for. They were loudly logged every night and never
    collected.
    """
    cid = _register(conn, "Metro", width=20_000, height=20_000, step=20)
    _enroll_kartaview(conn, cid)
    # A budget far under this city's sweep estimate: the old arm's dead end.
    cfg = _sweep_cfg(publish_enabled=False)
    # Ceiling out of the way (#452 review): the budget is the term under test.
    cfg.providers["kartaview"] = ProviderConfig(
        enabled=True, daily_request_budget=400, max_city_minutes=_NO_CITY_CEILING_MIN
    )

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)

    sweeps = [c for c in calls if c[1] == "kartaview"]
    assert sweeps, "an over-budget sweep must launch, not be skipped permanently"
    # Capped at the whole budget, since nothing else has spent today.
    assert sweeps[0][2]["request_cap"] == 400


@pytest.mark.parametrize("delta,should_launch", [(-1, False), (1, True)])
def test_a_remainder_under_the_calibration_floor_is_still_skipped(
    conn, monkeypatch, delta, should_launch
):
    """The one hazard the #274 branch introduces, and why the floor is not
    optional.

    A budget exhausted during radius calibration raises a plain DownloadError,
    NOT SweepIncompleteError — "nothing was swept and nothing is checkpointed" —
    so it takes none of the exit-83 amnesty and counts a real
    consecutive_failure. Launching under the floor would burn a failure to
    accomplish nothing, on the very metros this change exists to collect.
    """
    from streetscape_metadata_tracker.scheduler import _MIN_RADIUS_SWEEP_LAUNCH_REQUESTS

    budget = _MIN_RADIUS_SWEEP_LAUNCH_REQUESTS + delta
    cid = _register(conn, "Metro", width=12_000, height=12_000, step=20)
    _enroll_kartaview(conn, cid)
    cfg = _sweep_cfg(publish_enabled=False)
    cfg.providers["kartaview"] = ProviderConfig(enabled=True, daily_request_budget=budget)

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)
    sweeps = [c for c in calls if c[1] == "kartaview"]

    # Both budgets are far under this city's estimate, so the over-budget arm
    # would refuse BOTH: the floor straddled by one request is the only thing
    # that can distinguish them, which is what stops this passing vacuously.
    assert bool(sweeps) is should_launch
    if should_launch:
        assert sweeps[0][2]["request_cap"] == budget
    # Either way it is a budget decision, not a failure: the city stays due.
    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
        (cid, "kartaview"),
    ).fetchone()
    assert row is None or row["consecutive_failures"] == 0


def test_the_launch_floor_clears_the_radius_calibration_ladder():
    """Derived from the ladder's own documented bound rather than chosen, so
    retuning the ladder carries the floor with it. A rung costs either
    probes_per_rung answers or one probe's full retry budget (the rung is lost
    the moment a probe fails, hence the break), and the floor adds one root
    cell's full attempt on top — clearing calibration with nothing left to sweep
    is a legal pause, but it spends a night and a checkpoint-age day to record
    zero progress."""
    from streetscape_metadata_tracker.download_kartaview import (
        DEFAULT_BACKPRESSURE_RETRIES,
        DEFAULT_CALIBRATION_PROBES,
        RADIUS_LADDER_M,
    )
    from streetscape_metadata_tracker.scheduler import _MIN_RADIUS_SWEEP_LAUNCH_REQUESTS

    ladder = len(RADIUS_LADDER_M) * (DEFAULT_CALIBRATION_PROBES + DEFAULT_BACKPRESSURE_RETRIES)
    assert _MIN_RADIUS_SWEEP_LAUNCH_REQUESTS > ladder


def test_a_non_resumable_channel_keeps_the_permanent_skip(conn, monkeypatch):
    """The branch is scoped by CHANNEL_RESUMABLE, not applied to everything. A
    partial GSV grid is not a run — there is no way to spend half a budget
    usefully — so for gsv the dead end is still the honest answer."""
    cid = _register(conn, "Metro", width=12_000, height=12_000, step=20)
    _enroll_kartaview(conn, cid)
    cfg = _sweep_cfg(publish_enabled=False)
    # Per-provider, not the global [download] ceiling: the gate reads
    # cfg.providers[provider].daily_request_budget.
    cfg.providers["gsv"] = ProviderConfig(enabled=True, daily_request_budget=400)
    cfg.providers["kartaview"] = ProviderConfig(enabled=True, daily_request_budget=400)

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)

    # Same city, same budget, same night: the sweep launches capped and the grid
    # run does not, which is the whole distinction CHANNEL_RESUMABLE draws.
    assert not [c for c in calls if c[1] == "gsv"], "gsv over budget is still skipped"
    assert [c for c in calls if c[1] == "kartaview"], "the sweep still launches"


def _paced_seconds_for(requests: int, rate: int) -> float:
    """Wall clock a paced sweep needs for `requests`, at the rate the timeout
    assumes it will achieve. Written from the constants rather than from the
    scheduler's own helper, so this is an independent statement of the relation
    and not a restatement of the code under test."""
    from streetscape_metadata_tracker.scheduler import _SWEEP_ACHIEVED_RATE_FRACTION

    return requests / (rate * _SWEEP_ACHIEVED_RATE_FRACTION) * 60.0


@pytest.mark.parametrize("channel", ["kartaview", "kartaview_streets"])
def test_a_sweeps_cap_is_sized_to_what_its_own_timeout_can_pace(conn, monkeypatch, channel):
    """The cap and the timeout are one decision, or the arm taken is still the kill.

    #273 hands the child `budget - used` so an overrun becomes a deliberate
    pause — exit 83, amnestied, no consecutive_failure, and the spend still
    ledgered. A cap the child cannot physically REACH inside its own timeout
    buys none of that, and WHICH of the two ceilings binds moves with the
    config — which is why the cap is a `min` rather than the term that was
    smaller when #273 was written. At the 10 h batch it was written against,
    prod's 16/min paced ~9,600 against a 10,000 budget, so a fresh night's
    remainder was unreachable by arithmetic outright; at 12 h the same rate
    paces ~11,520 and the budget is the smaller term. Either way a city costing
    more than its timeout affords is SIGKILLed first: no exit code, a
    consecutive_failure, a city-cap slot spent, and no ledger write at all,
    since the child's add_api_usage calls both need it to return.

    Both terms are captured from the launch itself, so this asserts a RELATION
    between the two numbers the child receives rather than re-deriving one of
    them: the cap, paced at the rate the timeout was priced from, fits inside
    that timeout with the fixed slack still to spare. `cap == remaining` — the
    shape before this fix — fails it on the first assertion.

    Both KartaView channels, because both are resumable and both derive their
    timeout through the same `_kartaview_timeout_seconds` arm; a fix applied to
    the grid channel alone would leave the walk on the kill.
    """
    from streetscape_metadata_tracker.scheduler import _TIMEOUT_FIXED_SLACK_S

    budget, rate = 10_000, 16
    cid = _register(conn, "Metro", width=20_000, height=20_000, step=20)
    db.set_channel_membership(conn, cid, channel, True, cycle_days=90)
    cfg = _sweep_cfg(publish_enabled=False)
    cfg.providers[channel] = ProviderConfig(
        enabled=True, daily_request_budget=budget, max_requests_per_minute=rate
    )

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)

    sweeps = [c for c in calls if c[1] == channel]
    assert sweeps, "the sweep must still launch — this bounds the cap, it does not skip"
    cap, timeout_s = sweeps[0][2]["request_cap"], sweeps[0][2]["timeout_s"]
    # Nothing has spent today, so the budget remainder IS the budget: a cap
    # sized on the remainder alone would be 10,000 here.
    assert cap < budget, "a cap the timeout cannot reach leaves the SIGKILL as the live arm"
    assert _paced_seconds_for(cap, rate) + _TIMEOUT_FIXED_SLACK_S <= timeout_s, (
        "the child must be able to pace its whole cap, and still write the "
        "checkpoint, inside the timeout it was handed"
    )


def test_a_timeout_with_room_to_spare_leaves_the_cap_at_the_budget_remainder(conn, monkeypatch):
    """The complement, and the reason the cap is a `min` rather than a swap.

    The wall clock is a SECOND ceiling, not a replacement for the budget one: a
    night whose timeout can pace far more than the budget has left must still
    stop at the budget, or the ledger stops meaning anything and #274's floor
    gate is measured against the wrong number. A cap sized on the clock alone
    would read 4,000-odd here instead of 400.
    """
    from streetscape_metadata_tracker.scheduler import _TIMEOUT_FIXED_SLACK_S

    budget, rate = 400, 16
    cid = _register(conn, "Metro", width=20_000, height=20_000, step=20)
    _enroll_kartaview(conn, cid)
    # A 10-hour per-city timeout: the batch deadline clamps it, and either way
    # it paces thousands of requests against a 400-request remainder.
    cfg = _sweep_cfg(publish_enabled=False, city_timeout_minutes=600)
    cfg.providers["kartaview"] = ProviderConfig(
        enabled=True,
        daily_request_budget=budget,
        max_requests_per_minute=rate,
        # Ceiling out of the way (#452 review): the budget is the term under test.
        max_city_minutes=_NO_CITY_CEILING_MIN,
    )

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)

    sweeps = [c for c in calls if c[1] == "kartaview"]
    assert sweeps, "an over-budget sweep still launches capped (#274)"
    cap, timeout_s = sweeps[0][2]["request_cap"], sweeps[0][2]["timeout_s"]
    assert cap == budget, "the budget remainder still binds when the clock does not"
    # ...and it is genuinely the smaller of the two, not a coincidence: this
    # timeout affords strictly more than the cap it was compared against.
    assert _paced_seconds_for(cap, rate) + _TIMEOUT_FIXED_SLACK_S < timeout_s


def test_a_cap_the_clock_puts_under_the_calibration_floor_skips_like_an_empty_budget(
    conn, monkeypatch
):
    """The floor applies to the CAP, not to the budget remainder.

    A sweep that cannot clear radius calibration raises a plain DownloadError —
    nothing swept, nothing checkpointed — so it takes none of the exit-83
    amnesty and burns a real consecutive_failure. That is just as true when the
    wall clock is what runs out (a city started near the batch deadline, or a
    pace this slow) as when the budget is, and the budget here is 25x the floor:
    only a floor read against the final cap can refuse this launch.
    """
    from streetscape_metadata_tracker.scheduler import _MIN_RADIUS_SWEEP_LAUNCH_REQUESTS

    cid = _register(conn, "Bend", width=1_000, height=1_000, step=20)
    _enroll_kartaview(conn, cid)
    # 1/min against a 60-minute timeout: ~25 requests of wall clock, under the
    # ~34 the calibration ladder alone can cost. Stands in for the deadline
    # clamp, which reaches the same place by shortening the timeout instead.
    cfg = _sweep_cfg(publish_enabled=False, city_timeout_minutes=60)
    cfg.providers["kartaview"] = ProviderConfig(
        enabled=True,
        daily_request_budget=_MIN_RADIUS_SWEEP_LAUNCH_REQUESTS * 25,
        max_requests_per_minute=1,
    )

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)

    assert not [c for c in calls if c[1] == "kartaview"], (
        "launching under the floor burns a consecutive_failure to accomplish nothing"
    )
    # A budget decision, not a failure: the city stays due and unpunished.
    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
        (cid, "kartaview"),
    ).fetchone()
    assert row is None or row["consecutive_failures"] == 0


def test_the_pause_log_names_how_far_the_sweep_actually_got(conn, tmp_path, monkeypatch):
    """A pause is amnestied and consumes no city-cap slot, so without this a
    multi-night sweep is invisible: the log says "resumes on the next run" every
    night whether or not a single root cell was answered."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.checkpointing import checkpoint_path_for, frozen_bbox

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    monkeypatch.setenv("STREETSCAPE_CHECKPOINT_DIR", str(tmp_path))
    path = checkpoint_path_for(city.city_id, frozen_bbox(city), "kartaview")
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "state.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "roots_done": 3,
                "root_count": 8,
                "created_at": datetime.now(UTC).isoformat(),
            },
            f,
        )

    progress = sched._sweep_checkpoint_progress(_sweep_cfg(), city, "kartaview")
    assert "3/8 root cells" in sched._sweep_progress_note(progress)


def test_a_checkpoint_running_out_of_days_is_warned_about_at_warning_LEVEL(
    conn, tmp_path, monkeypatch, caplog
):
    """The pathology the age wall creates, which no individual night looks like.

    CHECKPOINT_MAX_AGE_S is measured from the FIRST commit, so a city that
    cannot finish inside it has its checkpoint discarded mid-crawl and
    re-sweeps from scratch — forever, and silently, because every night in
    between reads as ordinary progress.

    The notice used to be the substring "WARNING:" inside a record logged at
    INFO, which is invisible to every severity filter, every handler that splits
    by level, and every operator grepping for warnings — on the one line saying
    a sweep is about to have its whole spend thrown away. So this asserts the
    RECORD's level, not its text: the old shape emitted no warning record at all
    and put the word inside the progress note, which is what the second
    assertion refuses.
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = _checkpointed_city(conn, tmp_path, monkeypatch, roots_done=3, root_count=800, days_old=6)

    progress = sched._sweep_checkpoint_progress(_sweep_cfg(), city, "kartaview")
    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        sched._warn_if_checkpoint_near_the_age_wall(city.city_id, "kartaview", progress)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, "the age wall has to reach a severity filter, not just the text"
    assert "not finishing at this nightly budget" in warnings[0].getMessage()
    assert "WARNING" not in sched._sweep_progress_note(progress)


def test_a_fresh_checkpoint_is_not_warned_about(conn, tmp_path, monkeypatch, caplog):
    """The complement: a warning every night is a warning nobody reads. Sits
    beside the case above so a margin widened to "always" fails something."""
    from streetscape_metadata_tracker import scheduler as sched

    city = _checkpointed_city(conn, tmp_path, monkeypatch, roots_done=3, root_count=800, days_old=1)

    progress = sched._sweep_checkpoint_progress(_sweep_cfg(), city, "kartaview")
    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        sched._warn_if_checkpoint_near_the_age_wall(city.city_id, "kartaview", progress)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_an_unreadable_checkpoint_never_breaks_the_amnesty(conn, tmp_path, monkeypatch):
    """This runs inside a branch that has already decided the night was fine, so
    it must report nothing rather than raise. A garbage state file is the
    realistic shape — a commit interrupted mid-write."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.checkpointing import checkpoint_path_for, frozen_bbox

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    monkeypatch.setenv("STREETSCAPE_CHECKPOINT_DIR", str(tmp_path))
    path = checkpoint_path_for(city.city_id, frozen_bbox(city), "kartaview")
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "state.json"), "w", encoding="utf-8") as f:
        f.write("{not json")

    assert sched._sweep_checkpoint_progress(_sweep_cfg(), city, "kartaview") is None
    assert sched._sweep_progress_note(None) == ""
    # And a channel that cannot pause at all is silent rather than guessing.
    assert sched._sweep_checkpoint_progress(_sweep_cfg(), city, "gsv") is None


# ── The age wall, ACTED on rather than annotated (issues #273, #274) ─────────
#
# A checkpoint older than CHECKPOINT_MAX_AGE_S is discarded by the CHILD, which
# then re-commits on the same path with a fresh created_at -- so an
# under-budgeted city re-sweeps from root 0 every seven days, forever, and every
# individual night reads as ordinary progress. Nothing in the scheduler saw it:
# a pause records no consecutive_failure, contributes to no `unhealthy`
# component and sends no email, and the child's discard warning sits at the top
# of a log whose last 25 lines are the only part ever copied out.


def _wall_cfg(budget=100):
    """A KartaView channel whose nightly remainder cannot finish a Metro sweep.

    100 requests against a ~405-request estimate: over the calibration floor
    (34), so the FLOOR arm cannot be what refuses these launches, and under the
    estimate, so the night genuinely cannot finish the lattice. That gap is what
    makes the age-wall arm the only thing these cases can be exercising.
    """
    cfg = _sweep_cfg(publish_enabled=False)
    # The per-city ceiling (#452 review) is set out of the way, so the BUDGET
    # stays the term these cases exercise; the ceiling has its own tests.
    cfg.providers["kartaview"] = ProviderConfig(
        enabled=True, daily_request_budget=budget, max_city_minutes=_NO_CITY_CEILING_MIN
    )
    return cfg


@pytest.mark.parametrize("days_old", [6.1, 7.5])
def test_a_checkpoint_at_the_age_wall_is_refused_and_recorded_as_a_failure(
    conn, tmp_path, monkeypatch, caplog, days_old
):
    """Both nights of the pathology, and the second one is the discard itself.

    At 6.1 days the next resume spends a whole night on a checkpoint that will
    be thrown away before it can be used; at 7.5 the child has ALREADY passed
    the wall, so resuming discards the crawl and starts over at root 0 —
    stamping a fresh created_at, which is what makes the cycle weekly and
    endless rather than self-limiting.

    The refusal is recorded as a real failure on purpose, and that is the half
    that reaches an operator: `failures = attempted - succeeded` is what
    _finish_batch alerts on, and `consecutive_failures` is what quarantines the
    city after five nights instead of burning ~60k requests a cycle on a sweep
    that cannot finish. A pause records neither, which is exactly how this ran
    silently.
    """
    city = _checkpointed_city(
        conn,
        tmp_path,
        monkeypatch,
        roots_done=3,
        root_count=800,
        days_old=days_old,
        name="Metro",
        width=20_000,
        height=20_000,
    )
    _enroll_kartaview(conn, city.city_id)

    calls = []
    with caplog.at_level(logging.WARNING, logger="streetscape_scheduler"):
        rc = _run_loop_capturing_kwargs(monkeypatch, conn, _wall_cfg(), calls)

    assert not [c for c in calls if c[1] == "kartaview"], (
        "resuming buys one more night that the child then throws away with the checkpoint"
    )
    refusals = [r for r in caplog.records if "refusing to resume" in r.getMessage()]
    assert len(refusals) == 1
    assert refusals[0].levelno == logging.WARNING
    message = refusals[0].getMessage()
    assert city.city_id in message and "3/800" in message and "days old" in message
    # The alert path, both halves of it.
    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
        (city.city_id, "kartaview"),
    ).fetchone()
    assert row["consecutive_failures"] == 1, "a skip nothing counts is how this stayed invisible"
    assert rc != 0, "the night has to end unhealthy, or no email is sent"


def test_a_checkpoint_near_the_wall_that_tonight_CAN_finish_is_still_resumed(
    conn, tmp_path, monkeypatch
):
    """The refusal is "it cannot finish", not "it is old".

    A sweep 799 root cells into 800 needs a fraction of its estimate to land,
    and refusing it on its last night would throw away the whole crawl the wall
    is there to protect — the opposite of the point. Same city, same budget and
    a checkpoint the same age as the case above: only `roots_done` differs, so
    a guard that reads the age alone fails this.
    """
    city = _checkpointed_city(
        conn,
        tmp_path,
        monkeypatch,
        roots_done=799,
        root_count=800,
        days_old=6.1,
        name="Metro",
        width=20_000,
        height=20_000,
    )
    _enroll_kartaview(conn, city.city_id)

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, _wall_cfg(), calls)

    assert [c for c in calls if c[1] == "kartaview"], "its last night is the one that finishes it"


@pytest.mark.parametrize("checkpointed", [True, False])
def test_a_sweep_with_days_to_spare_launches_exactly_as_before(
    conn, tmp_path, monkeypatch, checkpointed
):
    """The two shapes a healthy night has — a young checkpoint, and none at all.

    Both launch capped and resume; neither records a failure. Without this the
    age-wall arm could be refusing every resumable channel and the tests above
    would still pass.
    """
    if checkpointed:
        city = _checkpointed_city(
            conn,
            tmp_path,
            monkeypatch,
            roots_done=3,
            root_count=800,
            days_old=1,
            name="Metro",
            width=20_000,
            height=20_000,
        )
    else:
        cid = _register(conn, "Metro", width=20_000, height=20_000, step=20)
        city = db.resolve_city(conn, cid)
    _enroll_kartaview(conn, city.city_id)

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, _wall_cfg(), calls)

    sweeps = [c for c in calls if c[1] == "kartaview"]
    assert sweeps, "a sweep with room to run is launched capped, exactly as #274 says"
    assert sweeps[0][2]["request_cap"] == 100
    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
        (city.city_id, "kartaview"),
    ).fetchone()
    assert row is None or row["consecutive_failures"] == 0


# ── The per-city ceiling on a resumable launch (PR #456 review, #452) ───────


def test_a_kartaview_launch_is_held_to_the_per_city_ceiling_not_the_nights_remainder(
    conn, monkeypatch
):
    """
    THE #452 REVIEW'S MAJOR 2. The city loop is sequential, so a resumable
    launch sized to the night's remainder holds every later city behind it: at
    the anonymous 1.5/min a 12 h remainder affords ~540 requests, which the
    serial sweep spends in ~6 h while every later city's Mapillary and GSV lanes
    wait. With no `max_city_minutes` configured, the KartaView default (60 min)
    bounds the TIMEOUT, and the cap and the child's clock stop follow from it.

    Kills: `request_cap = remaining` (20,000 here), the ceiling not applied to
    the timeout (the cap is then what the 12 h remainder affords), and the
    clock stop derived from the unceiled timeout.
    """
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.scheduler import (
        _KARTAVIEW_CITY_CEILING_S,
        _TIMEOUT_FIXED_SLACK_S,
        _crawl_max_seconds,
    )

    cid = _register(conn, "Metro", width=12_000, height=12_000, step=20)
    _enroll_kartaview(conn, cid)
    cfg = _sweep_cfg(publish_enabled=False, max_batch_hours=12)
    assert cfg.providers["kartaview"].max_city_minutes is None, "premise: the default applies"
    # Premise: without the ceiling, this launch would get far more than an hour.
    city = db.resolve_city(conn, cid)
    assert sched.city_timeout_seconds(cfg, city, "kartaview", conn=conn) > 4 * 3600

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)

    sweeps = [c for c in calls if c[1] == "kartaview"]
    assert sweeps, "a ceiling spreads a city over nights; it must never skip it"
    kwargs = sweeps[0][2]
    rate, fraction = 1.5, sched._SWEEP_ACHIEVED_RATE_FRACTION
    expected_cap = int((_KARTAVIEW_CITY_CEILING_S - _TIMEOUT_FIXED_SLACK_S) / 60 * rate * fraction)
    assert kwargs["timeout_s"] == _KARTAVIEW_CITY_CEILING_S
    assert kwargs["request_cap"] == expected_cap == 37
    assert kwargs["max_seconds"] == _crawl_max_seconds(_KARTAVIEW_CITY_CEILING_S) == 3000


def test_a_configured_per_city_ceiling_is_honoured_and_reaches_the_walk(conn, monkeypatch):
    """`[providers.kartaview].max_city_minutes` replaces the default, and the
    walk channel resolves its default through STREET_CHANNELS like every other
    pricing value. Kills: the configured value ignored, and a per-CHANNEL
    default table missing the walk (which would leave kartaview_streets
    unbounded)."""
    from streetscape_metadata_tracker.scheduler import (
        _KARTAVIEW_CITY_CEILING_S,
        _crawl_city_ceiling_s,
    )

    assert _crawl_city_ceiling_s("kartaview_streets", None) == _KARTAVIEW_CITY_CEILING_S
    # Tile censuses keep no default ceiling: Mapillary's lanes are what this protects.
    assert _crawl_city_ceiling_s("mapillary", None) is None
    assert _crawl_city_ceiling_s("panoramax", None) is None
    # And take none when configured either (#456 third round): the ceiling
    # brings the unfinishable skip and the fill's leave-to-due exception with
    # it, both accepted for the least important provider only.
    assert _crawl_city_ceiling_s("mapillary", ProviderConfig(max_city_minutes=30)) is None
    assert _crawl_city_ceiling_s("panoramax_streets", ProviderConfig(max_city_minutes=30)) is None

    cid = _register(conn, "Metro", width=20_000, height=20_000, step=20)
    _enroll_kartaview(conn, cid)
    cfg = _sweep_cfg(publish_enabled=False, max_batch_hours=12)
    cfg.providers["kartaview"] = ProviderConfig(
        enabled=True, daily_request_budget=20_000, max_city_minutes=120
    )
    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)
    kwargs = next(c[2] for c in calls if c[1] == "kartaview")
    assert kwargs["timeout_s"] == 7200
    assert kwargs["request_cap"] == int((7200 - 600) / 60 * 1.5 * 0.5)


def test_a_per_city_ceiling_under_the_launch_floor_is_raised_rather_than_skipping_every_city():
    """A ceiling whose cap cannot clear the calibration ladder would not slow
    KartaView down -- it would floor-skip every city every night. Kills: the
    `max(..., _crawl_city_ceiling_floor_s)` dropped, and the floor's +1 s (at
    exactly 3,320 s the float product lands one request short)."""
    from streetscape_metadata_tracker.scheduler import (
        _MIN_RADIUS_SWEEP_LAUNCH_REQUESTS,
        _crawl_city_ceiling_s,
        _sweep_requests_within_timeout,
    )

    for minutes in (1, 20, 55):
        pc = ProviderConfig(max_city_minutes=minutes)
        ceiling = _crawl_city_ceiling_s("kartaview", pc)
        assert ceiling == 3321, f"{minutes} min must be raised to the floor"
        assert (
            _sweep_requests_within_timeout(ceiling, "kartaview", pc)
            >= _MIN_RADIUS_SWEEP_LAUNCH_REQUESTS
        )
    # At the authenticated pace the floor is far lower, so a small value stands.
    fast = ProviderConfig(max_city_minutes=20, max_requests_per_minute=16)
    assert _crawl_city_ceiling_s("kartaview", fast) == 20 * 60


def test_a_deadline_clamp_under_the_per_city_ceiling_still_stands(conn):
    """The ceiling only ever SHORTENS a launch: a timeout the batch deadline
    already clamped below it is left alone. Kills: `timeout_s = ceiling_s`
    unconditionally, which would hand a late-night child a timeout past the
    deadline."""
    from streetscape_metadata_tracker.scheduler import _sweep_launch_plan

    cid = _register(conn, "Metro", width=20_000, height=20_000, step=20)
    plan = _sweep_launch_plan(
        _sweep_cfg(publish_enabled=False),
        db.resolve_city(conn, cid),
        "kartaview",
        conn,
        est=10_000,
        remaining=20_000,
        remaining_s=1800,
        city_channels=["kartaview"],
    )
    assert plan.timeout_s == 1800


def test_an_age_wall_the_per_city_ceiling_binds_names_that_ceiling(conn, tmp_path, monkeypatch):
    """When the per-city ceiling is the clock that walls a checkpoint, the
    refusal names `max_city_minutes` as the lever, not the batch deadline or
    the derived timeout. Kills: the ceiling arm dropped from the lever chain."""
    from streetscape_metadata_tracker.scheduler import _SWEEP_SKIP_AGE_WALL, _sweep_launch_plan

    city = _checkpointed_city(
        conn,
        tmp_path,
        monkeypatch,
        roots_done=3,
        root_count=800,
        days_old=6.5,
        name="Metro",
        width=20_000,
        height=20_000,
    )
    plan = _sweep_launch_plan(
        _sweep_cfg(publish_enabled=False),
        city,
        "kartaview",
        conn,
        est=10_000,
        remaining=20_000,
        remaining_s=None,
        city_channels=["kartaview"],
    )
    assert plan.skip == _SWEEP_SKIP_AGE_WALL
    # The LEVER, not the clock note: the note names the ceiling too whenever it
    # binds, so a bare substring match passed with the lever arm deleted.
    assert "raise [providers.kartaview].max_city_minutes" in plan.message
    assert "derived timeout" not in plan.message
    assert "daily_request_budget" not in plan.message


# ── A fresh crawl the ceiling cannot finish before the age wall (#456 review) ──


def test_the_ceiling_window_is_the_per_launch_cap_times_the_nights_before_the_wall():
    """At the KartaView defaults one launch affords 37 and a checkpoint gets six
    launches before `_SWEEP_SKIP_AGE_WALL` (the wall fires at 7 d − 1 d of
    margin), so a fresh crawl can spend 222 before it is discarded. A tile
    census has no ceiling, and pacing switched off makes the figure unknowable.
    Kills: `nights` read from CHECKPOINT_MAX_AGE_S without the margin (7)."""
    from streetscape_metadata_tracker.scheduler import CeilingWindow, _ceiling_window

    window = _ceiling_window("kartaview", None)
    assert window == CeilingWindow(ceiling_s=3600, per_night=37, nights=6)
    assert window.total == 222
    assert _ceiling_window("kartaview_streets", None) == window, "the walk shares the pair's"
    assert _ceiling_window("mapillary", None) is None
    assert _ceiling_window("kartaview", ProviderConfig(max_requests_per_minute=0)) is None


def test_a_fresh_crawl_the_ceiling_cannot_finish_before_the_wall_is_skipped_not_failed(
    conn, monkeypatch, caplog
):
    """THE #456 REVIEW'S MAJOR 2, Jon's decision (2026-10-28). Held to ~37 a
    launch, a ~405-request sweep would resume on six nights, each taking a
    reserved opt-in slot, be refused at the age wall with a consecutive_failure,
    and start over -- ~35 nights of slots per city before #421 quarantined it.
    It is skipped at the FIRST launch instead: no launch, no failure, the pair
    stays due, the WARNING names the levers and the Done line counts it apart.
    Kills: the `_SWEEP_SKIP_UNFINISHABLE` arm removed (the sweep launches
    capped), and the skip recorded as a failure."""
    from streetscape_metadata_tracker import scheduler as sched

    caplog.set_level(logging.INFO)
    cid = _register(conn, "Metro", width=20_000, height=20_000, step=20)
    _enroll_kartaview(conn, cid)
    cfg = _sweep_cfg(publish_enabled=False)
    city = db.resolve_city(conn, cid)
    est = sched._channel_estimate(cfg, city, "kartaview", conn)
    assert est > sched._ceiling_window("kartaview", cfg.providers["kartaview"]).total

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)

    assert [c for c in calls if c[1] == "kartaview"] == [], "never launched"
    row = conn.execute(
        "SELECT consecutive_failures, last_success_at FROM schedule_state "
        "WHERE city_id = ? AND provider = ?",
        (cid, "kartaview"),
    ).fetchone()
    assert row is None or (row["consecutive_failures"] == 0 and row["last_success_at"] is None)
    warning = [r for r in caplog.records if r.levelno == logging.WARNING and cid in r.message]
    assert len(warning) == 1
    text = warning[0].message
    assert f"~{est:,} estimated requests is more than the ~222" in text
    assert "37 a launch over 6 nights" in text
    assert "raise [providers.kartaview].max_city_minutes" in text
    assert f"`enroll-city {cid} --channel kartaview --remove`" in text
    done = [r.message for r in caplog.records if r.message.startswith("Done: ")][0]
    assert "1 channel(s) skipped as unfinishable under the per-city ceiling (kartaview 1)" in done
    assert "deferred for budget" not in done
    assert "failed" not in done.split("skipped as unfinishable")[0].split("runs succeeded")[1]


def test_a_crawl_with_a_live_checkpoint_is_never_unfinishable_the_age_wall_judges_it(
    conn, tmp_path, monkeypatch
):
    """A checkpoint is paid-for work: the unfinishable arm needs NO checkpoint,
    so a crawl that has started is resumed capped (and refused only by the age
    wall, with the progress it actually made). Kills: `has_checkpoint` ignored
    in `_fresh_crawl_unfinishable`."""
    from streetscape_metadata_tracker.scheduler import _sweep_launch_plan

    city = _checkpointed_city(
        conn,
        tmp_path,
        monkeypatch,
        roots_done=3,
        root_count=800,
        days_old=1.0,
        name="Metro",
        width=20_000,
        height=20_000,
    )
    plan = _sweep_launch_plan(
        _sweep_cfg(publish_enabled=False),
        city,
        "kartaview",
        conn,
        est=10_000,
        remaining=20_000,
        remaining_s=None,
        city_channels=["kartaview"],
    )
    assert plan.skip is None
    assert plan.request_cap == 37
    assert plan.ceiling_caps is True
    assert "launch capped at 37; resumes" == plan.label


def test_ceiling_caps_says_the_ceiling_sized_the_cap_not_a_smaller_budget(conn):
    """The fill reads `ceiling_caps` to tolerate a pause the CEILING causes and
    decline one the budget causes, so a budget remainder under the ceiling's
    cap must read False. Kills: `ceiling_caps=ceiling_binds` alone."""
    from streetscape_metadata_tracker.scheduler import _sweep_launch_plan

    cid = _register(conn, "Mid", width=12_000, height=12_000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = _sweep_cfg(publish_enabled=False)

    def plan(remaining):
        return _sweep_launch_plan(
            cfg,
            city,
            "kartaview",
            conn,
            est=145,
            remaining=remaining,
            remaining_s=None,
            city_channels=["kartaview"],
        )

    by_ceiling = plan(20_000)
    assert (by_ceiling.request_cap, by_ceiling.ceiling_caps) == (37, True)
    by_budget = plan(36)
    assert by_budget.skip is None, "36 clears the 34-request launch floor"
    assert (by_budget.request_cap, by_budget.ceiling_caps) == (36, False)


def test_an_unfinishable_city_takes_no_reserved_opt_in_slot(conn, monkeypatch, caplog):
    """The skip is free at the launch site but not in the slate: an unfinishable
    city stays due and never moves in the stalest-first order, so hoisted it
    would hold the same reserved slot every night and, once the finishable
    cities ahead of it had run, its channel would collect nothing at all. The
    reservation leaves it out and takes the finishable city behind it; the
    launch site's own predicate decides, so the two cannot disagree. Kills:
    the exclusion removed (Aaa, alphabetically first among never-run cities,
    takes the one slot and is skipped)."""
    from streetscape_metadata_tracker import scheduler as sched

    caplog.set_level(logging.INFO)
    # Two never-run enrolled cities whose gsv clocks are fresh: stranded, kind 1.
    big = _register(conn, "Aaa", width=20_000, height=20_000, step=20)
    small = _register(conn, "Bbb", width=1000, height=1000, step=20)
    filler = [_register(conn, n, width=1000, height=1000, step=20) for n in ("Ccc", "Ddd")]
    db.assign_schedule(conn, 90, providers=("gsv", "kartaview"))
    for cid in (big, small):
        db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
        db.record_attempt(conn, cid, success=True, provider="gsv")
    cfg = _sweep_cfg(publish_enabled=False)

    slate = sched._collect_due(
        conn, cfg, date(2026, 7, 2), ["gsv", "kartaview"], max_opt_in=1, max_cities=2
    )

    assert slate.cities[0].city_id == small, "the finishable city takes the one slot"
    assert slate.hoisted == 1
    assert [c.city_id for c in slate.cities][1:] == filler + [big], "still due, behind the cap"
    text = caplog.text
    assert "1 stranded city left out of the opt-in reservation" in text
    assert f"first {big} [kartaview]" in text
    assert (
        "(1 of them left out of the reservation as unfinishable under the per-city ceiling)" in text
    )


def test_a_city_with_one_finishable_due_channel_keeps_its_reserved_slot(conn):
    """The reservation's exclusion is "unfinishable on EVERY due channel", never
    "any" (#456 third round, finding 4): a city due on an unfinishable
    kartaview sweep and a finishable panoramax census still launches the
    census, so it keeps its slot -- excluded, its finishable channel would
    starve behind the skip. Kills: `all` for `any` in
    `_unfinishable_on_every_channel` (the "any" mutant that survived the
    first round)."""
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Aaa", width=20_000, height=20_000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = _sweep_cfg(publish_enabled=False)
    assert sched._city_channel_unfinishable(cfg, conn, city, "kartaview") is not None
    assert sched._city_channel_unfinishable(cfg, conn, city, "panoramax") is None, "no ceiling"
    assert sched._unfinishable_on_every_channel(cfg, conn, city, ["kartaview"]) is True
    assert (
        sched._unfinishable_on_every_channel(cfg, conn, city, ["kartaview", "panoramax"]) is False
    )
    assert (
        sched._unfinishable_on_every_channel(cfg, conn, city, ["panoramax", "kartaview"]) is False
    )
    assert sched._unfinishable_on_every_channel(cfg, conn, city, []) is False


def test_max_city_minutes_parses_and_bad_values_fall_back(tmp_path, caplog):
    """A bad value, a non-resumable channel or a channel outside the KartaView
    pair is named and ignored, never a night-aborting error. Kills: the key
    not read at load, the non-resumable guard dropped (a gsv child cut short
    is SIGKILLed and counted a failure, never paused), and the KartaView scope
    dropped (#456 third round: a Mapillary ceiling would skip big Mapillary
    cities as unfinishable and let the fill leave the top-priority provider to
    its due schedule)."""
    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text(
        "[providers.gsv]\nenabled = true\nmax_city_minutes = 30\n\n"
        "[providers.kartaview]\nenabled = true\nmax_city_minutes = 90\n\n"
        '[providers.kartaview_streets]\nenabled = true\nmax_city_minutes = "soon"\n\n'
        "[providers.mapillary]\nenabled = true\nmax_city_minutes = -5\n\n"
        "[providers.panoramax]\nenabled = true\nmax_city_minutes = 30\n"
    )
    with caplog.at_level(logging.WARNING):
        cfg = load_scheduler_config(str(cfg_path))
    assert cfg.providers["kartaview"].max_city_minutes == 90.0
    assert cfg.providers["gsv"].max_city_minutes is None
    assert cfg.providers["kartaview_streets"].max_city_minutes is None
    assert cfg.providers["mapillary"].max_city_minutes is None
    assert cfg.providers["panoramax"].max_city_minutes is None
    text = caplog.text
    assert "[providers.gsv] max_city_minutes is ignored" in text
    assert "[providers.kartaview_streets] max_city_minutes='soon'" in text
    assert "[providers.mapillary] max_city_minutes=-5" in text
    assert (
        "[providers.panoramax] max_city_minutes is ignored: the per-city ceiling is a "
        "KartaView feature (kartaview, kartaview_streets)"
    ) in text


# ── A paused grid sweep and its paired walk (issues #274, #290) ──────────────


def _kartaview_pair_cfg(**overrides):
    """Both KartaView channels and nothing else, so the slate is the pair."""
    providers = {
        "kartaview": ProviderConfig(enabled=True, daily_request_budget=20_000),
        "kartaview_streets": ProviderConfig(enabled=True, daily_request_budget=20_000),
    }
    return SchedulerConfig(providers=providers, publish_enabled=False, **overrides)


def _enroll_pair(conn, cid, channels=("kartaview", "kartaview_streets")):
    """Opt one city into each named opt-in channel (issues #248, #258)."""
    for channel in channels:
        db.set_channel_membership(conn, cid, channel, True, cycle_days=90)


def test_sweep_progress_reads_a_tile_census_record_not_only_a_radius_sweeps(
    conn, tmp_path, monkeypatch
):
    """The fail-quiet #318 had to fix, pinned from both sides.

    `sweep_progress` read `root_count`/`roots_done` and nothing else, and its
    best-effort `except (OSError, ValueError, KeyError, TypeError)` swallowed the
    KeyError a tile-census record produced. So it answered None -- which every
    caller reads as "there is no checkpoint", not as "I could not read one". A
    crash would have been caught the day Mapillary became resumable; a None is
    invisible, and what it silently disables is the age wall: the ONE skip that
    records a failure, and the only thing that can notice a checkpoint being
    discarded and re-swept from zero every seven days.

    Asserted through both layouts in one test, because the property is that they
    answer in the SAME vocabulary -- a caller must not have to know which
    provider wrote the file to read the fraction it is holding.
    """
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.checkpointing import sweep_progress

    def read(channel):
        progress = sched._sweep_checkpoint_progress(_sweep_cfg(), city, channel)
        assert progress is not None, f"{channel}'s own checkpoint record must be readable"
        return progress["units_done"], progress["unit_count"], progress["unit_name"]

    city = _checkpointed_city(
        conn, tmp_path, monkeypatch, roots_done=3, root_count=8, days_old=1, channel="mapillary"
    )
    assert read("mapillary") == (3, 8, "tiles")

    _write_sweep_checkpoint(city, "kartaview", roots_done=5, root_count=9, days_old=1)
    assert read("kartaview") == (5, 9, "root cells")

    # Unreadable is still None, and still without raising: one caller is a
    # launch gate and the other reports on a night that already succeeded.
    assert sweep_progress(str(tmp_path / "nothing-here")) is None


def test_an_unrecognised_checkpoint_layout_says_so_instead_of_guessing(tmp_path, caplog):
    """The tile arm is reached by NAME, not as the fall-through `else`.

    A third provider's layout hitting an `else` that assumes "tiles" raises
    KeyError on `tile_count`, which the best-effort `except` swallows into None
    -- the same fail-quiet as the test above, arriving after it was fixed, and
    invisible in exactly the same way. The answer is still None, because no
    caller may be broken by this function; what must not be silent is that the
    answer is "I could not read it" rather than "there is nothing here".
    """
    import json

    from streetscape_metadata_tracker.checkpointing import _state_path, sweep_progress

    path = str(tmp_path / "crawl")
    os.makedirs(path, exist_ok=True)
    with open(_state_path(path), "w", encoding="utf-8") as f:
        json.dump(
            {"hex_count": 12, "hexes_done": ["a", "b"], "created_at": "2026-09-01T00:00:00+00:00"},
            f,
        )

    with caplog.at_level(logging.WARNING):
        assert sweep_progress(path) is None
    assert [r for r in caplog.records if "unrecognised checkpoint layout" in r.getMessage()], (
        "a layout nobody taught it about has to reach an operator"
    )


def test_a_resumable_walk_names_its_grid_sibling(conn):
    """The pairing is DATA, not a "kartaview" spelled into the launch site.

    STREET_CHANNELS already maps every walk to the provider whose census it
    reads, and it is the table channel_census_cache_marker asks for the same
    reason: a second copy beside CHANNEL_RESUMABLE would have to be edited
    alongside it when a channel lands, and the one that was forgotten fails
    open. Read by direct indexing, so an unmapped walk is a KeyError.

    Asserted as set EQUALITY the way CHANNEL_RESUMABLE is, so a new resumable
    street channel cannot arrive without a decision about what it defers behind.
    """
    from streetscape_metadata_tracker.scheduler import (
        CHANNEL_RESUMABLE,
        STREET_CHANNELS,
        is_street_channel,
    )

    walks = {c for c, resumable in CHANNEL_RESUMABLE.items() if resumable and is_street_channel(c)}
    assert walks == {"kartaview_streets", "mapillary_streets", "panoramax_streets"}
    for walk in walks:
        sibling = STREET_CHANNELS[walk]
        assert sibling in CHANNEL_RESUMABLE, "the sibling has to be a scheduled channel"
        assert CHANNEL_RESUMABLE[sibling], (
            "a walk can only wait on a sibling that pauses and checkpoints; waiting on a "
            "channel that cannot would be a wait with no end"
        )


def test_a_walk_defers_while_its_grid_siblings_sweep_is_in_flight(
    conn, tmp_path, monkeypatch, caplog
):
    """Two sweeps of one lattice, which is what a paused grid run used to buy.

    kartaview_streets ranks immediately after kartaview for the same city. A
    PAUSED grid sweep leaves a checkpoint, not a cache entry, so the walk prices
    at full and — with both budget gates gone for resumable channels (#274) —
    launches a second, independently checkpointed sweep of the same bbox against
    the same per-IP host. When the grid finally completes, its census lands in
    the shared cache, reconcile_cache_hit discards the walk's older checkpoint,
    and everything the walk spent is thrown away.

    Deferring is neither a failure nor a budget skip: nothing is wrong, nothing
    was spent, and once the grid completes the walk collects for 0 requests
    (#290). It gets its own counter for exactly that reason, and the night's
    summary names it — a channel that quietly did not collect is the shape of
    failure #145 exists to make impossible.
    """
    city = _checkpointed_city(
        conn, tmp_path, monkeypatch, roots_done=3, root_count=8, days_old=0, channel="kartaview"
    )
    _enroll_pair(conn, city.city_id)

    calls = []
    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        _run_loop_capturing_kwargs(monkeypatch, conn, _kartaview_pair_cfg(), calls)

    assert not [c for c in calls if c[1] == "kartaview_streets"], (
        "the walk would sweep the same lattice a second time and have it discarded"
    )
    assert "deferred behind a paused sibling sweep" in caplog.text
    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
        (city.city_id, "kartaview_streets"),
    ).fetchone()
    assert row is None or row["consecutive_failures"] == 0, "a deferral is not a failure"


def test_a_walk_launches_when_no_grid_sweep_is_in_flight(conn, monkeypatch):
    """The complement, and the reason the gate reads the checkpoint rather than
    the channel: with the grid run complete (or never started) there is nothing
    to wait for, and the walk is the collection."""
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    _enroll_pair(conn, cid)

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, _kartaview_pair_cfg(), calls)

    assert [c for c in calls if c[1] == "kartaview_streets"], "nothing is in flight to wait on"


def test_a_walk_resuming_its_OWN_checkpoint_is_not_mistaken_for_its_siblings(
    conn, tmp_path, monkeypatch
):
    """A walk's store is keyed by (channel, network type) and a grid run's by
    the channel alone. A gate that read the checkpoint directory without the
    channel would see the walk's own in-flight crawl, defer it behind itself,
    and stall the channel forever."""
    city = _checkpointed_city(
        conn,
        tmp_path,
        monkeypatch,
        roots_done=3,
        root_count=8,
        days_old=0,
        channel="kartaview_streets",
        variant="drive",
    )
    _enroll_pair(conn, city.city_id)

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, _kartaview_pair_cfg(), calls)

    assert [c for c in calls if c[1] == "kartaview_streets"], "a walk resumes its own crawl"


def test_a_walk_never_defers_behind_a_sweep_tonight_will_not_run(conn, tmp_path, monkeypatch):
    """Deferral has to be bounded by something, or it is the age wall again.

    A checkpoint left by a channel that is not on tonight's slate for this city
    will not advance tonight either, so waiting on it is a wait with no end —
    the walk would silently never collect. The gate therefore asks whether the
    sibling is actually scheduled, not merely whether a directory exists.
    """
    city = _checkpointed_city(
        conn, tmp_path, monkeypatch, roots_done=3, root_count=8, days_old=0, channel="kartaview"
    )
    # The WALK alone: the grid channel is opt-in and this city is not in it.
    _enroll_pair(conn, city.city_id, channels=("kartaview_streets",))

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, _kartaview_pair_cfg(), calls)

    assert [c for c in calls if c[1] == "kartaview_streets"]
    assert not [c for c in calls if c[1] == "kartaview"], "the grid channel is not enrolled"


# ── The calibration floor and a free walk (issue #274 review) ────────────────


@pytest.mark.parametrize("cached,should_launch", [(True, True), (False, False)])
def test_the_calibration_floor_does_not_gate_a_walk_that_costs_nothing(
    conn, monkeypatch, cached, should_launch
):
    """The floor prices the radius-calibration ladder, which a cached census
    never walks.

    A walk whose grid run already put the census in the shared cache (#290)
    costs 0 requests: it reads the entry, joins it against the road network and
    finalizes. The ladder is not on that path, so the ladder's cost is not a
    reason to defer it — and the nights a nearly-spent budget leaves under the
    floor are exactly the nights the pairing is worth most. The uncached half is
    the same city, same budget, and IS refused, which is what keeps this from
    passing by making the floor unreachable.
    """
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    _enroll_pair(conn, cid, channels=("kartaview_streets",))
    if cached:
        _stamp_census_cache(city, "kartaview", fetched_by="kartaview")
    cfg = _kartaview_pair_cfg()
    # Under _MIN_RADIUS_SWEEP_LAUNCH_REQUESTS (34): a remainder that cannot pay for
    # calibration, and does not have to when there is nothing to calibrate.
    cfg.providers["kartaview_streets"] = ProviderConfig(enabled=True, daily_request_budget=10)

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)

    walks = [c for c in calls if c[1] == "kartaview_streets"]
    assert bool(walks) is should_launch
    if should_launch:
        assert walks[0][2]["request_cap"] == 10
        assert walks[0][2]["estimated_requests"] == 0


def test_a_free_walk_on_a_spent_budget_is_capped_at_one_not_uncapped(conn, monkeypatch):
    """ "Costs nothing" is a PREDICTION, and only the child learns otherwise.

    `est == 0` means the census is in the shared cache, so the launch floor is
    not applied — there is nothing to fund. With the night's budget exactly
    spent that leaves `request_cap` at 0, and `_request_cap_args` omits the flag
    for any cap below 1, which is right for "spend nothing" and catastrophic for
    the case the scheduler cannot see: `reconcile_cache_hit` refuses an entry
    older than the consumer's own checkpoint and `load_cached_census` refuses
    one that fails validation, and on either the child crawls for real. Uncapped,
    on an exhausted budget, against a per-IP host, with no `--daily-budget` on
    the command to catch it.

    So the cap floors at 1 rather than vanishing. Not at the launch floor: this
    branch is reached exactly when the budget cannot fund one, and handing a
    channel more than the night has left is the failure the budget prevents.
    """
    from streetscape_metadata_tracker.scheduler import _request_cap_args

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    _enroll_pair(conn, cid, channels=("kartaview_streets",))
    _stamp_census_cache(city, "kartaview", fetched_by="kartaview")
    cfg = _kartaview_pair_cfg()
    # Nothing left at all, which is what makes the cap non-positive.
    cfg.providers["kartaview_streets"] = ProviderConfig(enabled=True, daily_request_budget=0)

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)

    walks = [c for c in calls if c[1] == "kartaview_streets"]
    assert walks, "the free walk must still launch — that is the whole point of #290"
    assert walks[0][2]["estimated_requests"] == 0
    assert walks[0][2]["request_cap"] == 1, "floored at 1, not dropped and not raised to the floor"
    # And the flag genuinely reaches the child, which a cap of 0 would not.
    assert _request_cap_args("--kartaview-max-requests", walks[0][2]["request_cap"]) == [
        "--kartaview-max-requests",
        "1",
    ]


# ── The dry run and the live path, one decision (issue #274 review) ──────────


def test_the_dry_run_and_the_live_path_agree_on_a_metro(conn, monkeypatch, capsys):
    """The preview is the one thing an operator reads BEFORE a night.

    It priced every channel with `est > budget_left`, which is the right
    question for an all-or-nothing channel and the wrong one for a sweep that
    pauses and resumes: it printed "OVER BUDGET (deferred)" for exactly the
    metros _run_city_channels launches capped. Both now read one helper, so the
    number in the preview is the number the child is handed.

    The one thing the preview cannot share is the deadline clamp — a preview has
    no night in progress — so this city's derived timeout is deliberately well
    inside the batch window, where the clamp does not bind and the two agree
    exactly.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Metro", width=20_000, height=20_000, step=20)
    _enroll_kartaview(conn, cid)
    cfg = _wall_cfg()

    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    sched.cmd_run_due(cfg, today=date(2026, 7, 2), dry_run=True)
    preview = capsys.readouterr().out

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, cfg, calls)
    cap = [c for c in calls if c[1] == "kartaview"][0][2]["request_cap"]

    assert "OVER BUDGET" not in preview, "the live path launches this city, capped"
    assert f"launch capped at {cap:,}; resumes" in preview


def test_a_checkpointed_pause_is_not_recorded_as_a_city_failure(conn, monkeypatch):
    """A sweep that stopped with roots unvisited and CHECKPOINTED them (#239) is
    progress, not breakage — the CLI says exactly that and gives it its own exit
    code so a wrapper cannot escalate a legitimately capped night.

    It has to take the host branches' amnesty for the host branches' reason:
    get_due_cities filters on `consecutive_failures < max_consecutive_failures`
    and NOTHING but a success resets it, so charging a pause would retire the
    city after five of them. Which is not a hypothetical for this channel — a
    metro sweep needs more nights than that by construction: New York is
    ~12,355 requests, ~12.9 h of pacing against a 12 h max_batch_hours, and the
    r=500 metros cost ~4x their geometry estimate. So the failure counter would
    fire before the sweep it is meant to protect could ever finish."""
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    _enroll_kartaview(conn, cid)

    def run_one(city, provider):
        return _paused_sweep_outcome() if provider == "kartaview" else True

    _run_loop_with(monkeypatch, conn, _sweep_cfg(publish_enabled=False), run_one)

    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
        (cid, "kartaview"),
    ).fetchone()
    assert row is None or row["consecutive_failures"] == 0


def test_a_multi_night_sweep_is_never_quarantined_before_it_can_finish(conn, monkeypatch):
    """The operational corollary, and the whole reason the amnesty exists: a
    sweep that legitimately takes more nights than max_consecutive_failures must
    still be due on the night it would have completed."""
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    _enroll_kartaview(conn, cid)
    cfg = _sweep_cfg(publish_enabled=False)

    for day in range(8):  # comfortably past max_consecutive_failures (5)
        _run_loop_with(
            monkeypatch,
            conn,
            cfg,
            lambda city, provider: _paused_sweep_outcome() if provider == "kartaview" else True,
            today=date(2026, 7, 2) + timedelta(days=day),
        )

    due = db.get_due_cities(
        conn,
        today=date(2026, 7, 20),
        cycle_days=1,
        grace_days=0,
        max_consecutive_failures=5,
        # The channel's real default, not True: this asserts the city survives
        # the amnesty AND its enrolment, which is what a real night reads.
        default_membership=_sched.CHANNEL_DEFAULT_MEMBERSHIP["kartaview"],
        provider="kartaview",
    )
    assert cid in {c.city_id for c in due}


def test_a_sweep_killed_by_its_timeout_still_counts_a_failure(conn, monkeypatch):
    """The boundary of the amnesty, pinned so it is not read as wider than it is.

    A SIGKILLed child has NO exit code, so nothing here can tell a kill that
    checkpointed real progress from one that made none — and treating every
    timeout as progress would mean a genuinely stuck channel never trips the
    failure counter at all. So "a kill just resumes tomorrow" is true of the
    WORK and bounded at five nights by the SCHEDULE; the fix for a city whose
    clamped timeout cannot finish in five is #248's dueness work, not a wider
    amnesty here. See _kartaview_timeout_seconds."""
    from streetscape_metadata_tracker.scheduler import CollectionOutcome

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    _enroll_kartaview(conn, cid)

    def run_one(city, provider):
        if provider != "kartaview":
            return True
        return CollectionOutcome(False, "timed out after 180 minutes", exit_code=None)

    _run_loop_with(monkeypatch, conn, _sweep_cfg(publish_enabled=False), run_one)

    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
        (cid, "kartaview"),
    ).fetchone()
    assert row["consecutive_failures"] == 1


def test_a_busy_night_alerts_and_exits_nonzero_but_says_it_was_local(conn, monkeypatch):
    """
    Loud, like a blocked night — a city that quietly did not collect is exactly
    what #145 says must be impossible. But the subject and body must NOT say the
    provider refused us: the operator's next move is to find the local process,
    not to wait out a ban.
    """
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES
    from streetscape_metadata_tracker.scheduler import AlertConfig

    _register(conn, "Bend", width=1000, height=1000, step=20)

    published, alerts = [], []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            _busy_outcome(HOST_MAPILLARY_TILES) if provider == "mapillary" else True
        ),
    )
    _stub_tail(monkeypatch, sched, conn, published)
    monkeypatch.setattr(
        sched, "send_alert", lambda cfg, subject, body: alerts.append((subject, body))
    )

    rc = sched.cmd_run_due(
        _street_cfg(
            publish_enabled=True,
            alerts=AlertConfig(enabled=True, failure_threshold=99),
        ),
        today=date(2026, 7, 2),
    )

    assert rc == 1
    assert "publish" in published, "still publishes what was collected (#167)"
    assert len(alerts) == 1
    subject, body = alerts[0]
    assert "SKIPPED (host busy)" in subject
    assert "UNAVAILABLE" not in subject, "a busy lock is not the provider refusing us"
    assert "another process on this machine" in body
    assert "NO city was marked failed" in body


def test_the_subprocess_outcome_carries_the_childs_exit_code(monkeypatch, tmp_path):
    """
    The seam the whole breaker rests on: the child's message never crosses the
    process boundary, so if returncode is not copied onto the outcome, every
    host condition reads as an ordinary failure and the breaker is inert.
    """
    import subprocess

    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import (
        HOST_BUSY_EXIT_CODES,
        HOST_EXIT_CODES,
        HOST_MAPILLARY_TILES,
    )

    city = db.CityRow(
        city_id="bend--or",
        display_name="Bend, OR",
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=1000,
        grid_height_m=1000,
        step_m=20,
        created_at="2026-01-01T00:00:00+00:00",
        enabled=True,
        notes=None,
    )
    cfg = _street_cfg(publish_enabled=False)
    cfg.log_dir = str(tmp_path)

    for code in (
        HOST_EXIT_CODES[HOST_MAPILLARY_TILES],
        HOST_BUSY_EXIT_CODES[HOST_MAPILLARY_TILES],
        1,
    ):
        monkeypatch.setattr(
            subprocess, "run", lambda *a, code=code, **k: subprocess.CompletedProcess(a, code)
        )
        outcome = sched._run_collection_subprocess(
            cfg, ["true"], 60, city, "mapillary", date(2026, 7, 2)
        )
        assert not outcome.ok
        assert outcome.exit_code == code

    # A timeout has no exit code to report — a SIGKILLed child carries none,
    # which is precisely why #209 bounds the Overpass hang rather than relying
    # on the scheduler's timeout to name it.
    def _timeout(*a, **k):
        raise subprocess.TimeoutExpired(cmd="true", timeout=60)

    monkeypatch.setattr(subprocess, "run", _timeout)
    assert (
        sched._run_collection_subprocess(
            cfg, ["true"], 60, city, "mapillary", date(2026, 7, 2)
        ).exit_code
        is None
    )


def test_every_scheduled_channel_declares_its_per_ip_hosts():
    """
    CHANNEL_HOSTS is read with .get(provider, ()), so a channel added later
    would silently fail open — no breaker, no error, and the symptom is the
    pre-#208 behaviour on exactly the newest code path.
    """
    from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS
    from streetscape_metadata_tracker.scheduler import CHANNEL_HOSTS, STREET_CHANNELS

    assert set(CHANNEL_HOSTS) == set(KNOWN_PROVIDERS) | set(STREET_CHANNELS)


def test_a_mapillary_block_skips_both_mapillary_channels(conn, monkeypatch):
    """
    The grid channel and the road walk hit the SAME per-IP CDN, so one block
    takes out both (CHANNEL_HOSTS). Neither GSV channel is affected: gsv is
    metered per Google project, and gsv_streets uses Overpass.
    """
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    for name in ("Bend", "Corvallis"):
        _register(conn, name, width=1000, height=1000, step=20)

    ran = []

    def run_one(city, provider):
        ran.append(provider)
        return _blocked_outcome(HOST_MAPILLARY_TILES) if provider == "mapillary" else True

    _run_loop_with(monkeypatch, conn, _street_cfg(publish_enabled=False), run_one)

    assert ran.count("mapillary") == 1
    assert ran.count("mapillary_streets") == 0, "same CDN, same block"
    assert ran.count("gsv") == 2
    assert ran.count("gsv_streets") == 2


# ── the tail reports every condition, and the publish is not a crash surface ──


def _ok_backup(monkeypatch, sched):
    monkeypatch.setattr(
        sched.catalog_backup,
        "write_backup",
        lambda conn, backup_dir, when, **kw: sched.catalog_backup.BackupResult(
            ok=True, path=os.path.join(backup_dir, "stubbed.backup")
        ),
    )


def test_a_failed_index_and_a_failed_publish_arrive_in_ONE_complete_alert(conn, monkeypatch):
    """
    These two fail together far more often than separately — a vanished,
    unwritable or full data_dir breaks generate_aggregate_v2 AND makes
    sync_data_to_server.sh exit 1 — and the publish used to `return 1` above
    the alert block. So the operator got a bare "publish script FAILED" and
    never learned which index broke, or that the catalog backup went with it.

    _stub_tail hid this: it always returned 0 from _publish, so no existing test
    ever had both true at once.
    """
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Alpha", width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    _ok_backup(monkeypatch, sched)
    ran, published = [], []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", **kw: ran.append(city.city_id) or True,
    )
    _stub_tail(monkeypatch, sched, conn, published)

    def boom(c, data_dir):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(sched, "generate_aggregate_v2", boom)
    monkeypatch.setattr(
        sched, "_publish", lambda cfg, summary, **kw: published.append("publish") or 1
    )

    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    rc = sched.cmd_run_due(_publishing_cfg(), today=date(2026, 7, 2))

    assert "publish" in published, "the publish must still be ATTEMPTED (#167)"
    assert rc == 1
    assert len(alerts) == 1, "one email, not a partial one plus an early return"
    subject, body = alerts[0]
    assert "PUBLISH FAILED" in subject
    assert "1 published index(es) FAILED" in subject, (
        "the subject must name the index too — it is what the operator acts on"
    )
    assert "aggregate index failed" in body
    assert "No space left on device" in body, "the shared root cause must reach the body"


def _fake_publish_popen(returncode=0, write=None, hangs=False, dies_on_kill=True, seen=None):
    """A stand-in for the publish child, patched in at ``subprocess.Popen``.

    Patched at the real API rather than at a scheduler-side seam on purpose: the
    things these tests assert about the child — stdout redirected to a log file,
    ``start_new_session=True``, a BOUNDED wait — are properties of the call
    actually handed to the OS, and a helper-level fake would let any of the three
    be dropped without a test noticing.

    ``hangs`` makes the first wait time out, as a wedged rsync does;
    ``dies_on_kill=False`` additionally makes it survive SIGKILL, which is the
    uninterruptible-NFS case the reap grace exists for.
    """

    class _Proc:
        pid = 424242

        def __init__(self, cmd, **kwargs):
            self.cmd, self.returncode, self.killed = cmd, None, False
            if seen is not None:
                seen.update(kwargs)
                seen["cmd"] = cmd
                seen["waits"] = []
            if write and kwargs.get("stdout"):
                kwargs["stdout"].write(write)
                kwargs["stdout"].flush()

        def wait(self, timeout=None):
            if seen is not None:
                seen["waits"].append(timeout)
            if hangs and (not self.killed or not dies_on_kill):
                raise subprocess.TimeoutExpired(self.cmd, timeout)
            self.returncode = returncode
            return returncode

        def kill(self):
            self.killed = True

    return _Proc


def test_the_publish_child_never_inherits_a_dead_pipe(monkeypatch, tmp_path):
    """
    THE fix for 2026-08-17. Python ignores SIGPIPE only for itself; subprocess
    restores SIG_DFL in children. With stdio inherited, a `run-due ... |
    tail -40` whose reader has gone away means sync_data_to_server.sh (set -euo
    pipefail) takes SIGPIPE on its first echo — before any rsync — and the night
    publishes nothing. Every other guard in this file would have run, and the
    public site would still be stale.
    """
    from streetscape_metadata_tracker import scheduler as sched

    seen = {}

    monkeypatch.setattr(sched.subprocess, "Popen", _fake_publish_popen(seen=seen))
    cfg = _publishing_cfg(log_dir=str(tmp_path))

    assert sched._publish(cfg, "ctx") == 0
    assert seen["stdout"] is not None, "stdout must be redirected, never inherited"
    assert seen["stderr"] == subprocess.STDOUT
    assert seen["stdout"].name.startswith(str(tmp_path)), "…and it must go to a log file"
    assert len(list(tmp_path.glob("publish_*.log"))) == 1


def test_a_failed_publish_alert_carries_the_scripts_own_output(monkeypatch, tmp_path):
    """The publish log is the only place the rsync error text exists; an alert
    that omits it sends the operator back to the machine to find out why."""
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(
        sched.subprocess,
        "Popen",
        _fake_publish_popen(returncode=12, write="rsync: connection unexpectedly closed\n"),
    )
    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    rc = sched._publish(_publishing_cfg(log_dir=str(tmp_path)), "ctx")

    assert rc == 12
    assert len(alerts) == 1
    assert "rsync: connection unexpectedly closed" in alerts[0][1]

    alerts.clear()
    sched._publish(_publishing_cfg(log_dir=str(tmp_path)), "ctx", alert_on_failure=False)
    assert alerts == [], "the batch tail reports the failure itself, in one combined email"


def test_publish_logs_how_long_the_rsync_took(monkeypatch, tmp_path, caplog):
    """The rsync (~6,300 files) is the publish tail's largest component and was
    its only unmeasured one — everything else is either bounded in code
    (catalog_backup.BACKUP_TIMEOUT_S) or visible in the log's own timestamps.
    The tail is what the unit's TimeoutStopSec has to cover during a wind-down,
    so this line is the measurement any future re-sizing of that number has to
    be argued from (issue #206). An unasserted log line is one refactor from
    being dropped.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.subprocess, "Popen", _fake_publish_popen())
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    with caplog.at_level(logging.INFO):
        assert sched._publish(_publishing_cfg(log_dir=str(tmp_path)), "ctx") == 0
    assert re.search(r"Published in \d+\.\d+ s", caplog.text), (
        "a successful publish must record its duration"
    )

    # …and a failed one says how long it took to fail: 2 s (bad path, auth) and
    # 25 minutes (a stalled NFS transfer) are different incidents.
    caplog.clear()
    monkeypatch.setattr(sched.subprocess, "Popen", _fake_publish_popen(returncode=12))
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    with caplog.at_level(logging.INFO):
        assert sched._publish(_publishing_cfg(log_dir=str(tmp_path)), "ctx") == 12
    assert re.search(r"Publish script failed .* after \d+\.\d+ s", caplog.text)
    assert "Published in" not in caplog.text, "a failed publish must not report success"


def test_the_publish_is_bounded(monkeypatch, tmp_path):
    """The publish was the only unbounded subprocess.run in the scheduler, and
    it sits at the very END of the tail — so a hung rsync loses the publish for
    a night whose data is already collected (#167's shape by another route) and,
    since #206, can hold the whole 30-minute stop window by itself (issue #230).

    Asserted on the kwarg rather than on the wall clock: a test that actually
    waited PUBLISH_TIMEOUT_S out would take ten minutes.
    """
    from streetscape_metadata_tracker import scheduler as sched

    seen = {}

    monkeypatch.setattr(sched.subprocess, "Popen", _fake_publish_popen(seen=seen))
    assert sched._publish(_publishing_cfg(log_dir=str(tmp_path)), "ctx") == 0
    assert seen["waits"] == [sched.PUBLISH_TIMEOUT_S], (
        "the publish must be bounded; rsync sits on a half-open SSH connection "
        "or a stalled NFS mount indefinitely rather than erroring (#230)"
    )
    assert seen.get("start_new_session") is True, (
        "the child must lead its own process group, or the timeout's kill "
        "reaches only the shell and orphans the rsync — see "
        "test_a_hung_publish_kills_the_rsync_not_just_the_shell"
    )


# Every subprocess API that STARTS a child, not just the one the file happens to
# use today. `run` was the only spelling here when #230 landed, so a guard that
# named only `run` went green the moment _publish moved to `Popen` — while the
# bound it was guarding moved with it. The blocking wrappers take `timeout=`
# directly; `Popen` hands the caller the wait, so its bound lives on the
# `.wait(...)`/`.communicate(...)` that follows.
_BLOCKING_SUBPROCESS_CALLS = ("run", "call", "check_call", "check_output")


def _enclosing_functions(tree):
    """{node: enclosing ast.FunctionDef} for every Call in the module."""
    import ast

    owner = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                owner.setdefault(node, fn)
    return owner


def test_every_subprocess_in_the_scheduler_is_bounded():
    """The rule generalises, so enforce it rather than trusting the next author.

    Two call sites is a rule for humans and the third reintroduces #230 — the
    same reasoning as the `progress()` and `host_lock` source-inspection guards.
    AST rather than a regex, so a bound spelled across wrapped lines still reads
    as one.

    Checks the whole child-starting API surface, not just `subprocess.run`. That
    is not hypothetical tidiness: #230's own fix moved the publish to `Popen`
    (the timeout's kill has to reach the process GROUP, since the wedged rsync is
    a grandchild of the `bash` we spawn), and a `run`-only guard would have gone
    green across exactly that change. For `Popen` the bound is on the wait, so
    that is what gets looked for.
    """
    import ast

    tree = ast.parse(
        Path(_PROJECT_ROOT, "streetscape_metadata_tracker", "scheduler.py").read_text()
    )
    owner = _enclosing_functions(tree)

    def _subprocess_attr(node):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            return None
        value = node.func.value
        if isinstance(value, ast.Name) and value.id == "subprocess":
            return node.func.attr
        return None

    unbounded = []
    for node in ast.walk(tree):
        attr = _subprocess_attr(node)
        if attr in _BLOCKING_SUBPROCESS_CALLS:
            if not any(kw.arg == "timeout" for kw in node.keywords):
                unbounded.append(f"{attr} at line {node.lineno} (no timeout=)")
        elif attr == "Popen":
            # The bound is whatever waits on the handle, so look for a bounded
            # wait in the same function. Loose on purpose: this guard's job is to
            # notice an UNBOUNDED child being started, not to typecheck.
            fn = owner.get(node)
            waited = fn is not None and any(
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Attribute)
                and inner.func.attr in ("wait", "communicate")
                and any(kw.arg == "timeout" for kw in inner.keywords)
                for inner in ast.walk(fn)
            )
            if not waited:
                unbounded.append(f"Popen at line {node.lineno} (no bounded wait/communicate)")

    assert not unbounded, (
        f"unbounded child in scheduler.py: {unbounded}. Every child this file "
        f"starts outlives a supervisor deadline if it hangs — which for the "
        f"publish meant a SIGKILL with nothing in the log but `Publishing via …` "
        f"(issues #218, #230)."
    )


def test_a_hung_publish_fails_and_alerts_instead_of_hanging(monkeypatch, tmp_path, caplog):
    """A TimeoutExpired is an ordinary publish failure — logged, alerted,
    nonzero — never an exception, because #167's rule is that the tail reports
    rather than propagates. Raising here would take down the alert that is the
    only remaining thing in the tail.

    The line carries the bound AND the real elapsed as two numbers: subprocess's
    post-kill wait() is unbounded, so a gap between them is a SIGKILL the kernel
    deferred (an uninterruptible NFS RPC on the --local path), which nothing
    else in the system would show.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.subprocess, "Popen", _fake_publish_popen(hangs=True))
    monkeypatch.setattr(sched.os, "killpg", lambda pgid, sig: None)
    monkeypatch.setattr(sched.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")
    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))

    with caplog.at_level(logging.INFO):
        rc = sched._publish(_publishing_cfg(log_dir=str(tmp_path)), "ctx")

    assert rc != 0, "a timed-out publish is a failed publish"
    assert re.search(r"Publish script failed \(timed out at \d+ s\) after \d+\.\d+ s", caplog.text)
    assert "Published in" not in caplog.text, "a timed-out publish must not report success"
    assert len(alerts) == 1
    assert "timed out" in alerts[0][1], (
        "the alert must say WHICH failure this was; `exited 1` would send the "
        "operator looking up an rsync exit code that never happened"
    )


def test_a_hung_publish_kills_the_rsync_not_just_the_shell(monkeypatch, tmp_path, caplog):
    """The bound is worth nothing if it kills the wrong process.

    `cmd` is ["bash", sync_data_to_server.sh], and that script runs rsync as an
    ordinary child with echoes after it — no implicit exec — so
    subprocess.run's timeout path (Popen.kill() -> os.kill(self.pid)) reaches
    only the SHELL. The wedged rsync would be reparented and keep going: still
    holding the half-open SSH connection or the stalled NFS mount, still
    appending to the per-day publish log after _tail_lines has read it, and
    still live when a later `regenerate-aggregate --publish` appends to that
    same file and starts a SECOND rsync into the same docroot.

    So the kill must reach the process GROUP, which is why the child is started
    with start_new_session=True. Asserted on killpg rather than on a real
    process tree: spawning one and racing it would make this test the flakiest
    in the file for no extra confidence.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    seen = {}
    killed = []
    monkeypatch.setattr(sched.subprocess, "Popen", _fake_publish_popen(hangs=True, seen=seen))
    monkeypatch.setattr(sched.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(sched.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    with caplog.at_level(logging.INFO):
        assert sched._publish(_publishing_cfg(log_dir=str(tmp_path)), "ctx") != 0

    assert seen["start_new_session"] is True, (
        "without its own session the child stays in our process group and "
        "killpg would take the scheduler down with it"
    )
    assert killed == [(424242, signal.SIGKILL)], (
        "the timeout must SIGKILL the child's whole process group; killing the "
        "bash leader alone orphans the rsync that is actually wedged"
    )
    # And the reap that follows is bounded, unlike subprocess.run's.
    assert seen["waits"][-1] == sched._PUBLISH_REAP_GRACE_S


def test_the_publish_reap_is_bounded_when_the_kernel_refuses_the_kill(
    monkeypatch, tmp_path, caplog
):
    """The case no userspace bound can fix, and the one thing this code can still
    do about it: not wait.

    A --local child blocked in an uninterruptible NFS RPC defers SIGKILL until
    the mount answers — exactly as it would defer systemd's. subprocess.run's
    post-kill wait() is unbounded, so inheriting it would hand the tail back the
    very wait PUBLISH_TIMEOUT_S exists to end. The reap gives up after
    _PUBLISH_REAP_GRACE_S, says so, and lets the tail finish.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(
        sched.subprocess, "Popen", _fake_publish_popen(hangs=True, dies_on_kill=False)
    )
    monkeypatch.setattr(sched.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(sched.os, "killpg", lambda pgid, sig: None)
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")

    with caplog.at_level(logging.INFO):
        assert sched._publish(_publishing_cfg(log_dir=str(tmp_path)), "ctx") != 0

    assert "did not die within" in caplog.text, (
        "a child that survives SIGKILL must be named, not silently abandoned — "
        "it is still holding the mount the next publish will want"
    )


def test_a_publish_interrupted_by_ctrl_c_still_kills_its_group(monkeypatch, tmp_path):
    """start_new_session takes the child OUT of the terminal's foreground process
    group, so Ctrl-C no longer reaches it — which would trade the timeout's
    orphan for an interactive one. Anything unwinding past the wait kills the
    group on the way out.
    """
    from streetscape_metadata_tracker import scheduler as sched

    class _Interrupting:
        pid = 424242

        def __init__(self, cmd, **kw):
            pass

        def wait(self, timeout=None):
            raise KeyboardInterrupt

        def kill(self):
            pass

    killed = []
    monkeypatch.setattr(sched.subprocess, "Popen", _Interrupting)
    monkeypatch.setattr(sched.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(sched.os, "killpg", lambda pgid, sig: killed.append(pgid))

    with pytest.raises(KeyboardInterrupt):
        sched._publish(_publishing_cfg(log_dir=str(tmp_path)), "ctx")
    assert killed == [424242], "Ctrl-C must not leave the rsync running detached"


def test_the_batch_email_tail_survives_a_pasted_publish_failure(monkeypatch, tmp_path):
    """#218 put the publish log's tail INTO the scheduler log, and the batch email
    quotes that log's last N lines — so the fix can evict the context it exists
    to be read beside.

    A failed publish contributes _CHILD_LOG_TAIL_LINES + 2 lines and is the LAST
    thing a night writes, so at the old 40-line default it took 27 of 40 and
    pushed out which cities failed and which host refused us. The window is
    sized against what gets pasted into the log, not against the log's own
    narrative.
    """
    from streetscape_metadata_tracker import scheduler as sched

    assert sched._BATCH_LOG_TAIL_LINES >= 3 * (sched._CHILD_LOG_TAIL_LINES + 2) + 20, (
        "the batch email's window must hold a failed publish plus a couple of "
        "failed channels AND still show the night's own summary lines; sized "
        "below that, the most recent pasted block silently evicts the rest"
    )

    log = tmp_path / "streetscape_scheduler.log"
    log.write_text("".join(f"line {i}\n" for i in range(400)), encoding="utf-8")
    cfg = _publishing_cfg(log_dir=str(tmp_path))
    tail = sched._recent_log_tail(cfg, sched._BATCH_LOG_TAIL_LINES)
    assert len(tail.splitlines()) == sched._BATCH_LOG_TAIL_LINES


def test_a_failed_publish_reaches_the_batch_email_through_the_scheduler_log(monkeypatch, tmp_path):
    """The gap #218 named, pinned from the side that was broken.

    The nightly path calls _publish(alert_on_failure=False) so _finish_batch can
    send ONE combined email — and that email pastes _recent_log_tail and nothing
    else. While the script's output was copied only into _publish's own alert,
    every night that failed to publish reported a bare status and left the rsync
    error in a file on a host nobody reads.

    Asserted through _recent_log_tail rather than caplog, because the file is
    what the email actually quotes: a logger.error that never reached the handler
    would satisfy caplog and still lose the night's explanation.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(
        sched.subprocess,
        "Popen",
        _fake_publish_popen(returncode=12, write="rsync: connection unexpectedly closed\n"),
    )
    cfg = _publishing_cfg(log_dir=str(tmp_path))

    handler = logging.FileHandler(tmp_path / "streetscape_scheduler.log", encoding="utf-8")
    sched.logger.addHandler(handler)
    try:
        assert sched._publish(cfg, "ctx", alert_on_failure=False) == 12
    finally:
        sched.logger.removeHandler(handler)
        handler.close()

    assert "rsync: connection unexpectedly closed" in sched._recent_log_tail(cfg), (
        "the batch email quotes the scheduler log and nothing else, so the "
        "publish script's own output has to land THERE, not only in the alert "
        "the batch path suppresses (issue #218)"
    )


def test_a_loop_crash_still_names_itself_when_an_index_also_failed(conn, monkeypatch):
    """`errored` had no subject part, so a night that BOTH crashed in the city
    loop and failed an index reported only the index — and the crash, the more
    serious of the two, appeared nowhere in the line that actually gets read."""
    from streetscape_metadata_tracker import scheduler as sched

    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")
    _ok_backup(monkeypatch, sched)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {})
    monkeypatch.setattr(sched, "generate_driving_plan_summary", lambda c, d: {})

    def boom(c, data_dir):
        raise RuntimeError("index broke")

    monkeypatch.setattr(sched, "generate_aggregate_v2", boom)

    rc = sched._finish_batch(
        _publishing_cfg(publish_enabled=False),
        conn,
        "summary line",
        succeeded=1,
        attempted=1,
        today=date(2026, 7, 2),
        errored=True,
    )

    assert rc == 1
    subject = alerts[0][0]
    assert "LOOP CRASHED" in subject
    assert "1 published index(es) FAILED" in subject
    assert "0 failed collection(s)" not in subject, "no zero-noise when a real condition exists"


def test_an_errored_night_alone_reads_cleanly(conn, monkeypatch):
    """The flip side: with nothing else wrong, the subject should be the crash,
    not the crash plus a meaningless '0 failed collection(s)'."""
    from streetscape_metadata_tracker import scheduler as sched

    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")
    _ok_backup(monkeypatch, sched)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: {"cities_count": 0})
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    monkeypatch.setattr(sched, "generate_driving_plan_summary", lambda c, d: {"records": []})

    rc = sched._finish_batch(
        _publishing_cfg(publish_enabled=False),
        conn,
        "summary line",
        succeeded=1,
        attempted=1,
        today=date(2026, 7, 2),
        errored=True,
    )

    assert rc == 1
    assert alerts[0][0].startswith("LOOP CRASHED on ")


def test_regenerate_still_publishes_when_an_index_fails(conn, monkeypatch, capsys):
    """
    cmd_regenerate is what _tail_artifact's docstring prescribes as the recovery
    from a stale index, so it has to survive the conditions that make one stale.
    It used to call all three builders unguarded and then print BEFORE
    publishing — so a dead stdout, or one broken index, aborted the recovery
    before it recovered anything.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    def boom(c, data_dir):
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(sched, "generate_aggregate_v2", boom)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": [1, 2]})
    monkeypatch.setattr(sched, "generate_driving_plan_summary", lambda c, d: {"records": [1]})

    published = []
    monkeypatch.setattr(sched, "_publish", lambda cfg, ctx, **kw: published.append("publish") or 0)

    rc = sched.cmd_regenerate(_publishing_cfg(), publish=True)

    assert published == ["publish"], (
        "the two healthy indexes and the previous good aggregate must still ship"
    )
    assert rc == 1, "but the failure is reported, not swallowed"
    out = capsys.readouterr().out
    assert "cities.json.gz NOT regenerated" in out, (
        "the operator must see WHICH index did not rebuild"
    )
    assert "2 walks" in out, "…and the ones that did must still report their counts"


def test_emit_survives_a_reader_that_went_away():
    """cmd_regenerate's prints sit in front of its publish; a dead pipe there
    must not abort the recovery."""
    from streetscape_metadata_tracker import scheduler as sched

    class DeadStdout:
        def write(self, *a, **kw):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            raise BrokenPipeError(32, "Broken pipe")

    with contextlib.redirect_stdout(DeadStdout()):
        sched._emit("this must not raise")


def test_exit_reports_the_status_we_computed_even_with_a_broken_stdout(monkeypatch):
    """
    CPython replaces the exit status with 120 when finalization's flush of
    sys.stdout fails — and setup_logging's StreamHandler(sys.stdout) guarantees
    there is buffered data to fail on. That silently clobbered the whole exit
    vocabulary (0/1, 64, 75/76, 79/80): a healthy piped night reported failure
    to systemd, and a wrapper could not read 64 as "bad argument" any more.
    """
    from streetscape_metadata_tracker import scheduler as sched

    class DeadStream:
        def flush(self):
            raise BrokenPipeError(32, "Broken pipe")

        def fileno(self):
            raise io.UnsupportedOperation("no fd here")

    monkeypatch.setattr(sched.sys, "stdout", DeadStream())
    monkeypatch.setattr(sched.sys, "stderr", DeadStream())

    with pytest.raises(SystemExit) as excinfo:
        sched._exit(sched.USAGE_EXIT_CODE)
    assert excinfo.value.code == sched.USAGE_EXIT_CODE, (
        "a broken pipe must not rewrite the status this module chose"
    )

    with pytest.raises(SystemExit) as excinfo:
        sched._exit(0)
    assert excinfo.value.code == 0


# ---------------------------------------------------------------------------
# Concurrent channel lanes (issue #240)
#
# One city's channels may run at once, up to [schedule].max_concurrent_channels
# — but never two that need the same per-IP third party. That is the whole
# safety argument: what Mapillary's tile CDN, Overpass and KartaView see from
# this machine is unchanged, and only the night's wall clock moves.
#
# Everything here is an ORDERING claim, which is why these tests read the
# start/end log a fake collection writes rather than timing anything. Every wait
# carries a timeout, so a lane scheduler that has stopped overlapping (or has
# started overlapping things it must not) fails red instead of hanging the suite.
# ---------------------------------------------------------------------------

# Generous enough that a loaded CI box never trips it, short enough that a real
# breakage is a failed test rather than a hung run.
_LANE_TIMEOUT_S = 10.0
# How long a lane test holds channels open while watching for one that must not
# have been launched. Absence is only observable by waiting, and this window is
# elapsed in full only when nothing went wrong — so keep it small enough to pay
# on every run and long enough that a main thread finishing one more pricing
# pass (a couple of catalog reads) lands well inside it.
_AFFINITY_PROBE_S = 0.5


class _LaneLog:
    """Thread-safe start/end record of the fake collections a city ran.

    ``events`` is ``("start" | "end", city_id, provider, seq)`` in the order the
    lanes actually reached those points. A monotonic ``seq`` taken under the
    lock rather than a timestamp: every question worth asking here is a
    happens-before question ("did these two overlap?", "was that one ever
    started at all?"), and a clock would only make the answers flaky.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.events: list[tuple[str, str, str, int]] = []

    def record(self, kind: str, city_id: str, provider: str) -> None:
        with self._lock:
            self.events.append((kind, city_id, provider, len(self.events) + 1))

    def seq(self, kind: str, provider: str) -> int:
        """The sequence number of the one ``kind`` event for ``provider``."""
        hits = [e[3] for e in self.events if e[0] == kind and e[2] == provider]
        assert len(hits) == 1, f"expected exactly one {kind!r} for {provider}, got {hits}"
        return hits[0]

    def starts(self) -> list[str]:
        return [e[2] for e in self.events if e[0] == "start"]

    def cities(self) -> list[str]:
        """City ids in the order their first event landed."""
        seen = []
        for _kind, city_id, _provider, _seq in self.events:
            if city_id not in seen:
                seen.append(city_id)
        return seen

    def peak_in_flight(self) -> int:
        peak = live = 0
        for kind, *_rest in self.events:
            live += 1 if kind == "start" else -1
            peak = max(peak, live)
        return peak


def _stub_lane_collection(sched, monkeypatch, *, outcome=None, gate=None):
    """Stand in for the collection subprocess in a lane test (issue #240).

    ``_stub_collection``'s fake is a single point in time; a lane test needs both
    edges, because what the lane scheduler has to prove is which channels were
    alive at the same moment.

    It never touches ``conn``, and that is the point rather than an omission: the
    scheduler hands a worker ``conn=None`` because ``db.connect`` opens the
    catalog ``check_same_thread=True``, so a fake that quietly reached for the
    fixture handle would go green over a design that could not work off-thread.

    ``gate(city_id, provider)`` runs between the two edges and is where a test
    puts a Barrier or an Event to force — or to forbid — an overlap.
    """
    log = _LaneLog()
    outcome = outcome or (lambda city_id, provider: True)

    def fake_run(cfg, city, today, provider="gsv", **kwargs):
        log.record("start", city.city_id, provider)
        try:
            if gate is not None:
                gate(city.city_id, provider)
            return outcome(city.city_id, provider)
        finally:
            log.record("end", city.city_id, provider)

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    return log


def _lane_city(conn, name="Bend"):
    """A registered city plus its frozen row, ready for _run_city_channels."""
    return db.resolve_city(conn, _register(conn, name, width=1000, height=1000, step=20))


def _run_channels(sched, cfg, conn, city, providers, **overrides):
    """Drive _run_city_channels directly, with the batch's arguments defaulted."""
    kwargs = dict(
        blocked_hosts=sched.HostBreaker(),
        busy_hosts=Counter(),
        deferred_channels=Counter(),
        deferred_host_budget=Counter(),
        rejected_argv=sched.ArgvRejections(),
        deadline_deferred=Counter(),
        ceiling_skipped=Counter(),
        batch_deadline=None,
        stop_requested=None,
    )
    kwargs.update(overrides)
    return sched._run_city_channels(cfg, conn, city, date(2026, 7, 2), providers, **kwargs)


def _no_salvage(sched, monkeypatch):
    """Neutralize orphan reconciliation for tests whose fakes report failure.

    Both reconcilers read the catalog and the data directory; a lane test is
    about scheduling, and letting a real salvage attempt run would make it
    depend on what happens to be on disk.
    """
    monkeypatch.setattr(sched, "_reconcile_orphaned_run", lambda *a, **k: False)
    monkeypatch.setattr(sched, "_reconcile_orphaned_walk", lambda *a, **k: False)


def test_host_disjoint_channels_of_one_city_genuinely_overlap_at_knob_2(conn, monkeypatch):
    """The premise of #240: two channels that share no per-IP host run at once.

    The barrier is the assertion — a scheduler that still runs channels
    back-to-back never gets a second party to it and fails on the timeout. gsv
    (no per-IP host) and mapillary (the tile CDN) are the disjoint pair.
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    barrier = threading.Barrier(2)
    log = _stub_lane_collection(
        sched, monkeypatch, gate=lambda city_id, provider: barrier.wait(_LANE_TIMEOUT_S)
    )

    attempted, succeeded, skipped = _run_channels(
        sched, _street_cfg(max_concurrent_channels=2), conn, city, ["gsv", "mapillary"]
    )

    assert (attempted, succeeded, skipped) == (2, 2, 0)
    assert log.peak_in_flight() == 2, "both channels must have been in flight together"


def _record_lane_connection_limits(sched, monkeypatch):
    """Capture the `connection_limit` each child is actually offered.

    `_stub_lane_collection`'s fake swallows it into **kwargs and never looks,
    which is exactly how the division went unpinned: deleting `// lanes` left
    the whole suite green while every child silently doubled its sockets.
    """
    offered: list[int | None] = []

    def fake_run(cfg, city, today, provider="gsv", **kwargs):
        offered.append(kwargs.get("connection_limit"))
        return True

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    # Neutralize the RESOURCE GUARD, which is a third limiter on this path and a
    # separate concern from the division and the clamp these tests are about.
    # `_run_city_channels` calls plan_connection_limit(share, read_system_pressure(),
    # cfg.resource_guard), the guard is `enabled = True` both by dataclass default
    # and in the production TOML, and nothing in conftest.py stubs it -- so without
    # this line the assertions below are assertions about the DEVELOPER'S BOX.
    # read_system_pressure returns None on macOS (no /proc), which is exactly why
    # this was green locally while being red anywhere that matters: measured, a
    # runner with MemAvailable < 8 GiB drops the share to min_connection_limit = 5,
    # and a box with load5 > 0.9 x ncpu -- makelab2 sits near that during a ZFS
    # stall -- scales it down proportionally. CLAUDE.md's claim that the suite can
    # run during a live nightly batch depends on stubs like this one.
    monkeypatch.setattr(sched, "read_system_pressure", lambda: None)
    return offered


def test_a_production_child_is_offered_the_divided_socket_share(conn, monkeypatch):
    """The claim #352 rests on, read END TO END off the real production config.

    `[download].connection_limit` went 50 -> 100 in the same change that took
    `[schedule].max_concurrent_channels` 1 -> 2, on the argument that every
    child stays on exactly the 50 sockets it had before -- i.e. that the knob
    buys overlap without paying for it out of the GSV grid run's throughput.
    Nothing tested that: the config assertions are literals about a TOML file,
    and a `100 // 2 == 50` line beside them is arithmetic, not behaviour.

    WHAT THIS DOES AND DOES NOT CATCH, measured rather than assumed. It fails on
    any config change that drops a prod child BELOW 50 (connection_limit back to
    50 at two lanes, or a knob raise to 4) -- which is the regression the PR's
    whole justification is about. It does NOT discriminate the division from the
    clamp: at 100 and two lanes, `100 // 2` and a bare `min(100, 50)` both land
    on 50, so deleting `// lanes` leaves this GREEN. Verified by mutation.

    The two tests below cover one mutation each, and this one covers neither:
    delete `// lanes` and only
    `test_the_divided_share_still_divides_when_the_clamp_does_not_bite` fails;
    delete the clamp and only
    `test_dropping_the_knob_to_one_lane_does_not_double_a_childs_sockets` does.
    All three are needed; none subsumes another.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cfg = load_scheduler_config(os.path.join(_PROJECT_ROOT, "config", "scheduler.makelab1.toml"))
    city = _lane_city(conn)
    offered = _record_lane_connection_limits(sched, monkeypatch)

    _run_channels(sched, cfg, conn, city, ["gsv", "mapillary"])

    assert offered, "no child was launched"
    assert set(offered) == {50}, f"production child offered {set(offered)}, want 50"


def test_the_divided_share_still_divides_when_the_clamp_does_not_bite(conn, monkeypatch):
    """The clamp is a backstop, not a replacement for the division.

    Pinned separately because a clamp written as `min(connection_limit, 50)` --
    dropping the `// lanes` -- would pass the production test above by
    coincidence (100 // 2 and min(100, 50) are both 50) while silently handing
    every child 50 sockets at three and four lanes too.
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    offered = _record_lane_connection_limits(sched, monkeypatch)

    _run_channels(
        sched,
        _street_cfg(max_concurrent_channels=2, connection_limit=50),
        conn,
        city,
        ["gsv", "mapillary"],
    )

    assert set(offered) == {25}, f"offered {set(offered)}, want the divided 25"


def test_dropping_the_knob_to_one_lane_does_not_double_a_childs_sockets(conn, monkeypatch, caplog):
    """Division makes a knob DROP a socket raise, which is the trap #352 set.

    At `connection_limit = 100`, one lane is `100 // 1 = 100` -- double what
    production ran on for its whole history, and the state three separate routes
    reach without anyone intending it: docs/scheduler.md instructs dropping the
    knob to 1 on any 79/80 busy-skip, `_lane_count` falls back to 1 on a typo'd
    value while this key has no validation at all, and a staged deploy lands the
    config before the knob moves.

    Worse, deploy/systemd/streetscape-tracker.service names one lane as the SAFE
    state for the #304 connection_limit experiment -- so without the clamp this
    PR turned the unit's one stated safe harbour into the hazard.

    The WARNING is asserted too: a clamp that bit silently would leave
    `connection_limit` reading like a number the children honour when they do
    not.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    offered = _record_lane_connection_limits(sched, monkeypatch)

    with caplog.at_level(logging.WARNING, logger=sched.logger.name):
        _run_channels(
            sched,
            _street_cfg(max_concurrent_channels=1, connection_limit=100),
            conn,
            city,
            ["gsv"],
        )

    assert set(offered) == {sched.MAX_PER_CHILD_CONNECTION_LIMIT}, (
        f"one lane offered {set(offered)}, want the clamped {sched.MAX_PER_CHILD_CONNECTION_LIMIT}"
    )
    # Assert the CONTENT, not just that something was logged. Measured: gutting
    # the whole six-line f-string down to `logger.warning("clamping")` left the
    # entire file green -- while satisfying none of the reason the warning exists,
    # which is that a silent clamp leaves `connection_limit` reading like a number
    # the children honour when they do not. A message that names neither the
    # configured value, nor the lane count, nor the share it landed on tells an
    # operator nothing.
    clamp_warnings = [r.message for r in caplog.records if "clamping" in r.message]
    assert clamp_warnings, "the clamp must say it bit"
    said = clamp_warnings[0]
    for needle in ("connection_limit=100", "1 lane", "100 sockets per child", "50"):
        assert needle in said, f"the clamp warning must name {needle!r}; it said: {said}"


def test_no_more_than_max_concurrent_channels_are_ever_in_flight(conn, monkeypatch):
    """The knob is a cap, not a hint.

    gsv (no host), gsv_streets (Overpass) and mapillary (tiles) are pairwise
    host-disjoint, so affinity alone would let all three run together; at knob 2
    exactly two ever may. The barrier proves the floor (a sequential
    implementation cannot clear it), the peak proves the ceiling.
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    barrier = threading.Barrier(2)

    def gate(city_id, provider):
        # Only the first two launched wait; the third must not be able to join a
        # party of two, and would deadlock the run if it tried.
        if provider in ("gsv", "gsv_streets"):
            barrier.wait(_LANE_TIMEOUT_S)

    log = _stub_lane_collection(sched, monkeypatch, gate=gate)

    attempted, succeeded, _skipped = _run_channels(
        sched,
        _street_cfg(max_concurrent_channels=2),
        conn,
        city,
        ["gsv", "gsv_streets", "mapillary"],
    )

    assert (attempted, succeeded) == (3, 3)
    assert log.peak_in_flight() == 2, (
        "three host-disjoint channels at knob 2 must still peak at two in flight"
    )


def test_channels_sharing_a_host_never_overlap_even_at_knob_4(conn, monkeypatch):
    """The provider-facing invariant, and the reason #240 is safe to ship.

    mapillary_streets needs BOTH Overpass (gsv_streets' host) and the tile CDN
    (mapillary's), so however high the knob goes it must start only after both
    of those have finished. If it ever overlapped either, the tile CDN would see
    two talkers from this IP and the configured 60/min would silently become
    120/min — the exact shape of the 2026-08-12 block (see docs/provider-access.md).
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    trio = threading.Barrier(3)
    streets_started = threading.Event()
    overlapped_with: list[str] = []
    # Only the channels that actually SHARE a per-IP host with mapillary_streets
    # can be violated by it. gsv declares no host at all, so gsv running
    # alongside mapillary_streets is not the bug — it is the feature #240 exists
    # to deliver. Recording it as an overlap made this test fail on roughly one
    # run in eight: all three probe windows open together, so whenever gsv was
    # the last of the trio off the barrier, the other two could finish, be
    # classified, and let mapillary_streets start while gsv was still watching.
    shares_a_host_with_streets = {
        p
        for p in ("gsv", "gsv_streets", "mapillary")
        if set(sched.CHANNEL_HOSTS[p]) & set(sched.CHANNEL_HOSTS["mapillary_streets"])
    }
    assert shares_a_host_with_streets == {"gsv_streets", "mapillary"}, (
        "the host map changed; this test's premise (gsv is the disjoint one) needs re-deriving"
    )

    def gate(city_id, provider):
        if provider == "mapillary_streets":
            streets_started.set()
            return
        trio.wait(_LANE_TIMEOUT_S)
        # The three disjoint channels are now all alive. HOLD them there and
        # watch for the fourth, because the interesting failure does not
        # announce itself: with affinity removed, mapillary_streets is submitted
        # in the same pass, but it is a thread that does nothing, so it can
        # still be scheduled after these three have returned. Timing alone would
        # therefore let a scheduler with no affinity at all pass this test. The
        # window only elapses in full when the answer is the right one.
        if streets_started.wait(_AFFINITY_PROBE_S) and provider in shares_a_host_with_streets:
            overlapped_with.append(provider)

    log = _stub_lane_collection(sched, monkeypatch, gate=gate)

    # Submit order is a property of the PARENT, so read it there rather than
    # from the workers' start events: several lanes launched in one pass reach
    # their first line in whatever order the OS feels like. city_timeout_seconds
    # is called once per launched channel, on the launching thread, immediately
    # before the submit.
    submitted: list[str] = []

    def spy_timeout(cfg, city, provider, conn=None, remaining_s=None):
        submitted.append(provider)
        # 180 minutes, the city_timeout_minutes floor, and NOT the 600 s this
        # returned before #318. 600 is exactly _TIMEOUT_FIXED_SLACK_S, so a
        # resumable channel stubbed with it affords zero paced requests, falls
        # under its launch floor and is skipped -- which silently removed a
        # channel this test's barrier is counting on. A stub standing in for a
        # derivation has to stay inside that derivation's realistic range once
        # something starts reading its VALUE rather than just its existence.
        return 10_800

    monkeypatch.setattr(sched, "city_timeout_seconds", spy_timeout)

    attempted, succeeded, _skipped = _run_channels(
        sched,
        _street_cfg(max_concurrent_channels=4),
        conn,
        city,
        ["gsv", "gsv_streets", "mapillary", "mapillary_streets"],
    )

    assert (attempted, succeeded) == (4, 4)
    assert overlapped_with == [], (
        "mapillary_streets ran while a channel it shares a per-IP host with was "
        "still in flight — that is two talkers to one metered host from one "
        "process, which is the whole thing #240 must not do"
    )
    assert submitted == ["gsv", "gsv_streets", "mapillary", "mapillary_streets"], (
        "channels are submitted in canonical (most-expensive-first) order"
    )
    assert log.peak_in_flight() == 3, (
        "THESE four channels at knob 4 still peak at three: mapillary_streets "
        "shares a host with two of them, so the ceiling is host affinity and "
        "not the knob. The figure is a property of the channel SET, not a "
        "constant — kartaview shares its host with nothing (#248), so the five "
        "configured channels peak at four"
    )


def test_a_mapillary_block_at_knob_3_still_means_mapillary_streets_is_never_submitted(
    conn, monkeypatch, caplog
):
    """The breaker's read-then-act ordering has to survive a deferral.

    Sequentially this was trivial: mapillary ran, recorded the block, and
    mapillary_streets read `blocked_hosts` afterwards. With lanes the second
    channel is deferred rather than reached in order — and it stays deferred
    precisely BECAUSE it shares the blocked host, so it is still un-launched when
    the block is recorded and hits the breaker at its own submit. Re-verification
    of test_a_mapillary_block_skips_both_mapillary_channels at knob > 1.

    The staging is the test, and it is deliberate rather than incidental. At knob
    3 the first launch pass fills every lane, so mapillary_streets is held back
    by the LANE CAP, which an affinity bug would also respect — left there, this
    test passes with or without the gate. The window that actually distinguishes
    them is the launch pass triggered when a lane frees while mapillary is still
    in flight and still unclassified, so the test builds exactly that: gsv is let
    go first, the other two are held until gsv has been fully classified
    (``record_attempt`` is the seam, since that is the last thing classification
    does), and mapillary_streets is watched for during a probe window that only
    elapses in full when it was never submitted.

    Without this staging the outcome turned on which future ``wait`` happened to
    return first: measured at 4 failures in 6 runs with the affinity gate deleted,
    i.e. a mutation detector that missed a third of the time. It now fails every
    run — see docs/testing.md.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    city = _lane_city(conn)
    gsv_classified = threading.Event()
    held_pair = threading.Barrier(2)
    streets_started = threading.Event()
    overlapped_with: list[str] = []

    real_record_attempt = sched.db.record_attempt

    def spy_record_attempt(conn_, city_id, *args, provider=None, **kwargs):
        result = real_record_attempt(conn_, city_id, *args, provider=provider, **kwargs)
        if provider == "gsv":
            # Classification of gsv is COMPLETE. Whatever the lane scheduler does
            # with the freed lane, it does from here on, while the other two
            # channels are demonstrably still in flight.
            gsv_classified.set()
        return result

    monkeypatch.setattr(sched.db, "record_attempt", spy_record_attempt)

    def gate(city_id, provider):
        if provider == "gsv":
            return  # frees a lane immediately
        if provider == "mapillary_streets":
            streets_started.set()
            return
        # gsv_streets and mapillary: stay alive across the launch pass that the
        # freed lane triggers, then watch for the channel that must not appear.
        assert gsv_classified.wait(_LANE_TIMEOUT_S), "gsv was never classified"
        held_pair.wait(_LANE_TIMEOUT_S)
        if streets_started.wait(_AFFINITY_PROBE_S):
            overlapped_with.append(provider)

    log = _stub_lane_collection(
        sched,
        monkeypatch,
        gate=gate,
        outcome=lambda city_id, provider: (
            _blocked_outcome(HOST_MAPILLARY_TILES) if provider == "mapillary" else True
        ),
    )
    blocked = _sched.HostBreaker()

    with caplog.at_level(logging.INFO):
        attempted, succeeded, skipped = _run_channels(
            sched,
            _street_cfg(max_concurrent_channels=3),
            conn,
            city,
            ["gsv", "gsv_streets", "mapillary", "mapillary_streets"],
            blocked_hosts=blocked,
        )

    assert overlapped_with == [], (
        "mapillary_streets was submitted into the window where a lane had freed "
        "but mapillary's block was not yet recorded — the breaker cannot save a "
        "channel that is already running, which is why affinity has to hold it"
    )
    assert "mapillary_streets" not in log.starts(), (
        "a channel needing a host that refused us must never be launched"
    )
    assert blocked == {HOST_MAPILLARY_TILES}
    assert (attempted, succeeded, skipped) == (2, 2, 0), (
        "neither the blocked channel nor the one skipped behind it is an attempt"
    )
    assert "already refused this host" in caplog.text


def test_a_busy_exit_at_knob_3_skips_one_channel_without_poisoning_the_lanes(conn, monkeypatch):
    """Busy is not blocked, and the lanes must keep that distinction.

    A busy exit means another process on this machine holds the host — it ends
    when that process does — so it skips one channel and nothing else. Getting
    this wrong in the other direction would be worse than the sequential bug it
    mirrors: one manual run would cost the whole night's Mapillary work.
    """
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    city = _lane_city(conn)
    log = _stub_lane_collection(
        sched,
        monkeypatch,
        outcome=lambda city_id, provider: (
            _busy_outcome(HOST_MAPILLARY_TILES) if provider == "mapillary" else True
        ),
    )
    blocked = _sched.HostBreaker()
    busy: Counter[str] = Counter()

    attempted, succeeded, skipped = _run_channels(
        sched,
        _street_cfg(max_concurrent_channels=3),
        conn,
        city,
        ["gsv", "gsv_streets", "mapillary", "mapillary_streets"],
        blocked_hosts=blocked,
        busy_hosts=busy,
    )

    assert busy == Counter({HOST_MAPILLARY_TILES: 1})
    assert blocked == set(), "a busy local lock is not a provider refusal"
    assert "mapillary_streets" in log.starts(), (
        "the sibling of a busy channel is still worth running — the lock frees "
        "when the other local process finishes"
    )
    assert (attempted, succeeded, skipped) == (3, 3, 0)


def test_budget_skips_are_final_but_host_deferrals_relaunch(conn, monkeypatch):
    """The two ways a channel can fail to launch are not the same thing.

    A budget skip is a decision — priced once, logged, and never reconsidered
    for this city tonight. A host deferral is not a decision at all: the channel
    stays pending, silently, and launches the moment its sibling frees the host.
    Conflating them would either re-price skipped channels in a loop or drop
    deferred ones on the floor.
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    cfg = _street_cfg(max_concurrent_channels=3)
    # A zero budget, so mapillary cannot launch tonight however it is gated.
    # It used to be the `est > budget` permanent skip; since #318 the channel is
    # resumable, so what refuses it is the launch floor -- nothing left to cap a
    # crawl at. Either way it is a decision, which is what this test is about.
    cfg.providers["mapillary"] = ProviderConfig(enabled=True, daily_request_budget=0)

    priced: list[str] = []
    real_estimate = sched.estimate_requests
    monkeypatch.setattr(
        sched,
        "estimate_requests",
        lambda city, provider="gsv", **kw: (
            priced.append(provider) or real_estimate(city, provider, **kw)
        ),
    )
    barrier = threading.Barrier(2)

    def gate(city_id, provider):
        if provider in ("gsv", "gsv_streets"):
            barrier.wait(_LANE_TIMEOUT_S)

    log = _stub_lane_collection(sched, monkeypatch, gate=gate)

    attempted, succeeded, skipped = _run_channels(
        sched, cfg, conn, city, ["gsv", "gsv_streets", "mapillary", "mapillary_streets"]
    )

    assert "mapillary" not in log.starts()
    assert skipped == 1
    # TWO, and not because the skip is reconsidered. Pricing one channel costs
    # two `estimate_requests` calls -- `_channel_estimate` for the budget arm and
    # `city_timeout_seconds` for the timeout -- which is what the two gsv
    # channels have always cost here. Mapillary showed 1 before #318 only
    # because `est > budget` skipped it BEFORE the timeout derivation was
    # reached; it is resumable now, so `_sweep_launch_plan` sizes a cap first and
    # makes the same two calls. What is actually being pinned is that the count
    # MATCHES A CHANNEL THAT LAUNCHED -- a skip reconsidered on the next launch
    # pass would double it again, which is the spin, so the assertion still
    # fails on the behaviour it was written against.
    assert priced.count("mapillary") == priced.count("gsv") == 2, (
        "a channel skipped on budget must be priced once and then left alone; "
        "re-pricing it every pass is how a deferral loop turns into a spin"
    )
    assert (attempted, succeeded) == (3, 3)
    assert log.seq("start", "mapillary_streets") > log.seq("end", "gsv_streets"), (
        "the deferred channel waits for the Overpass sibling and then runs"
    )


def test_a_stop_lets_in_flight_lanes_drain_and_declines_the_pending_channels_by_name(
    conn, monkeypatch, caplog
):
    """A stop is a SUBMIT gate, not a kill.

    Work already in flight has been paid for whatever we do next, so it finishes
    and is credited; what a wind-down actually prevents is the channels nothing
    has been asked of yet — and with Mapillary enabled those are the ones that
    would otherwise fire into a live per-IP tile block (#205/#206). Naming them
    is the whole point of the message.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    stop = threading.Event()
    barrier = threading.Barrier(2)

    def gate(city_id, provider):
        barrier.wait(_LANE_TIMEOUT_S)  # both lanes are live before the stop lands
        stop.set()

    log = _stub_lane_collection(sched, monkeypatch, gate=gate)

    with caplog.at_level(logging.INFO):
        attempted, succeeded, skipped = _run_channels(
            sched,
            _street_cfg(max_concurrent_channels=2),
            conn,
            city,
            ["gsv", "gsv_streets", "mapillary", "mapillary_streets"],
            stop_requested=stop,
        )

    assert sorted(log.starts()) == ["gsv", "gsv_streets"]
    assert (attempted, succeeded, skipped) == (2, 2, 0), (
        "children that finished before the stop reached them are still credited"
    )
    assert f"{city.city_id}: stop requested — not starting mapillary, mapillary_streets" in (
        caplog.text
    )


def test_children_killed_together_by_the_stop_are_not_failures_for_any_channel(
    conn, monkeypatch, caplog
):
    """The unit's KillMode is control-group, so a `systemctl stop` reaches every
    in-flight child at once — N of them now, not one.

    Each dies with "exited -15", which is in neither host-exit table and reads as
    an ordinary collection failure. Charging even one to the city burns a
    `consecutive_failures` slot that only a success ever resets, and makes a
    deliberate stop end the unit red (issue #206). The amnesty therefore has to
    be applied per RESULT, not once at the exit.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    _no_salvage(sched, monkeypatch)
    recorded = []
    monkeypatch.setattr(sched.db, "record_attempt", lambda *a, **k: recorded.append((a, k)) or None)

    stop = threading.Event()
    barrier = threading.Barrier(2)

    def gate(city_id, provider):
        barrier.wait(_LANE_TIMEOUT_S)
        stop.set()

    _stub_lane_collection(
        sched,
        monkeypatch,
        gate=gate,
        outcome=lambda city_id, provider: sched.CollectionOutcome(
            False, f"exited -15 (see collect_{provider}.log)", -15
        ),
    )

    with caplog.at_level(logging.INFO):
        attempted, succeeded, skipped = _run_channels(
            sched,
            _street_cfg(max_concurrent_channels=2),
            conn,
            city,
            ["gsv", "gsv_streets", "mapillary", "mapillary_streets"],
            stop_requested=stop,
        )

    assert (attempted, succeeded, skipped) == (0, 0, 0), (
        "a channel we killed was never really attempted"
    )
    assert recorded == [], "a stop must not record a failure against any channel"
    assert caplog.text.count("child was killed by the stop signal") == 2
    assert "not starting mapillary, mapillary_streets" in caplog.text


def test_a_worker_error_drains_the_siblings_before_the_night_reports_unhealthy(conn, monkeypatch):
    """An unexpected exception in one lane must not discard its siblings' work.

    The siblings' collections are already paid for, so they are classified and
    recorded first; only then does the error propagate, which is what turns the
    night into _STOP_REASON_ERROR upstream — unhealthy, but still publishing
    what it collected (issue #167).
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    recorded = []
    monkeypatch.setattr(
        sched.db,
        "record_attempt",
        lambda conn_, city_id, success, provider=None, error=None: recorded.append(
            (provider, success)
        ),
    )
    barrier = threading.Barrier(2)

    def outcome(city_id, provider):
        if provider == "gsv":
            raise RuntimeError("something unexpected")
        return True

    _stub_lane_collection(
        sched,
        monkeypatch,
        gate=lambda city_id, provider: barrier.wait(_LANE_TIMEOUT_S),
        outcome=outcome,
    )

    with pytest.raises(RuntimeError, match="something unexpected"):
        _run_channels(
            sched, _street_cfg(max_concurrent_channels=2), conn, city, ["gsv", "gsv_streets"]
        )

    assert recorded == [("gsv_streets", True)], (
        "the sibling that finished must be credited before the error escapes"
    )


def test_a_MAIN_thread_error_also_drains_the_siblings_and_still_trips_the_breaker(
    conn, monkeypatch
):
    """The mirror of the worker-error case, and the one lanes actually created.

    Classification runs on the main thread and touches the catalog and the log,
    so it can raise (a sqlite error out of `record_attempt`, a salvage that
    throws, a `BrokenPipeError` out of `logger.error` — this file treats a dead
    output pipe as a live condition in four other places). Before #240 that could
    not lose anything: one channel was in flight and it was classified before the
    next started. With lanes, a raise there used to skip the rest of the drain,
    block in `pool.shutdown(wait=True)` for the siblings' FULL remaining runtime,
    and then discard their already-paid-for outcomes.

    The expensive half of that is invisible in a test; the cheap half is not.
    `blocked_hosts` is the assertion because it is the one that outlives the
    city: a host refusal dropped here means the night-level breaker never trips
    and every later city keeps firing at a host that already refused this IP.
    """
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    city = _lane_city(conn)
    # gsv is let go first and gsv_streets is held until gsv's classification has
    # actually raised, so the failure is guaranteed to land with a sibling still
    # in flight. Without that staging the two finish together, `wait` may hand
    # back gsv_streets first, and the test passes whether or not the drain works.
    gsv_classification_failed = threading.Event()

    def exploding_record_attempt(conn_, city_id, success, provider=None, error=None):
        if provider == "gsv":
            gsv_classification_failed.set()
            raise sqlite3.OperationalError("database is locked")

    def gate(city_id, provider):
        if provider == "gsv":
            return
        assert gsv_classification_failed.wait(_LANE_TIMEOUT_S), "gsv was never classified"

    monkeypatch.setattr(sched.db, "record_attempt", exploding_record_attempt)
    _stub_lane_collection(
        sched,
        monkeypatch,
        gate=gate,
        outcome=lambda city_id, provider: (
            True if provider == "gsv" else _blocked_outcome(HOST_OVERPASS)
        ),
    )
    blocked = _sched.HostBreaker()

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        _run_channels(
            sched,
            _street_cfg(max_concurrent_channels=2),
            conn,
            city,
            ["gsv", "gsv_streets"],
            blocked_hosts=blocked,
        )

    assert blocked == {HOST_OVERPASS}, (
        "the sibling's host refusal was already paid for and must survive the "
        "main thread's own failure — otherwise the night-level breaker never "
        "trips and later cities keep hitting a host that refused this IP"
    )


def test_every_lane_exception_is_logged_even_though_only_one_is_re_raised(
    conn, monkeypatch, caplog
):
    """Two lanes can fail for unrelated reasons in one completion pass.

    Only one exception can propagate, so the other's cause exists nowhere but the
    log — and the [alerts] email carries only this log's tail. Stashing the first
    and silently dropping the rest recreates the "collection failed with no
    cause" hole the per-attempt child logs were added to close.
    """
    import logging

    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    barrier = threading.Barrier(2)

    def outcome(city_id, provider):
        raise RuntimeError(f"{provider} blew up")

    _stub_lane_collection(
        sched,
        monkeypatch,
        gate=lambda city_id, provider: barrier.wait(_LANE_TIMEOUT_S),
        outcome=outcome,
    )

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match="blew up"):
        _run_channels(
            sched, _street_cfg(max_concurrent_channels=2), conn, city, ["gsv", "gsv_streets"]
        )

    assert "gsv blew up" in caplog.text and "gsv_streets blew up" in caplog.text, (
        "both causes must reach the log; only one of them can be re-raised"
    )


def test_the_deadline_is_a_submit_gate_and_every_lane_child_gets_its_own_remaining_s(
    conn, monkeypatch
):
    """Each child is priced against the shared deadline at ITS OWN submit.

    That is the correct reading with lanes: every in-flight child genuinely does
    have until the same deadline, so one clock read per LAUNCHED channel is not
    an approximation. Pricing them all off one read taken before the first launch
    would hand a late-launching channel a timeout it has no right to.

    The clock here is safe to stub despite the knob (see _WorkClock): every
    advance happens inside the recorder, which the launch pass calls on the main
    thread.
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    clock = _WorkClock(per_unit_s=1000.0)
    monkeypatch.setattr(sched.time, "monotonic", clock)

    priced = []
    main_thread = threading.get_ident()

    def fake_timeout(cfg, city, provider, conn=None, remaining_s=None):
        priced.append((provider, remaining_s, threading.get_ident()))
        clock.work()
        # 180 minutes, the city_timeout_minutes floor, and NOT the 600 s this
        # returned before #318. 600 is exactly _TIMEOUT_FIXED_SLACK_S, so a
        # resumable channel stubbed with it affords zero paced requests, falls
        # under its launch floor and is skipped -- which silently removed a
        # channel this test's barrier is counting on. A stub standing in for a
        # derivation has to stay inside that derivation's realistic range once
        # something starts reading its VALUE rather than just its existence.
        return 10_800

    # A NON-resumable channel's timeout comes from `_clamp_timeout`, fed the
    # estimate its deadline gate already derived (#373), so the clock read is
    # recorded there; the estimate spy says which channel it belongs to and
    # answers a need that fits, so nothing is deferred.
    asking = []

    def fake_estimate(cfg, city, provider, conn=None):
        asking.append(provider)
        return 619

    def fake_clamp(cfg, estimate, remaining_s):
        priced.append((asking[-1], remaining_s, threading.get_ident()))
        clock.work()
        return 10_800

    monkeypatch.setattr(sched, "city_timeout_seconds", fake_timeout)
    monkeypatch.setattr(sched, "city_timeout_estimate_seconds", fake_estimate)
    monkeypatch.setattr(sched, "_clamp_timeout", fake_clamp)
    _stub_lane_collection(sched, monkeypatch)

    _run_channels(
        sched,
        _street_cfg(max_concurrent_channels=3),
        conn,
        city,
        ["gsv", "gsv_streets", "mapillary", "mapillary_streets"],
        batch_deadline=10_000.0,
    )

    assert priced == [
        ("gsv", 10_000.0, main_thread),
        ("gsv_streets", 9_000.0, main_thread),
        ("mapillary", 8_000.0, main_thread),
        ("mapillary_streets", 7_000.0, main_thread),
    ], (
        "one clock read per launched channel, on the launching thread, each "
        "priced against what was left of the deadline when IT started"
    )


def test_budget_pricing_and_ledger_reads_stay_on_the_main_thread_in_submit_order(conn, monkeypatch):
    """A lane worker runs _run_one_city and nothing else.

    ``db.connect`` opens the catalog with ``check_same_thread=True``, so every
    read of it — the budget ledger included — has to happen on the thread that
    owns it. This is also what keeps the read-then-write budget guard honest:
    the reads are serialized by being on one thread, in submit order, so two
    channels cannot both see "under budget" and both spend.
    """
    from streetscape_metadata_tracker import scheduler as sched

    city = _lane_city(conn)
    main_thread = threading.get_ident()
    calls = []

    real_estimate = sched.estimate_requests
    real_usage = sched.db.get_api_usage

    def spy_estimate(city, provider="gsv", **kw):
        calls.append(("estimate", provider, threading.get_ident()))
        return real_estimate(city, provider, **kw)

    def spy_usage(conn_, day, provider):
        calls.append(("usage", provider, threading.get_ident()))
        return real_usage(conn_, day, provider)

    monkeypatch.setattr(sched, "estimate_requests", spy_estimate)
    monkeypatch.setattr(sched.db, "get_api_usage", spy_usage)
    _stub_lane_collection(sched, monkeypatch)

    _run_channels(
        sched,
        _street_cfg(max_concurrent_channels=3),
        conn,
        city,
        ["gsv", "gsv_streets", "mapillary", "mapillary_streets"],
    )

    assert {ident for _kind, _provider, ident in calls} == {main_thread}
    assert [provider for kind, provider, _ in calls if kind == "usage"] == [
        "gsv",
        "gsv_streets",
        "mapillary",
        "mapillary_streets",
    ], "the ledger is read once per channel, in submit order, on one thread"


def test_a_citys_lanes_drain_before_the_next_city_is_priced(conn, monkeypatch):
    """The city is the join point, and two properties depend on it.

    Paired snapshots: every channel of a city shares one run date, which only
    holds while the city loop stays sequential (Shape A). And budget ordering:
    the next city is priced against a ledger the previous city has finished
    writing to, rather than one still being written.
    """
    from streetscape_metadata_tracker import scheduler as sched

    for name in ("Alpha", "Beta"):
        _register(conn, name, width=1000, height=1000, step=20)
    db.assign_schedule(conn, 90)
    conn.execute("UPDATE schedule_state SET last_success_at = NULL")
    conn.commit()

    log = _stub_lane_collection(sched, monkeypatch)
    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)

    sched.cmd_run_due(
        _street_cfg(max_concurrent_channels=3, publish_enabled=False), today=date(2026, 7, 2)
    )

    order = log.cities()
    assert len(order) == 2, "both cities should have been collected"
    first, second = order
    boundary = max(seq for _k, city_id, _p, seq in log.events if city_id == first)
    assert all(seq > boundary for _k, city_id, _p, seq in log.events if city_id == second), (
        "no channel of the second city may start before the first city is quiet"
    )


def test_knob_1_is_the_default_and_runs_the_channels_inline_and_in_order(
    conn, monkeypatch, tmp_path
):
    """The default must be the pre-#240 behaviour, to the thread.

    Not "a pool of size 1": inline on the calling thread. That is what makes the
    default byte-equivalent, and it is what lets anything substituting
    _run_one_city keep using the catalog handle — every existing test in this
    file depends on both.
    """
    from streetscape_metadata_tracker import scheduler as sched

    assert SchedulerConfig().max_concurrent_channels == 1
    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text("[schedule]\ncycle_days = 90\n")
    assert load_scheduler_config(str(cfg_path)).max_concurrent_channels == 1

    city = _lane_city(conn)
    threads = set()
    log = _stub_lane_collection(
        sched, monkeypatch, gate=lambda city_id, provider: threads.add(threading.get_ident())
    )

    attempted, succeeded, _skipped = _run_channels(
        sched, _street_cfg(), conn, city, ["gsv", "gsv_streets", "mapillary", "mapillary_streets"]
    )

    assert (attempted, succeeded) == (4, 4)
    assert threads == {threading.get_ident()}, "at one lane the channel body runs inline"
    assert log.peak_in_flight() == 1, "nothing overlaps at the default"
    assert [e[0] for e in log.events] == ["start", "end"] * 4
    assert log.starts() == ["gsv", "gsv_streets", "mapillary", "mapillary_streets"]


@pytest.mark.parametrize("value", ["0", "-2", "1.5", '"three"', "true"])
def test_max_concurrent_channels_rejects_a_nonsense_value_and_falls_back_to_1(
    tmp_path, value, caplog
):
    """Warn and fall back, never raise: a load-time error over one key of one
    section takes down every subcommand, including backup-status and
    restore-backup — the handles an operator needs during an incident.

    ``true`` is in the list because TOML booleans are Python ints, so a bare
    isinstance check would accept it as one lane and read as if it had been
    honoured.
    """
    import logging

    cfg_path = tmp_path / "s.toml"
    cfg_path.write_text(f"[schedule]\nmax_concurrent_channels = {value}\n")

    with caplog.at_level(logging.WARNING):
        cfg = load_scheduler_config(str(cfg_path))

    assert cfg.max_concurrent_channels == 1
    assert "max_concurrent_channels" in caplog.text


# ── The shared census cache, at the scheduler seam (issue #290) ────────────


def _stamp_census_cache(city, provider, *, fetched_by, age_days=0):
    """Write the marker `census_cache_probe` reads. No parts: the probe is
    deliberately marker-only, so this is exactly what production hands it."""
    from streetscape_metadata_tracker.checkpointing import census_cache_path_for, frozen_bbox
    from tests.conftest import stamp_census_cache

    return stamp_census_cache(
        census_cache_path_for(provider, city.city_id, frozen_bbox(city)),
        provider,
        fetched_by=fetched_by,
        age_days=age_days,
        api_requests_total=41,
    )


def test_a_cached_census_prices_a_channel_at_zero(conn):
    """
    The gates this feeds are `est > budget` and `used + est > budget`. Without
    this the CHEAPEST channel of the night — a road walk whose census the grid
    run bought minutes earlier — is exactly the one a nearly-spent budget
    defers, and the pairing the cache exists to exploit never happens on the
    nights it helps most.
    """
    from streetscape_metadata_tracker.scheduler import _channel_estimate

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = SchedulerConfig(providers={"mapillary_streets": ProviderConfig()})

    assert _channel_estimate(cfg, city, "mapillary_streets", conn) > 0
    _stamp_census_cache(city, "mapillary", fetched_by="mapillary")
    assert _channel_estimate(cfg, city, "mapillary_streets", conn) == 0


def test_only_the_census_channels_read_the_cache(conn):
    """
    gsv and gsv_streets query per point; there is no census to share, so an
    entry for the same city must not silently price them at zero.
    """
    from streetscape_metadata_tracker.scheduler import _channel_estimate

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = SchedulerConfig(providers={p: ProviderConfig() for p in ("gsv", "gsv_streets")})
    _stamp_census_cache(city, "mapillary", fetched_by="mapillary")

    assert _channel_estimate(cfg, city, "gsv", conn) > 0
    assert _channel_estimate(cfg, city, "gsv_streets", conn) > 0


def test_both_census_channel_pairs_read_their_providers_entry(conn):
    """
    The channel -> provider mapping is the whole point: 'mapillary' and
    'mapillary_streets' are different ledgers reading ONE observation, and
    since #258 'kartaview' and 'kartaview_streets' are the same pair over the
    radius sweep.

    Directionality is asserted BOTH ways for KartaView, because production has
    now done it both ways round: the first KartaView walk (Krabi, 2026-08-31)
    paid the sweep itself and stamped `fetched_by: kartaview_streets`, which is
    the entry the next grid run reads for free. The cache keys on the PROVIDER
    and merely records who paid — a channel-keyed entry would reuse nothing,
    silently, which is the failure this pins.
    """
    from streetscape_metadata_tracker.scheduler import _channel_estimate

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    channels = ("mapillary", "mapillary_streets", "kartaview", "kartaview_streets")
    cfg = SchedulerConfig(providers={p: ProviderConfig() for p in channels})

    _stamp_census_cache(city, "mapillary", fetched_by="mapillary_streets")
    assert _channel_estimate(cfg, city, "mapillary", conn) == 0
    assert _channel_estimate(cfg, city, "mapillary_streets", conn) == 0
    assert _channel_estimate(cfg, city, "kartaview", conn) > 0, "different provider, own entry"
    assert _channel_estimate(cfg, city, "kartaview_streets", conn) > 0

    # The paired night, in the order the scheduler actually launches them: the
    # grid run pays, and the walk ranked immediately after it prices at 0.
    _stamp_census_cache(city, "kartaview", fetched_by="kartaview")
    assert _channel_estimate(cfg, city, "kartaview", conn) == 0
    assert _channel_estimate(cfg, city, "kartaview_streets", conn) == 0

    # And the reverse, which is how the seed city was actually collected.
    _stamp_census_cache(city, "kartaview", fetched_by="kartaview_streets")
    assert _channel_estimate(cfg, city, "kartaview", conn) == 0
    assert _channel_estimate(cfg, city, "kartaview_streets", conn) == 0


def test_an_expired_entry_prices_the_channel_at_full_cost(conn):
    """The window is what keeps a fortnight-old census out of a snapshot dated
    today, so it has to be priced as the fetch it will actually become."""
    from streetscape_metadata_tracker.scheduler import _channel_estimate

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = SchedulerConfig(providers={"mapillary_streets": ProviderConfig()})

    _stamp_census_cache(city, "mapillary", fetched_by="mapillary", age_days=9)
    assert _channel_estimate(cfg, city, "mapillary_streets", conn) > 0


def test_an_entry_that_would_expire_during_the_batch_is_priced_as_a_fetch(conn):
    """
    The probe runs at slate time and the child loads the entry up to
    max_batch_hours later. An entry the loader would refuse by then must not be
    priced at zero: the child would fetch at full cost with the budget gate
    already passed and no in-child request cap.
    """
    from streetscape_metadata_tracker.scheduler import _channel_estimate

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    # 6.8 days old: inside the 7-day consumer window, but not by a 10-hour batch.
    _stamp_census_cache(city, "mapillary", fetched_by="mapillary", age_days=6.8)

    loose = SchedulerConfig(providers={"mapillary_streets": ProviderConfig()}, max_batch_hours=1)
    assert _channel_estimate(loose, city, "mapillary_streets", conn) == 0
    tight = SchedulerConfig(providers={"mapillary_streets": ProviderConfig()}, max_batch_hours=10)
    assert _channel_estimate(tight, city, "mapillary_streets", conn) > 0


def test_a_cached_census_does_not_collapse_the_child_timeout(conn):
    """
    `estimate_requests` stays cache-BLIND on purpose, and this is why: it is
    also the input to the timeout derivations, and a 0 there would time a child
    against the flat floor. A reuse is fast, but a cache entry the collector
    then rejects means the child fetches for real — and a SIGKILL costs the
    requests already spent AND a consecutive_failure.
    """
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    cid = _register(conn, "Metropolis", width=40000, height=40000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = SchedulerConfig(
        city_timeout_minutes=1, providers={"mapillary": ProviderConfig(max_requests_per_minute=60)}
    )
    before = city_timeout_seconds(cfg, city, "mapillary", conn=conn)
    _stamp_census_cache(city, "mapillary", fetched_by="mapillary_streets")

    assert city_timeout_seconds(cfg, city, "mapillary", conn=conn) == before
    assert before > cfg.city_timeout_minutes * 60, "the derivation, not the floor"


def test_the_dry_run_names_a_cached_census(conn, monkeypatch, tmp_path, capsys):
    """
    A dry run has to price what the night will ACTUALLY spend. Reading the raw
    estimate would show an over-budget deferral for a channel the real run
    launches for nothing.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    _stamp_census_cache(city, "mapillary", fetched_by="mapillary")
    cfg = SchedulerConfig(
        data_dir=str(tmp_path),
        db_path=str(tmp_path / "x.db"),
        backup_dir=str(tmp_path / "backups"),
        publish_enabled=False,
        providers={
            "mapillary": ProviderConfig(enabled=True),
            "mapillary_streets": ProviderConfig(enabled=True),
        },
    )

    assert sched.cmd_run_due(cfg, dry_run=True, today=date(2026, 7, 2)) == 0
    out = capsys.readouterr().out
    assert "cached census from mapillary" in out
    assert re.search(r"mapillary_streets\s+~\s*0 req", out), out


def test_the_tail_prunes_the_cache_and_says_how_many(conn, monkeypatch, tmp_path, caplog):
    """
    The cache is bounded by this and by nothing else: an entry is written for
    every census the night fetched and is not overwritten until that city comes
    round again, ~80 days later. In the tail beside the backup and the publish,
    where #167's rule is that no housekeeping step may cost the night's
    visibility.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    fresh = _stamp_census_cache(city, "mapillary", fetched_by="mapillary")
    stale = _stamp_census_cache(city, "kartaview", fetched_by="kartaview", age_days=9)
    cfg = SchedulerConfig(
        data_dir=str(tmp_path), backup_dir=str(tmp_path / "backups"), publish_enabled=False
    )

    with caplog.at_level("INFO"):
        sched._finish_batch(cfg, conn, "summary", succeeded=1, attempted=1, today=date(2026, 7, 2))

    assert os.path.isdir(fresh)
    assert not os.path.exists(stale)
    assert "Pruned 1 expired cached census" in caplog.text


def test_the_tail_records_the_cgroup_memory_peak(conn, monkeypatch, tmp_path, caplog):
    """
    How close the night came to `MemoryHigh` (issue #305).

    Both destinations are asserted because they answer different questions and
    only one of them is retrospective. The [alerts] email carries the SUMMARY,
    so the append is what an operator reads on the night it mattered; the LOG
    line is what `grep 'cgroup peak'` finds a week later, and it is not
    redundant with the append — cmd_run_due emits its "Done: ..." line before
    _finish_batch runs, so a summary-only append never reaches the scheduler log
    on a healthy night.

    Read after the aggregate rebuild rather than beside the elapsed-time figure:
    on a big-census night the tail, not the city loop, sets the peak (#157).
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(
        sched.cgroup_memory,
        "describe_cgroup_memory",
        lambda: "cgroup peak 18.88 GiB of 40 GiB MemoryHigh (47%)",
    )
    published = {}

    def fake_publish(cfg, context, **_kw):
        published["context"] = context
        return 0

    monkeypatch.setattr(sched, "_publish", fake_publish)
    cfg = SchedulerConfig(
        data_dir=str(tmp_path), backup_dir=str(tmp_path / "backups"), publish_enabled=True
    )

    with caplog.at_level("INFO"):
        sched._finish_batch(cfg, conn, "summary", succeeded=1, attempted=1, today=date(2026, 7, 2))

    assert "cgroup peak 18.88 GiB of 40 GiB MemoryHigh (47%)" in caplog.text
    assert published["context"] == "summary; cgroup peak 18.88 GiB of 40 GiB MemoryHigh (47%)"


def test_the_cgroup_peak_is_read_after_the_aggregate_rebuild(conn, monkeypatch, tmp_path):
    """
    Ordering, which is the reason the call sits in `_finish_batch` at all.

    On a big-census night the tail and not the city loop sets the peak (#157):
    `generate_aggregate_v2` is the heaviest step either side of it, and a reading
    taken before it would quote the city loop's number and miss the actual high
    water mark by whatever the rebuild adds.

    Untested, that argument is a comment. Both other tail tests here patch the
    reader and assert on the summary, which passes identically with the call
    moved to the top of the function -- so this pins the sequence rather than the
    output.
    """
    from streetscape_metadata_tracker import scheduler as sched

    order = []
    monkeypatch.setattr(
        sched, "generate_aggregate_v2", lambda c, d: order.append("aggregate") or {}
    )
    monkeypatch.setattr(
        sched.cgroup_memory,
        "describe_cgroup_memory",
        lambda: (order.append("cgroup peak"), "cgroup peak 1.00 GiB (no cgroup memory cap)")[1],
    )
    monkeypatch.setattr(sched, "_publish", lambda cfg, context, **_kw: 0)
    cfg = SchedulerConfig(
        data_dir=str(tmp_path), backup_dir=str(tmp_path / "backups"), publish_enabled=True
    )

    sched._finish_batch(cfg, conn, "summary", succeeded=1, attempted=1, today=date(2026, 7, 2))

    assert order == ["aggregate", "cgroup peak"], (
        "the peak must be read AFTER the aggregate rebuild, which is what makes "
        "it the whole night's high-water mark rather than the city loop's"
    )


def test_the_tail_says_nothing_when_the_cgroup_cannot_be_read(conn, monkeypatch, tmp_path):
    """
    A host without cgroup v2 (or a kernel before 5.19, which has no
    `memory.peak`) must add nothing at all rather than a placeholder. The
    summary is already dense and is what the alert email carries, so a line
    saying the number is unknown costs an operator a read and tells them
    nothing — and a zero would read as a night with enormous headroom, which is
    the conclusion #305 exists to stop anyone drawing without evidence.
    """
    from streetscape_metadata_tracker import scheduler as sched

    monkeypatch.setattr(sched.cgroup_memory, "describe_cgroup_memory", lambda: None)
    published = {}

    def fake_publish(cfg, context, **_kw):
        published["context"] = context
        return 0

    monkeypatch.setattr(sched, "_publish", fake_publish)
    cfg = SchedulerConfig(
        data_dir=str(tmp_path), backup_dir=str(tmp_path / "backups"), publish_enabled=True
    )

    sched._finish_batch(cfg, conn, "summary", succeeded=1, attempted=1, today=date(2026, 7, 2))

    assert published["context"] == "summary"


def test_the_tail_survives_a_broken_cache_directory(conn, monkeypatch, tmp_path):
    """
    #167's posture: the prune is housekeeping, and the publish and the alert
    come after it. A filesystem it cannot read must cost a log line, never the
    night's visibility.
    """
    from streetscape_metadata_tracker import scheduler as sched

    def refuse(*a, **k):
        raise PermissionError("nope")

    monkeypatch.setattr(sched.os, "listdir", refuse)
    cfg = SchedulerConfig(
        data_dir=str(tmp_path), backup_dir=str(tmp_path / "backups"), publish_enabled=False
    )
    assert sched._finish_batch(
        cfg, conn, "summary", succeeded=1, attempted=1, today=date(2026, 7, 2)
    ) in (0, 1)


def test_a_free_cached_walk_on_a_spent_budget_is_launched_without_a_cap(conn):
    """A cap of 0 must never reach a child, and `is not None` let it.

    The child's positive_int refuses 0 at parse time -- correctly, since a cap
    of 0 stops a crawl before it commits anything and then tells the operator to
    re-run -- so emitting it turns the launch into argparse exit 2, a real
    consecutive_failure rather than the budget deferral it resembles.

    The path is not exotic and it WORKED before this feature: the launch floor
    is gated on `est > 0`, and `est == 0` is the cached-census case (#290). So a
    night whose budget is exactly spent, launching a walk whose census its grid
    sibling already paid for, reaches a launch with `remaining == 0` on a
    channel about to spend nothing. #274's review already established that this
    walk must launch -- it is the one free collection of the night -- so the
    flag is omitted rather than the launch refused.

    Asserted on all four (channel, flag) pairs, since the same two lines were
    written at four sites and the bug was at all of them.
    """
    from streetscape_metadata_tracker.scheduler import _request_cap_args, _street_collect_cmd

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    today = date(2026, 7, 1)

    for channel, flag in (
        ("mapillary_streets", "--mapillary-max-requests"),
        ("kartaview_streets", "--kartaview-max-requests"),
    ):
        for cap in (0, -1):
            cmd = _street_collect_cmd(_sweep_cfg(), city, today, channel, 8, 9_000, cap)
            assert flag not in cmd, f"{channel} got {flag} {cap}, which argparse refuses"

    # The grid builders reach the same helper; asserted there rather than
    # through a subprocess capture, since what is under test is the condition
    # and all four sites now share exactly one copy of it.
    for flag in ("--mapillary-max-requests", "--kartaview-max-requests"):
        assert _request_cap_args(flag, 0) == []
        assert _request_cap_args(flag, -1) == []
        assert _request_cap_args(flag, None) == []
        # ...and a real cap still travels, so the guard cannot be "omit always".
        assert _request_cap_args(flag, 1) == [flag, "1"]


def test_each_tile_census_prices_its_launch_floor_from_its_own_retry_budget(monkeypatch):
    """Both are 5 today, which is what makes a shared constant latent rather
    than wrong -- and exactly how it would survive until one provider's retry
    budget was retuned and the other's floor silently followed it.

    WHICH IS WHY THIS RETUNES ONE. Asserting `launch_floor ==
    download_panoramax.TILE_MAX_TRIES` is satisfied by ANY wiring while both
    constants read 5: the row was written with Mapillary's constant once, and
    this test -- named for that defect -- passed with it in place, as did the
    other 2,301. Moving one provider's number and watching only that
    provider's floor follow is the only form of this that can fail, and it
    works only because the row resolves the module attribute when it is built
    rather than freezing an alias at import.
    """
    from streetscape_metadata_tracker import download_mapillary, download_panoramax
    from streetscape_metadata_tracker.scheduler import _crawl_pricing

    assert _crawl_pricing("mapillary").launch_floor == download_mapillary.TILE_MAX_TRIES
    assert _crawl_pricing("panoramax").launch_floor == download_panoramax.TILE_MAX_TRIES

    monkeypatch.setattr(download_panoramax, "TILE_MAX_TRIES", 7)
    assert _crawl_pricing("panoramax").launch_floor == 7, "reads Panoramax's own constant"
    assert _crawl_pricing("mapillary").launch_floor == download_mapillary.TILE_MAX_TRIES, (
        "and Mapillary's floor does not follow it"
    )

    monkeypatch.setattr(download_mapillary, "TILE_MAX_TRIES", 9)
    assert _crawl_pricing("mapillary").launch_floor == 9
    assert _crawl_pricing("panoramax").launch_floor == 7


def test_each_tile_census_prices_its_pace_from_its_own_default_rate(monkeypatch):
    """The other half of the row, and the half with a LIVE difference.

    Panoramax paces at half Mapillary's rate on purpose -- nobody has asked the
    forum what the instance will tolerate, so the default is deliberately
    conservative (#316). A row wired to Mapillary's 60 would hand the eventual
    launch arm twice the pace that decision chose, and `default_rate` is only
    read when the channel has no `[providers.*]` block, which is exactly the
    state a newly wired provider is in.
    """
    from streetscape_metadata_tracker import download_mapillary, download_panoramax
    from streetscape_metadata_tracker.scheduler import _crawl_pricing

    assert (
        download_panoramax.DEFAULT_TILE_REQUESTS_PER_MINUTE
        != download_mapillary.DEFAULT_TILE_REQUESTS_PER_MINUTE
    ), "the two defaults must differ or this test pins nothing"
    assert (
        _crawl_pricing("panoramax").default_rate
        == download_panoramax.DEFAULT_TILE_REQUESTS_PER_MINUTE
    )
    assert (
        _crawl_pricing("mapillary").default_rate
        == download_mapillary.DEFAULT_TILE_REQUESTS_PER_MINUTE
    )

    monkeypatch.setattr(download_panoramax, "DEFAULT_TILE_REQUESTS_PER_MINUTE", 17)
    assert _crawl_pricing("panoramax").default_rate == 17
    assert (
        _crawl_pricing("mapillary").default_rate
        == download_mapillary.DEFAULT_TILE_REQUESTS_PER_MINUTE
    )


# ---------------------------------------------------------------------------
# The breaker re-checks on a cooldown, and names what it stranded (issue #341)
#
# Before #341 a refusal latched for the whole night. Two Overpass refusals
# (2026-09-13, 09-15) each cleared within about an hour and stranded 20 cities
# between them: every skipped city's GSV grid run had succeeded, so it left the
# night with a grid snapshot and no walk, not gsv-due again for ~83 days, and
# nothing counted it as a failure. These pin the four changes: a spaced,
# capped, fail-closed re-check that resumes street channels the same night; a
# latch that never re-checks a host with no positive reset test; a skip that
# spares a walk whose network is already frozen; and a Done line + alert that
# name the stranded cities.
# ---------------------------------------------------------------------------


def _recovering_probe(answers):
    """A re-check that answers the given sequence, then keeps answering the last."""
    answers = list(answers)
    calls = []

    def probe():
        calls.append(1)
        return answers.pop(0) if len(answers) > 1 else answers[0]

    probe.calls = calls
    return probe


def _drive_night(monkeypatch, conn, cfg, run_one, today=date(2026, 7, 2), published=None):
    """_run_loop_with, but returning the alert and the log-visible summary too.

    ``published`` collects the tail's steps, for a test that asserts it ran.
    """
    from streetscape_metadata_tracker import scheduler as sched

    alerts = []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            run_one(city, provider)
        ),
    )
    _stub_tail(monkeypatch, sched, conn, [] if published is None else published)
    monkeypatch.setattr(
        sched, "send_alert", lambda cfg, subject, body: alerts.append((subject, body))
    )
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")
    rc = sched.cmd_run_due(cfg, today=today)
    return rc, alerts


def test_the_recheck_constants_are_the_documented_ones():
    """45 min sits inside the ~1 h both measured Overpass refusals took to clear;
    4 re-checks bound a night to the first three hours after a trip. Changing
    either is a pacing decision (CLAUDE.md's READ THIS FIRST), not a tune-up."""
    assert _sched.HOST_RECHECK_COOLDOWN_S == 45 * 60
    assert _sched.HOST_RECHECKS_PER_NIGHT == 4


def test_only_overpass_has_a_reset_test():
    """A host with no entry keeps the original all-night latch. That is the
    deliberate answer for Mapillary's tile CDN (a block lasts ~24 h and
    re-probing it is the retry hazard the forum warned about) and for
    KartaView and Panoramax, for which no positive reset signal has been
    measured. Adding one is a decision to record in HOST_RECHECKS' comment."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS, overpass_serving

    assert set(_sched.HOST_RECHECKS) == {HOST_OVERPASS}
    # Pinned to the fail-CLOSED predicate, never to the fail-open pre-flight.
    # (conftest swaps the entry for the suite, so compare against the saved
    # original rather than the live dict.)
    assert _REAL_HOST_RECHECKS[HOST_OVERPASS] is overpass_serving


def test_a_refusal_that_clears_inside_the_cooldown_resumes_street_channels_the_same_night(
    conn, monkeypatch, caplog
):
    """The headline behaviour. Cooldown 0 so every ask re-checks; the probe says
    'not yet' twice and then 'serving'. Channels run gsv, gsv_streets,
    mapillary, mapillary_streets per city, so the sequence of re-checks is
    fully determined by the launch order."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    probe = _recovering_probe([False, False, True])
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, probe)

    for name in ("Alpha", "Beta", "Gamma"):
        _register(conn, name, width=1000, height=1000, step=20)

    ran = []
    tripped = []

    def run_one(city, provider):
        ran.append((city.city_id.split("--")[0], provider))
        if provider == "gsv_streets" and not tripped:
            tripped.append(city.city_id)
            return _blocked_outcome(HOST_OVERPASS)
        return True

    with caplog.at_level(logging.INFO):
        rc, alerts = _drive_night(
            monkeypatch,
            conn,
            _street_cfg(
                publish_enabled=False, alerts=AlertConfig(enabled=True, failure_threshold=99)
            ),
            run_one,
        )

    assert ran == [
        ("alpha", "gsv"),
        ("alpha", "gsv_streets"),  # the refusal: trips the breaker
        ("alpha", "mapillary"),
        # alpha/mapillary_streets: re-check 1 -> not serving -> skipped
        ("beta", "gsv"),
        # beta/gsv_streets: re-check 2 -> not serving -> skipped
        ("beta", "mapillary"),
        ("beta", "mapillary_streets"),  # re-check 3 -> serving -> resumed
        ("gamma", "gsv"),
        ("gamma", "gsv_streets"),  # no longer latched: no further re-check
        ("gamma", "mapillary"),
        ("gamma", "mapillary_streets"),
        # The end-of-night retry (issue #380) walks the three the host cost,
        # in the night's order, with no further re-check.
        ("alpha", "gsv_streets"),
        ("alpha", "mapillary_streets"),
        ("beta", "gsv_streets"),
    ]
    assert len(probe.calls) == 3, "one request per re-check, none once recovered"

    # The night is still unhealthy -- a refusal cost it launches and stranded
    # cities -- but the subject says the host recovered rather than that it is
    # unavailable, since the operator's next move differs (nothing to wait out).
    assert rc == 1
    ((subject, body),) = alerts
    assert "UNAVAILABLE" not in subject
    assert "1 host(s) REFUSED then recovered" in subject
    assert "resumed from the re-check that cleared it" in body
    done = [r.message for r in caplog.records if r.message.startswith("Done: ")]
    assert done and "refused this host then recovered on re-check" in done[0]
    assert "2 launch(es) skipped while latched" in done[0]


def test_the_reset_test_is_fail_closed_at_the_breaker(monkeypatch):
    """A probe that raises, or answers anything falsy, keeps the host latched
    and still spends its re-check slot -- an exception is not a reason to ask
    again sooner."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    def boom():
        raise RuntimeError("DNS exploded")

    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, boom)
    breaker = _sched.HostBreaker(cooldown_s=0, max_rechecks=2)
    breaker.trip(HOST_OVERPASS)
    assert breaker.blocking((HOST_OVERPASS,)) == {HOST_OVERPASS}
    assert breaker.rechecks[HOST_OVERPASS] == 1
    assert breaker.latched == {HOST_OVERPASS}
    assert breaker.recovered == set()


def test_rechecks_are_single_spaced_and_capped(monkeypatch):
    """Pinned against a hand-driven clock: nothing is asked before the cooldown
    has elapsed since the trip or the last failed re-check, each due ask is
    exactly one probe call, and after the cap nothing is ever asked again --
    however far the clock moves and however many launches want the host."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    probe = _recovering_probe([False])
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, probe)
    now = {"t": 1000.0}
    breaker = _sched.HostBreaker(cooldown_s=100, max_rechecks=3, clock=lambda: now["t"])
    breaker.trip(HOST_OVERPASS)

    for t in (1000.0, 1050.0, 1099.9):
        now["t"] = t
        assert breaker.blocking((HOST_OVERPASS,)) == {HOST_OVERPASS}
        assert probe.calls == [], f"asked before the cooldown at t={t}"

    now["t"] = 1100.0
    breaker.blocking((HOST_OVERPASS,))
    assert len(probe.calls) == 1
    now["t"] = 1150.0
    breaker.blocking((HOST_OVERPASS,))
    assert len(probe.calls) == 1, "spaced from the LAST failed re-check, not the trip"
    now["t"] = 1200.0
    breaker.blocking((HOST_OVERPASS,))
    now["t"] = 1300.0
    breaker.blocking((HOST_OVERPASS,))
    assert len(probe.calls) == 3
    for t in (1400.0, 5000.0, 1e9):
        now["t"] = t
        assert breaker.blocking((HOST_OVERPASS,)) == {HOST_OVERPASS}
    assert len(probe.calls) == 3, "capped per night"
    assert breaker.rechecks[HOST_OVERPASS] == 3

    # A host nothing asks about is never probed, however latched: the
    # re-check is spent only when a launch actually wants the host.
    other = _sched.HostBreaker(cooldown_s=0, max_rechecks=3, clock=lambda: 0.0)
    other.trip(HOST_OVERPASS)
    other.blocking(())
    assert other.rechecks[HOST_OVERPASS] == 0


def test_a_host_with_no_reset_test_stays_latched_all_night(monkeypatch):
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    breaker = _sched.HostBreaker(cooldown_s=0, max_rechecks=99, clock=lambda: 1e12)
    breaker.trip(HOST_MAPILLARY_TILES)
    for _ in range(5):
        assert breaker.blocking((HOST_MAPILLARY_TILES,)) == {HOST_MAPILLARY_TILES}
    assert breaker.rechecks[HOST_MAPILLARY_TILES] == 0
    assert breaker.recovered == set()


def test_a_recovered_host_that_refuses_again_re_latches(monkeypatch):
    """Recovery is not amnesty: a later child refused by the same host trips it
    again, the trip count says so, and the re-check budget keeps counting."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, _recovering_probe([True]))
    breaker = _sched.HostBreaker(cooldown_s=0, max_rechecks=4)
    breaker.trip(HOST_OVERPASS)
    assert breaker.blocking((HOST_OVERPASS,)) == set()
    assert breaker.recovered == {HOST_OVERPASS}
    breaker.trip(HOST_OVERPASS)
    assert breaker.latched == {HOST_OVERPASS}
    assert breaker.recovered == set()
    assert breaker.trips[HOST_OVERPASS] == 2
    assert breaker == {HOST_OVERPASS}, "membership is monotone: refused tonight"


def test_a_walk_whose_network_is_frozen_is_not_skipped_by_a_latched_overpass(
    conn, monkeypatch, tmp_path, caplog
):
    """fetch_graph returns a frozen GraphML before it takes the Overpass lock or
    probes, so that walk is not an Overpass request and the breaker has no
    reason to skip it. Keyed on the channel's network_type."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS
    from streetscape_metadata_tracker.naming import network_cache_path

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    gamma = _register(conn, "Gamma", width=1000, height=1000, step=20)
    # Beta's drive network is frozen; Gamma has only an all_public one, which
    # says nothing about the 'drive' walk the channel is configured for.
    for cid, network_type in ((beta, "drive"), (gamma, "all_public")):
        path = network_cache_path(cid, str(tmp_path), network_type)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()

    ran = []

    def run_one(city, provider):
        ran.append((city.city_id.split("--")[0], provider))
        if provider == "gsv_streets" and city.city_id == alpha:
            return _blocked_outcome(HOST_OVERPASS)
        return True

    cfg = _street_cfg(publish_enabled=False, data_dir=str(tmp_path))
    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, cfg, run_one)

    walks = [(c, p) for c, p in ran if p.endswith("_streets")]
    assert walks == [
        ("alpha", "gsv_streets"),  # the refusal
        ("beta", "gsv_streets"),  # frozen: launched despite the latch
        ("beta", "mapillary_streets"),  # same network, same exemption
    ], walks
    assert "street network is already frozen" in caplog.text
    # Gamma's frozen all_public network does not stand in for the drive walk.
    assert ("gamma", "gsv_streets") not in ran


def test_the_frozen_exemption_relaxes_only_the_overpass_entry(conn, monkeypatch, tmp_path):
    """A Mapillary walk needs Overpass AND the tile CDN. A frozen network spares
    it the first; a latched tile CDN still skips it."""
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES, HOST_OVERPASS
    from streetscape_metadata_tracker.naming import network_cache_path

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    path = network_cache_path(beta, str(tmp_path), "drive")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()

    ran = []

    def run_one(city, provider):
        ran.append((city.city_id.split("--")[0], provider))
        if city.city_id == alpha and provider == "gsv_streets":
            return _blocked_outcome(HOST_OVERPASS)
        if city.city_id == alpha and provider == "mapillary":
            return _blocked_outcome(HOST_MAPILLARY_TILES)
        return True

    _drive_night(
        monkeypatch, conn, _street_cfg(publish_enabled=False, data_dir=str(tmp_path)), run_one
    )

    assert ("beta", "gsv_streets") in ran, "Overpass relaxed by the frozen network"
    assert ("beta", "mapillary_streets") not in ran, "the tile CDN is still latched"
    assert ("beta", "mapillary") not in ran


def test_the_done_line_counts_and_the_alert_names_the_stranded_cities(conn, monkeypatch, caplog):
    """Stranded = a walk a refused host cost the city (its own refused child, or
    a breaker skip) whose grid sibling landed tonight. 'host(s) UNAVAILABLE'
    was true on 09-13 and 09-15 and said nothing about the 4, then 16, cities
    with no route back for ~83 days."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    gamma = _register(conn, "Gamma", width=1000, height=1000, step=20)

    def run_one(city, provider):
        # Gamma's grid run fails, so Gamma stays gsv-due and is NOT stranded.
        if provider == "gsv" and city.city_id == gamma:
            return False
        if provider == "gsv_streets" and city.city_id == alpha:
            return _blocked_outcome(HOST_OVERPASS)
        return True

    cfg = SchedulerConfig(
        providers={
            "gsv": ProviderConfig(enabled=True, daily_request_budget=10_000_000),
            "gsv_streets": ProviderConfig(enabled=True, daily_request_budget=2_000_000),
        },
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=99),
    )
    with caplog.at_level(logging.INFO):
        rc, alerts = _drive_night(monkeypatch, conn, cfg, run_one)

    assert rc == 1
    done = [r.message for r in caplog.records if r.message.startswith("Done: ")]
    assert done and "2 city(ies) STRANDED un-walked" in done[0]
    ((subject, body),) = alerts
    assert "1 host(s) UNAVAILABLE" in subject, "never recovered: still latched"
    assert "2 city(ies) STRANDED un-walked" in subject
    assert f"{alpha} (gsv_streets)" in body
    assert f"{beta} (gsv_streets)" in body
    assert gamma not in body.split("came out of the night")[1], "its grid run failed; it stays due"
    # One pasteable command naming exactly the stranded pair, sorted, with no
    # --limit anywhere: the old `--limit N` advice walked the stalest-due queue
    # (issue #362). A config built in code has no file, so no --config either.
    assert _alert_commands(body) == [
        ["run-due", "--provider", "gsv_streets", "--city", alpha, "--city", beta]
    ]
    assert "~83 days" in body
    # The pairing rule names the night's own UTC date (_drive_night's today),
    # which is what _finish_batch must thread through (#376 review, F1).
    assert "started on 2026-07-02 (UTC)" in body
    # STRANDED lines are WARNINGs in the log, one per lost walk.
    stranded_lines = [
        r for r in caplog.records if "STRANDED" in r.message and r.levelno == logging.WARNING
    ]
    assert {r.message.split(" ")[0] for r in stranded_lines} == {alpha, beta}


def test_stranding_is_decided_after_the_city_drains(conn, monkeypatch):
    """With lanes the grid sibling may still be in flight when the walk is
    skipped, so the record is written once the city is quiet. Driven through
    _run_city_channels directly with the breaker pre-latched."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    city = _lane_city(conn)
    blocked = sched.HostBreaker()
    blocked.trip(HOST_OVERPASS)

    monkeypatch.setattr(sched, "_run_one_city", lambda cfg, c, today, provider="gsv", **kw: True)
    _run_channels(
        sched,
        _street_cfg(),
        conn,
        city,
        ["gsv", "gsv_streets", "mapillary", "mapillary_streets"],
        blocked_hosts=blocked,
    )

    assert blocked.stranded == {city.city_id: ["gsv_streets", "mapillary_streets"]}
    assert blocked.skipped[HOST_OVERPASS] == 2
    assert blocked.skipped_launches == 2


def test_a_busy_host_strands_a_city_exactly_like_a_refusal(conn, monkeypatch, caplog):
    """An exit-80 walk skip does not trip the breaker, but the city still leaves
    the night with a grid run and no walk. The lock's other holder is most
    often a hand prefreeze pass, or the chained one beside a hand-started night, which is
    what makes this the failure #341 is about, reached by the PR's own tool."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)

    def run_one(city, provider):
        if provider == "gsv_streets" and city.city_id == alpha:
            return _busy_outcome(HOST_OVERPASS)
        return True

    cfg = SchedulerConfig(
        providers={
            "gsv": ProviderConfig(enabled=True, daily_request_budget=10_000_000),
            "gsv_streets": ProviderConfig(enabled=True, daily_request_budget=2_000_000),
        },
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=99),
    )
    with caplog.at_level(logging.INFO):
        rc, alerts = _drive_night(monkeypatch, conn, cfg, run_one)

    assert rc == 1
    done = [r.message for r in caplog.records if r.message.startswith("Done: ")]
    assert done and "1 city(ies) STRANDED un-walked" in done[0]
    # Not "by the breaker": a busy host and a rejected argv strand a city too (#359).
    assert "by the breaker" not in done[0]
    ((subject, body),) = alerts
    assert "SKIPPED (host busy)" in subject
    assert "1 city(ies) STRANDED un-walked" in subject
    assert "UNAVAILABLE" not in subject, "a busy lock is not the provider refusing us"
    assert f"{alpha} (gsv_streets)" in body
    assert beta not in body.split("came out of the night")[1]
    assert "refused, throttled, moved or locally busy host" in body


# ---------------------------------------------------------------------------
# The end-of-night stranded-walk retry (issue #380)
#
# A night finishes in ~2-3 h of its 12 h window, and an Overpass refusal has
# cleared on a minutes-to-~1 h scale, yet once the loop passed a city nothing
# asked the breaker on its behalf again. These pin the pass that does: it
# walks exactly the stranded (city, walk) pairs, through the same breaker, on
# tonight's date; a recovery leaves `stranded` and is counted, a failure keeps
# the original entry; and its one extra try waits out the cooldown only when a
# re-check is left, the deadline has room, and no stop was asked for.
# ---------------------------------------------------------------------------


def _two_walk_cfg(**overrides):
    """gsv + gsv_streets only, so a night's walks are one channel per city."""
    return SchedulerConfig(
        providers={
            "gsv": ProviderConfig(enabled=True, daily_request_budget=10_000_000),
            "gsv_streets": ProviderConfig(enabled=True, daily_request_budget=2_000_000),
        },
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=99),
        **overrides,
    )


def _refuse_alpha_first_walk(alpha):
    """A run_one where Alpha's first walk is refused by Overpass and all else lands."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        if provider == "gsv_streets" and city.city_id == alpha and ran.count(ran[-1]) == 1:
            return _blocked_outcome(HOST_OVERPASS)
        return True

    return ran, run_one


def _record_waits(monkeypatch, stop_on_wait=False):
    """Replace the cooldown wait with a recorder; optionally a SIGTERM arrives in it."""
    waits = []

    def wait(stop, seconds):
        waits.append(seconds)
        if stop_on_wait:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(_sched, "_wait_out_recheck_cooldown", wait)
    return waits


def _done_line(caplog):
    done = [r.message for r in caplog.records if r.message.startswith("Done: ")]
    assert len(done) == 1
    return done[0]


def test_a_stranded_walk_whose_host_serves_again_is_recovered_the_same_night(
    conn, monkeypatch, caplog
):
    """Alpha's walk is refused, Beta's is skipped by a re-check that still says
    no; at the pass the re-check says serving, both walks run and land, leave
    `stranded`, and are counted -- so neither the Done line nor the alert
    reports a STRANDED city, and no recovery command is printed."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    probe = _recovering_probe([False, True])
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, probe)
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    ran, run_one = _refuse_alpha_first_walk(alpha)
    waits = _record_waits(monkeypatch)

    with caplog.at_level(logging.INFO):
        rc, alerts = _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    assert ran == [
        (alpha, "gsv"),
        (alpha, "gsv_streets"),  # refused: trips the breaker
        (beta, "gsv"),
        # beta/gsv_streets: re-check 1 says no -> skipped -> stranded
        (alpha, "gsv_streets"),  # the pass: re-check 2 says serving
        (beta, "gsv_streets"),
    ]
    # Every stranded walk landed, yet the refusal still cost the night
    # launches: unhealthy, alerting, named as recovered (CLAUDE.md's rule).
    assert rc == 1
    assert len(probe.calls) == 2
    assert waits == [], "nothing was left to wait for"
    done = _done_line(caplog)
    assert "STRANDED" not in done
    assert "4/4 runs succeeded across 2 cities" in done, "retries count as runs, not cities"
    assert "2 stranded walk(s) recovered by the end-of-night retry" in done
    ((subject, body),) = alerts
    assert "1 host(s) REFUSED then recovered" in subject
    assert "STRANDED" not in subject
    assert "came out of the night" not in body
    assert "2 stranded walk(s) were recovered by the end-of-night retry" in body
    assert _alert_commands(body) == []
    # Recorded as a success, so the walk is no longer due on its channel.
    for cid in (alpha, beta):
        row = conn.execute(
            "SELECT last_success_at FROM schedule_state WHERE city_id = ? AND provider = ?",
            (cid, "gsv_streets"),
        ).fetchone()
        assert row["last_success_at"] is not None, cid


def test_a_stranded_walk_still_refused_at_the_pass_keeps_its_entry(conn, monkeypatch, caplog):
    """The re-check never clears. The pass asks for both walks, asks once more
    while a re-check is left (at a cooldown of 0 the next one is already due,
    so there is nothing to wait for), and stops at the nightly cap of four
    re-checks. No child is launched, both original entries survive (never
    re-derived: the grid sibling is not in the retry's call), and the alert
    names both with its recovery command.

    The breaker skipped ONE launch (Beta's, in the loop); the pass's four
    re-asks are not launches and must not be counted as skips (PR #384
    review: this night used to report 5)."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    probe = _recovering_probe([False])
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, probe)
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    ran, run_one = _refuse_alpha_first_walk(alpha)
    waits = _record_waits(monkeypatch)

    with caplog.at_level(logging.INFO):
        _rc, alerts = _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    assert ran == [(alpha, "gsv"), (alpha, "gsv_streets"), (beta, "gsv")]
    # 1 in the loop (Beta's launch), 2 in the pass's first try, 1 after the
    # wait -- Beta's second ask finds the cap spent and probes nothing.
    assert len(probe.calls) == _sched.HOST_RECHECKS_PER_NIGHT == 4
    assert waits == [], "the next re-check was already due"
    done = _done_line(caplog)
    assert "2 city(ies) STRANDED un-walked" in done
    assert "1 launch(es) skipped while latched" in done
    assert "recovered by the end-of-night retry" not in done
    ((subject, body),) = alerts
    assert "2 city(ies) STRANDED un-walked" in subject
    assert f"{alpha} (gsv_streets)" in body and f"{beta} (gsv_streets)" in body
    assert "could not walk the host-stranded ones either" in body
    assert " 1 channel launch(es) were skipped in all" in body
    assert _alert_commands(body) == [
        ["run-due", "--provider", "gsv_streets", "--city", alpha, "--city", beta]
    ]


def test_the_pass_does_not_wait_when_the_deadline_cannot_hold_the_cooldown(
    conn, monkeypatch, caplog
):
    """A 45-min night under the real 45-min cooldown: the loop runs, the pass's
    first ask finds no re-check due, and waiting would outlast the batch
    deadline -- so there is no wait, no child, and the entry is kept."""
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    ran, run_one = _refuse_alpha_first_walk(alpha)
    waits = _record_waits(monkeypatch)

    with caplog.at_level(logging.INFO):
        _rc, alerts = _drive_night(monkeypatch, conn, _two_walk_cfg(max_batch_hours=0.75), run_one)

    assert waits == []
    assert ran == [(alpha, "gsv"), (alpha, "gsv_streets")]
    assert "the batch deadline is too close" in caplog.text
    assert "1 city(ies) STRANDED un-walked" in _done_line(caplog)
    ((_subject, body),) = alerts
    assert f"{alpha} (gsv_streets)" in body


def test_a_sigterm_during_the_pass_still_reaches_the_tail(conn, monkeypatch, caplog):
    """systemd's stop arrives while the pass waits out the cooldown. The wait
    returns at once, nothing further is launched, the loop returns its
    counters with the stop named, and the tail (aggregate, manifest, publish)
    still runs -- the #167 contract, extended over the new pass."""
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    ran, run_one = _refuse_alpha_first_walk(alpha)
    waits = _record_waits(monkeypatch, stop_on_wait=True)
    published = []

    with caplog.at_level(logging.INFO):
        _rc, alerts = _drive_night(
            monkeypatch,
            conn,
            _two_walk_cfg(),
            run_one,
            published=published,
        )

    assert len(waits) == 1
    assert ran == [(alpha, "gsv"), (alpha, "gsv_streets")]
    done = _done_line(caplog)
    assert f"stopped early ({_sched._STOP_REASON_SIGTERM})" in done
    assert "1 city(ies) STRANDED un-walked" in done
    assert "aggregate" in published and "manifest" in published
    ((_subject, body),) = alerts
    assert f"{alpha} (gsv_streets)" in body


def test_the_pass_spends_no_recheck_the_loop_already_spent(conn, monkeypatch):
    """At a cap of one, Beta's launch in the loop spends the night's only
    re-check. The pass asks the breaker, which probes nothing, and has no
    reason to wait: there is no second retry budget beside the breaker's."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setattr(_sched, "HOST_RECHECKS_PER_NIGHT", 1)
    probe = _recovering_probe([False])
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, probe)
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    _register(conn, "Beta", width=1000, height=1000, step=20)
    ran, run_one = _refuse_alpha_first_walk(alpha)
    waits = _record_waits(monkeypatch)

    _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    assert len(probe.calls) == 1, "the loop's one re-check, and none from the pass"
    assert waits == []
    assert [p for _, p in ran].count("gsv_streets") == 1


def test_the_retry_walks_on_tonights_run_date(conn, monkeypatch):
    """A recovered walk must carry its grid run's --run-date, or the pair is
    lost. Captured from the REAL argv (_run_one_city builds it), on a night
    dated in the past so any re-derived 'today' differs."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, _recovering_probe([True]))
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    walks = []

    def capture(cfg, cmd, timeout_s, city, provider, today):
        if provider == "gsv_streets":
            walks.append(cmd[cmd.index("--run-date") + 1])
            if len(walks) == 1:
                return _blocked_outcome(HOST_OVERPASS)
        return _sched.CollectionOutcome(True, "stubbed")

    monkeypatch.setattr(_sched, "_run_collection_subprocess", capture)
    monkeypatch.setattr(_sched, "_reconcile_orphaned_run", lambda *a, **k: True)
    _stub_tail(monkeypatch, _sched, conn, [])
    monkeypatch.setattr(_sched, "send_alert", lambda *a, **k: None)
    _sched.cmd_run_due(_two_walk_cfg(), today=date(2026, 7, 2))

    assert walks == ["2026-07-02", "2026-07-02"], "the refused walk, then its retry"
    row = conn.execute(
        "SELECT last_success_at FROM schedule_state WHERE city_id = ? AND provider = ?",
        (alpha, "gsv_streets"),
    ).fetchone()
    assert row["last_success_at"] is not None


def _busy_walk_night(monkeypatch, conn, caplog, busy_times):
    """Alpha's walk finds Overpass busy locally ``busy_times`` times, then lands;
    Beta's Mapillary grid is refused, so the night alerts regardless."""
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES, HOST_OVERPASS

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    walks = []

    def run_one(city, provider):
        if provider == "gsv_streets" and city.city_id == alpha:
            walks.append(provider)
            if len(walks) <= busy_times:
                return _busy_outcome(HOST_OVERPASS)
        if provider == "mapillary" and city.city_id == beta:
            return _blocked_outcome(HOST_MAPILLARY_TILES)
        return True

    cfg = _two_walk_cfg()
    cfg.providers["mapillary"] = ProviderConfig(enabled=True, daily_request_budget=40_000)
    with caplog.at_level(logging.INFO):
        _rc, alerts = _drive_night(monkeypatch, conn, cfg, run_one)
    ((subject, body),) = alerts
    return alpha, walks, _done_line(caplog), subject, body


def test_a_recovered_busy_strand_is_no_longer_reported_as_a_busy_skip(conn, monkeypatch, caplog):
    """Found by the #380 pass's own review: a walk stranded by a BUSY lock
    (exit 80) that the pass then lands must leave `busy_hosts`, or the email
    keeps saying its channel 'stays due' for a skip that is no longer
    outstanding. It is named instead as BUSY then recovered, with its host and
    count, mirroring a refusal that recovered."""
    alpha, walks, done, subject, body = _busy_walk_night(monkeypatch, conn, caplog, busy_times=1)

    assert walks == ["gsv_streets", "gsv_streets"], "busy in the loop, landed in the pass"
    assert "busy locally" not in done
    assert "SKIPPED (host busy)" not in subject
    assert "1 host(s) BUSY then recovered" in subject
    assert (
        "1 stranded walk(s) had been skipped because the Overpass API (overpass-api.de) "
        "was busy with another process on this machine" in body
    )
    # The busy paragraph, whose "they stay due" is what went stale. (The
    # Mapillary refusal's own paragraph rightly still says its channels do.)
    assert "another process on this machine held the lock" not in body
    assert "1 stranded walk(s) were recovered by the end-of-night retry" in body
    assert "1 of them had been skipped because the Overpass API" in body
    assert "STRANDED" not in subject


def test_a_night_whose_only_busy_strand_was_recovered_still_alerts(conn, monkeypatch):
    """With nothing else wrong and nothing outstanding, a busy strand the pass
    landed still makes the night unhealthy: another process held the lock and
    cost it a launch, most often the pre-freeze pass overrunning, and CLAUDE.md
    says a busy night alerts unconditionally and exits nonzero. Named as BUSY
    then recovered, never as a skip that stays due."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    walks = []

    def run_one(city, provider):
        if provider == "gsv_streets" and city.city_id == alpha:
            walks.append(provider)
            if len(walks) == 1:
                return _busy_outcome(HOST_OVERPASS)
        return True

    rc, alerts = _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    assert walks == ["gsv_streets", "gsv_streets"]
    assert rc == 1
    ((subject, body),) = alerts
    assert subject.startswith("1 host(s) BUSY then recovered on ")
    assert "failed collection" not in subject
    assert "1 stranded walk(s) had been skipped because the Overpass API" in body
    assert "locks/*.lock.owner" in body
    assert "stay due" not in body


def test_a_busy_strand_busy_again_at_the_pass_is_counted_once(conn, monkeypatch, caplog):
    """The lock is still held when the pass retries: the walk stays stranded
    and the busy paragraph counts ONE skipped channel, not the loop's and the
    retry's as two."""
    alpha, walks, done, subject, body = _busy_walk_night(monkeypatch, conn, caplog, busy_times=2)

    assert walks == ["gsv_streets", "gsv_streets"]
    assert "1 channel(s) skipped, the Overpass API (overpass-api.de) busy locally" in done
    assert "1 channel(s) SKIPPED (host busy)" in subject
    assert "1 city(ies) STRANDED un-walked" in subject
    assert f"{alpha} (gsv_streets)" in body
    assert "recovered by the end-of-night retry" not in body


def test_the_pass_restores_the_per_host_skip_count_and_retries_an_unlatched_walk(
    conn, monkeypatch, caplog
):
    """PR #384 review, finding 1, per host. Beta's loop skip is the night's one
    real skip. At the pass Alpha's ask is re-checked (still refusing) and
    skipped; Beta's ask is re-checked and clears -- and the recovery line must
    still say ONE launch was skipped, not count Alpha's re-ask. Alpha, no
    longer latched by anything, is then walked on the second try without a
    wait."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setitem(
        _sched.HOST_RECHECKS, HOST_OVERPASS, _recovering_probe([False, False, True])
    )
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    ran, run_one = _refuse_alpha_first_walk(alpha)
    waits = _record_waits(monkeypatch)

    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    assert "(1 launch(es) were skipped while it was latched)" in caplog.text
    assert [c for c, p in ran if p == "gsv_streets"] == [alpha, beta, alpha]
    assert waits == []
    done = _done_line(caplog)
    assert "1 launch(es) skipped while latched" in done
    assert "2 stranded walk(s) recovered by the end-of-night retry" in done


def test_the_pass_does_not_wait_for_a_walk_a_never_rechecked_host_still_holds(
    conn, monkeypatch, caplog
):
    """PR #384 review, finding 2. Alpha's Mapillary walk is refused by the tile
    CDN, which is never re-checked; Beta's grid fails and its walk is refused
    by Overpass, which is. Overpass having a re-check left is no reason to
    wait 45 min: Alpha's walk cannot launch however long the pass waits."""
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES, HOST_OVERPASS

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    waits = _record_waits(monkeypatch)
    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        if city.city_id == alpha and provider == "mapillary_streets":
            return _blocked_outcome(HOST_MAPILLARY_TILES)
        if city.city_id == beta and provider == "gsv":
            return False
        if city.city_id == beta and provider == "gsv_streets":
            return _blocked_outcome(HOST_OVERPASS)
        return True

    cfg = _street_cfg(publish_enabled=False, alerts=AlertConfig(enabled=True, failure_threshold=99))
    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, cfg, run_one)

    assert waits == []
    assert "still refuses them, so waiting cannot help" in caplog.text
    assert ran.count((alpha, "mapillary_streets")) == 1, "never launched again"
    assert "1 city(ies) STRANDED un-walked" in _done_line(caplog)


def test_the_pass_waits_until_the_next_recheck_not_a_flat_cooldown(conn, monkeypatch):
    """PR #384 review, finding 2. The breaker's next re-check is already
    under way from the trip, so the wait is what is LEFT of the cooldown --
    strictly less than it -- never the whole cooldown again."""
    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 600)
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    _ran, run_one = _refuse_alpha_first_walk(alpha)
    waits = _record_waits(monkeypatch)

    _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    assert len(waits) == 1
    assert 590 < waits[0] < 600


def test_the_wait_gate_leaves_room_for_a_childs_floor_timeout(conn, monkeypatch, caplog):
    """The gate is `wait + _MIN_PACED_LAUNCH_S`, not the wait alone: with
    3150 s of night left and a 2700 s wait, waiting would leave a retried
    child 450 s, under the 600 s fixed slack below which no paced child can
    launch (#373) -- though above the 300 s clamp floor the gate used to add,
    which is what the 450 s pins. (The 45-min night of the test above cannot
    see the floor term: 2700 is under 2700 + anything.)"""
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    _ran, run_one = _refuse_alpha_first_walk(alpha)
    waits = _record_waits(monkeypatch)

    with caplog.at_level(logging.INFO):
        _drive_night(
            monkeypatch,
            conn,
            _two_walk_cfg(max_batch_hours=(2700 + 450) / 3600),
            run_one,
        )

    assert waits == []
    assert "the batch deadline is too close" in caplog.text


def test_a_sigterm_during_the_last_retried_walk_is_reported(conn, monkeypatch, caplog):
    """PR #384 review, finding 3. The stop lands while the pass's only child
    runs; that walk lands and nothing is left to ask about, but the night was
    still stopped and the `Done:` line must say so, as the loop's own
    after-city check does (issue #206)."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, _recovering_probe([True]))
    _register(conn, "Alpha", width=1000, height=1000, step=20)
    stop = threading.Event()

    @contextlib.contextmanager
    def fake_stop_on_sigterm():
        yield stop

    monkeypatch.setattr(_sched, "_stop_on_sigterm", fake_stop_on_sigterm)
    walks = []

    def run_one(city, provider):
        if provider == "gsv_streets":
            walks.append(provider)
            if len(walks) == 1:
                return _blocked_outcome(HOST_OVERPASS)
            stop.set()  # systemd's stop, arriving mid-child
        return True

    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    done = _done_line(caplog)
    assert len(walks) == 2
    assert "1 stranded walk(s) recovered by the end-of-night retry" in done
    assert f"stopped early ({_sched._STOP_REASON_SIGTERM})" in done


def test_the_pass_reports_its_own_deadline_stop(conn, monkeypatch, caplog):
    """PR #384 review, finding 3. The loop worked through its whole due list,
    so it has no stop reason; the pass then finds the deadline too close to
    launch a child. That is a stop, and the `Done:` line must name it."""
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    clock = _WorkClock(per_unit_s=3400.0)
    monkeypatch.setattr(_sched.time, "monotonic", clock)
    _ran, refuse = _refuse_alpha_first_walk(alpha)

    def run_one(city, provider):
        outcome = refuse(city, provider)
        if provider == "gsv_streets":
            clock.work()  # the refusal leaves 200 s of a 1 h night
        return outcome

    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, _two_walk_cfg(max_batch_hours=1), run_one)

    done = _done_line(caplog)
    assert (
        "stopped early (batch deadline reached (1 h) during the end-of-night retry; "
        "1 stranded walk(s) not retried)" in done
    )


def test_a_cap_ended_night_whose_pass_is_stopped_reports_both(conn, monkeypatch, caplog):
    """PR #384 review, finding 3. The loop ends on the city cap, then the pass
    takes systemd's stop during its wait. `stop_reason or pass_stop` kept only
    the cap; both stopped something, so both are named."""
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    _register(conn, "Beta", width=1000, height=1000, step=20)
    _ran, run_one = _refuse_alpha_first_walk(alpha)
    _record_waits(monkeypatch, stop_on_wait=True)

    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, _two_walk_cfg(max_cities_per_day=1), run_one)

    assert f"stopped early (city cap reached (1); {_sched._STOP_REASON_SIGTERM})" in _done_line(
        caplog
    )


def test_the_pass_forwards_the_nights_argv_rejections(conn, monkeypatch, caplog):
    """#359 made `rejected_argv` a REQUIRED keyword of `_run_city_channels`.
    Without it the pass's call raised TypeError on every night with a
    stranded walk, which #167's handler turned into "stopped early
    (unexpected error)". Here the retried walk is itself rejected: the one
    rejection reaches the night's counter and the walk stays stranded."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, _recovering_probe([True]))
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    walks = []

    def run_one(city, provider):
        if provider == "gsv_streets":
            walks.append(provider)
            return _blocked_outcome(HOST_OVERPASS) if len(walks) == 1 else _rejected_outcome()
        return True

    with caplog.at_level(logging.INFO):
        _rc, alerts = _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    done = _done_line(caplog)
    assert len(walks) == 2, "refused in the loop, rejected at the pass"
    assert "unexpected error" not in done
    assert "1 launch(es) REJECTED by our own CLI (gsv_streets)" in done
    assert "1 city(ies) STRANDED un-walked" in done
    ((_subject, body),) = alerts
    assert body.count(f"{alpha} [gsv_streets]: exited 2") == 1


def test_an_argv_rejected_strand_is_never_retried(conn, monkeypatch, caplog):
    """Decision on #384 (option A): a walk stranded because our own CLI
    rejected its argv (exit 2, #359) is NOT retried by the pass. The failure
    is deterministic, so a retry would only waste a launch, record the same
    rejection twice and name the city twice in the alert. Even with Overpass
    serving and a re-check to spare, it stays stranded, counted and listed
    once."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, _recovering_probe([True]))
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    walks = []
    waits = _record_waits(monkeypatch)

    def run_one(city, provider):
        if provider == "gsv_streets":
            walks.append(provider)
            return _rejected_outcome()
        return True

    with caplog.at_level(logging.INFO):
        rc, alerts = _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    assert walks == ["gsv_streets"], "launched once, in the loop; never by the pass"
    assert waits == []
    assert rc == 1
    done = _done_line(caplog)
    assert "1 launch(es) REJECTED by our own CLI (gsv_streets)" in done
    assert "1 city(ies) STRANDED un-walked" in done
    assert "recovered by the end-of-night retry" not in done
    ((subject, body),) = alerts
    assert "1 launch(es) REJECTED by our own CLI" in subject
    assert "1 city(ies) STRANDED un-walked" in subject
    # Named once in the rejection list and once in the stranded list.
    assert body.count(f"{alpha} [gsv_streets]: exited 2") == 1
    assert body.count(f"{alpha} (gsv_streets)") == 1


def test_a_deadline_ended_night_names_the_deadline_once(conn, monkeypatch, caplog):
    """PR #384 final review, N1. The loop stops at the deadline with Beta
    unattempted, and the pass then meets the same deadline at its first walk.
    That is one stop, so the `Done:` line says "batch deadline reached" once."""
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    _register(conn, "Beta", width=1000, height=1000, step=20)
    clock = _WorkClock(per_unit_s=3400.0)
    monkeypatch.setattr(_sched.time, "monotonic", clock)
    _ran, refuse = _refuse_alpha_first_walk(alpha)

    def run_one(city, provider):
        outcome = refuse(city, provider)
        if city.city_id == alpha and provider == "gsv_streets":
            clock.work()  # 200 s of a 1 h night left: under the loop's start gate
        return outcome

    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, _two_walk_cfg(max_batch_hours=1), run_one)

    done = _done_line(caplog)
    assert "stopped early (batch deadline reached (1 h); 1 due cities not attempted)" in done
    assert done.count("batch deadline reached") == 1


def test_a_city_whose_grid_run_failed_is_never_retried(conn, monkeypatch):
    """Gamma's walk is lost to the latched host too, but its gsv grid failed,
    so it was never stranded: it stays gsv-due and re-pairs on its own. The
    pass walks what is STRANDED, not every walk the breaker cost the night --
    even with the host serving again."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setitem(
        _sched.HOST_RECHECKS, HOST_OVERPASS, _recovering_probe([False, False, True])
    )
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    gamma = _register(conn, "Gamma", width=1000, height=1000, step=20)
    ran, refuse_alpha = _refuse_alpha_first_walk(alpha)

    def run_one(city, provider):
        if provider == "gsv" and city.city_id == gamma:
            ran.append((city.city_id, provider))
            return False
        return refuse_alpha(city, provider)

    _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    walks = [cid for cid, p in ran if p == "gsv_streets"]
    assert walks == [alpha, alpha, beta], "Alpha refused, then the pass: Alpha, Beta"
    assert gamma not in walks


def _alert_commands(body):
    """Every recovery command the STRANDED paragraph prints, as argv lists with
    the interpreter prefix stripped (issue #362)."""
    prefix = ["python", "-m", "streetscape_metadata_tracker.scheduler"]
    out = []
    for line in body.splitlines():
        if line.startswith("python -m streetscape_metadata_tracker.scheduler "):
            argv = shlex.split(line)
            assert argv[:3] == prefix
            out.append(argv[3:])
    return out


def _dry_run_selection(cfg, argv, capsys, today=date(2026, 7, 2)):
    """Parse a printed command with the REAL parser, dry-run it, and return the
    {(city_id, channel)} pairs the night would launch.

    The dry run prints one `  {city_id} {channel} ~{est} req` line per slot
    inside the day cap, so the regex recovers exactly the launch set."""
    args = build_parser().parse_args(argv)
    assert args.command == "run-due"
    capsys.readouterr()  # discard whatever the night printed
    rc = _sched.cmd_run_due(
        cfg,
        dry_run=True,
        limit=args.limit,
        today=today,
        requested_providers=args.providers,
        requested_cities=args.cities,
    )
    assert rc == 0
    out = capsys.readouterr().out
    return {(m.group(1), m.group(2)) for m in re.finditer(r"^  (\S+)\s+(\S+)\s+~", out, re.M)}


def _gsv_walk_cfg(**overrides):
    return SchedulerConfig(
        providers={
            "gsv": ProviderConfig(enabled=True, daily_request_budget=10_000_000),
            "gsv_streets": ProviderConfig(enabled=True, daily_request_budget=2_000_000),
        },
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=99),
        **overrides,
    )


def test_the_stranded_alerts_command_selects_exactly_the_stranded_cities(conn, monkeypatch, capsys):
    """The acceptance test for #362. On 2026-09-22 none of 8 stranded cities
    was in the first 10 of any walk channel's queue, so `--limit N` walked
    other cities. Two never-collected decoys registered after the night sort
    AHEAD of the stranded pair on gsv_streets (NULL last_success_at, then
    city_id), the shape of prod's queue."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    wiggins = _register(conn, "Wiggins", width=1000, height=1000, step=20)
    williams = _register(conn, "Williams", width=1000, height=1000, step=20)

    def run_one(city, provider):
        if provider == "gsv_streets" and city.city_id == wiggins:
            return _blocked_outcome(HOST_OVERPASS)
        return True  # williams' walk is breaker-skipped, never launched

    cfg = _gsv_walk_cfg()
    _rc, ((_subject, body),) = _drive_night(monkeypatch, conn, cfg, run_one)

    aardvark = _register(conn, "Aardvark", width=1000, height=1000, step=20)
    bobcat = _register(conn, "Bobcat", width=1000, height=1000, step=20)

    # Control: the old advice really does walk the decoys, so this fixture's
    # queue has other cities at its head and the assertion below can fail.
    old_advice = _dry_run_selection(
        cfg, ["run-due", "--provider", "gsv_streets", "--limit", "2"], capsys
    )
    assert old_advice == {(aardvark, "gsv_streets"), (bobcat, "gsv_streets")}

    (command,) = _alert_commands(body)
    assert _dry_run_selection(cfg, command, capsys) == {
        (wiggins, "gsv_streets"),
        (williams, "gsv_streets"),
    }


def test_stranded_commands_are_grouped_by_the_exact_channel_set(conn, monkeypatch, capsys):
    """Alpha loses both walks; Beta loses only gsv_streets because its mapillary
    GRID failed, which leaves Beta un-attempted -- and so still DUE -- on
    mapillary_streets. One combined command would walk Beta there and pay a
    full census for an un-paired walk; one command per exact channel set
    names each city only where it was stranded."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)

    def run_one(city, provider):
        if provider == "gsv_streets" and city.city_id == alpha:
            return _blocked_outcome(HOST_OVERPASS)
        if provider == "mapillary" and city.city_id == beta:
            return False
        return True

    cfg = _street_cfg(publish_enabled=False, alerts=AlertConfig(enabled=True, failure_threshold=99))
    _rc, ((_subject, body),) = _drive_night(monkeypatch, conn, cfg, run_one)

    # The trap is real: Beta is still due on the walk it was NOT stranded on.
    still_due = db.get_due_cities(
        conn,
        today=date(2026, 7, 2),
        cycle_days=cfg.cycle_days,
        grace_days=cfg.grace_days,
        max_consecutive_failures=cfg.max_consecutive_failures,
        default_membership=True,
        provider="mapillary_streets",
    )
    assert beta in {c.city_id for c in still_due}

    commands = _alert_commands(body)
    assert commands == [
        ["run-due", "--provider", "gsv_streets", "--city", beta],
        ["run-due", "--provider", "gsv_streets,mapillary_streets", "--city", alpha],
    ]
    assert _dry_run_selection(cfg, commands[0], capsys) == {(beta, "gsv_streets")}
    assert _dry_run_selection(cfg, commands[1], capsys) == {
        (alpha, "gsv_streets"),
        (alpha, "mapillary_streets"),
    }


def test_the_stranded_command_reaches_an_opt_in_walk_channel(conn, monkeypatch, capsys):
    """`run-due --provider` takes opt-in channels (only assess-city refuses
    them), and --city honours membership rather than widening it: an
    un-enrolled city is never selected, stranded or not."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    cfg = SchedulerConfig(
        providers={
            "kartaview": ProviderConfig(enabled=True, daily_request_budget=200_000),
            "kartaview_streets": ProviderConfig(enabled=True, daily_request_budget=200_000),
        },
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=99),
    )
    bend = _register(conn, "Bend", width=1000, height=1000, step=20)
    for channel in ("kartaview", "kartaview_streets"):
        db.set_channel_membership(conn, bend, channel, True, cycle_days=cfg.cycle_days)

    def run_one(city, provider):
        if provider == "kartaview_streets":
            return _blocked_outcome(HOST_OVERPASS)
        return True

    _rc, ((_subject, body),) = _drive_night(monkeypatch, conn, cfg, run_one)

    aardvark = _register(conn, "Aardvark", width=1000, height=1000, step=20)
    db.set_channel_membership(conn, aardvark, "kartaview_streets", True, cycle_days=cfg.cycle_days)
    zebra = _register(conn, "Zebra", width=1000, height=1000, step=20)

    (command,) = _alert_commands(body)
    assert command == ["run-due", "--provider", "kartaview_streets", "--city", bend]
    assert _sched._select_providers(cfg, ["kartaview_streets"]) == ["kartaview_streets"]
    selected = _dry_run_selection(cfg, command, capsys)
    assert selected == {(bend, "kartaview_streets")}
    control = _dry_run_selection(
        cfg, ["run-due", "--provider", "kartaview_streets", "--limit", "1"], capsys
    )
    assert control == {(aardvark, "kartaview_streets")}
    assert zebra not in {c for c, _ in selected | control}


def test_the_stranded_command_carries_the_config_it_ran_under(
    conn, monkeypatch, tmp_path, data_dir, capsys
):
    """Prod runs `--config .../scheduler.makelab1.toml`, and the repo default
    diverges materially, so a command without it would run against the wrong
    catalog, budgets and publish settings.

    The config is loaded by a RELATIVE path from its own directory, so the
    stored path must be made absolute: a relative one would resolve against
    whatever directory the operator pastes the command in (#376 review, F2).
    The printed command is then parsed, its `--config` re-loaded, and dry-run
    under that config, so the round trip is end to end (#376 review, F5)."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    path = tmp_path / "prod.toml"
    path.write_text(
        f'[paths]\ndata_dir = "{data_dir}"\n\n'
        "[publish]\nenabled = false\n\n"
        "[alerts]\nenabled = true\nfailure_threshold = 99\n\n"
        "[providers.gsv]\nenabled = true\n\n"
        "[providers.gsv_streets]\nenabled = true\n"
    )
    monkeypatch.chdir(tmp_path)
    cfg = load_scheduler_config("prod.toml")
    assert Path(cfg.config_path).is_absolute()
    assert Path(cfg.config_path).resolve() == path.resolve()
    assert SchedulerConfig().config_path is None, "a config built in code names no file"

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)

    def run_one(city, provider):
        return _blocked_outcome(HOST_OVERPASS) if provider == "gsv_streets" else True

    _rc, ((_subject, body),) = _drive_night(monkeypatch, conn, cfg, run_one)

    (command,) = _alert_commands(body)
    assert command == [
        "--config",
        cfg.config_path,
        "run-due",
        "--provider",
        "gsv_streets",
        "--city",
        alpha,
    ]
    parsed = build_parser().parse_args(command)
    assert parsed.config == cfg.config_path
    # Pasted from another directory, the printed --config still loads the
    # same file, and dry-running under it selects exactly the stranded pair.
    monkeypatch.chdir(data_dir)
    reloaded = load_scheduler_config(parsed.config)
    assert reloaded.config_path == cfg.config_path
    assert _dry_run_selection(reloaded, command, capsys) == {(alpha, "gsv_streets")}


def test_the_stranded_command_quotes_a_city_id_the_shell_would_split(conn, monkeypatch, capsys):
    """sanitize_city_query_str keeps apostrophes, so a real city_id can open a
    quotation an unquoted paste never closes."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    coeur = _register(conn, "Coeur d'Alene", width=1000, height=1000, step=20)
    assert "'" in coeur, "the fixture must carry the character under test"

    def run_one(city, provider):
        return _blocked_outcome(HOST_OVERPASS) if provider == "gsv_streets" else True

    cfg = _gsv_walk_cfg()
    _rc, ((_subject, body),) = _drive_night(monkeypatch, conn, cfg, run_one)

    (command,) = _alert_commands(body)
    assert command == ["run-due", "--provider", "gsv_streets", "--city", coeur]
    assert _dry_run_selection(cfg, command, capsys) == {(coeur, "gsv_streets")}


def test_the_stranded_note_sorts_cities_and_channels_and_prints_its_date():
    """The night-level tests strand cities in an order that is already sorted,
    so they cannot see a lost sort (#376 review, F3). Here the breaker records
    cities out of order and one city's channels in reverse: each command must
    list its channels sorted, its cities sorted, and the commands in channel-
    set order. The date is a non-default one, so a hard-coded or shifted date
    in the pairing sentence fails (#376 review, F1)."""
    breaker = _sched.HostBreaker()
    breaker.strand("zeta", "mapillary_streets")
    breaker.strand("zeta", "gsv_streets")
    breaker.strand("delta", "gsv_streets")
    breaker.strand("beta", "gsv_streets")
    breaker.strand("alpha", "gsv_streets")
    breaker.strand("alpha", "mapillary_streets")

    body = _sched._stranded_alert_note(SchedulerConfig(), breaker, date(2026, 9, 22))

    assert _alert_commands(body) == [
        ["run-due", "--provider", "gsv_streets", "--city", "beta", "--city", "delta"],
        [
            "run-due",
            "--provider",
            "gsv_streets,mapillary_streets",
            "--city",
            "alpha",
            "--city",
            "zeta",
        ],
    ]
    assert "started on 2026-09-22 (UTC)" in body
    assert _sched._stranded_alert_note(SchedulerConfig(), _sched.HostBreaker(), date.today()) == ""


def test_a_two_host_channel_skip_counts_one_launch(conn, monkeypatch):
    """mapillary_streets needs Overpass AND the tile CDN. With both latched its
    one skipped launch is attributed to both hosts for the recovery log line,
    but the summary and alert count launches, not host-attributions."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES, HOST_OVERPASS

    city = _lane_city(conn)
    blocked = sched.HostBreaker()
    blocked.trip(HOST_OVERPASS)
    blocked.trip(HOST_MAPILLARY_TILES)
    monkeypatch.setattr(sched, "_run_one_city", lambda cfg, c, today, provider="gsv", **kw: True)
    _run_channels(sched, _street_cfg(), conn, city, ["mapillary_streets"], blocked_hosts=blocked)

    assert blocked.skipped == {HOST_OVERPASS: 1, HOST_MAPILLARY_TILES: 1}
    assert blocked.skipped_launches == 1
    assert "1 launch(es) skipped while latched" in sched._blocked_summary_note(blocked)
    assert "1 channel launch(es) were skipped in all" in sched._blocked_alert_note(blocked)


def test_a_frozen_walk_spends_no_recheck(conn, monkeypatch, tmp_path):
    """A re-check is spent only when a launch actually wants the host. A walk on
    a frozen network does not want Overpass, so it must not be the launch that
    asks -- Overpass leaves the wanted set before `blocking` is called."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS
    from streetscape_metadata_tracker.naming import network_cache_path

    probe = _recovering_probe([False])
    monkeypatch.setitem(sched.HOST_RECHECKS, HOST_OVERPASS, probe)
    frozen = _lane_city(conn, "Frozen")
    cold = _lane_city(conn, "Cold")
    path = network_cache_path(frozen.city_id, str(tmp_path), "drive")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()

    blocked = sched.HostBreaker(cooldown_s=0)
    blocked.trip(HOST_OVERPASS)
    ran = []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, c, today, provider="gsv", **kw: ran.append((c.city_id, provider)) or True,
    )
    cfg = _street_cfg(data_dir=str(tmp_path))
    _run_channels(sched, cfg, conn, frozen, ["gsv_streets"], blocked_hosts=blocked)
    assert ran == [(frozen.city_id, "gsv_streets")]
    assert probe.calls == [], "the frozen walk never wanted Overpass"

    _run_channels(sched, cfg, conn, cold, ["gsv_streets"], blocked_hosts=blocked)
    assert len(probe.calls) == 1, "the cold walk is the one that asks"
    assert ran == [(frozen.city_id, "gsv_streets")]


def test_the_breaker_refuses_every_set_operation_that_would_desync_it():
    """`update` would add a host without latching it; `discard`/`clear` would
    drop one while `latched` still skips launches, so `bool(breaker)` would tell
    the alert nothing refused us; `copy` returns a plain set that has forgotten
    all of it. The docstring's rule is a red test, not a comment."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    b = _sched.HostBreaker()
    b.trip(HOST_OVERPASS)
    for op in (
        lambda: b.update({"x"}),
        lambda: b.discard(HOST_OVERPASS),
        lambda: b.remove(HOST_OVERPASS),
        lambda: b.clear(),
        lambda: b.pop(),
        lambda: b.copy(),
        lambda: b.__ior__({"x"}),
        lambda: b.__isub__({HOST_OVERPASS}),
        lambda: b.intersection_update(set()),
    ):
        with pytest.raises(TypeError, match="HostBreaker"):
            op()
    assert b == {HOST_OVERPASS} and b.latched == {HOST_OVERPASS}
    # Positional construction is refused too: a breaker is never "a set of hosts".
    with pytest.raises(TypeError):
        _sched.HostBreaker({HOST_OVERPASS})
    # Non-mutating reads still work, since the alert and summary rely on them.
    assert b | {"x"} == {HOST_OVERPASS, "x"}
    assert sorted(b) == [HOST_OVERPASS]


def test_a_plain_set_is_still_accepted_by_the_tail_as_an_all_night_latch(conn, monkeypatch):
    """_finish_batch's older callers pass a set of host names; that is a breaker
    that tripped on each and never re-checked, and it alerts exactly as before."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES

    _ok_backup(monkeypatch, sched)
    alerts = []
    monkeypatch.setattr(sched, "send_alert", lambda cfg, subj, body: alerts.append((subj, body)))
    monkeypatch.setattr(sched, "_recent_log_tail", lambda cfg, n=40: "")
    rc = sched._finish_batch(
        _publishing_cfg(alerts=AlertConfig(enabled=True, recipient="x@y", failure_threshold=99)),
        conn,
        "summary",
        succeeded=0,
        attempted=0,
        today=date(2026, 7, 2),
        blocked_hosts={HOST_MAPILLARY_TILES},
    )
    assert rc == 1
    ((subject, body),) = alerts
    assert "1 host(s) UNAVAILABLE" in subject
    assert "STRANDED" not in subject
    assert "Mapillary" in body and "NO city was marked failed" in body


# ── Panoramax as the seventh and eighth channels (issue #335) ────────────────
#
# The arms that made `panoramax` schedulable at all and `panoramax_streets` a
# channel for the first time. Grouped here rather than distributed into the
# Mapillary and KartaView sections above: what these pin is a CHANNEL PAIR
# arriving, and every one of them is about the same wiring landing together.


def _px_cfg(rate=None, jitter=None, budget=4_000, **overrides):
    """A config carrying both Panoramax channels.

    `rate` and `jitter` default to None — the "unset" state, which is a distinct
    contract from any value (it means "leave the collector's own default in
    force"), so a test that wants the pass-through has to name a NON-default
    number and a test that wants the omission has to leave them here.
    """
    providers = {
        "panoramax": ProviderConfig(
            enabled=True, daily_request_budget=budget, max_requests_per_minute=rate, jitter=jitter
        ),
        "panoramax_streets": ProviderConfig(
            enabled=True, daily_request_budget=budget, max_requests_per_minute=rate, jitter=jitter
        ),
    }
    return SchedulerConfig(providers=providers, **overrides)


def test_every_scheduled_channel_has_an_explicit_rank():
    """Set EQUALITY, the same posture as CHANNEL_HOSTS and CHANNEL_RESUMABLE.

    `CHANNEL_RANK` is read with `.get(p, _UNRANKED)` so a config typo cannot
    raise mid-night, and that fallback is precisely what ordered kartaview by
    accident until #238 made it a decision. A channel landing without an entry
    inherits the fallback, ties with every other unranked name, and is ordered
    ALPHABETICALLY against them — so its position holds only until a second
    unwritten channel lands beside it, and nothing anywhere says which of the
    two orderings was intended.

    Asserted against the same union the other three tables use, so one new
    provider token turns four tables red rather than none.
    """
    from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS
    from streetscape_metadata_tracker.scheduler import CHANNEL_RANK, STREET_CHANNELS

    assert set(CHANNEL_RANK) == set(KNOWN_PROVIDERS) | set(STREET_CHANNELS)
    # Distinct, or "rank" is not an order: two channels sharing a number fall
    # back to alphabetical between themselves, silently.
    assert len(set(CHANNEL_RANK.values())) == len(CHANNEL_RANK)


def test_the_panoramax_pair_ranks_last_and_adjacent():
    """The position AND the adjacency, which are two different decisions.

    Last, because a checkpointed tile census absorbs deadline truncation
    cheaply — the exception the ordering rule carves out — and behind
    kartaview's pair because that sweep is the longer of the two.

    Adjacent, because both channels read ONE z15 census: whichever runs first
    pays it and promotes it into the shared cache (#290), and the second prices
    at 0. Anything ranked between them is the ordering that is actually wrong.
    """
    from streetscape_metadata_tracker.scheduler import CHANNEL_RANK

    cfg = _px_cfg()
    cfg.providers["gsv"] = ProviderConfig(enabled=True)
    cfg.providers["kartaview"] = ProviderConfig(enabled=True)
    cfg.providers["kartaview_streets"] = ProviderConfig(enabled=True)
    order = cfg.enabled_providers()
    assert order == ["gsv", "kartaview", "kartaview_streets", "panoramax", "panoramax_streets"]

    # Asserted on the TABLE as well as on one config's order, because a config
    # that happens to enable nothing between them cannot see a rank that moved:
    # the property is that no channel at all may be ranked between the pair.
    assert CHANNEL_RANK["panoramax_streets"] == CHANNEL_RANK["panoramax"] + 1
    assert CHANNEL_RANK["panoramax"] == max(CHANNEL_RANK.values()) - 1, "last of the pairs"


@pytest.mark.parametrize("channel", ["panoramax", "panoramax_streets"])
def test_the_panoramax_estimate_is_the_z15_lattice_not_the_grid_formula(conn, channel):
    """The fail-open arm this closes, from the direction the walk channel hits it.

    `estimate_requests`' final `return` is the GSV grid formula — one request
    per grid point — which for a 5 x 5 km city at 20 m is ~62,500 against a
    lattice of a few hundred tiles. The grid token has had its arm since #323;
    `panoramax_streets` is a NEW token, and without widening that arm it would
    have fallen through to the formula, which is exactly how #238 describes
    KartaView's budget guard being wrong in both directions at once.
    """
    from streetscape_metadata_tracker.download_panoramax import estimate_tile_count
    from streetscape_metadata_tracker.scheduler import estimate_requests

    city = db.resolve_city(conn, _register(conn, "Bend", width=5000, height=5000, step=20))
    lattice = estimate_tile_count(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    grid_formula = (city.grid_width_m // city.step_m + 1) * (city.grid_height_m // city.step_m + 1)
    assert lattice < grid_formula / 10, "the fixture must separate the two, or this pins nothing"
    assert estimate_requests(city, channel, conn=conn) == lattice
    # And the walk's cost does NOT track sample spacing: it joins one census
    # locally, so spacing_m and network_type must not move the number.
    assert (
        estimate_requests(city, channel, conn=conn, spacing_m=1, network_type="all_public")
        == lattice
    )


@pytest.mark.parametrize("channel", ["panoramax", "panoramax_streets"])
def test_a_paced_panoramax_census_outgrows_the_flat_timeout(conn, channel):
    """The arm whose ABSENCE was the reason to keep the channel unwired.

    An unlisted channel falls through `city_timeout_seconds`' allow-list to the
    flat `city_timeout_minutes` floor. Panoramax's layer starts at z15 where
    Mapillary's is z14 and it paces at half the rate, so the same bbox is far
    more wall-clock: Anchorage's pre-cap 105 x 84 km grid is tens of thousands
    of z15 tiles, hours of deliberate sleeping, and a SIGKILL at 180 minutes
    costs the requests already spent AND counts a failure only a success resets.

    Both channels, because they read the identical census.
    """
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    city = db.resolve_city(
        conn, _register_at(conn, "Anchorage", 61.2, -149.9, width=105588, height=83676)
    )
    cfg = _px_cfg(rate=30)
    floor = 180 * 60
    derived = city_timeout_seconds(cfg, city, channel)
    assert derived > floor, "a large z15 census must not be squeezed into the flat floor"


@pytest.mark.parametrize("channel", ["panoramax", "panoramax_streets"])
def test_the_panoramax_timeout_reads_the_channels_own_configured_rate(conn, channel):
    """Not just "above the floor": the CONFIGURED rate has to be the live term.

    A derivation that reached for a constant — or for Mapillary's 60, which is
    what a shared `_tile_census_timeout_seconds` would have done before
    `_CRAWL_PRICING` gave each provider its own row — would time every
    Panoramax run against a pace it never runs at. Halving the rate must double
    the pacing, so the two timeouts cannot be equal.

    PARAMETRIZED OVER BOTH CHANNELS, because `city_timeout_seconds` reads TWO
    tuples and only one of them was covered. The allow-list tuple decides
    "derive or take the flat floor"; a SECOND tuple one line down decides
    "which derivation". Dropping `panoramax_streets` from the second while
    leaving it in the first sends the walk to the GSV branch, whose unset rate
    falls back to `cfg.max_requests_per_minute` (24,000 by default) — the
    timeout collapses onto the 180-minute floor and the whole suite stayed
    green. `test_a_paced_panoramax_census_outgrows_the_flat_timeout` cannot see
    it because `_px_cfg(rate=30)` hands the GSV branch a usable 30/min too; the
    `unset == rate=DEFAULT` equality below is what catches it, since the GSV
    branch's unset fallback is 24,000 rather than 30.
    """
    from streetscape_metadata_tracker.download_panoramax import DEFAULT_TILE_REQUESTS_PER_MINUTE
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    city = db.resolve_city(
        conn, _register_at(conn, "Anchorage", 61.2, -149.9, width=105588, height=83676)
    )
    fast = city_timeout_seconds(_px_cfg(rate=120), city, channel)
    slow = city_timeout_seconds(_px_cfg(rate=30), city, channel)
    assert slow > fast
    # And an unconfigured channel falls to the PROVIDER's own default, not
    # Mapillary's and not the GSV `[download]` figure. This is the assertion
    # that fails both when the pricing row is rewired to Mapillary's constants
    # while both sit at their shipped values, and when a channel is routed to
    # the GSV derivation at all.
    unset = city_timeout_seconds(_px_cfg(rate=None), city, channel)
    assert unset == city_timeout_seconds(
        _px_cfg(rate=DEFAULT_TILE_REQUESTS_PER_MINUTE), city, channel
    )


def test_an_unpaced_panoramax_channel_keeps_the_flat_floor(conn):
    """0 disables pacing, which leaves nothing to derive a duration from — and
    is a distinct state from unset, which means the collector's default."""
    from streetscape_metadata_tracker.scheduler import city_timeout_seconds

    city = db.resolve_city(
        conn, _register_at(conn, "Anchorage", 61.2, -149.9, width=105588, height=83676)
    )
    assert city_timeout_seconds(_px_cfg(rate=0), city, "panoramax") == 180 * 60


def test_the_panoramax_grid_child_gets_the_pace_the_jitter_and_the_cap(conn, monkeypatch, tmp_path):
    """All three VALUES, none of them at its default.

    A flag asserted only at its default lets the call site hard-code anything,
    so every number here is deliberately NOT what the collector would pick on
    its own: 7/min against a default of 30, 0.25 against 0.6, and a cap only a
    caller can compute.

    The pace matters twice over. The CLI's own default happens to match this
    channel's shipped config, so omitting the flag would look harmless — but
    `_tile_census_timeout_seconds` divides the tile count by the CONFIGURED
    rate, so a configured rate the child never hears would be measured against
    a pace it never used, and the disagreement shows up only as a SIGKILL.
    """
    cmd, city = _grid_cmd(
        monkeypatch, tmp_path, conn, "panoramax", _px_cfg(rate=7, jitter=0.25), request_cap=1234
    )
    assert cmd[cmd.index("--panoramax-max-requests-per-minute") + 1] == "7"
    assert cmd[cmd.index("--panoramax-jitter") + 1] == "0.25"
    assert cmd[cmd.index("--panoramax-max-requests") + 1] == "1234"
    # The GSV pacing flag is still passed and still untouched — the CLI ignores
    # it for this provider, and nothing here may change GSV's behaviour.
    assert "--max-requests-per-minute" in cmd
    # '--' terminator stays last so a display name is never read as a flag.
    assert cmd[cmd.index("--") + 1] == city.display_name
    assert cmd[-1] == city.display_name


def test_an_unset_panoramax_knob_leaves_the_collectors_default_in_force(
    conn, monkeypatch, tmp_path
):
    """Omission is the OTHER half of the contract, not an oversight.

    Unset means the collector's own default, and for this channel that default
    is what the timeout derivation assumes too, so the two agree. Sending the
    flag anyway would be wrong for the cap in particular: the CLI's
    positive_int refuses 0 at parse time, so a degraded "0" is a parse error
    rather than a crawl-to-completion.
    """
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "panoramax", _px_cfg())
    assert "--panoramax-max-requests-per-minute" not in cmd
    assert "--panoramax-jitter" not in cmd
    assert "--panoramax-max-requests" not in cmd


def test_a_gsv_grid_child_never_gets_the_panoramax_flags(conn, monkeypatch, tmp_path):
    """Scoped to the channel that can honour them. Handing a GSV child
    `--panoramax-jitter` is an argparse error, and a cap on a channel with no
    checkpoint turns a bounded overrun into a half-collected grid."""
    cfg = _px_cfg(rate=7, jitter=0.25)
    cfg.providers["gsv"] = ProviderConfig(enabled=True)
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, "gsv", cfg, request_cap=1234)
    for flag in (
        "--panoramax-max-requests-per-minute",
        "--panoramax-jitter",
        "--panoramax-max-requests",
    ):
        assert flag not in cmd


def test_the_panoramax_walk_child_gets_the_same_three_flags(conn):
    """The walk crawls the IDENTICAL z15 lattice whenever the pairing misses, so
    a flag present on the grid side and absent here would make the two channels
    pace, jitter or stop differently against one per-IP host.

    The cap is the half that could not exist before this issue:
    `collect_panoramax_street_samples_async` had no `max_requests` parameter at
    all, so `CHANNEL_RESUMABLE["panoramax_streets"] = True` would have been a
    claim nothing downstream honoured — the budget gate believing a night was
    bounded by a stop nothing sends.
    """
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    cfg = _px_cfg(rate=7, jitter=0.25)
    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 1), "panoramax_streets", 8, 9_000, 1_234)

    assert cmd[cmd.index("--provider") + 1] == "panoramax"
    assert cmd[cmd.index("--panoramax-max-requests-per-minute") + 1] == "7"
    assert cmd[cmd.index("--panoramax-jitter") + 1] == "0.25"
    assert cmd[cmd.index("--panoramax-max-requests") + 1] == "1234"
    # A gate and a stop, with opposite subtraction conventions: --daily-budget
    # is the FULL ceiling because this collector subtracts today's spend itself.
    assert cmd[cmd.index("--daily-budget") + 1] == "9000"
    # Never another provider's flags — an argparse error in the child.
    assert "--mapillary-max-requests" not in cmd
    assert "--kartaview-max-requests" not in cmd

    plain = _street_collect_cmd(cfg, city, date(2026, 7, 1), "panoramax_streets", 8, 9_000)
    assert "--panoramax-max-requests" not in plain, "unset still means crawl to completion"


def test_a_scheduled_walk_is_never_handed_more_sockets_than_its_provider_holds(conn):
    """The host's share and the provider's ceiling are two limits, and both hold.

    `_street_collect_cmd` passed its lane share as `--connection-limit` for
    EVERY street channel, and the child resolves `args.connection_limit or
    <this provider's default>` — so `_WALK_CONNECTION_LIMITS` was dead code on
    every scheduled walk from the day the flag was added. `panoramax_streets`
    therefore ran at production's 50 from #335 onwards: ten times the 5 chosen
    for it, held open against a volunteer-run meta-catalog that publishes no
    rate limit, returns no `Retry-After` and has no credential to identify us
    by.

    Pinned by handing the argv to the CHILD'S OWN parser and asking the child's
    own resolver what it would do with it, because that is the only assertion
    that can tell a fixed scheduler from a table the scheduler overrides:
    `PANORAMAX_WALK_CONNECTION_LIMIT == 5` was true throughout the period
    production walked at 50.
    """
    from streetscape_metadata_tracker.download_common import SERIAL_WALK_PROVIDERS
    from streetscape_metadata_tracker.scheduler import STREET_CHANNELS, _street_collect_cmd
    from streetscape_street_analyzer import collect

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))

    def child_would_hold(channel, share):
        cmd = _street_collect_cmd(SchedulerConfig(), city, date(2026, 7, 1), channel, share, 9_000)
        # cmd[:3] is `python -m streetscape_street_analyzer.collect`; the rest is
        # this child's argv, parsed here by the parser that will parse it there.
        args = collect.build_parser().parse_args(cmd[3:])
        provider = STREET_CHANNELS[channel]
        if provider in SERIAL_WALK_PROVIDERS:
            # Its arm never calls `_walk_connection_limit` — there is no pool to
            # size — so what the flag says is all there is to assert.
            return args.connection_limit
        return collect._walk_connection_limit(args, provider)

    # The regression, at exactly the share production configures.
    assert child_would_hold("panoramax_streets", 50) == 5
    # And the lane division still bites BELOW that ceiling: the clamp composes
    # the two limits, it does not replace one with the other.
    assert child_would_hold("panoramax_streets", 3) == 3

    # The Mapillary walk is the same clamp at the same number (#361): its grid
    # channel holds 5 sockets on the same per-IP tile CDN, and until #361 the
    # walk held production's full share of 50 there -- ten times the grid.
    assert child_would_hold("mapillary_streets", 50) == 5
    assert child_would_hold("mapillary_streets", 3) == 3
    assert child_would_hold("mapillary_streets", 90) == 5

    # The one channel whose own ceiling IS 50 keeps the share it is given,
    # divided (2 lanes) or throttled by the resource guard as it may be...
    assert child_would_hold("gsv_streets", 50) == 50
    assert child_would_hold("gsv_streets", 25) == 25
    # ...and is clamped too once a configured share exceeds its own number,
    # so this is a min in both directions rather than a per-provider special case.
    assert child_would_hold("gsv_streets", 90) == 50

    # kartaview is untouched: its sweep is serial, so the flag it is handed is
    # the share, unchanged, and nothing downstream reads it.
    assert child_would_hold("kartaview_streets", 50) == 50
    kv = _street_collect_cmd(
        SchedulerConfig(), city, date(2026, 7, 1), "kartaview_streets", 50, 9_000
    )
    assert kv[kv.index("--connection-limit") + 1] == "50"


def test_every_street_provider_declares_its_socket_ceiling():
    """Set equality, the posture CHANNEL_HOSTS and CHANNEL_RESUMABLE already take.

    The clamp reads `WALK_CONNECTION_LIMITS.get(provider)` and leaves a miss
    alone, which is right for kartaview (serial sweep, no pool) and silent for a
    provider somebody forgot — the exact silence that let `panoramax_streets`
    walk at 50. Declaring both sets makes that omission a failure here instead.
    """
    from streetscape_metadata_tracker.download_common import (
        SERIAL_WALK_PROVIDERS,
        WALK_CONNECTION_LIMITS,
    )
    from streetscape_metadata_tracker.scheduler import STREET_CHANNELS

    pooled, serial = set(WALK_CONNECTION_LIMITS), set(SERIAL_WALK_PROVIDERS)
    assert pooled | serial == set(STREET_CHANNELS.values())
    assert not pooled & serial, "a provider either holds a pool or does not"


def test_a_panoramax_walk_reads_its_grid_siblings_cached_census_for_nothing(conn):
    """The #290 pairing, which is the whole argument for the adjacent rank.

    Both channels read ONE observation of one bbox. The cache keys on the
    PROVIDER and merely records who paid, so the walk prices at 0 against an
    entry the grid run stamped — and the budget gates this feeds (`est >
    budget`, `used + est > budget`) would otherwise defer the cheapest channel
    of the night on exactly the nights it matters.
    """
    from streetscape_metadata_tracker.scheduler import _channel_estimate

    city = db.resolve_city(conn, _register(conn, "Bend", width=5000, height=5000, step=20))
    cfg = _px_cfg()

    assert _channel_estimate(cfg, city, "panoramax_streets", conn) > 0
    _stamp_census_cache(city, "panoramax", fetched_by="panoramax")
    assert _channel_estimate(cfg, city, "panoramax_streets", conn) == 0
    # And the reverse direction, which production does too: a walk that paid
    # first hands the grid run a free census.
    assert _channel_estimate(cfg, city, "panoramax", conn) == 0


@pytest.mark.parametrize("channel", ["panoramax", "panoramax_streets"])
def test_the_enrolment_note_prices_at_the_CONFIGURED_panoramax_rate(conn, channel):
    """The printed pace is the channel's configured one, never the collector's.

    The test above configures 30/min, which IS the collector default, so a
    `_enrolment_cost_note` that ignored the configured rate passed it. Since
    #405 stage 1 production runs 60/min, so that mutation would print twice the
    real wall clock to the operator deciding whether to enrol. Asserted at a
    value that is neither the default nor prod's, and through prod's own config.
    """
    city = db.resolve_city(conn, _register(conn, "Krabi", width=10000, height=10000, step=20))
    tiles = estimate_requests(city, channel, conn=conn)
    assert tiles > 0
    (line, *_rest) = _sched._enrolment_cost_note(conn, _px_cfg(rate=45), city, channel)
    assert f"~{tiles:,} requests" in line
    assert line.endswith(f"(~{tiles / 45:.0f} min paced at 45/min)"), line
    prod = load_scheduler_config(os.path.join(_PROJECT_ROOT, "config", "scheduler.makelab1.toml"))
    (prod_line, *_rest) = _sched._enrolment_cost_note(conn, prod, city, channel)
    assert "paced at 60/min" in prod_line, prod_line


def test_enroll_city_prices_a_panoramax_enrolment(conn, monkeypatch, tmp_path, capsys):
    """The gate that would have gone missing silently.

    `_enrolment_cost_note` was gated on `channel != "kartaview"` — written when
    that was the only opt-in channel, and reading as a statement about WHICH
    channel rather than about whether one can be priced. The operator seeing
    the number IS the mitigation for #248's risk 1, and it would have been
    absent exactly where the estimate is largest.

    The KartaView-specific r=1000 caveat must NOT appear: a tile lattice is
    recomputed from the frozen bbox on every call and has no equivalent
    unknown, so printing it here would be a hedge rather than an error bar.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=10000, height=10000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    cfg.providers["panoramax"] = ProviderConfig(enabled=True, max_requests_per_minute=30)

    assert sched.cmd_enroll_city(cfg, cid, channel="panoramax") == 0
    out = capsys.readouterr().out
    city = db.resolve_city(conn, cid)
    tiles = sched.estimate_requests(city, "panoramax", conn=conn)
    assert f"~{tiles:,} requests" in out
    assert "paced at 30/min" in out
    assert "GEOMETRY estimate" not in out, "that caveat is KartaView's radius, not a lattice"
    # Bare enrol works at all only because the channel is opt-in.
    assert sched.is_opt_in_channel("panoramax")
    assert db.get_channel_membership(conn, cid, "panoramax") == 1


def test_a_default_membership_channel_is_still_not_priced_at_enrolment(
    conn, monkeypatch, tmp_path, capsys
):
    """Widening the gate must not start pricing every channel.

    `--remove --channel mapillary` reaches this same line, and a cost figure
    there reads as a spend about to happen — the reason `_cmd_enroll_bulk`
    stopped pricing its own inverse. So the gate is "opt-in AND priced as one
    crawl", not "priced as one crawl".
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=10000, height=10000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    cfg.providers["mapillary"] = ProviderConfig(enabled=True)

    assert sched.cmd_enroll_city(cfg, cid, channel="mapillary", remove=True) == 0
    assert "requests" not in capsys.readouterr().out


def test_enroll_all_on_panoramax_is_dry_run_and_cheapest_first(conn, monkeypatch, tmp_path, capsys):
    """`--all` behaves exactly as it does for kartaview, which is the point:
    the guards are per-CHANNEL-CLASS (opt-in or not), never per channel name.

    Dry-run until --execute because the blast radius is the catalog, and
    cheapest-first because a city that finishes its crawl in one night never
    writes a checkpoint and so never meets the 7-day age wall.
    """
    from streetscape_metadata_tracker import scheduler as sched

    small = _register(conn, "Bend", width=1000, height=1000, step=20)
    big = _register(conn, "Metro", width=40000, height=40000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    cfg.providers["panoramax"] = ProviderConfig(enabled=True)

    assert sched.cmd_enroll_city(cfg, None, channel="panoramax", all_cities=True) == 0
    out = capsys.readouterr().out
    assert "WOULD ENROL" in out
    assert out.index(small) < out.index(big), "cheapest first"
    assert db.get_channel_membership(conn, small, "panoramax") is None, "dry run writes nothing"

    assert sched.cmd_enroll_city(cfg, None, channel="panoramax", all_cities=True, execute=True) == 0
    assert db.get_channel_membership(conn, small, "panoramax") == 1


def test_assess_city_refuses_an_opt_in_channel_and_says_what_it_does_collect(conn):
    """The decision, pinned rather than left to be re-litigated.

    assess-city's default path collects every ENABLED channel in
    ASSESS_CHANNELS, so listing a Panoramax channel would pay a z15 tile census
    on every assessment of a city with a 63.8% measured chance of holding no
    Panoramax imagery — and would stamp last_success_at on a `member = 0` row
    for a city nobody enrolled. So it exits 64 and names the way to get the
    walk for one city.

    The message is asserted, not only the refusal: it used to explain the GSV
    grid run for every rejection, which answers a question an operator asking
    for a Panoramax walk did not ask.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cfg = _px_cfg()
    cfg.providers["gsv_streets"] = ProviderConfig(enabled=True)
    with pytest.raises(sched._UsageError) as excinfo:
        sched._select_assess_channels(cfg, ["panoramax_streets"])
    message = str(excinfo.value)
    assert "gsv_streets" in message, "it has to say what assess-city DOES collect"
    assert "run-due --provider panoramax_streets" in message
    assert "GSV grid run" not in message
    # The gsv rejection keeps its own, still-correct explanation.
    cfg.providers["gsv"] = ProviderConfig(enabled=True)
    with pytest.raises(sched._UsageError) as gsv_err:
        sched._select_assess_channels(cfg, ["gsv"])
    assert "GSV grid run" in str(gsv_err.value)


def test_the_dry_run_prices_both_panoramax_channels_and_the_pairing(conn, monkeypatch, capsys):
    """The preview is the one thing an operator reads BEFORE a night, and this
    is the night a rollout actually runs: two channels, one city, one census.

    Both are resumable, so neither takes the `est > budget` arm — the preview
    must name the cap each child would get rather than reporting a deferral the
    live path does not make. And the pairing has to be visible: the walk is
    priced at 0 against the grid run's cached census, which is what makes
    enrolling both nearly free and enrolling only the walk not.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Bend", width=5000, height=5000, step=20)
    city = db.resolve_city(conn, cid)
    for channel in ("panoramax", "panoramax_streets"):
        db.set_channel_membership(conn, cid, channel, True, cycle_days=90)
    cfg = _px_cfg(rate=30, publish_enabled=False)

    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    sched.cmd_run_due(cfg, today=date(2026, 7, 2), dry_run=True)
    preview = capsys.readouterr().out

    tiles = sched.estimate_requests(city, "panoramax", conn=conn)
    assert tiles > 0, "the fixture must cost something, or every line below is vacuous"
    for channel in ("panoramax", "panoramax_streets"):
        assert f"{channel:16s} ~{tiles:>9,} req" in preview, (
            "each channel priced by the z15 lattice, both of them"
        )
    assert "OVER BUDGET" not in preview, "a resumable channel is launched capped, not deferred"

    # A city the night cannot finish takes the CAPPED arm rather than the
    # permanent skip — the inversion #274 made and the reason both channels had
    # to be CHANNEL_RESUMABLE before they could be scheduled at all.
    # 10 against this city's 42-tile lattice: over the launch floor (one tile's
    # retry budget, 5), so the FLOOR arm cannot be what this is exercising, and
    # under the estimate, so the night genuinely cannot finish the lattice.
    lean = _px_cfg(rate=30, budget=10, publish_enabled=False)
    assert 5 < 10 < tiles, "the fixture must sit between the floor and the estimate"
    sched.cmd_run_due(lean, today=date(2026, 7, 2), dry_run=True)
    capped = capsys.readouterr().out
    assert "launch capped at 10; resumes" in capped
    assert "OVER BUDGET" not in capped

    # With the grid run's census already in the shared cache, the walk prices at
    # 0 — the pairing, visible in the preview an operator sizes a tranche from.
    _stamp_census_cache(city, "panoramax", fetched_by="panoramax")
    sched.cmd_run_due(cfg, today=date(2026, 7, 2), dry_run=True)
    cached = capsys.readouterr().out
    assert f"panoramax_streets ~{0:>9,} req" in cached
    assert "cached census from panoramax" in cached
    assert "launch capped at" not in cached, "nothing is being crawled, so nothing is capped"


def _missing_config_path():
    """A path that certainly does not exist, for the loader's missing-file arm."""
    import uuid

    return f"/nonexistent-{uuid.uuid4().hex}/scheduler.toml"


def test_enroll_city_survives_a_config_file_that_does_not_exist(conn, monkeypatch, capsys):
    """A review predicted a crash here. It does not reproduce, and THAT is what
    this pins — so the next reader does not re-file it.

    The reasoning was: `load_scheduler_config` returns a bare `SchedulerConfig()`
    for a missing file, `_enrolment_cost_note` reads `cfg.providers.get(...)`
    unguarded, and every other site in the module writes `(cfg.providers or {})`
    — so a missing config would `AttributeError` on `None`. The first step is
    false: `SchedulerConfig.__post_init__` replaces a `None` `providers` with a
    gsv-only dict, and `dataclasses.replace` re-runs it, so nothing in the repo
    can hand this function a `None`.

    The guard went in anyway (one spelling of the idiom across the module), and
    this drives the real path end to end rather than asserting the guard's
    presence: a non-existent config path, an opt-in channel, a cost note that
    prints. A test that constructed `providers=None` by hand would be green
    against a state the loader cannot produce — the mistake
    `test_the_screen_paces_from_the_wired_channels_block` was rewritten for.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=10000, height=10000, step=20)
    cfg = sched.load_scheduler_config(_missing_config_path())
    assert cfg.providers, "the loader fills a missing file's providers rather than leaving None"
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    assert sched.cmd_enroll_city(cfg, cid, channel="panoramax") == 0
    out = capsys.readouterr().out
    assert "requests" in out, "the cost note still prints off a config with no panoramax block"
    # And the rate it prices at is the collector's default, since no block
    # configured one — the branch `pc is None` reaches.
    from streetscape_metadata_tracker.download_panoramax import DEFAULT_TILE_REQUESTS_PER_MINUTE

    assert f"paced at {DEFAULT_TILE_REQUESTS_PER_MINUTE}/min" in out


def test_a_walk_enrolment_says_its_figure_is_the_unpaired_price(
    conn, monkeypatch, tmp_path, capsys
):
    """The note contradicted the rollout advice it exists to support.

    `estimate_requests` is cache-blind on purpose — it also feeds the timeout,
    where a 0 would collapse a child onto the flat floor — so a walk's line is
    the FULL crawl even when the pairing will hand it that census for nothing
    (#290). Printed bare, it makes enrolling the pair look like paying twice
    when the second channel is the free one.

    Both branches, because the sibling's membership is the fact that decides
    which case the city is in and it is the operator's lever, not the cache's:
    a cache entry describes a past night, an enrolment describes every future
    one.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=10000, height=10000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)
    cfg.providers["panoramax"] = ProviderConfig(enabled=True)
    cfg.providers["panoramax_streets"] = ProviderConfig(enabled=True)

    assert sched.cmd_enroll_city(cfg, cid, channel="panoramax_streets") == 0
    unpaired = capsys.readouterr().out
    assert "UNPAIRED walk pays" in unpaired
    assert "panoramax is NOT a member" in unpaired

    # Enrol the grid sibling and the same command now says to expect 0.
    assert sched.cmd_enroll_city(cfg, cid, channel="panoramax") == 0
    capsys.readouterr()
    assert sched.cmd_enroll_city(cfg, cid, channel="panoramax_streets") == 0
    paired = capsys.readouterr().out
    assert "panoramax is already a member, so expect 0" in paired

    # The GRID channel's own note never carries the pairing line: it is the one
    # that pays, so telling it about a free night would be the same error in
    # the other direction.
    assert sched.cmd_enroll_city(cfg, cid, channel="panoramax") == 0
    assert "UNPAIRED walk pays" not in capsys.readouterr().out


def test_the_kartaview_walk_is_priced_at_enrolment_too(conn, monkeypatch, tmp_path, capsys):
    """A BEHAVIOUR CHANGE on an existing channel, pinned because it had no test.

    `_enrolment_cost_note`'s old `channel != "kartaview"` gate meant
    `kartaview_streets` — an opt-in channel since #258, with a real per-city
    cost — printed nothing at enrolment. Widening the gate for Panoramax (#335)
    gave it a note as a side effect, which is the right outcome and exactly the
    kind of neighbouring change that ships unnoticed.

    It gets the radius sweep's vocabulary, not the tile lattice's: the 1.80x
    overhead multiplier and the r=1000 NOTE, because both channels read the
    same sweep and `_crawl_pricing` maps the walk to its provider.
    """
    from streetscape_metadata_tracker import scheduler as sched

    cid = _register(conn, "Krabi", width=10000, height=10000, step=20)
    cfg = _enroll_cfg(tmp_path, conn, monkeypatch)

    assert sched.cmd_enroll_city(cfg, cid, channel="kartaview_streets") == 0
    out = capsys.readouterr().out
    assert "requests at 1.80x overhead" in out, "the sweep's vocabulary, not a lattice's"
    assert "GEOMETRY estimate" in out, "and the r=1000 caveat, since this reads that sweep"
    # The anonymous pace since #452, read from the constant the note prices with.
    from streetscape_metadata_tracker.download_kartaview import DEFAULT_SWEEP_REQUESTS_PER_MINUTE

    assert f"paced at {DEFAULT_SWEEP_REQUESTS_PER_MINUTE}/min" in out
    # And the pairing line, naming its own grid sibling rather than Panoramax's.
    assert "kartaview is NOT a member" in out


# ---------------------------------------------------------------------------
# An argv our own CLI rejected (issue #359)
#
# The scheduler builds every child argv itself, so a child exit 2 is a
# config/CLI contradiction, never the city's. It must be alerted loudly and must
# NOT be recorded as a city failure: five of those quarantined a city for a
# 90-day cycle with no alert telling it from a city that was not due.
# ---------------------------------------------------------------------------


def _rejected_outcome():
    from streetscape_metadata_tracker.download_common import ARGV_REJECTED_EXIT_CODE
    from streetscape_metadata_tracker.scheduler import CollectionOutcome

    return CollectionOutcome(
        False,
        "exited 2 (our own CLI rejected the argv the scheduler built; argv: x)",
        exit_code=ARGV_REJECTED_EXIT_CODE,
    )


def test_argv_rejected_exit_code_is_argparses_and_disjoint_from_every_other_family():
    """2 is inherited from argparse, not allocated, so the classification only
    works while no other family reuses it -- and while it IS argparse's number."""
    from streetscape_metadata_tracker import download_common as dc

    assert dc.ARGV_REJECTED_EXIT_CODE == 2
    assert dc.ARGV_REJECTED_EXIT_CODE not in set(dc.HOST_EXIT_CODES.values())
    assert dc.ARGV_REJECTED_EXIT_CODE not in set(dc.HOST_BUSY_EXIT_CODES.values())
    assert dc.ARGV_REJECTED_EXIT_CODE not in {
        dc.SWEEP_INCOMPLETE_EXIT_CODE,
        _sched.USAGE_EXIT_CODE,
        0,
        1,
    }


def test_an_argv_rejection_is_not_recorded_as_a_city_failure(conn, monkeypatch):
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)

    def run_one(city, provider):
        return _rejected_outcome() if provider == "mapillary" else True

    _run_loop_with(monkeypatch, conn, _street_cfg(publish_enabled=False), run_one)

    row = conn.execute(
        "SELECT consecutive_failures, last_error FROM schedule_state "
        "WHERE city_id = ? AND provider = ?",
        (cid, "mapillary"),
    ).fetchone()
    assert row is None or (row["consecutive_failures"] == 0 and row["last_error"] is None)


def test_repeated_argv_rejections_never_quarantine_a_city(conn, monkeypatch):
    """Six nights -- one past the cap -- must leave the city as due as it started."""
    from streetscape_metadata_tracker import db as sdb

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    cfg = _street_cfg(publish_enabled=False)

    def run_one(city, provider):
        return _rejected_outcome() if provider == "mapillary" else True

    for day in range(6):
        _run_loop_with(
            monkeypatch, conn, cfg, run_one, today=date(2026, 7, 2) + timedelta(days=day)
        )

    due = sdb.get_due_cities(
        conn,
        today=date(2026, 7, 20),
        cycle_days=1,
        grace_days=0,
        max_consecutive_failures=5,
        default_membership=True,
        provider="mapillary",
    )
    assert cid in [c.city_id for c in due]


def test_an_argv_rejected_night_alerts_unconditionally_exits_nonzero_and_still_publishes(
    conn, monkeypatch
):
    """Loud like a busy or blocked night, but named as what it is: the next move
    is a config edit, not waiting out a ban or hunting a local process."""
    from streetscape_metadata_tracker import scheduler as sched

    _register(conn, "Bend", width=1000, height=1000, step=20)

    published, alerts = [], []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg, city, today, provider="gsv", connection_limit=None, daily_budget=0, conn=None, remaining_s=None, **_: (
            _rejected_outcome() if provider == "mapillary" else True
        ),
    )
    _stub_tail(monkeypatch, sched, conn, published)
    monkeypatch.setattr(
        sched, "send_alert", lambda cfg, subject, body: alerts.append((subject, body))
    )

    rc = sched.cmd_run_due(
        _street_cfg(
            publish_enabled=True,
            alerts=AlertConfig(enabled=True, failure_threshold=99),
        ),
        today=date(2026, 7, 2),
    )

    assert rc == 1
    assert "publish" in published, "still publishes what was collected (#167)"
    ((subject, body),) = alerts
    assert "1 launch(es) REJECTED by our own CLI" in subject
    assert "UNAVAILABLE" not in subject
    assert "host busy" not in subject
    assert "NO city was marked failed" in body
    assert "launch(es) on mapillary were refused" in body


def test_an_argv_rejection_does_not_skip_the_next_citys_same_channel(conn, monkeypatch):
    """Not a breaker: per-city argv differs (the connection share, the request
    cap), so a rejection for one city says nothing about the next one's argv."""
    for name in ("Bend", "Corvallis"):
        _register(conn, name, width=1000, height=1000, step=20)

    asked = []

    def run_one(city, provider):
        if provider == "mapillary":
            asked.append(city.city_id)
            return _rejected_outcome()
        return True

    _run_loop_with(monkeypatch, conn, _street_cfg(publish_enabled=False), run_one)

    assert len(asked) == 2


def test_the_subprocess_outcome_names_an_argv_rejection_and_quotes_the_argv(monkeypatch, tmp_path):
    """The child log is appended across attempts, so its argv header can fall
    outside the quoted tail; the outcome carries the argv itself."""
    import sys

    from streetscape_metadata_tracker import scheduler as sched

    city = db.CityRow(
        city_id="bend--or",
        display_name="Bend, OR",
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.05,
        center_lon=-121.31,
        grid_width_m=1000,
        grid_height_m=1000,
        step_m=20,
        created_at="2026-01-01T00:00:00+00:00",
        enabled=True,
        notes=None,
    )
    cfg = _street_cfg(publish_enabled=False)
    cfg.log_dir = str(tmp_path)
    secret = "SECRETKEY_abcdef123456"
    cmd = [sys.executable, "x.py", "--connection-limit", "150", "--api-key", secret]

    def rejected(*a, stdout=None, **k):
        # What argparse writes before it exits 2: usage, then `prog: error: ...`.
        stdout.write("usage: x.py [-h]\n")
        stdout.write("x.py: error: argument --connection-limit: invalid choice\n")
        return subprocess.CompletedProcess(a, 2)

    monkeypatch.setattr(sched, "redact_credentials", lambda s: s.replace(secret, "[REDACTED]"))
    monkeypatch.setattr(subprocess, "run", rejected)
    outcome = sched._run_collection_subprocess(cfg, cmd, 60, city, "gsv", date(2026, 7, 2))
    assert outcome.exit_code == 2
    assert "our own CLI rejected" in outcome.reason
    assert "--connection-limit 150" in outcome.reason
    # The argv is quoted into a reason that reaches the catalog and the alert
    # mail, so it goes through the same redaction the child log header does.
    assert secret not in outcome.reason
    assert "[REDACTED]" in outcome.reason
    # The parser's own message names the flag; the alert quotes it per rejection.
    assert "x.py: error: argument --connection-limit: invalid choice" in outcome.reason

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1))
    outcome = sched._run_collection_subprocess(cfg, cmd, 60, city, "gsv", date(2026, 7, 2))
    assert "our own CLI rejected" not in outcome.reason
    assert "--connection-limit 150" not in outcome.reason


def test_the_done_line_counts_argv_rejections_per_channel(conn, monkeypatch, caplog):
    _register(conn, "Bend", width=1000, height=1000, step=20)

    def run_one(city, provider):
        return _rejected_outcome() if provider == "mapillary" else True

    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, _street_cfg(publish_enabled=False), run_one)

    done = [r.message for r in caplog.records if r.message.startswith("Done: ")]
    assert done and "1 launch(es) REJECTED by our own CLI (mapillary)" in done[0]


def test_the_alert_names_each_argv_rejection_rather_than_pointing_into_the_log_tail(
    conn, monkeypatch
):
    """The [alerts] mail quotes only the scheduler log's last lines, and on a full
    night the `exited 2` lines have scrolled out of it -- so the note itself must
    name the city, the channel and the reason (argv, parser error, child log)."""
    from streetscape_metadata_tracker import scheduler as sched

    bend = _register(conn, "Bend", width=1000, height=1000, step=20)
    corvallis = _register(conn, "Corvallis", width=1000, height=1000, step=20)

    def run_one(city, provider):
        if provider == "mapillary":
            return sched.CollectionOutcome(
                False,
                f"exited 2 (argv: x.py {city.city_id}); x.py: error: bad flag "
                f"(see collect_{city.city_id}_mapillary_2026-07-02.log)",
                exit_code=2,
            )
        return True

    cfg = _street_cfg(publish_enabled=False, alerts=AlertConfig(enabled=True, failure_threshold=99))
    rc, alerts = _drive_night(monkeypatch, conn, cfg, run_one)

    assert rc == 1
    ((_subject, body),) = alerts
    for cid in (bend, corvallis):
        assert (
            f"{cid} [mapillary]: exited 2 (argv: x.py {cid}); x.py: error: bad flag "
            f"(see collect_{cid}_mapillary_2026-07-02.log)"
        ) in body


def test_the_argv_rejection_list_is_capped_and_says_how_many_it_left_out():
    from streetscape_metadata_tracker import scheduler as sched

    rejected = sched.ArgvRejections()
    for i in range(sched._ARGV_REJECTIONS_LISTED + 3):
        rejected.record(f"city-{i}", "gsv", f"reason-{i}")

    note = sched._rejected_argv_alert_note(rejected)
    assert rejected["gsv"] == sched._ARGV_REJECTIONS_LISTED + 3
    assert f"city-{sched._ARGV_REJECTIONS_LISTED - 1} [gsv]" in note
    assert f"city-{sched._ARGV_REJECTIONS_LISTED} [gsv]" not in note
    assert "... and 3 more" in note
    assert sched._rejected_argv_alert_note(sched.ArgvRejections()) == ""


def test_a_rejected_walk_strands_its_city_exactly_like_a_busy_skip(conn, monkeypatch):
    """The grid sibling lands, the walk does not, and the city is not gsv-due
    for ~83 days -- the same consequence a busy skip has, so the same record."""
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)

    def run_one(city, provider):
        return _rejected_outcome() if provider == "gsv_streets" else True

    cfg = SchedulerConfig(
        providers={
            "gsv": ProviderConfig(enabled=True, daily_request_budget=10_000_000),
            "gsv_streets": ProviderConfig(enabled=True, daily_request_budget=2_000_000),
        },
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=99),
    )
    rc, alerts = _drive_night(monkeypatch, conn, cfg, run_one)

    assert rc == 1
    ((subject, body),) = alerts
    assert "1 city(ies) STRANDED un-walked" in subject
    assert f"{alpha} (gsv_streets)" in body
    # The rejected walk gets the same by-name recovery as a busy one (#362).
    assert _alert_commands(body) == [["run-due", "--provider", "gsv_streets", "--city", alpha]]


# ── The child's wall-clock stop (issue #344) ───────────────────────────────
#
# A resumable child is handed `--*-max-seconds timeout_s - _CRAWL_CLOCK_MARGIN_S`
# beside its request cap, so a crawl slower than the assumed achieved-rate
# fraction pauses itself (exit 83: checkpointed, ledgered, amnestied) before the
# parent's SIGKILL. Every test here asserts STRICT inequalities against the
# timeout, because the failure being guarded -- a margin of 0 or less -- makes
# the child's deadline land on or after the kill, and presence alone cannot see
# that.

_CLOCK_FLAGS = {
    "kartaview": "--kartaview-max-seconds",
    "kartaview_streets": "--kartaview-max-seconds",
    "mapillary": "--mapillary-max-seconds",
    "mapillary_streets": "--mapillary-max-seconds",
    "panoramax": "--panoramax-max-seconds",
    "panoramax_streets": "--panoramax-max-seconds",
}


def _every_channel_cfg():
    """All eight scheduled channels enabled, budgets too big to interfere."""
    providers = {
        channel: ProviderConfig(enabled=True, daily_request_budget=10_000_000)
        for channel in ("gsv", "gsv_streets", *_CLOCK_FLAGS)
    }
    return SchedulerConfig(providers=providers, publish_enabled=False)


def test_the_six_clock_flags_are_exactly_the_resumable_channels():
    """Set equality, so a channel flipped resumable cannot land without a flag."""
    from streetscape_metadata_tracker.scheduler import CHANNEL_RESUMABLE

    assert set(_CLOCK_FLAGS) == {c for c, v in CHANNEL_RESUMABLE.items() if v}


def test_every_resumable_launch_gets_a_clock_stop_strictly_inside_its_timeout(conn, monkeypatch):
    """
    Through the real launch loop, so the plan -> `_run_one_city` hand-off is
    what is pinned, not only the plan: a `max_seconds` computed and then not
    passed down reaches no child.

    One night, all eight channels, one city: each resumable launch must carry
    ``0 < max_seconds < timeout_s`` and exactly ``timeout_s - margin``; each GSV
    launch must carry None, since a partial grid is not a run and the flag would
    only produce artifacts nobody can publish.
    """
    from streetscape_metadata_tracker.scheduler import _CRAWL_CLOCK_MARGIN_S

    cid = _register(conn, "Metro", width=5_000, height=5_000, step=20)
    for channel in ("kartaview", "kartaview_streets", "panoramax", "panoramax_streets"):
        db.set_channel_membership(conn, cid, channel, True, cycle_days=90)

    calls = []
    _run_loop_capturing_kwargs(monkeypatch, conn, _every_channel_cfg(), calls)

    launched = {provider: kwargs for _cid, provider, kwargs in calls}
    assert set(launched) == {"gsv", "gsv_streets", *_CLOCK_FLAGS}, "every channel must launch"
    for channel in _CLOCK_FLAGS:
        max_seconds, timeout_s = launched[channel]["max_seconds"], launched[channel]["timeout_s"]
        assert max_seconds is not None, f"{channel} launched with no clock stop"
        assert 0 < max_seconds < timeout_s, (
            f"{channel}: a deadline at or past the SIGKILL leaves the kill as the live arm"
        )
        assert max_seconds == timeout_s - _CRAWL_CLOCK_MARGIN_S
    for channel in ("gsv", "gsv_streets"):
        assert launched[channel].get("max_seconds") is None


def test_the_clock_margin_is_the_tail_slack_and_positive():
    """Pinned against the constant it is documented as, and against zero: the
    strict inequality above reads the margin, so this is what refuses a margin
    that was "tuned" to nothing."""
    from streetscape_metadata_tracker.scheduler import (
        _CRAWL_CLOCK_MARGIN_S,
        _TIMEOUT_FIXED_SLACK_S,
    )

    assert _CRAWL_CLOCK_MARGIN_S == _TIMEOUT_FIXED_SLACK_S == 600


@pytest.mark.parametrize("channel", ["kartaview", "mapillary", "panoramax"])
def test_every_grid_launch_site_emits_its_own_clock_flag(conn, monkeypatch, tmp_path, channel):
    """The three grid arms of `_run_one_city`, with a value that is not a
    default, and never a sibling provider's flag."""
    cfg = SchedulerConfig(providers={channel: ProviderConfig()})
    cmd, _ = _grid_cmd(monkeypatch, tmp_path, conn, channel, cfg, max_seconds=1234)
    flag = _CLOCK_FLAGS[channel]
    assert cmd[cmd.index(flag) + 1] == "1234"
    assert [a for a in cmd if a.endswith("-max-seconds")] == [flag]
    assert cmd.index(flag) < cmd.index("--"), "a flag after '--' is read as the city name"

    plain, _ = _grid_cmd(monkeypatch, tmp_path / "b", conn, channel, cfg)
    assert not [a for a in plain if a.endswith("-max-seconds")], "unset must mean no clock stop"


@pytest.mark.parametrize("channel", ["kartaview_streets", "mapillary_streets", "panoramax_streets"])
def test_every_street_launch_site_emits_its_own_clock_flag(conn, channel):
    """The three street arms of `_street_collect_cmd`, same three assertions."""
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    cfg = _every_channel_cfg()
    cmd = _street_collect_cmd(cfg, city, date(2026, 7, 1), channel, 8, 9_000, max_seconds=1234)
    flag = _CLOCK_FLAGS[channel]
    assert cmd[cmd.index(flag) + 1] == "1234"
    assert [a for a in cmd if a.endswith("-max-seconds")] == [flag]
    assert cmd.index(flag) < cmd.index("--")

    plain = _street_collect_cmd(cfg, city, date(2026, 7, 1), channel, 8, 9_000)
    assert not [a for a in plain if a.endswith("-max-seconds")]


@pytest.mark.parametrize("channel", sorted(_sched.CHANNEL_RESUMABLE))
def test_run_one_city_forwards_max_seconds_on_every_resumable_arm(
    conn, monkeypatch, tmp_path, channel
):
    """
    Pinned at the layer that CONSUMES the value (#344 review): the loop test
    stubs `_run_one_city` and the builder tests call `_street_collect_cmd`
    directly, so `_run_one_city` dropping `max_seconds` on its street arm left
    the suite green. Every scheduled channel, set-derived, through the real
    `_run_one_city` with only `subprocess.run` faked: a resumable one must carry
    its own flag with the caller's value, a non-resumable one must carry none.
    """
    cmd, _ = _grid_cmd(
        monkeypatch,
        tmp_path,
        conn,
        channel,
        _every_channel_cfg(),
        timeout_s=7_200,
        estimated_requests=0,
        max_seconds=1234,
    )
    clock_flags = [a for a in cmd if a.endswith("-max-seconds")]
    if _sched.CHANNEL_RESUMABLE[channel]:
        flag = _CLOCK_FLAGS[channel]
        assert clock_flags == [flag]
        assert cmd[cmd.index(flag) + 1] == "1234"
    else:
        assert clock_flags == [], f"{channel} is not resumable and has nothing to pause into"


def test_a_gsv_child_never_gets_a_clock_flag_even_when_handed_one(conn, monkeypatch, tmp_path):
    """Non-resumable channels ignore `max_seconds` at the builder too, not only
    because the loop passes None: a GSV child has no checkpoint to pause into."""
    from streetscape_metadata_tracker.scheduler import _street_collect_cmd

    grid, city = _grid_cmd(monkeypatch, tmp_path, conn, "gsv", SchedulerConfig(), max_seconds=500)
    street = _street_collect_cmd(
        _every_channel_cfg(), city, date(2026, 7, 1), "gsv_streets", 8, 9_000, max_seconds=500
    )
    for cmd in (grid, street):
        assert not [a for a in cmd if a.endswith("-max-seconds")]


@pytest.mark.parametrize("timeout_s", [1, 599, 600])
def test_a_timeout_at_or_under_the_margin_forwards_no_flag_rather_than_a_nonpositive_one(
    conn, timeout_s
):
    """The child's positive_int refuses 0 and below with argparse exit 2 -- the
    trap `_request_cap_args` records -- so the plan must say None, and the
    builder must drop anything under 1 even if handed one."""
    from streetscape_metadata_tracker.scheduler import (
        _crawl_clock_args,
        _crawl_max_seconds,
        _street_collect_cmd,
    )

    assert _crawl_max_seconds(timeout_s) is None
    assert _crawl_max_seconds(601) == 1, "the boundary: one second is a real budget"
    for value in (0, -1, None):
        assert _crawl_clock_args("--mapillary-max-seconds", value) == []
    assert _crawl_clock_args("--mapillary-max-seconds", 1) == ["--mapillary-max-seconds", "1"]

    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)
    cmd = _street_collect_cmd(
        _every_channel_cfg(), city, date(2026, 7, 1), "mapillary_streets", 8, 9_000, max_seconds=0
    )
    assert "--mapillary-max-seconds" not in cmd


def test_the_launch_plan_carries_the_clock_stop_it_derived_from_its_own_timeout(conn):
    """`_sweep_launch_plan` is shared with the dry run; the two must agree."""
    from streetscape_metadata_tracker.scheduler import _CRAWL_CLOCK_MARGIN_S, _sweep_launch_plan

    cid = _register(conn, "Metro", width=5_000, height=5_000, step=20)
    city = db.resolve_city(conn, cid)
    plan = _sweep_launch_plan(
        _every_channel_cfg(),
        city,
        "mapillary",
        conn,
        est=100,
        remaining=10_000,
        remaining_s=None,
        city_channels=["mapillary"],
    )
    assert plan.skip is None
    assert 0 < plan.max_seconds < plan.timeout_s
    assert plan.max_seconds == plan.timeout_s - _CRAWL_CLOCK_MARGIN_S


@pytest.mark.parametrize(
    ("pause_line", "expected"),
    [
        (
            "mapillary crawl paused at 2/9 tiles (stopped by its wall-clock budget); re-run",
            "stopped by its wall-clock budget",
        ),
        (
            "mapillary crawl paused at 2/9 tiles (stopped by its request cap); re-run",
            "stopped by its request cap",
        ),
    ],
)
def test_a_paused_childs_reason_names_the_ceiling_that_paused_it(
    conn, monkeypatch, tmp_path, pause_line, expected
):
    """The night's log has to say whether the budget or the clock paused a crawl,
    and the exception never crosses the process boundary -- so the scheduler
    reads the child's own pause line, and the LAST one, since child logs are
    appended across attempts."""
    from streetscape_metadata_tracker import scheduler as sched
    from streetscape_metadata_tracker.download_common import (
        SWEEP_INCOMPLETE_EXIT_CODE,
        SWEEP_STOP_PHRASES,
    )

    other = next(p for p in SWEEP_STOP_PHRASES.values() if p != expected)
    cid = _register(conn, "Bend", width=1000, height=1000, step=20)
    city = db.resolve_city(conn, cid)

    def fake_run(cmd, timeout=None, cwd=None, stdout=None, **kwargs):
        # An earlier attempt's pause first: the reason must name the latest.
        stdout.write(f"mapillary crawl paused at 1/9 tiles ({other}); re-run\n")
        stdout.write(pause_line + "\n")

        class R:
            returncode = SWEEP_INCOMPLETE_EXIT_CODE

        return R()

    monkeypatch.setattr(sched.subprocess, "run", fake_run)
    cfg = SchedulerConfig(log_dir=str(tmp_path))
    outcome = sched._run_collection_subprocess(cfg, ["x"], 60, city, "mapillary", date(2026, 7, 1))
    assert outcome.exit_code == SWEEP_INCOMPLETE_EXIT_CODE
    assert "crawl paused" in outcome.reason, "83 must read as a pause, not a bare exit code"
    assert expected in outcome.reason
    assert other not in outcome.reason


# ── Deadline deferral of non-resumable channels (issue #373) ────────────────
#
# Fixture geometry, at SchedulerConfig's 24,000/min and the 180-min floor:
# a 1 km grid's gsv estimate is 619 s (the 600 s fixed slack plus pacing) and a
# 20 km grid's is 8,115 s (~2.25 h). Both are BELOW the 10,800 s floor, which
# is what lets the first test tell the estimate from the floored timeout.


def _deadline_recorder(sched, monkeypatch):
    """Record every launch's channel and timeout; every child succeeds."""
    launched = []

    def fake_run(cfg, city, today, provider="gsv", **kwargs):
        launched.append((city.city_id, provider, kwargs.get("timeout_s")))
        return True

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    return launched


def _attempt_recorder(sched, monkeypatch):
    """Spy on db.record_attempt so a test can assert nothing was recorded."""
    calls = []
    real = sched.db.record_attempt

    def spy(conn_, city_id, **kwargs):
        calls.append((city_id, kwargs.get("provider"), kwargs.get("success")))
        return real(conn_, city_id, **kwargs)

    monkeypatch.setattr(sched.db, "record_attempt", spy)
    return calls


def _gsv_cfg(**overrides):
    return SchedulerConfig(
        providers={"gsv": ProviderConfig(enabled=True, daily_request_budget=10_000_000)},
        **overrides,
    )


def test_the_floor_is_not_the_deadline_predictor(conn, monkeypatch):
    """A small gsv city (estimate 619 s) with an hour left -- LESS than the
    180-min floor -- still launches, clamped to the hour exactly as before
    #373. Predicting with the floored timeout would defer every gsv city for
    the last three hours of every night."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    cfg = _gsv_cfg()
    assert sched.city_timeout_estimate_seconds(cfg, city, "gsv") < 3600
    assert sched.city_timeout_seconds(cfg, city, "gsv") > 3600, "the floor must exceed the hour"
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()

    result = _run_channels(
        sched, cfg, conn, city, ["gsv"], batch_deadline=3600.0, deadline_deferred=deferred
    )

    assert launched == [(city.city_id, "gsv", 3600)]
    assert result == (1, 1, 0)
    assert not deferred


def test_a_non_resumable_child_that_cannot_fit_is_deferred_not_launched(conn, monkeypatch):
    """A 2.25 h gsv city with an hour left: nothing launched, nothing recorded
    (so it stays due and consecutive_failures is untouched), counted per
    channel, and attempted == 0 so it costs the batch no city-cap slot."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Mid", width=20_000, height=20_000, step=20))
    cfg = _gsv_cfg()
    assert sched.city_timeout_estimate_seconds(cfg, city, "gsv") > 2 * 3600
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    launched = _deadline_recorder(sched, monkeypatch)
    attempts = _attempt_recorder(sched, monkeypatch)
    failures_before = conn.execute(
        "SELECT COALESCE(SUM(consecutive_failures), 0) FROM schedule_state"
    ).fetchone()[0]
    deferred: Counter[str] = Counter()

    result = _run_channels(
        sched, cfg, conn, city, ["gsv"], batch_deadline=3600.0, deadline_deferred=deferred
    )

    assert launched == []
    assert attempts == []
    assert result == (0, 0, 0), "not an attempt, not a budget skip"
    assert deferred == Counter({"gsv": 1})
    assert (
        conn.execute(
            "SELECT COALESCE(SUM(consecutive_failures), 0) FROM schedule_state"
        ).fetchone()[0]
        == failures_before
    )


def test_no_batch_deadline_never_defers(conn, monkeypatch):
    """The operator / assess-city path passes batch_deadline=None: even a city
    needing ~19 h launches, with its full unclamped timeout."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Huge", width=60_000, height=60_000, step=20))
    cfg = _gsv_cfg()
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()

    _run_channels(sched, cfg, conn, city, ["gsv"], batch_deadline=None, deadline_deferred=deferred)

    assert launched == [(city.city_id, "gsv", sched.city_timeout_seconds(cfg, city, "gsv"))]
    assert launched[0][2] > 12 * 3600
    assert not deferred


def test_an_unknowable_estimate_never_defers(conn, monkeypatch):
    """Pacing disabled leaves nothing to derive a need from, so the estimate is
    None and the child launches under the clamp exactly as before #373."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Huge", width=60_000, height=60_000, step=20))
    cfg = _gsv_cfg(max_requests_per_minute=0)
    assert sched.city_timeout_estimate_seconds(cfg, city, "gsv") is None
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()

    _run_channels(sched, cfg, conn, city, ["gsv"], batch_deadline=400.0, deadline_deferred=deferred)

    assert launched == [(city.city_id, "gsv", 400)]
    assert not deferred


def test_resumable_channels_take_their_launch_plan_not_the_deadline_gate(conn, monkeypatch):
    """Every resumable channel, with a need no night could hold: each still
    reaches _sweep_launch_plan and launches capped, because a capped sweep
    PAUSES at its cap (exit 83, amnestied) instead of being killed."""
    from streetscape_metadata_tracker import scheduler as sched

    resumable = sorted(p for p in sched.CHANNEL_HOSTS if sched.is_resumable_channel(p))
    assert len(resumable) == 6
    city = db.resolve_city(conn, _register(conn, "Mid", width=12_000, height=12_000, step=20))
    cfg = SchedulerConfig(
        providers={p: ProviderConfig(enabled=True, daily_request_budget=40_000) for p in resumable}
    )
    monkeypatch.setattr(sched, "city_timeout_estimate_seconds", lambda *a, **k: 10**9)
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    planned = []
    real_plan = sched._sweep_launch_plan

    def spy_plan(cfg_, city_, channel, *a, **k):
        planned.append(channel)
        return real_plan(cfg_, city_, channel, *a, **k)

    monkeypatch.setattr(sched, "_sweep_launch_plan", spy_plan)
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()

    for channel in resumable:
        _run_channels(
            sched, cfg, conn, city, [channel], batch_deadline=3600.0, deadline_deferred=deferred
        )

    assert planned == resumable
    assert [p for _cid, p, _t in launched] == resumable
    assert not deferred


def test_a_fully_deferred_city_costs_no_city_cap_slot(conn, monkeypatch):
    """Cap 1: the first city defers its only channel, so it is not counted,
    earns no inter-city sleep, and the second (small) city is still collected.
    The loop hands the per-channel count back in its return tuple."""
    from streetscape_metadata_tracker import scheduler as sched

    big = db.resolve_city(conn, _register(conn, "Mid", width=20_000, height=20_000, step=20))
    small = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    sleeps = []
    monkeypatch.setattr(sched.time, "sleep", lambda s: sleeps.append(s))
    launched = _deadline_recorder(sched, monkeypatch)

    result = sched._run_city_loop(
        _gsv_cfg(),
        conn,
        date(2026, 7, 2),
        [big, small],
        {big.city_id: ["gsv"], small.city_id: ["gsv"]},
        3600.0,
        threading.Event(),
        max_cities=1,
    )

    processed, succeeded, attempted, skipped_budget, stop_reason = result[:5]
    assert launched == [(small.city_id, "gsv", 3600)]
    assert (processed, succeeded, attempted, skipped_budget) == (1, 1, 1, 0)
    assert stop_reason is None
    # deadline_deferred is second to last since ceiling_skipped joined the tuple (#456).
    assert result[-2] == Counter({"gsv": 1})
    assert sleeps == []


@pytest.mark.parametrize("lanes", [1, 2])
def test_a_deferred_first_channel_defers_the_whole_city(conn, monkeypatch, caplog, lanes):
    """One city, one call: the 2.25 h gsv grid run -- the city's FIRST channel
    -- defers, so its ~35 min walk and both Mapillary channels defer with it,
    each counted, logged once. Run alone they would land tonight and the grid
    later, un-pairing the city, and add per-IP Mapillary volume on a night
    that bought no grid run. Both lane counts, since with lanes the rest of
    the city would otherwise launch in the same pass."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Mid", width=20_000, height=20_000, step=20))
    cfg = _street_cfg(max_concurrent_channels=lanes)
    assert sched.city_timeout_estimate_seconds(cfg, city, "gsv", conn=conn) > 3600
    assert sched.city_timeout_estimate_seconds(cfg, city, "gsv_streets", conn=conn) < 3600
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()
    providers = ["gsv", "gsv_streets", "mapillary", "mapillary_streets"]

    with caplog.at_level(logging.INFO):
        result = _run_channels(
            sched, cfg, conn, city, providers, batch_deadline=3600.0, deadline_deferred=deferred
        )

    assert launched == []
    assert result == (0, 0, 0)
    assert deferred == Counter(dict.fromkeys(providers, 1))
    rest = [r.message for r in caplog.records if "deferring the rest of this city" in r.message]
    assert rest == [
        f"{city.city_id}: deferring the rest of this city "
        f"(gsv_streets, mapillary, mapillary_streets) so its snapshots stay paired (#373)."
    ]


def test_a_walk_is_judged_on_its_own_estimate_once_its_grid_launched(conn, monkeypatch):
    """The grid fits and launches; the walk's own need does not fit and it
    defers alone. With the grid landed, that walk is recorded as a DEADLINE
    stranding on the breaker -- the city is not gsv-due for ~83 days."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    cfg = _street_cfg()
    real = sched.city_timeout_estimate_seconds
    monkeypatch.setattr(
        sched,
        "city_timeout_estimate_seconds",
        lambda cfg_, c, p, conn=None: 7200 if p == "gsv_streets" else real(cfg_, c, p, conn=conn),
    )
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()
    breaker = sched.HostBreaker()

    result = _run_channels(
        sched,
        cfg,
        conn,
        city,
        ["gsv", "gsv_streets"],
        batch_deadline=3600.0,
        deadline_deferred=deferred,
        ceiling_skipped=Counter(),
        blocked_hosts=breaker,
    )

    assert [p for _cid, p, _t in launched] == ["gsv"]
    assert result == (1, 1, 0)
    assert deferred == Counter({"gsv_streets": 1})
    assert breaker.stranded == {city.city_id: ["gsv_streets"]}
    assert breaker.deadline_stranded == {(city.city_id, "gsv_streets")}
    assert not breaker, "no host refused anything"


def test_a_deadline_deferral_is_on_the_done_line_and_is_not_a_failure(conn, monkeypatch, caplog):
    """Alpha's two channels need more than any night holds and defer; Beta
    collects. The Done line names the count per channel apart from the budget
    and sibling deferrals, and at failure_threshold=1 the night neither alerts
    nor exits nonzero -- nothing failed, the night was full."""
    from streetscape_metadata_tracker import scheduler as sched

    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    real_estimate = sched.city_timeout_estimate_seconds

    def estimate(cfg, city, provider, conn=None):
        if city.city_id == alpha:
            return 10**9
        return real_estimate(cfg, city, provider, conn=conn)

    monkeypatch.setattr(sched, "city_timeout_estimate_seconds", estimate)
    cfg = SchedulerConfig(
        providers={
            "gsv": ProviderConfig(enabled=True, daily_request_budget=10_000_000),
            "gsv_streets": ProviderConfig(enabled=True, daily_request_budget=2_000_000),
        },
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=1),
    )
    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        return True

    with caplog.at_level(logging.INFO):
        rc, alerts = _drive_night(monkeypatch, conn, cfg, run_one)

    assert ran == [(beta, "gsv"), (beta, "gsv_streets")]
    done = _done_line(caplog)
    assert "2/2 runs succeeded across 1 cities" in done
    assert "; 2 channel(s) deferred for the deadline (gsv 1, gsv_streets 1)" in done
    assert "deferred for budget" not in done
    assert rc == 0
    assert alerts == []


@pytest.mark.parametrize("remaining_s", [None, 1, 1800, 10**6])
def test_the_timeout_is_the_clamped_floored_estimate_on_every_arm(conn, remaining_s):
    """city_timeout_seconds == clamp(max(floor, estimate)), or clamp(floor)
    when the estimate is None, for every scheduled channel plus an unknown
    one -- so the deferral's predictor and the child's timeout cannot drift.
    Both sizes, so both sides of max() are taken on every derived arm."""
    from streetscape_metadata_tracker import scheduler as sched

    channels = sorted(sched.CHANNEL_HOSTS)
    assert len(channels) == 8
    cfg = SchedulerConfig(
        providers={p: ProviderConfig(enabled=True, daily_request_budget=10**7) for p in channels}
    )
    floor = cfg.city_timeout_minutes * 60
    small = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    giant = db.resolve_city(conn, _register(conn, "Giant", width=150_000, height=150_000, step=20))

    def clamp(v):
        return v if remaining_s is None else int(max(300, min(v, remaining_s)))

    over_floor = set()
    for city in (small, giant):
        for channel in [*channels, "not_a_channel"]:
            estimate = sched.city_timeout_estimate_seconds(cfg, city, channel, conn=conn)
            expected = clamp(floor if estimate is None else max(floor, estimate))
            got = sched.city_timeout_seconds(cfg, city, channel, conn=conn, remaining_s=remaining_s)
            assert got == expected, (city.city_id, channel)
            if estimate is not None and estimate > floor:
                over_floor.add(channel)
            if city is small:
                assert estimate is None or estimate < floor, channel
    assert over_floor == set(channels), "every derived arm must be exercised above the floor"
    assert sched.city_timeout_estimate_seconds(cfg, giant, "not_a_channel") is None
    unpaced = SchedulerConfig(max_requests_per_minute=0)
    assert sched.city_timeout_estimate_seconds(unpaced, giant, "gsv") is None


# Literal timeouts computed by the PRE-#373 `city_timeout_seconds` (commit
# 2a94a68) on the fixture geometry above, all eight channels enabled at their
# defaults. The refactor into estimate + `_clamp_timeout` was checked against
# that formula on 120 (city, channel, remaining_s) shapes with no difference;
# these are the ones where a derived arm clears the floor, plus both clamps.
# Hard-coded so a later refactor cannot move a child's timeout silently -- the
# equality test above would stay green if the estimate and the timeout moved
# TOGETHER.
#
# The kartaview row is the one deliberate move: #452 changed the DEFAULT pace
# from 16/min to the anonymous 1.5/min, and this fixture runs every channel at
# its default, so the same pre-#373 formula now reads 2,450,400 (it read 230,268
# at 16/min). The formula did not change; its input did.
_PRE_373_TIMEOUTS = [
    ("Bend", 1000, "gsv", None, 10_800),
    ("Giant", 150_000, "gsv", None, 422_587),
    ("Giant", 150_000, "gsv", 7200, 7200),
    ("Giant", 150_000, "gsv", 1, 300),
    ("Giant", 150_000, "gsv_streets", None, 84_412),
    ("Giant", 150_000, "kartaview", None, 2_450_400),
    ("Giant", 150_000, "mapillary", None, 14_628),
    ("Giant", 150_000, "panoramax", None, 110_895),
]


@pytest.mark.parametrize("name, width, channel, remaining_s, expected", _PRE_373_TIMEOUTS)
def test_the_timeout_numbers_are_the_pre_373_ones(
    conn, name, width, channel, remaining_s, expected
):
    from streetscape_metadata_tracker import scheduler as sched

    channels = sorted(sched.CHANNEL_HOSTS)
    cfg = SchedulerConfig(
        providers={p: ProviderConfig(enabled=True, daily_request_budget=10**7) for p in channels}
    )
    city = db.resolve_city(conn, _register(conn, name, width=width, height=width, step=20))

    got = sched.city_timeout_seconds(cfg, city, channel, conn=conn, remaining_s=remaining_s)

    assert got == expected


def test_the_loop_stops_once_no_paced_channel_can_launch(conn, monkeypatch, caplog):
    """500 s left -- above the 300 s clamp floor, below the 600 s fixed slack
    every paced derivation carries. No non-resumable channel can fit and no
    resumable one can afford a request, so the loop stops with the deadline
    reason instead of walking all 30 cities: nothing deferred or budget-skipped
    is counted, and the log is not a line per channel. At 601 s it still asks."""
    from streetscape_metadata_tracker import scheduler as sched

    cities = [
        db.resolve_city(conn, _register(conn, f"C{i:02d}", width=1000, height=1000, step=20))
        for i in range(30)
    ]
    cfg = _street_cfg()
    providers = {
        c.city_id: ["gsv", "gsv_streets", "mapillary", "mapillary_streets"] for c in cities
    }
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    launched = _deadline_recorder(sched, monkeypatch)

    with caplog.at_level(logging.INFO):
        result = sched._run_city_loop(
            cfg, conn, date(2026, 7, 2), cities, providers, 500.0, threading.Event(), max_cities=80
        )

    processed, succeeded, attempted, skipped_budget, stop_reason = result[:5]
    assert stop_reason == (
        f"batch deadline reached ({cfg.max_batch_hours:g} h); 30 due cities not attempted"
    )
    assert (processed, succeeded, attempted, skipped_budget) == (0, 0, 0, 0)
    assert result[-2] == Counter()
    assert launched == []
    assert len(caplog.records) < 5

    asked = []
    real = sched._run_city_channels
    monkeypatch.setattr(
        sched, "_run_city_channels", lambda *a, **k: asked.append(a[2]) or real(*a, **k)
    )
    sched._run_city_loop(
        cfg, conn, date(2026, 7, 2), cities, providers, 601.0, threading.Event(), max_cities=80
    )
    assert asked, "above the fixed slack the loop still starts cities"


def test_the_deadline_gate_subtracts_the_clock(conn, monkeypatch):
    """The clock at 100,000 and the deadline an hour after it: a 2.25 h city
    defers. Every other test freezes the clock at 0, where comparing the need
    against `batch_deadline` itself reads the same as against the remainder."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Mid", width=20_000, height=20_000, step=20))
    monkeypatch.setattr(sched.time, "monotonic", lambda: 100_000.0)
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()

    _run_channels(
        sched, _gsv_cfg(), conn, city, ["gsv"], batch_deadline=103_600.0, deadline_deferred=deferred
    )

    assert launched == []
    assert deferred == Counter({"gsv": 1})


@pytest.mark.parametrize("need_s, launches", [(3600, True), (3601, False)])
def test_the_deadline_gate_boundary(conn, monkeypatch, need_s, launches):
    """With 3,600 s left a need of exactly 3,600 s launches (clamped to it) and
    3,601 s defers: the gate is a strict `>` against the remainder, no slack."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(sched, "city_timeout_estimate_seconds", lambda *a, **k: need_s)
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()

    _run_channels(
        sched, _gsv_cfg(), conn, city, ["gsv"], batch_deadline=3600.0, deadline_deferred=deferred
    )

    assert launched == ([(city.city_id, "gsv", 3600)] if launches else [])
    assert deferred == (Counter() if launches else Counter({"gsv": 1}))


def test_the_walk_predictor_reads_the_catalog(conn, monkeypatch):
    """A frozen street network's edge count is what prices a gsv_streets walk;
    without the catalog handle the estimate falls back to the grid-area proxy,
    which for this city is a tenth of it -- the #373 kill straight back. So
    the gate must pass `conn`: the walk defers only because it did."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    conn.execute(
        "INSERT INTO street_networks (city_id, network_type, graphml_filename, node_count,"
        " edge_count, fetched_at) VALUES (?, 'drive', 'x.graphml', 1, 200000, '2026-07-01')",
        (city.city_id,),
    )
    conn.commit()
    cfg = _street_cfg()
    with_conn = sched.city_timeout_estimate_seconds(cfg, city, "gsv_streets", conn=conn)
    without = sched.city_timeout_estimate_seconds(cfg, city, "gsv_streets")
    assert without < 3600 < with_conn
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()

    _run_channels(
        sched, cfg, conn, city, ["gsv_streets"], batch_deadline=3600.0, deadline_deferred=deferred
    )

    assert launched == []
    assert deferred == Counter({"gsv_streets": 1})


def test_a_launched_channel_derives_its_estimate_once(conn, monkeypatch):
    """The gate's estimate is handed to `_clamp_timeout`, not re-derived by
    `city_timeout_seconds`: a launched gsv channel reads `estimate_requests`
    twice -- once for the budget (`_channel_estimate`), once for its wall-clock
    derivation -- never three times."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    launched = _deadline_recorder(sched, monkeypatch)
    calls = []
    real = sched.estimate_requests

    def spy(*a, **k):
        calls.append(a[1])
        return real(*a, **k)

    monkeypatch.setattr(sched, "estimate_requests", spy)

    _run_channels(sched, _gsv_cfg(), conn, city, ["gsv"], batch_deadline=3600.0)

    assert launched == [(city.city_id, "gsv", 3600)]
    assert calls == ["gsv", "gsv"]


@pytest.mark.parametrize("need_s, warns", [(12 * 3600 + 1, True), (12 * 3600, False)])
def test_a_channel_no_night_can_hold_warns(conn, monkeypatch, caplog, need_s, warns):
    """Before #373 a child that could never fit was killed, alerted on and
    quarantined after five nights; deferred, it must not become one INFO line
    a night forever. A need past the whole max_batch_hours window WARNS with
    the remedies; one that could fit an emptier night stays INFO."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(sched, "city_timeout_estimate_seconds", lambda *a, **k: need_s)
    _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()

    with caplog.at_level(logging.INFO):
        _run_channels(
            sched,
            _gsv_cfg(max_batch_hours=12),
            conn,
            city,
            ["gsv"],
            batch_deadline=3600.0,
            deadline_deferred=deferred,
            ceiling_skipped=Counter(),
        )

    assert deferred == Counter({"gsv": 1})
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    if warns:
        assert len(warnings) == 1
        assert "can NEVER fit a night" in warnings[0]
        assert "max_batch_hours = 12 h" in warnings[0]
        assert "resize_city.py" in warnings[0] and "--force" in warnings[0]
    else:
        assert warnings == []


def test_a_walk_the_deadline_strands_is_counted_logged_with_its_command_and_does_not_alert(
    conn, monkeypatch, caplog
):
    """Alpha's grid lands, then its walk's need exceeds the remainder. The
    walk is deferred ONCE (the retry pass never sees it) and the city is
    STRANDED -- not gsv-due for ~83 days -- so the Done line counts it. But a
    deadline stranding alone is routine once nights end on the deadline, so
    it does NOT alert and the night exits 0; the operator's recovery command
    is in the stranding's own WARNING line instead."""
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    real = _sched.city_timeout_estimate_seconds

    def estimate(cfg, city, provider, conn=None):
        return 10**9 if provider == "gsv_streets" else real(cfg, city, provider, conn=conn)

    monkeypatch.setattr(_sched, "city_timeout_estimate_seconds", estimate)
    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        return True

    with caplog.at_level(logging.INFO):
        rc, alerts = _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    assert ran == [(alpha, "gsv")]
    done = _done_line(caplog)
    assert "; 1 channel(s) deferred for the deadline (gsv_streets 1)" in done
    assert "; 1 city(ies) STRANDED un-walked (1 by the batch deadline)" in done
    assert not any("End-of-night retry" in r.message for r in caplog.records)
    assert rc == 0
    assert alerts == []
    [line] = [
        r.message
        for r in caplog.records
        if r.levelno == logging.WARNING and "STRANDED" in r.message and "deadline" in r.message
    ]
    assert _alert_commands(line.split("keep the pair: ", 1)[1]) == [
        ["run-due", "--provider", "gsv_streets", "--city", alpha]
    ]


def test_the_retry_pass_never_defers_a_walk_it_cannot_fit(conn, monkeypatch, caplog):
    """Alpha's walk is refused by Overpass and stranded; by the retry pass the
    host serves again but the walk no longer fits the remainder. The pass
    prices it BEFORE its call, so it stays stranded for its original reason
    and is never counted as a deadline deferral too -- one walk, one report."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, _recovering_probe([True]))
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    ran, run_one = _refuse_alpha_first_walk(alpha)
    _record_waits(monkeypatch)
    in_pass = {"on": False}
    real_pass = _sched._retry_stranded_walks

    def wrapped(*a, **k):
        in_pass["on"] = True
        return real_pass(*a, **k)

    monkeypatch.setattr(_sched, "_retry_stranded_walks", wrapped)
    real = _sched.city_timeout_estimate_seconds

    def estimate(cfg, city, provider, conn=None):
        if in_pass["on"] and provider == "gsv_streets":
            return 10**9
        return real(cfg, city, provider, conn=conn)

    monkeypatch.setattr(_sched, "city_timeout_estimate_seconds", estimate)

    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, _two_walk_cfg(), run_one)

    assert ran == [(alpha, "gsv"), (alpha, "gsv_streets")], "the pass launched nothing"
    done = _done_line(caplog)
    assert "deferred for the deadline" not in done
    assert "; 1 city(ies) STRANDED un-walked" in done
    assert "by the batch deadline" not in done, "the host reason, not the deadline"
    assert any(
        r.message.startswith(f"{alpha} [gsv_streets]: stays stranded — the deadline")
        for r in caplog.records
    )


def test_a_deferral_past_the_deadline_logs_zero_minutes_not_negative(conn, monkeypatch, caplog):
    """A serial sibling can run past the deadline, leaving the remainder
    negative when the next channel is priced; the log says 0 min, not -1."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    monkeypatch.setattr(sched.time, "monotonic", lambda: 3630.0)
    _deadline_recorder(sched, monkeypatch)

    with caplog.at_level(logging.INFO):
        _run_channels(sched, _gsv_cfg(), conn, city, ["gsv"], batch_deadline=3600.0)

    [line] = [r.message for r in caplog.records if "deferring —" in r.message]
    assert "and 0 min remain" in line


def test_the_retry_pass_does_not_start_inside_the_dead_zone(conn, monkeypatch, caplog):
    """A 1 h night: Alpha's Mapillary census lands, its walk is refused by
    Overpass and stranded, and that refusal leaves 500 s -- above the 300 s
    clamp floor, below the 600 s fixed slack. The loop is done, and the retry
    pass must not start: asking would spend a real Overpass re-check and then
    floor-skip the resumable walk into "deferred for budget" (#373)."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    probe = _recovering_probe([True])
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, probe)
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    now = [1_000.0]
    monkeypatch.setattr(_sched.time, "monotonic", lambda: now[0])
    cfg = SchedulerConfig(
        providers={
            "mapillary": ProviderConfig(enabled=True, daily_request_budget=40_000),
            "mapillary_streets": ProviderConfig(enabled=True, daily_request_budget=5_000),
        },
        max_batch_hours=1,
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=99),
    )
    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        if provider == "mapillary_streets":
            now[0] += 3600 - 500
            return _blocked_outcome(HOST_OVERPASS)
        return True

    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, cfg, run_one)

    assert ran == [(alpha, "mapillary"), (alpha, "mapillary_streets")]
    assert probe.calls == [], "no Overpass re-check spent in the dead zone"
    done = _done_line(caplog)
    assert "deferred for budget" not in done
    assert "1 city(ies) STRANDED un-walked" in done
    assert not any("End-of-night retry" in r.message for r in caplog.records)


def test_the_alert_marks_a_deadline_stranding_when_the_night_alerts_for_another_reason(
    conn, monkeypatch
):
    """Alpha's walk is stranded by the deadline, which alone would not alert;
    Beta's grid run FAILS at failure_threshold 1, which does. The STRANDED
    paragraph then lists Alpha with its reason, so the operator can tell it
    from a host stranding (which waits for the host)."""
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    _no_salvage(_sched, monkeypatch)
    real = _sched.city_timeout_estimate_seconds

    def estimate(cfg, city, provider, conn=None):
        if city.city_id == alpha and provider == "gsv_streets":
            return 10**9
        return real(cfg, city, provider, conn=conn)

    monkeypatch.setattr(_sched, "city_timeout_estimate_seconds", estimate)
    cfg = SchedulerConfig(
        providers={
            "gsv": ProviderConfig(enabled=True, daily_request_budget=10_000_000),
            "gsv_streets": ProviderConfig(enabled=True, daily_request_budget=2_000_000),
        },
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=1),
    )

    rc, alerts = _drive_night(
        monkeypatch,
        conn,
        cfg,
        lambda city, provider: not (city.city_id == beta and provider == "gsv"),
    )

    assert rc == 1
    [(_subject, body)] = alerts
    assert f"{alpha} (gsv_streets: the batch deadline)" in body
    assert "never retries a walk marked `the batch deadline`" in body


def test_a_walk_deferred_after_its_grid_FAILED_is_not_stranded(conn, monkeypatch):
    """The grid run fails and the walk defers: the city is still gsv-due, so
    it comes back tomorrow with both, and nothing is stranded."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    real = sched.city_timeout_estimate_seconds
    monkeypatch.setattr(
        sched,
        "city_timeout_estimate_seconds",
        lambda cfg_, c, p, conn=None: 7200 if p == "gsv_streets" else real(cfg_, c, p, conn=conn),
    )
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    _no_salvage(sched, monkeypatch)
    monkeypatch.setattr(sched, "_run_one_city", lambda *a, **k: False)
    breaker = sched.HostBreaker()
    deferred: Counter[str] = Counter()

    _run_channels(
        sched,
        _street_cfg(),
        conn,
        city,
        ["gsv", "gsv_streets"],
        batch_deadline=3600.0,
        deadline_deferred=deferred,
        ceiling_skipped=Counter(),
        blocked_hosts=breaker,
        record_failures=False,
    )

    assert deferred == Counter({"gsv_streets": 1})
    assert breaker.stranded == {}
    assert breaker.deadline_stranded == set()


def test_a_deferred_first_WALK_defers_only_itself(conn, monkeypatch):
    """A city excluded from gsv leads with its walk. A deferred walk has no
    grid to pair with, so the whole-city rule does not fire: only the walk
    defers, and the Mapillary census still launches."""
    from streetscape_metadata_tracker import scheduler as sched

    city = db.resolve_city(conn, _register(conn, "Bend", width=1000, height=1000, step=20))
    real = sched.city_timeout_estimate_seconds
    monkeypatch.setattr(
        sched,
        "city_timeout_estimate_seconds",
        lambda cfg_, c, p, conn=None: 7200 if p == "gsv_streets" else real(cfg_, c, p, conn=conn),
    )
    monkeypatch.setattr(sched.time, "monotonic", lambda: 0.0)
    launched = _deadline_recorder(sched, monkeypatch)
    deferred: Counter[str] = Counter()

    _run_channels(
        sched,
        _street_cfg(),
        conn,
        city,
        ["gsv_streets", "mapillary"],
        batch_deadline=3600.0,
        deadline_deferred=deferred,
        ceiling_skipped=Counter(),
    )

    assert [p for _cid, p, _t in launched] == ["mapillary"]
    assert deferred == Counter({"gsv_streets": 1})


def test_the_retry_pass_stops_between_walks_inside_the_dead_zone(conn, monkeypatch, caplog):
    """The PER-WALK gate, apart from the pre-start one: the pass starts with
    most of a 1 h night left, Alpha's retried walk lands and its child uses
    the clock down to 500 s. Beta's walk must not be asked: under the 600 s
    fixed slack a resumable walk can only floor-skip into "deferred for
    budget", and asking would spend the breaker's attention for nothing."""
    from streetscape_metadata_tracker.download_common import HOST_OVERPASS

    monkeypatch.setattr(_sched, "HOST_RECHECK_COOLDOWN_S", 0)
    # Loop: Beta's launch re-checks and is refused (so it strands too); the
    # pass: Alpha's ask re-checks and clears.
    probe = _recovering_probe([False, True])
    monkeypatch.setitem(_sched.HOST_RECHECKS, HOST_OVERPASS, probe)
    alpha = _register(conn, "Alpha", width=1000, height=1000, step=20)
    beta = _register(conn, "Beta", width=1000, height=1000, step=20)
    _record_waits(monkeypatch)
    now = [1_000.0]
    monkeypatch.setattr(_sched.time, "monotonic", lambda: now[0])
    cfg = SchedulerConfig(
        providers={
            "mapillary": ProviderConfig(enabled=True, daily_request_budget=40_000),
            "mapillary_streets": ProviderConfig(enabled=True, daily_request_budget=5_000),
        },
        max_batch_hours=1,
        publish_enabled=False,
        alerts=AlertConfig(enabled=True, failure_threshold=99),
    )
    ran = []

    def run_one(city, provider):
        ran.append((city.city_id, provider))
        if provider == "mapillary_streets" and city.city_id == alpha:
            if ran.count((alpha, "mapillary_streets")) == 1:
                return _blocked_outcome(HOST_OVERPASS)
            now[0] = 1_000.0 + 3600 - 500  # the retried child leaves 500 s
        return True

    with caplog.at_level(logging.INFO):
        _drive_night(monkeypatch, conn, cfg, run_one)

    assert ran == [
        (alpha, "mapillary"),
        (alpha, "mapillary_streets"),
        (beta, "mapillary"),
        (alpha, "mapillary_streets"),
    ]
    assert len(probe.calls) == 2, "Beta's walk was never asked about in the pass"
    done = _done_line(caplog)
    assert "deferred for budget" not in done
    assert "1 stranded walk(s) recovered" in done
    assert "1 city(ies) STRANDED un-walked" in done
    assert "during the end-of-night retry; 1 stranded walk(s) not retried" in done


# ── A shared rolling-24h budget per per-IP host (issue #385) ────────────────
#
# Block 4 (2026-09-28 02:27 PDT) landed after ~4,600 tile requests in ~24.5 h:
# a daytime mapillary_streets catch-up charged to the NEXT UTC date, plus the
# first 80-city night. Neither channel's daily budget was exceeded, because each
# read only its own api_usage row for one UTC date. These pin the pool both
# Mapillary channels now draw from, counted over a rolling 24 h.

_HB_NOW = datetime(2026, 9, 28, 6, 0, tzinfo=UTC)
_HB_TODAY = _HB_NOW.date()


def _host_budget_cfg(tmp_path, *, hosts="3000", mapillary_budget=40_000, walk_budget=5_000):
    """Load a Mapillary-pair config THROUGH the loader (never hand-built).

    ``hosts`` is the [hosts.mapillary_tiles] budget as TOML text, None for no
    [hosts] section at all, or a raw TOML block when it starts with ``[``.
    """
    if hosts is None:
        hosts_block = ""
    elif hosts.startswith("["):
        hosts_block = hosts
    else:
        hosts_block = f"[hosts.mapillary_tiles]\nrolling_24h_request_budget = {hosts}\n"
    path = tmp_path / "hosts.toml"
    path.write_text(
        "[providers.gsv]\nenabled = false\n\n"
        f"[providers.mapillary]\nenabled = true\ndaily_request_budget = {mapillary_budget}\n"
        "max_requests_per_minute = 40\njitter = 0.6\n\n"
        f"[providers.mapillary_streets]\nenabled = true\ndaily_request_budget = {walk_budget}\n"
        "max_requests_per_minute = 40\njitter = 0.6\n\n"
        f'[paths]\ndata_dir = "{tmp_path / "data"}"\nlog_dir = "{tmp_path / "logs"}"\n'
        f'backup_dir = "{tmp_path / "backups"}"\n\n' + hosts_block
    )
    return load_scheduler_config(str(path))


def _seed_host(conn, n, at, provider="mapillary_streets"):
    """Put ``n`` tile requests in host_usage at ``at`` -- and nowhere else."""
    conn.execute(
        "INSERT INTO host_usage VALUES (?, 'mapillary_tiles', ?, ?)", (at.isoformat(), provider, n)
    )
    conn.commit()


def _host_run(monkeypatch, conn, cfg, calls, *, spend=0, **run_kwargs):
    """cmd_run_due with a fake child that ledgers ``min(spend, cap)`` the way the real one does.

    The spend goes through ``db.add_api_usage`` -- the real write seam -- so the
    next launch's read sees it exactly as it would in production.
    """
    from streetscape_metadata_tracker import scheduler as sched

    def fake(cfg_, city, today_, provider="gsv", request_cap=None, **kwargs):
        calls.append((city.city_id, provider, dict(kwargs, request_cap=request_cap)))
        n = spend if request_cap is None else min(spend, request_cap)
        if n:
            db.add_api_usage(conn, today_, n, provider)
        return True

    monkeypatch.setattr(sched, "_run_one_city", fake)
    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)
    return sched.cmd_run_due(cfg, today=_HB_TODAY, **run_kwargs)


def _caps(calls, provider):
    return [c[2]["request_cap"] for c in calls if c[1] == provider]


def test_block_4s_catch_up_then_night_is_gated_across_the_utc_boundary(
    conn, monkeypatch, tmp_path, frozen_utc_clock
):
    """Block 4's shape: 1,444 from a catch-up 9 h ago, on the PREVIOUS UTC date.

    The channel's own daily row is empty (the catch-up was the other channel,
    and yesterday), so only a rolling window that reaches back across midnight
    can see it. Each city's cap is 3,000 minus the catch-up minus what this
    night's earlier city already spent.
    """
    frozen_utc_clock(_HB_NOW - timedelta(hours=9))
    db.add_api_usage(conn, _HB_TODAY - timedelta(days=1), 1444, "mapillary_streets")
    frozen_utc_clock(_HB_NOW)
    for name in ("Bend", "Corvallis"):
        _register(conn, name)
    cfg = _host_budget_cfg(tmp_path)

    calls = []
    _host_run(monkeypatch, conn, cfg, calls, spend=300, requested_providers=["mapillary"])

    assert _caps(calls, "mapillary") == [3000 - 1444, 3000 - 1444 - 300]


def test_the_budget_is_shared_by_both_channels_on_the_host(
    conn, monkeypatch, tmp_path, frozen_utc_clock
):
    """The grid channel's 2,500 leaves the walk 500, whatever the walk's own row says."""
    frozen_utc_clock(_HB_NOW - timedelta(hours=1))
    db.add_api_usage(conn, _HB_TODAY, 2500, "mapillary")
    frozen_utc_clock(_HB_NOW)
    _register(conn, "Bend")
    cfg = _host_budget_cfg(tmp_path)
    assert db.get_api_usage(conn, _HB_TODAY, "mapillary_streets") == 0

    calls = []
    _host_run(monkeypatch, conn, cfg, calls, requested_providers=["mapillary_streets"])

    assert _caps(calls, "mapillary_streets") == [500]


@pytest.mark.parametrize(
    "host_used,mapillary_budget,deadline_s,cap,host_deferred,budget_skipped,host_named",
    [
        pytest.param(2500, 40_000, None, 500, 0, 0, True, id="host-governs-the-cap"),
        pytest.param(0, 800, None, 800, 0, 0, False, id="channel-governs-the-cap"),
        pytest.param(2999, 40_000, None, None, 1, 0, True, id="host-governs-the-skip"),
        pytest.param(0, 1, None, None, 0, 1, False, id="channel-governs-the-skip"),
        # Host remainder == channel remainder: the CHANNEL is the named term
        # (strictly smaller governs), so the skip is a plain budget skip.
        pytest.param(2999, 1, None, None, 0, 1, False, id="a-tie-goes-to-the-channel"),
        # The host governs the LEDGER term, but a 5 s deadline clamps the clock
        # term to 0 and that is what put the cap under the floor.
        pytest.param(2000, 40_000, 5, None, 0, 1, False, id="the-clock-binds-the-skip"),
    ],
)
def test_the_remainder_is_the_minimum_and_the_skip_names_its_ceiling(
    conn,
    monkeypatch,
    tmp_path,
    frozen_utc_clock,
    caplog,
    host_used,
    mapillary_budget,
    deadline_s,
    cap,
    host_deferred,
    budget_skipped,
    host_named,
):
    """Both directions of the minimum, for a capped launch and for a floor skip.

    A skip the HOST's window caused is counted in ``deferred_host_budget``, never
    ``skipped_budget``: the channel has budget left today, and the operator's
    lever is a different knob. Two review cases pin WHICH term bound: a tie is
    the channel's, and a skip the deadline clamp caused is the clock's even
    while the host is the smaller ledger remainder -- attributing either to the
    host would send the operator to the wrong knob. A host-capped launch names
    the host on its cap line, and nothing else does.
    """
    from streetscape_metadata_tracker import scheduler as sched

    frozen_utc_clock(_HB_NOW)
    if host_used:
        _seed_host(conn, host_used, _HB_NOW - timedelta(hours=2))
    cfg = _host_budget_cfg(tmp_path, mapillary_budget=mapillary_budget)
    city = _lane_city(conn)
    # Over every cap here, so a capped launch logs its cap line.
    monkeypatch.setattr(sched, "_channel_estimate", lambda *a, **k: 1000)
    calls = []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg_, city_, today_, provider="gsv", **kw: calls.append(kw) or True,
    )
    deferred = Counter()

    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        _attempted, _succeeded, skipped = _run_channels(
            sched,
            cfg,
            conn,
            city,
            ["mapillary"],
            deferred_host_budget=deferred,
            batch_deadline=None if deadline_s is None else time.monotonic() + deadline_s,
        )

    assert [c["request_cap"] for c in calls] == ([] if cap is None else [cap])
    assert deferred == (Counter({"mapillary_tiles": 1}) if host_deferred else Counter())
    assert skipped == budget_skipped
    city_lines = [r.getMessage() for r in caplog.records if city.city_id in r.getMessage()]
    assert city_lines, "every case here logs its decision"
    named = [line for line in city_lines if "rolling-24h budget of" in line]
    assert bool(named) == host_named, city_lines
    if host_named and cap is not None:
        assert "launching capped" in named[0] and f"{cap:,} left in the rolling-24h" in named[0]


@pytest.mark.parametrize(
    "hosts,spent,spent_hours_ago,deadline_h,launched_cap,wall_text",
    [
        # Last night's 2,947, stamped 20 h ago, ages out 4 h into a 12 h batch:
        # tonight can grant nearly all of 3,000, so the crawl launches capped at
        # the 53 left right now. Fails if the wall reads the MOMENTARY remainder.
        pytest.param("3000", 2947, 20, 12, 53, None, id="last-nights-spend-frees"),
        # THIS night's 2,947, stamped 1 h ago, is still in the window when the
        # batch ends: 53 is all tonight can ever grant, so the crawl could never
        # finish, and the wall must refuse it (a recorded failure) rather than
        # launch a capped slice whose checkpoint is discarded next week with no
        # failure at all. Fails if the ceiling is the host's FULL budget.
        pytest.param(
            "3000",
            2947,
            1,
            12,
            None,
            "will not fit tonight's 53 (53 left in the rolling-24h budget of",
            id="tonights-spend-persists",
        ),
        # A 300 budget can never grant the ~360 left, however much frees.
        pytest.param(
            "300",
            100,
            20,
            12,
            None,
            "will not fit tonight's 300 (300 is the most the rolling-24h budget of",
            id="budget-under-the-crawl",
        ),
        # No batch deadline (an operator run): nothing is assumed to age out, so
        # the ceiling is the momentary remainder -- the conservative reading.
        pytest.param("3000", 2947, 20, None, None, "will not fit tonight's 53", id="no-deadline"),
    ],
)
def test_the_age_wall_projects_against_what_tonights_batch_can_grant(
    conn,
    tmp_path,
    monkeypatch,
    caplog,
    hosts,
    spent,
    spent_hours_ago,
    deadline_h,
    launched_cap,
    wall_text,
):
    """Issue #385 review: the age wall's ceiling is the host budget minus the
    spend still in the window when the BATCH ENDS (``batch_end - 24h`` onward).

    The channel has 40,000 left, the checkpoint is 6.5 days old with ~360
    requests to go, and the arm that RECORDS A FAILURE is the question. When it
    refuses on the host, it names the host's knob.
    """
    from streetscape_metadata_tracker import clock
    from streetscape_metadata_tracker import scheduler as sched

    # Real clock, not frozen: the checkpoint's age is measured from the wall
    # clock _write_sweep_checkpoint stamps.
    now = clock.utc_now()
    city = _checkpointed_city(
        conn,
        tmp_path,
        monkeypatch,
        roots_done=10,
        root_count=100,
        days_old=6.5,
        channel="mapillary",
    )
    monkeypatch.setattr(sched, "_channel_estimate", lambda *a, **k: 400)
    calls = []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg_, city_, today_, provider="gsv", **kw: calls.append(kw) or True,
    )
    _seed_host(conn, spent, now - timedelta(hours=spent_hours_ago), provider="mapillary")
    cfg = _host_budget_cfg(tmp_path, hosts=hosts)

    with caplog.at_level(logging.WARNING, logger="streetscape_scheduler"):
        attempted, succeeded, _ = _run_channels(
            sched,
            cfg,
            conn,
            city,
            ["mapillary"],
            batch_deadline=None if deadline_h is None else time.monotonic() + deadline_h * 3600,
        )

    row = conn.execute(
        "SELECT consecutive_failures FROM schedule_state WHERE city_id = ? AND provider = ?",
        (city.city_id, "mapillary"),
    ).fetchone()
    if launched_cap is not None:
        assert [c["request_cap"] for c in calls] == [launched_cap]
        assert (attempted, succeeded) == (1, 1), "a capped launch, not a recorded failure"
        assert row is None or row["consecutive_failures"] == 0
        return
    assert calls == [] and (attempted, succeeded) == (1, 0)
    refusal = next(r.getMessage() for r in caplog.records if "refusing to resume" in r.getMessage())
    assert wall_text in refusal
    assert "raise [hosts.mapillary_tiles].rolling_24h_request_budget" in refusal


@pytest.mark.parametrize(
    "spent_hours_ago,verdict",
    [
        pytest.param(20, "launch capped at 53; resumes [host rolling-24h budget]", id="frees"),
        pytest.param(1, "REFUSED (checkpoint 6.5 d old, 10/100)", id="persists"),
    ],
)
def test_the_dry_run_age_wall_agrees_with_the_live_one(
    conn, tmp_path, monkeypatch, capsys, spent_hours_ago, verdict
):
    """Issue #385 review: the preview passes the SAME age-wall ceiling the night does.

    Its batch is assumed to start now and run ``max_batch_hours`` (10 h here),
    so 2,947 stamped 20 h ago ages out before it ends and the preview shows the
    capped launch the night makes; stamped 1 h ago it does not, and the preview
    shows the refusal. Handing the plan ``remainder.remaining`` (or no batch
    end) instead turns the first case into a refusal the night never makes.
    """
    from streetscape_metadata_tracker import clock
    from streetscape_metadata_tracker import scheduler as sched

    now = clock.utc_now()
    city = _checkpointed_city(
        conn,
        tmp_path,
        monkeypatch,
        roots_done=10,
        root_count=100,
        days_old=6.5,
        channel="mapillary",
    )
    _seed_host(conn, 2947, now - timedelta(hours=spent_hours_ago), provider="mapillary")
    cfg = _host_budget_cfg(tmp_path)
    assert cfg.max_batch_hours == 10
    monkeypatch.setattr(sched, "_channel_estimate", lambda *a, **k: 400)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    assert (
        sched.cmd_run_due(cfg, dry_run=True, today=now.date(), requested_providers=["mapillary"])
        == 0
    )
    line = next(line for line in capsys.readouterr().out.splitlines() if city.city_id in line)
    assert line.split("req  ", 1)[1] == verdict


def test_the_dry_runs_own_spend_counts_against_a_later_citys_age_wall(
    conn, tmp_path, monkeypatch, capsys
):
    """Issue #385 review: spend the PREVIEW simulates tonight stays in the window
    at batch end, so it comes off a later city's age-wall ceiling.

    Albany (first by city_id) prices at 2,800 and previews as ok; Bend's
    6.5-day checkpoint then has ~360 left against a pool tonight can refill to
    only 3,000 - 2,800 = 200, and the preview must show the refusal the night
    would make. Adding the simulated spend to ``used`` alone leaves the ceiling
    at 3,000 and previews a capped launch instead.
    """
    from streetscape_metadata_tracker import clock
    from streetscape_metadata_tracker import scheduler as sched

    now = clock.utc_now()
    albany = _register(conn, "Albany", width=1000, height=1000, step=20)
    bend = _checkpointed_city(
        conn,
        tmp_path,
        monkeypatch,
        roots_done=10,
        root_count=100,
        days_old=6.5,
        channel="mapillary",
    )
    assert albany < bend.city_id
    cfg = _host_budget_cfg(tmp_path)
    monkeypatch.setattr(
        sched,
        "_channel_estimate",
        lambda cfg_, city, provider, conn_, **k: 2800 if city.city_id == albany else 400,
    )
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    assert (
        sched.cmd_run_due(cfg, dry_run=True, today=now.date(), requested_providers=["mapillary"])
        == 0
    )
    lines = capsys.readouterr().out.splitlines()
    verdict = {
        cid: next(line for line in lines if cid in line).split("req  ", 1)[1]
        for cid in (albany, bend.city_id)
    }
    assert verdict == {albany: "ok", bend.city_id: "REFUSED (checkpoint 6.5 d old, 10/100)"}


@pytest.mark.parametrize(
    "remaining_s,est,lever",
    [
        # A deadline 20 minutes out clamps the timeout: 0 requests after the
        # fixed slack. The lever is the batch deadline.
        pytest.param(
            1200,
            400,
            "the batch deadline, which clamped this launch's timeout to",
            id="the-deadline-clamp",
        ),
        # No deadline, and a crawl far larger than the city's own derived
        # timeout can pace. The lever is that timeout, not the batch.
        pytest.param(
            None,
            10_000_000,
            "the city's own 180-minute derived timeout ([schedule].city_timeout_minutes",
            id="the-derived-timeout",
        ),
    ],
)
def test_an_age_wall_the_clock_binds_names_the_timeout_not_a_budget(
    conn, tmp_path, monkeypatch, remaining_s, est, lever
):
    """Issue #385 review: when a TIMEOUT is the smaller term, no budget is the
    lever -- and which timeout it is decides what to change."""
    from streetscape_metadata_tracker.scheduler import _SWEEP_SKIP_AGE_WALL, _sweep_launch_plan

    city = _checkpointed_city(
        conn,
        tmp_path,
        monkeypatch,
        roots_done=10,
        root_count=100,
        days_old=6.5,
        channel="mapillary",
    )
    cfg = _host_budget_cfg(tmp_path)
    plan = _sweep_launch_plan(
        cfg,
        city,
        "mapillary",
        conn,
        est=est,
        remaining=100_000_000,
        remaining_s=remaining_s,
        city_channels=["mapillary"],
    )
    assert plan.skip == _SWEEP_SKIP_AGE_WALL
    assert lever in plan.message
    assert "daily_request_budget" not in plan.message
    assert "rolling_24h_request_budget" not in plan.message


def test_the_age_wall_ceiling_counts_spend_from_exactly_batch_end_minus_24h(
    conn, tmp_path, monkeypatch, frozen_utc_clock
):
    """Issue #385 review: the batch-end boundary, to the second.

    Clock frozen and ``time.monotonic`` pinned, so the live path's
    ``_batch_end_utc`` puts the batch end exactly 12 h out. A row stamped
    exactly ``batch_end - 24h`` is still in the window when the batch ends and
    comes off the ceiling; one a second earlier ages out first and does not.
    Both are inside the momentary window. Fails if the boundary moves by
    hours, or if the batch end is not the deadline's wall-clock equivalent.
    """
    from streetscape_metadata_tracker import scheduler as sched

    frozen_utc_clock(_HB_NOW)
    monkeypatch.setattr(sched.time, "monotonic", lambda: 5_000.0)
    boundary = _HB_NOW + timedelta(hours=12) - timedelta(hours=24)
    _seed_host(conn, 500, boundary, provider="mapillary")
    _seed_host(conn, 700, boundary - timedelta(seconds=1), provider="mapillary")
    cfg = _host_budget_cfg(tmp_path)

    batch_end = sched._batch_end_utc(5_000.0 + 12 * 3600)
    assert batch_end == _HB_NOW + timedelta(hours=12)
    remainder = sched._budget_remainder(cfg, conn, _HB_TODAY, "mapillary", batch_end=batch_end)
    assert remainder.remaining == 3000 - 1200, "both rows are in the window right now"
    assert (remainder.ceiling, remainder.ceiling_host) == (3000 - 500, "mapillary_tiles")


def test_a_non_resumable_channel_on_a_budgeted_host_is_deferred_by_the_host(
    conn, monkeypatch, tmp_path, frozen_utc_clock, capsys
):
    """The all-or-nothing arm, live and in the preview (issue #385 review).

    No metered channel takes it today -- every one is resumable -- so it is
    reached by patching is_resumable_channel. 1,000 requests do not fit the 10
    the host has left, although the channel's own 40,000 is untouched: the
    night counts it in ``deferred_host_budget`` (not ``skipped_budget``) and the
    dry run labels it as the host's deferral.
    """
    from streetscape_metadata_tracker import scheduler as sched

    frozen_utc_clock(_HB_NOW)
    _seed_host(conn, 2990, _HB_NOW - timedelta(hours=1))
    cfg = _host_budget_cfg(tmp_path)
    city = _lane_city(conn)
    monkeypatch.setattr(sched, "is_resumable_channel", lambda channel: False)
    monkeypatch.setattr(sched, "_channel_estimate", lambda *a, **k: 1000)
    calls = []
    monkeypatch.setattr(
        sched,
        "_run_one_city",
        lambda cfg_, city_, today_, provider="gsv", **kw: calls.append(kw) or True,
    )
    deferred = Counter()

    _attempted, _succeeded, skipped = _run_channels(
        sched, cfg, conn, city, ["mapillary"], deferred_host_budget=deferred
    )
    assert calls == [] and skipped == 0
    assert deferred == Counter({"mapillary_tiles": 1})

    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    assert sched.cmd_run_due(cfg, dry_run=True, today=_HB_TODAY) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if city.city_id in line]
    assert lines and all("DEFERRED (host rolling-24h budget)" in line for line in lines), lines


def test_the_dry_run_draws_the_host_pool_down_across_both_channels(
    conn, monkeypatch, tmp_path, frozen_utc_clock, capsys
):
    """Three cities x both Mapillary channels at 12 requests each, against a pool of 30.

    The preview applies the live rule (``_combine_remainder``) to a SIMULATED
    window, so each launch it prints draws the pool down for the next -- across
    channels, since the pool is the host's: ok, ok, capped at 6, then three
    deferrals. Without the drawdown all six print "ok" beside a night that
    defers four of them.
    """
    from streetscape_metadata_tracker import scheduler as sched

    frozen_utc_clock(_HB_NOW)
    for name in ("Bend", "Corvallis", "Eugene"):
        _register(conn, name)
    cfg = _host_budget_cfg(tmp_path, hosts="30")
    monkeypatch.setattr(sched, "_channel_estimate", lambda *a, **k: 12)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    assert sched.cmd_run_due(cfg, dry_run=True, today=_HB_TODAY) == 0
    rows = [line for line in capsys.readouterr().out.splitlines() if "~       12 req" in line]
    verdicts = [line.split("req  ", 1)[1] for line in rows]
    assert verdicts == [
        "ok",
        "ok",
        "launch capped at 6; resumes [host rolling-24h budget]",
        "deferred (0 req under the launch floor) [host rolling-24h budget]",
        "deferred (0 req under the launch floor) [host rolling-24h budget]",
        "deferred (0 req under the launch floor) [host rolling-24h budget]",
    ]


def test_no_host_budget_configured_is_todays_launch_exactly(
    conn, monkeypatch, tmp_path, frozen_utc_clock
):
    """Absent, empty or unreachable [hosts] launches byte-identical children.

    Captured at ``_run_collection_subprocess`` -- the REAL ``_run_one_city``
    builds the argv, so the request-cap flag, the timeout and everything else
    the gate could move is compared as the child would receive it, for the grid
    run AND the walk. 10,000 requests sit in the window: with no budget, an
    empty ``[hosts]`` table, or a budget of 10,000,000 (whose remainder never
    undercuts the channel's own 2,000) the launches are identical. The same
    ledger under the prod budget changes them, which is what makes the first
    three a measurement rather than a harness blind to the host term.
    """
    from streetscape_metadata_tracker import scheduler as sched

    frozen_utc_clock(_HB_NOW)
    _seed_host(conn, 10_000, _HB_NOW - timedelta(hours=1))
    _register(conn, "Bend")
    launches = []

    def capture(cfg_, cmd, timeout_s, city, provider, today_):
        launches.append((provider, tuple(cmd), timeout_s))
        return sched.CollectionOutcome(True, "stubbed")

    monkeypatch.setattr(sched, "_run_collection_subprocess", capture)
    monkeypatch.setattr(sched, "_reconcile_orphaned_run", lambda *a, **k: True)
    monkeypatch.setattr(sched, "_reconcile_orphaned_walk", lambda *a, **k: True)
    _stub_tail(monkeypatch, sched, conn, [])
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)

    nights = {}
    for key, spelling in (
        ("absent", None),
        ("empty", "[hosts]\n"),
        ("unreachable", "10000000"),
        ("budgeted", "3000"),
    ):
        # Each night starts from the same catalog: a success would otherwise
        # make the city not-due for the next spelling.
        conn.execute("DELETE FROM schedule_state")
        conn.commit()
        launches.clear()
        cfg = _host_budget_cfg(tmp_path, hosts=spelling, mapillary_budget=2000, walk_budget=2000)
        assert cfg.host_budget_errors == []
        sched.cmd_run_due(
            cfg, today=_HB_TODAY, requested_providers=["mapillary", "mapillary_streets"]
        )
        nights[key] = list(launches)

    assert [p for p, _, _ in nights["absent"]] == ["mapillary", "mapillary_streets"]
    assert nights["empty"] == nights["absent"]
    assert nights["unreachable"] == nights["absent"]
    assert nights["budgeted"] != nights["absent"], "the harness can see a host term"


@pytest.mark.parametrize(
    "block",
    [
        "[hosts.tiles_mapillary]\nrolling_24h_request_budget = 3000\n",
        "[hosts.mapillary_tiles]\nrolling_24h_request_budget = 0\n",
        "[hosts.mapillary_tiles]\nrolling_24h_request_budget = -5\n",
        "[hosts.mapillary_tiles]\nrolling_24h_request_budget = true\n",
        '[hosts.mapillary_tiles]\nrolling_24h_request_budget = "3000"\n',
        "[hosts.mapillary_tiles]\nrolling_24h_request_budget = 3000\ndaily = 1\n",
        "[hosts.mapillary_tiles]\n",
        # A real per-IP host no channel's ledger meters: it would load clean and
        # never bind, so it is refused like a typo (issue #385 review).
        "[hosts.overpass]\nrolling_24h_request_budget = 3000\n",
    ],
    ids=[
        "unknown-token",
        "zero",
        "negative",
        "bool",
        "string",
        "extra-key",
        "missing-key",
        "unmetered-host",
    ],
)
def test_an_invalid_host_budget_refuses_the_channel_running_commands(
    conn, monkeypatch, tmp_path, caplog, block
):
    """Invalid [hosts.*] fails at load: recorded, never silently ignored.

    Ignoring it would fall back to NO budget -- the fail-open direction for a
    guard whose job is to hold volume down -- so run-due and assess-city refuse
    with USAGE_EXIT_CODE before the catalog is opened.
    """
    from streetscape_metadata_tracker import scheduler as sched

    with caplog.at_level(logging.ERROR, logger="streetscape_scheduler"):
        cfg = _host_budget_cfg(tmp_path, hosts=block)
    assert cfg.host_budgets == {}
    assert len(cfg.host_budget_errors) == 1
    # The loader LOGS each error as it records it, so a read-only subcommand
    # that proceeds still leaves the reason in the log.
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == (
        cfg.host_budget_errors
    )
    if "overpass" in block or "tiles_mapillary" in block:
        assert "metered hosts: kartaview, mapillary_tiles, panoramax" in cfg.host_budget_errors[0]
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)
    assert sched.cmd_run_due(cfg, today=_HB_TODAY) == sched.USAGE_EXIT_CODE
    assert sched.cmd_assess_city(cfg, "Bend, OR") == sched.USAGE_EXIT_CODE
    assert connected == []


@pytest.mark.parametrize("host_used,cap", [(2900, 100), (2999, None)])
def test_a_filtered_walk_catch_up_by_city_is_gated(
    conn, monkeypatch, tmp_path, frozen_utc_clock, caplog, host_used, cap
):
    """`run-due --provider mapillary_streets --city ...` -- the 09-27 burst's own path.

    Capped at what the host has left, or deferred under the launch floor with
    the host named on the city's line AND on the Done: line.
    """
    frozen_utc_clock(_HB_NOW)
    _seed_host(conn, host_used, _HB_NOW - timedelta(hours=3), provider="mapillary")
    cid = _register(conn, "Bend")
    _register(conn, "Corvallis")
    cfg = _host_budget_cfg(tmp_path)

    calls = []
    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        _host_run(
            monkeypatch,
            conn,
            cfg,
            calls,
            requested_providers=["mapillary_streets"],
            requested_cities=[cid],
        )

    assert _caps(calls, "mapillary_streets") == ([] if cap is None else [cap])
    assert {c[0] for c in calls} <= {cid}
    done = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Done:")]
    note = "1 deferred for the rolling-24h budget of Mapillary's tile CDN"
    if cap is None:
        assert any(note in d for d in done), done
        lines = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith(f"{cid} [mapillary_streets]: deferred — ")
        ]
        assert len(lines) == 1, lines
        # The host clause is named exactly ONCE (the review found it twice:
        # once as a prefix and again inside plan.message).
        assert lines[0].count("the rolling-24h budget of Mapillary's tile CDN") == 1
        assert "2,999 of 3,000 used since 2026-09-27 06:00 UTC" in lines[0]
        assert "deferred for budget" not in done[0]
    else:
        assert not any(note in d for d in done)


def test_dry_run_and_status_print_the_host_window(
    conn, monkeypatch, tmp_path, frozen_utc_clock, capsys
):
    """The preview and the status table both show the pool, and the preview marks
    the cities the host would defer -- rather than "ok" beside a night that
    defers them."""
    from streetscape_metadata_tracker import scheduler as sched

    frozen_utc_clock(_HB_NOW)
    _seed_host(conn, 2998, _HB_NOW - timedelta(hours=1))
    _register(conn, "Bend")
    cfg = _host_budget_cfg(tmp_path)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)

    assert sched.cmd_run_due(cfg, dry_run=True, today=_HB_TODAY) == 0
    out = capsys.readouterr().out
    assert "mapillary_tiles rolling 24 h: 2,998 / 3,000" in out.splitlines()[0]
    city_lines = [line for line in out.splitlines() if "bend--oregon" in line]
    assert len(city_lines) == 2 and all("[host rolling-24h budget]" in line for line in city_lines)

    assert sched.cmd_status(cfg) == 0
    assert "mapillary_tiles rolling 24 h: 2,998 / 3,000 requests used." in capsys.readouterr().out


def test_a_second_city_sees_the_first_citys_spend(conn, monkeypatch, tmp_path, frozen_utc_clock):
    """The host term is re-read PER LAUNCH: the night's own earlier child wrote to it."""
    frozen_utc_clock(_HB_NOW)
    for name in ("Bend", "Corvallis"):
        _register(conn, name)
    cfg = _host_budget_cfg(tmp_path)

    calls = []
    _host_run(monkeypatch, conn, cfg, calls, spend=1000, requested_providers=["mapillary"])

    assert _caps(calls, "mapillary") == [3000, 2000]


def test_the_metered_host_map_agrees_with_channel_hosts():
    """Every channel with a non-Overpass per-IP host is metered, on exactly that host.

    Derived from CHANNEL_HOSTS rather than a named list, so a ninth channel on a
    per-IP host is a red test until someone decides what its ledger counts.
    """
    from streetscape_metadata_tracker.download_common import CHANNEL_METERED_HOST, HOST_OVERPASS
    from streetscape_metadata_tracker.scheduler import CHANNEL_HOSTS

    per_ip = {c: set(hosts) - {HOST_OVERPASS} for c, hosts in CHANNEL_HOSTS.items()}
    assert set(CHANNEL_METERED_HOST) == {c for c, hosts in per_ip.items() if hosts}
    for channel, host in CHANNEL_METERED_HOST.items():
        assert per_ip[channel] == {host}, channel


def test_the_tail_prunes_old_host_usage_and_survives_a_failed_prune(
    conn, monkeypatch, tmp_path, frozen_utc_clock, caplog
):
    """30 days kept, older dropped; a prune that raises is reported, never raised.

    Reported in BOTH places it can be seen: the scheduler log, and the summary
    the publish log records (asserted through the ``_publish`` the tail hands it
    to, so the check does not depend on the log line's wording).
    """
    from streetscape_metadata_tracker import scheduler as sched

    frozen_utc_clock(_HB_NOW)
    _seed_host(conn, 5, _HB_NOW - timedelta(days=31))
    _seed_host(conn, 7, _HB_NOW - timedelta(days=29))
    _register(conn, "Bend")
    cfg = _host_budget_cfg(tmp_path)

    assert _host_run(monkeypatch, conn, cfg, [], requested_providers=["mapillary"]) == 0
    assert [r[0] for r in conn.execute("SELECT requests FROM host_usage")] == [7]

    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(sched.db, "prune_host_usage", boom)
    published = []
    monkeypatch.setattr(
        sched, "_publish", lambda cfg_, summary, **kw: published.append(summary) or 0
    )
    cfg = _host_budget_cfg(
        tmp_path,
        hosts="[hosts.mapillary_tiles]\nrolling_24h_request_budget = 3000\n\n"
        "[publish]\nenabled = true\n",
    )
    assert cfg.publish_enabled
    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        rc = sched._finish_batch(cfg, conn, "run-due test", 1, 1, _HB_TODAY)
    assert rc == 0, "a failed prune alone does not make the night unhealthy"
    assert any("host_usage prune failed" in r.getMessage() for r in caplog.records)
    assert len(published) == 1
    assert "; host_usage prune FAILED (OperationalError('disk I/O error'))" in published[0]


def test_the_rolling_window_is_24_hours_wide(conn, tmp_path, frozen_utc_clock):
    """Spend 23 h back is inside the window, spend 25 h back is not.

    Read through ``_budget_remainder``, the gate itself, rather than
    ``db.get_host_usage`` with a hand-picked ``since``: what is pinned is
    ``HOST_BUDGET_WINDOW``'s effect on a launch, so moving the constant either
    way by two hours is a red test.
    """
    from streetscape_metadata_tracker import scheduler as sched

    frozen_utc_clock(_HB_NOW)
    _seed_host(conn, 700, _HB_NOW - timedelta(hours=23))
    _seed_host(conn, 900, _HB_NOW - timedelta(hours=25))
    cfg = _host_budget_cfg(tmp_path)

    remainder = sched._budget_remainder(cfg, conn, _HB_TODAY, "mapillary")
    assert (remainder.host, remainder.host_used, remainder.remaining) == (
        "mapillary_tiles",
        700,
        3000 - 700,
    )
    assert remainder.window_start == _HB_NOW - timedelta(hours=24)


def test_the_stranded_walk_retry_pass_counts_into_the_nights_host_counter(
    conn, monkeypatch, tmp_path, frozen_utc_clock, caplog
):
    """Issue #385 review: the #380 retry pass is handed the CALLER's counter.

    Its walks go through _run_city_channels like the main loop's, so a walk the
    host's window defers there has to reach the night's ``Done:`` line. Handing
    the pass a throwaway ``Counter()`` would type-check, run, and lose every
    such deferral. The pass is faked to record one, so what is pinned is the
    wiring, not the retry logic (``test_*stranded*`` pin that).
    """
    from streetscape_metadata_tracker import scheduler as sched

    frozen_utc_clock(_HB_NOW)
    _register(conn, "Bend")
    cfg = _host_budget_cfg(tmp_path)

    def fake_retry(*a, deferred_host_budget, **k):
        deferred_host_budget["mapillary_tiles"] += 1
        return None

    monkeypatch.setattr(sched, "_retry_stranded_walks", fake_retry)
    with caplog.at_level(logging.INFO, logger="streetscape_scheduler"):
        _host_run(monkeypatch, conn, cfg, [], requested_providers=["mapillary"])

    done = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Done:")]
    assert len(done) == 1
    assert "; 1 deferred for the rolling-24h budget of Mapillary's tile CDN" in done[0]
