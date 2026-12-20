"""Policy-layer tests for cli.py (audit 2026-07-11: previously untested).

These drive the real async_main() with sys.argv patched, the city
pre-registered (so no geocoding), and the provider downloaders stubbed —
exercising the skip policy, --force, same-date dedup, --provider parsing with
its multi-provider fail-fast and its per-provider downloader dispatch, the
credential-free --check-boundary preview, the systemic-failure rejection path
(rename + nonzero exit + ledger), the immutable-snapshot overwrite refusal,
and ledger recording for failed downloads. No network.
"""

import asyncio
import logging
import os
import sys
from datetime import date

import pandas as pd
import pytest

from streetscape_metadata_tracker import cli, db, naming
from streetscape_metadata_tracker.checkpointing import census_cache_path_for
from streetscape_metadata_tracker.city_registration import cap_dimensions
from streetscape_metadata_tracker.download_common import (
    HOST_BUSY_EXIT_CODES,
    HOST_EXIT_CODES,
    HOST_MAPILLARY_TILES,
    PROCESS_STARTED_MONOTONIC,
    SWEEP_INCOMPLETE_EXIT_CODE,
    DownloadError,
    HostBlockedError,
    HostBusyError,
    grid_bbox,
)
from streetscape_metadata_tracker.download_kartaview import SweepIncompleteError
from streetscape_metadata_tracker.download_mapillary import DEFAULT_TILE_REQUESTS_PER_MINUTE
from streetscape_metadata_tracker.fileutils import load_city_csv_file
from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS, generate_run_filename
from tests.conftest import (
    COLUMNS,
    EVENING_LOCAL_DATE,
    EVENING_UTC,
    EVENING_UTC_DATE,
    make_city_df,
    make_mapillary_city_df,
    write_city_csv_gz,
)

RUN_DATE = date(2026, 7, 1)

GRID = dict(grid_width_m=100, grid_height_m=100, step_m=20)


@pytest.fixture
def catalog(data_dir):
    """(conn, city_id, data_dir) with one registered city, frozen geometry."""
    conn = db.connect(os.path.join(data_dir, "streetscape_tracker.db"))
    city_id = db.register_city(
        conn,
        city_name="Bend",
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="us",
        center_lat=44.05,
        center_lon=-121.31,
        **GRID,
    )
    yield conn, city_id, data_dir
    conn.close()


def run_filename(city_id, provider="gsv", run_date=RUN_DATE):
    base = generate_run_filename(
        city_id,
        GRID["grid_width_m"],
        GRID["grid_height_m"],
        GRID["step_m"],
        run_date,
        provider=provider,
    )
    return f"{base}.csv.gz"


def run_cli(monkeypatch, city_id, data_dir, *extra, provider="gsv", run_date=RUN_DATE):
    """
    Invoke the real async_main with patched argv; returns its exit code.

    `provider=None` OMITS the flag entirely, which is the only way to exercise
    argparse's default — see
    test_omitting_provider_runs_the_type_function_over_the_default.
    `run_date=None` likewise omits `--run-date` (see
    test_the_default_run_date_is_the_utc_calendar_date_not_the_local_one).
    """
    argv = [
        "streetscape_tracker.py",
        city_id,
        *(() if provider is None else ("--provider", provider)),
        "--download-dir",
        data_dir,
        *(() if run_date is None else ("--run-date", run_date.isoformat())),
        "--no-visual",
        "--no-publish-json",
        *extra,
    ]
    monkeypatch.setattr(sys, "argv", argv)
    return asyncio.run(cli.async_main())


def stub_downloader(calls, df_factory=None, api_requests=25, error=None):
    """
    A downloader double honoring the real contract: writes the output
    csv.gz, returns the result dict (or raises `error`). Records each
    call's kwargs in `calls`.
    """

    async def stub(**kwargs):
        calls.append(kwargs)
        if error is not None:
            raise error
        frame = (df_factory or (lambda: make_city_df([("p1", "2020-05-01")])))()
        path = kwargs["output_csv_gz_path"]
        write_city_csv_gz(frame, path)
        return {
            "df": load_city_csv_file(path),
            "filename_with_path": path,
            "api_requests": api_requests,
            "started_at": "2026-07-01T00:00:00+00:00",
            "finished_at": "2026-07-01T00:05:00+00:00",
        }

    return stub


def gsv_configs(monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda provider: {"api_key": "k", "access_token": "t"})


# ── Skip policy ─────────────────────────────────────────────────────────────


def _host_spend(conn, provider):
    """What ``provider`` charged to the per-host rolling ledger (issue #385)."""
    return conn.execute(
        "SELECT COALESCE(SUM(requests), 0) FROM host_usage WHERE provider = ?", (provider,)
    ).fetchone()[0]


def test_skip_when_recent_run(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    db.register_run(
        conn,
        city_id=city_id,
        run_date=date(2026, 6, 21),  # 10 days before RUN_DATE
        csv_filename=run_filename(city_id, run_date=date(2026, 6, 21)),
    )
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir) == 0
    assert calls == [], "skip policy must prevent any download"
    assert db.get_latest_run(conn, city_id).run_date == "2026-06-21"


def test_force_overrides_skip(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    db.register_run(
        conn,
        city_id=city_id,
        run_date=date(2026, 6, 21),
        csv_filename=run_filename(city_id, run_date=date(2026, 6, 21)),
    )
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir, "--force") == 0
    assert len(calls) == 1
    latest = db.get_latest_run(conn, city_id)
    assert latest.run_date == RUN_DATE.isoformat()
    # The new run is fully cataloged, with its per-run JSON linked.
    assert latest.json_filename == run_filename(city_id).replace(".csv.gz", ".json.gz")
    assert db.get_api_usage(conn, RUN_DATE) == 25


# ── A new city is registered DISABLED (issue #431) ──────────────────────────


class _NewtownLoc:
    """The subset of a geoutils location object registration reads."""

    city = "Newtown"
    state = None
    state_code = None
    country = "Testland"
    country_code = "tl"
    latitude = 44.10
    longitude = -121.20
    bbox_center = (44.11, -121.21)


def _stub_geocode(monkeypatch):
    from streetscape_metadata_tracker import city_registration as cr

    monkeypatch.setattr(cr, "get_city_location_data", lambda query, *a, **k: _NewtownLoc())
    monkeypatch.setattr(cr, "get_search_dimensions", lambda query, w, h: (100.0, 100.0))


def _due_gsv(conn, today=date(2026, 7, 2)):
    return [
        c.city_id
        for c in db.get_due_cities(
            conn,
            today=today,
            cycle_days=90,
            grace_days=10,
            max_consecutive_failures=5,
            default_membership=True,
            provider="gsv",
        )
    ]


def test_a_new_city_run_registers_it_disabled_prints_the_hint_and_still_collects(
    monkeypatch, catalog, capsys
):
    """
    Issue #431 on the collector CLI: the run itself happens (nothing on this
    path reads cities.enabled), but the city it registers is DISABLED, the
    operator is told the one command that enables it, and gsv's nightly queue
    does not hold it. The catalog's own city IS due, so the absence is not an
    artifact of a query that sees nothing.
    """
    from streetscape_metadata_tracker import city_registration as cr

    conn, city_id, data_dir = catalog
    _stub_geocode(monkeypatch)
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    rc = run_cli(monkeypatch, "Newtown, Testland", data_dir)

    assert rc == 0
    assert len(calls) == 1, "a disabled city is still collectable on demand"
    new = db.resolve_city(conn, "Newtown, Testland")
    assert new is not None and new.city_id != city_id
    assert new.enabled is False
    assert cr.enable_hint(new.city_id) in capsys.readouterr().out
    due = _due_gsv(conn)
    assert city_id in due
    assert new.city_id not in due


def test_a_run_on_an_enabled_city_prints_no_enable_hint(monkeypatch, catalog, capsys):
    """The hint is conditional on the city being disabled, not printed on every run."""
    from streetscape_metadata_tracker import city_registration as cr

    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir) == 0

    out = capsys.readouterr().out
    assert "City: " in out  # the run reached the line the hint would follow
    assert cr.enable_hint(city_id) not in out
    assert "registered DISABLED" not in out


def test_max_requests_per_minute_threads_to_downloader(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir, "--max-requests-per-minute", "5000") == 0
    assert calls[0]["max_requests_per_minute"] == 5000


def test_max_requests_per_minute_defaults_to_80pct_of_default_quota(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir) == 0
    assert calls[0]["max_requests_per_minute"] == 24_000


def test_a_connection_limit_above_the_in_flight_bound_is_clamped_and_warned_not_refused(
    monkeypatch, catalog, capsys
):
    """
    The surplus is inert -- the GSV engine never has more than PIPELINE_DEPTH x
    batch_size requests in flight (#304; one batch before it) -- so refusing it
    cost a hand-run its collection and, under the scheduler, quarantined the
    city (issue #359). The clamp is one-directional: a limit at or below the
    bound passes through unwarned, including one above a single batch, which
    the pipelined engine can now use.
    """
    from streetscape_metadata_tracker.download_gsv import PIPELINE_DEPTH

    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))
    bound = PIPELINE_DEPTH * 100

    rc = run_cli(
        monkeypatch,
        city_id,
        data_dir,
        "--force",
        "--connection-limit",
        str(bound + 50),
        "--batch-size",
        "100",
    )
    assert rc == 0
    assert calls[0]["connection_limit"] == bound
    err = capsys.readouterr().err
    assert f"exceeds {PIPELINE_DEPTH} x --batch-size 100 = {bound}" in err

    # The other direction at the parser: a second collection on the same run
    # date is a no-op, so this half reads what parse_args hands async_main.
    # 150 is above one batch but inside the pipelined bound: no clamp now.
    monkeypatch.setattr(
        sys,
        "argv",
        ["streetscape_tracker.py", city_id, "--connection-limit", "150", "--batch-size", "100"],
    )
    assert cli.parse_args().connection_limit == 150
    assert "exceeds" not in capsys.readouterr().err

    # The boundary itself: a limit of EXACTLY the bound (400 at batch 100) is
    # usable, so it passes through unwarned (a `>=` clamp would warn on it).
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "streetscape_tracker.py",
            city_id,
            "--connection-limit",
            str(bound),
            "--batch-size",
            "100",
        ],
    )
    assert cli.parse_args().connection_limit == bound
    assert "exceeds" not in capsys.readouterr().err


def _mapillary_stub(calls):
    return stub_downloader(
        calls, df_factory=lambda: make_mapillary_city_df([("m1", "2023-01-01")]), api_requests=4
    )


def test_mapillary_tile_pace_threads_to_the_downloader(monkeypatch, catalog):
    """The GSV flag above is a project-quota figure three orders of magnitude
    larger and the CLI applies it only to the GSV path, so Mapillary's per-IP
    tile cap needs its own flag reaching its own downloader (issue #198)."""
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", _mapillary_stub(calls))

    exit_code = run_cli(
        monkeypatch,
        city_id,
        data_dir,
        "--mapillary-max-requests-per-minute",
        "30",
        provider="mapillary",
    )
    assert exit_code == 0
    assert calls[0]["max_requests_per_minute"] == 30


def test_mapillary_tile_pace_defaults_to_the_conservative_tile_rate(monkeypatch, catalog):
    """Unset must not mean unpaced, and must not mean the GSV number."""
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", _mapillary_stub(calls))

    assert run_cli(monkeypatch, city_id, data_dir, provider="mapillary") == 0
    assert calls[0]["max_requests_per_minute"] == DEFAULT_TILE_REQUESTS_PER_MINUTE


def test_the_mapillary_grid_and_walk_hold_one_socket_count_on_the_tile_cdn(monkeypatch, catalog):
    """The grid's effective connection limit IS the walk's ceiling (#361).

    Both channels talk to `tiles.mapillary.com`, which meters by IP. The grid
    arm forwards no `--connection-limit`, so its sockets are whatever the
    downloader defaults to; the walk's are `WALK_CONNECTION_LIMITS["mapillary"]`.
    Until #361 those were 5 and 50, under a comment claiming they were equal.

    Two halves, because either alone is vacuous: the parity of the two numbers
    says nothing if the grid arm starts forwarding the flag (the default would
    then be dead and the grid would hold 50), and the absence of the flag says
    nothing about what the default is. A non-default `--connection-limit 17`
    is passed so that a forwarded value would be visible rather than masked.
    """
    import inspect

    from streetscape_metadata_tracker import download_mapillary as dm
    from streetscape_metadata_tracker.download_common import (
        MAPILLARY_TILE_CONNECTION_LIMIT,
        WALK_CONNECTION_LIMITS,
    )

    def default_of(fn):
        return inspect.signature(fn).parameters["connection_limit"].default

    from streetscape_street_analyzer import collect_mapillary

    grid_default = default_of(dm.download_mapillary_metadata_async)
    assert grid_default == default_of(dm.fetch_city_images_async)
    # The two defaults no production caller reaches today -- every caller
    # passes the value -- pinned anyway, because the next caller that omits it
    # inherits whatever they say, on the same per-IP host.
    assert grid_default == default_of(dm._fetch_city_images)
    assert grid_default == default_of(collect_mapillary.collect_mapillary_street_samples_async)
    assert grid_default == WALK_CONNECTION_LIMITS["mapillary"]
    assert WALK_CONNECTION_LIMITS["mapillary"] == MAPILLARY_TILE_CONNECTION_LIMIT == 5

    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", _mapillary_stub(calls))
    rc = run_cli(monkeypatch, city_id, data_dir, "--connection-limit", "17", provider="mapillary")
    assert rc == 0
    assert "connection_limit" not in calls[0], "the grid arm must take the downloader's default"


def test_mapillary_jitter_threads_to_the_downloader(monkeypatch, catalog):
    """The jitter is the axis under test after three per-IP blocks (issue #292):
    the flag must reach the downloader."""
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", _mapillary_stub(calls))

    exit_code = run_cli(
        monkeypatch, city_id, data_dir, "--mapillary-jitter", "0.25", provider="mapillary"
    )
    assert exit_code == 0
    assert calls[0]["jitter"] == pytest.approx(0.25)


def test_mapillary_jitter_defaults_on(monkeypatch, catalog):
    """Leaving the flag unset must mean the jittered default, never the
    metronome — the exact cadence is the pattern under test."""
    from streetscape_metadata_tracker.download_mapillary import DEFAULT_TILE_JITTER

    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", _mapillary_stub(calls))

    assert run_cli(monkeypatch, city_id, data_dir, provider="mapillary") == 0
    assert calls[0]["jitter"] == DEFAULT_TILE_JITTER
    assert DEFAULT_TILE_JITTER > 0


def test_a_jitter_of_one_or_more_is_refused_at_parse_time(monkeypatch, catalog):
    """1 admits a zero gap — an unpaced burst against the tile CDN — so argparse
    exits 2 before any request, rather than the limiter raising mid-city."""
    conn, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        run_cli(monkeypatch, city_id, data_dir, "--mapillary-jitter", "1", provider="mapillary")
    assert exc.value.code == 2


def test_same_run_date_is_noop(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    db.register_run(conn, city_id=city_id, run_date=RUN_DATE, csv_filename=run_filename(city_id))
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    # Even --force must not duplicate/overwrite the same-date snapshot.
    assert run_cli(monkeypatch, city_id, data_dir, "--force") == 0
    assert calls == []


# ── The default run date (issue #347) ───────────────────────────────────────


def test_the_default_run_date_is_the_utc_calendar_date_not_the_local_one(
    monkeypatch, catalog, pacific_local_zone, frozen_utc_clock
):
    """
    With no --run-date at 17:30 PDT, the grid run is dated the UTC day.

    The road walk had the local-calendar bug (#347) and the grid CLI did not,
    but nothing but the grep in test_clock pinned that: a local read spelled
    any way the grep does not match (`datetime.now().date()`,
    `date.fromtimestamp(time.time())`, ...) passed the whole suite. This drives
    the real default through `async_main` instead. The frozen instant is in
    the past, so any read of the host's real calendar -- local or UTC -- gives
    neither date asserted here.
    """
    conn, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    frozen_utc_clock(EVENING_UTC)
    seen = []

    async def record(conn_, args, city_row, run_date, provider, config, vis_path):
        seen.append(run_date)

    monkeypatch.setattr(cli, "_collect_one_run", record)
    assert run_cli(monkeypatch, city_id, data_dir, run_date=None) == 0
    assert seen == [EVENING_UTC_DATE]
    assert EVENING_UTC_DATE != EVENING_LOCAL_DATE, "the two calendars must disagree here"


# ── Systemic-failure rejection ──────────────────────────────────────────────


def _denied_df(n=20):
    ts = "2026-07-01T00:00:00+00:00"
    rows = [
        (44.0 + i * 0.001, -121.0, ts, None, None, None, None, None, "REQUEST_DENIED")
        for i in range(n)
    ]
    return pd.DataFrame(rows, columns=COLUMNS)


def test_rejected_run_renames_exits_nonzero_and_still_records_usage(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(
        cli,
        "download_gsv_metadata_async",
        stub_downloader(calls, df_factory=_denied_df, api_requests=400),
    )

    assert run_cli(monkeypatch, city_id, data_dir) == 1, "scheduler counts failures via exit code"
    out_path = os.path.join(data_dir, run_filename(city_id))
    assert not os.path.exists(out_path), "rejected run must not keep the publishable name"
    assert os.path.exists(f"{out_path}.rejected"), "raw responses kept under .rejected"
    assert db.get_latest_run(conn, city_id) is None, "rejected run must not be cataloged"
    # The requests were really spent: the ledger write precedes the guard.
    assert db.get_api_usage(conn, RUN_DATE) == 400


# ── Fail-fast and per-provider isolation ────────────────────────────────────


def test_multiple_providers_fail_fast_before_any_download(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    calls = []

    def configs(provider):
        if provider == "mapillary":
            raise ValueError("MAPILLARY_ACCESS_TOKEN not set")
        return {"api_key": "k"}

    monkeypatch.setattr(cli, "load_config", configs)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", stub_downloader(calls))

    with pytest.raises(SystemExit) as excinfo:
        run_cli(monkeypatch, city_id, data_dir, provider="gsv,mapillary")
    assert excinfo.value.code == 1
    # The whole point of fail-fast: GSV must NOT have collected, or the
    # series would be left unpaired.
    assert calls == []


def test_one_provider_fails_other_continues(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    gsv_calls, mly_calls = [], []
    gsv_error = DownloadError("Download failed: boom")
    gsv_error.api_requests = 1234
    gsv_configs(monkeypatch)
    monkeypatch.setattr(
        cli, "download_gsv_metadata_async", stub_downloader(gsv_calls, error=gsv_error)
    )
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        stub_downloader(
            mly_calls,
            df_factory=lambda: make_mapillary_city_df([("m1", "2023-01-01")]),
            api_requests=4,
        ),
    )

    assert run_cli(monkeypatch, city_id, data_dir, provider="gsv,mapillary") == 1
    assert len(gsv_calls) == 1 and len(mly_calls) == 1
    # Mapillary's run is cataloged despite GSV failing…
    assert db.get_latest_run(conn, city_id, provider="mapillary") is not None
    assert db.get_latest_run(conn, city_id, provider="gsv") is None
    # …and the failed GSV download's spent requests still hit the ledger.
    assert db.get_api_usage(conn, RUN_DATE, provider="gsv") == 1234
    assert db.get_api_usage(conn, RUN_DATE, provider="mapillary") == 4


# ── Immutable snapshots ─────────────────────────────────────────────────────


def test_refuses_to_overwrite_existing_uncataloged_snapshot(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    out_path = os.path.join(data_dir, run_filename(city_id))
    with open(out_path, "wb") as f:
        f.write(b"orphan or concurrent run in flight")
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir) == 1
    assert calls == [], "must refuse before issuing any request"
    with open(out_path, "rb") as f:
        assert f.read() == b"orphan or concurrent run in flight", "existing file untouched"


# ── Host-level exit codes (issue #208) ──────────────────────────────────────
#
# The child half of the breaker's contract, and the only place it is testable:
# the scheduler sees nothing but `returncode`, so if this layer returns a plain
# 1 the whole night-level breaker is silently inert and the symptom is the
# pre-#208 behaviour it was built to remove — cities marked failed, and
# `consecutive_failures` climbing toward a 90-day quarantine.


def test_a_blocked_host_exits_with_that_hosts_code(monkeypatch, catalog):
    _, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        stub_downloader(
            [], error=HostBlockedError("tile CDN redirected", host=HOST_MAPILLARY_TILES)
        ),
    )

    rc = run_cli(monkeypatch, city_id, data_dir, provider="mapillary")
    assert rc == HOST_EXIT_CODES[HOST_MAPILLARY_TILES]


def test_a_busy_lock_exits_with_the_busy_code_not_the_blocked_one(monkeypatch, catalog):
    """A local collision must not present as a provider refusal — the scheduler
    would skip that host's channels for the whole night over a process that is
    about to finish."""
    _, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        stub_downloader([], error=HostBusyError("pid 123 holds it", host=HOST_MAPILLARY_TILES)),
    )

    rc = run_cli(monkeypatch, city_id, data_dir, provider="mapillary")
    assert rc == HOST_BUSY_EXIT_CODES[HOST_MAPILLARY_TILES]
    assert rc != HOST_EXIT_CODES[HOST_MAPILLARY_TILES]


def test_a_throttled_host_exits_with_the_throttled_code(monkeypatch, catalog):
    """Issue #444: a backpressure stop is neither the refusal (75) nor a pause
    (83) -- the scheduler latches the host on it without recording a refusal
    or a failure, so the grid CLI must hand it over as its own number."""
    from streetscape_metadata_tracker.download_common import (
        HOST_THROTTLED_EXIT_CODES,
        HostThrottledError,
    )

    _, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        stub_downloader([], error=HostThrottledError("429s", host=HOST_MAPILLARY_TILES)),
    )

    rc = run_cli(monkeypatch, city_id, data_dir, provider="mapillary")
    assert rc == HOST_THROTTLED_EXIT_CODES[HOST_MAPILLARY_TILES] == 87


@pytest.mark.parametrize(
    ("provider", "downloader", "host"),
    [
        ("kartaview", "download_kartaview_metadata_async", "kartaview"),
        ("panoramax", "download_panoramax_metadata_async", "panoramax"),
    ],
)
def test_a_moved_endpoint_exits_with_the_endpoint_moved_code(
    monkeypatch, catalog, provider, downloader, host
):
    """Issue #452: a route that answered 404 everywhere is neither a refusal
    (81/84, which writes a host_refusals row) nor a plain failure (1, which
    counts toward quarantine). The grid CLI hands it over as its own number,
    and still ledgers the requests the probes spent. Kills: the exception
    caught as a plain DownloadError, or host_exit_code's branch missing."""
    from streetscape_metadata_tracker.download_common import (
        HOST_ENDPOINT_MOVED_EXIT_CODES,
        HostEndpointMovedError,
    )

    conn, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    error = HostEndpointMovedError("404 at every probe", host=host)
    error.api_requests = 6

    async def stub(**kwargs):
        raise error

    monkeypatch.setattr(cli, downloader, stub)
    rc = run_cli(monkeypatch, city_id, data_dir, provider=provider)
    assert rc == HOST_ENDPOINT_MOVED_EXIT_CODES[host]
    assert rc in (89, 90)
    assert db.get_api_usage(conn, RUN_DATE, provider=provider) == 6


def test_the_kartaview_rate_flag_takes_a_fraction(monkeypatch, catalog):
    """The scheduler forwards the anonymous pace as "1.5" (#452). Kills: the
    flag left `type=int`, where argparse exits 2 -- which the scheduler
    classifies as ARGV REJECTED, never collecting the channel at all."""
    _, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    calls = []
    inner = kartaview_stub()

    async def capture(**kwargs):
        calls.append(kwargs)
        return await inner(**kwargs)

    monkeypatch.setattr(cli, "download_kartaview_metadata_async", capture)
    rc = run_cli(
        monkeypatch,
        city_id,
        data_dir,
        "--kartaview-max-requests-per-minute",
        "1.5",
        provider="kartaview",
    )
    assert rc == 0
    assert calls[0]["max_requests_per_minute"] == 1.5


def test_a_mixed_failure_exits_1_rather_than_a_host_code(monkeypatch, catalog):
    """
    Mapillary blocked AND GSV genuinely broken. Reporting the host code would
    let the breaker's "no city failure recorded" posture swallow a real bug in
    the GSV path, which is nothing to do with the host.
    """
    conn, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    monkeypatch.setattr(
        cli, "download_gsv_metadata_async", stub_downloader([], error=DownloadError("boom"))
    )
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        stub_downloader([], error=HostBlockedError("refused", host=HOST_MAPILLARY_TILES)),
    )

    assert run_cli(monkeypatch, city_id, data_dir, provider="gsv,mapillary") == 1


def test_a_host_failure_alongside_a_success_still_reports_the_host(monkeypatch, catalog):
    """GSV collected fine; only Mapillary hit the host. Every FAILURE was the
    host, so the breaker should hear about it."""
    conn, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader([]))
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        stub_downloader([], error=HostBlockedError("refused", host=HOST_MAPILLARY_TILES)),
    )

    assert (
        run_cli(monkeypatch, city_id, data_dir, provider="gsv,mapillary")
        == (HOST_EXIT_CODES[HOST_MAPILLARY_TILES])
    )
    assert db.get_latest_run(conn, city_id, provider="gsv") is not None


def test_a_blocked_host_still_records_what_it_spent(monkeypatch, catalog):
    """The refused requests were issued and the CDN counted them (#198/#203's
    one-token-one-increment invariant), so the ledger must learn about them."""
    conn, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    error = HostBlockedError("refused", host=HOST_MAPILLARY_TILES)
    error.api_requests = 5
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", stub_downloader([], error=error))

    run_cli(monkeypatch, city_id, data_dir, provider="mapillary")
    assert db.get_api_usage(conn, RUN_DATE, provider="mapillary") == 5
    # ...and the per-host rolling ledger (issue #385), through the same seam:
    # this is the FAILED-download arm's add_api_usage, and the refused requests
    # are exactly the ones the tile CDN counted against this IP.
    assert _host_spend(conn, "mapillary") == 5


# ── Registration-time grid cap (issue #166) ─────────────────────────────────


def test_cap_dimensions_clamps_each_side_to_40km():
    """Auto-derived grids are capped at 40 km/side at registration (issue
    #166), so newly registered cities can't recreate the oversized grids that
    scripts/cap_oversized_grids.py had to fix retroactively."""
    # Cairo's real pre-cap OSM-derived geometry
    w, h = cap_dimensions(66_453, 63_475, "Cairo, Egypt")
    assert (w, h) == (40_000, 40_000)

    # One long side clamps independently; the sane side is untouched
    w, h = cap_dimensions(51_568, 25_146, "Caracas, Venezuela")
    assert (w, h) == (40_000, 25_146)

    # At or under the cap passes through unchanged
    assert cap_dimensions(40_000, 12_000, "Fine") == (40_000, 12_000)


# ── The two census-provider request counts (issues #225, #239, #256) ───────


def kartaview_configs(monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda provider: {"access_token": "t"})


def kartaview_stub(*, api_requests=25, api_requests_total=33):
    async def stub(**kwargs):
        path = kwargs["output_csv_gz_path"]
        write_city_csv_gz(make_mapillary_city_df([("p1", "2023-05-01")]), path)
        return {
            "df": load_city_csv_file(path),
            "filename_with_path": path,
            "api_requests": api_requests,
            "api_requests_total": api_requests_total,
            "num_flat_images": 0,
            "started_at": "2026-07-01T00:00:00+00:00",
            "finished_at": "2026-07-01T00:05:00+00:00",
        }

    return stub


def mapillary_configs(monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda provider: {"access_token": "MLY|t"})


def tmp_checkpoint(data_dir):
    """A stand-in checkpoint directory; the real one is built by checkpoint_path_for."""
    path = os.path.join(os.path.dirname(data_dir), "checkpoints", "mapillary", "fixture")
    os.makedirs(path, exist_ok=True)
    return path


def census_stub(*, api_requests=25, api_requests_total=33, checkpoint_path=None):
    """A Mapillary grid downloader that reports both counters, as the real one does."""

    async def stub(**kwargs):
        path = kwargs["output_csv_gz_path"]
        write_city_csv_gz(make_mapillary_city_df([("p1", "2023-05-01")]), path)
        return {
            "df": load_city_csv_file(path),
            "filename_with_path": path,
            "api_requests": api_requests,
            "api_requests_total": api_requests_total,
            "checkpoint_path": checkpoint_path,
            "num_flat_images": 0,
            "started_at": "2026-07-01T00:00:00+00:00",
            "finished_at": "2026-07-01T00:05:00+00:00",
        }

    return stub


def test_the_run_row_takes_the_sweeps_cost_and_the_ledger_this_processs(monkeypatch, catalog):
    """
    A resumed KartaView sweep reports two different numbers, and they go to two
    different places (#239). Getting this backwards is silent in both
    directions, and it WAS backwards until a real Krabi sweep showed it.

    `runs.api_requests` describes the RUN, so it must say what the whole sweep
    cost -- 25 tonight after 8 on an earlier night is a run that cost 33.
    `db.add_api_usage` is additive and keyed by (date, provider), so it takes
    only tonight's 25: feeding it the cumulative figure would charge the earlier
    night's requests against tonight's budget gate a second time, and the gate
    would start deferring cities that fit.
    """
    conn, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_kartaview_metadata_async", kartaview_stub())

    assert run_cli(monkeypatch, city_id, data_dir, provider="kartaview") == 0
    run = db.get_latest_run(conn, city_id, provider="kartaview")
    assert run.api_requests == 33, "the run row must carry the sweep's cost"
    assert db.get_api_usage(conn, RUN_DATE, provider="kartaview") == 25, (
        "the additive daily ledger must carry only this process's spend"
    )


def test_a_provider_without_a_cumulative_count_still_records_its_spend(monkeypatch, catalog):
    """
    The fallback matters: gsv publishes no `api_requests_total` (it resumes
    through a `.downloading` sibling, whose earlier processes' spend survives
    only in api_usage), so a bare subscript would make every GSV run raise
    KeyError. Both census providers DO publish it -- see the two tests either
    side of this one.
    """
    conn, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader([], api_requests=17))

    assert run_cli(monkeypatch, city_id, data_dir, provider="gsv") == 0
    assert db.get_latest_run(conn, city_id, provider="gsv").api_requests == 17


def test_a_resumed_census_row_takes_the_crawl_and_the_ledger_this_process(monkeypatch, catalog):
    """
    The Mapillary twin of the KartaView test above (#256).

    Worth pinning separately rather than trusting the shared code path: the
    two providers reach `register_run` through different downloader arms, and
    this is the split that was silently backwards for KartaView until a real
    sweep showed it. A resumed census night is the ordinary case now, not an
    exotic one.
    """
    conn, city_id, data_dir = catalog
    mapillary_configs(monkeypatch)
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        census_stub(api_requests=9, api_requests_total=41),
    )

    assert run_cli(monkeypatch, city_id, data_dir, provider="mapillary") == 0
    run = db.get_latest_run(conn, city_id, provider="mapillary")
    assert run.api_requests == 41, "the run row must carry the whole crawl's cost"
    assert db.get_api_usage(conn, RUN_DATE, provider="mapillary") == 9, (
        "the additive daily ledger must carry only this process's spend"
    )
    # The success arm's add_api_usage meters the host too (issue #385), with the
    # same per-process figure -- the rolling window counts requests made, and a
    # resumed crawl's earlier nights were charged on those nights.
    assert _host_spend(conn, "mapillary") == 9


def test_the_census_checkpoint_is_discarded_only_after_the_run_row_lands(monkeypatch, catalog):
    """
    Discarding inside the downloader -- where the delete first lived -- made a
    register_run failure cost the whole crawl again (PR #251 review). The
    checkpoint must outlive every step that can still fail cheaply.
    """
    conn, city_id, data_dir = catalog
    mapillary_configs(monkeypatch)
    checkpoint = tmp_checkpoint(data_dir)
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        census_stub(checkpoint_path=checkpoint),
    )

    def explode(*a, **k):
        raise RuntimeError("catalog write failed")

    monkeypatch.setattr(db, "register_run", explode)
    # main()'s catch-all turns the crash into a nonzero exit rather than letting
    # it escape, which is what the scheduler counts as a failure.
    assert run_cli(monkeypatch, city_id, data_dir, provider="mapillary") != 0
    assert os.path.isdir(checkpoint), "a failed register must not spend the checkpoint"


def test_an_incomplete_sweep_exits_83_and_publishes_nothing(monkeypatch, catalog):
    """
    83 means "this made progress, run it again", which is a different
    instruction from 1. The scheduler branch that will read it must `continue`
    WITHOUT record_attempt(success=False): get_due_cities filters on
    consecutive_failures and nothing but a success resets it, so a city that
    legitimately needs three nights would quarantine itself for a whole cycle
    for making progress.
    """
    conn, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    error = SweepIncompleteError(
        "budget", checkpoint_path="/cp", units_done=2, unit_count=16, unit_name="root cells"
    )
    error.api_requests = 4

    async def stub(**kwargs):
        raise error

    monkeypatch.setattr(cli, "download_kartaview_metadata_async", stub)
    assert (
        run_cli(monkeypatch, city_id, data_dir, provider="kartaview") == SWEEP_INCOMPLETE_EXIT_CODE
    )
    # Nothing published -- a partial census dated today would diff as "every
    # pano in the rest of the city removed" -- but the spend is on the ledger,
    # because those requests were issued and KartaView counted them.
    assert db.get_latest_run(conn, city_id, provider="kartaview") is None
    assert db.get_api_usage(conn, RUN_DATE, provider="kartaview") == 4


def test_a_paused_mapillary_census_exits_83_and_publishes_nothing(monkeypatch, catalog):
    """The census reached the pause path in #318, and the CLI must classify it.

    Everything about this is the KartaView test above with a different
    downloader stubbed, which is the point: one exception, one exit code, one
    aggregation. A second classification arm for the tile census is exactly what
    hoisting SweepIncompleteError into download_common exists to prevent, so a
    Mapillary pause has to land on the SAME branch rather than on a parallel one
    that could drift.

    The unit says "tiles" here and "root cells" above, and that is the whole
    reason the field is provider-supplied: this string is what an operator reads
    to decide whether a night made progress.
    """
    conn, city_id, data_dir = catalog
    mapillary_configs(monkeypatch)
    error = SweepIncompleteError(
        "request cap", checkpoint_path="/cp", units_done=61, unit_count=104, unit_name="tiles"
    )
    error.api_requests = 61

    async def stub(**kwargs):
        raise error

    monkeypatch.setattr(cli, "download_mapillary_metadata_async", stub)
    assert (
        run_cli(monkeypatch, city_id, data_dir, provider="mapillary") == SWEEP_INCOMPLETE_EXIT_CODE
    )
    # Nothing published, because a partial census dated today diffs against its
    # predecessor as "every pano in the rest of the city removed" -- but the
    # spend IS on the ledger, because those tiles were fetched and the CDN
    # counted them against the per-IP limit either way.
    assert db.get_latest_run(conn, city_id, provider="mapillary") is None
    assert db.get_api_usage(conn, RUN_DATE, provider="mapillary") == 61


@pytest.mark.parametrize(
    ("flag", "provider"),
    [("--mapillary-max-requests", "mapillary"), ("--panoramax-max-requests", "panoramax")],
)
def test_the_tile_census_caps_refuse_zero_at_parse_time(monkeypatch, catalog, flag, provider):
    """0 is not "off" on any of the three caps, and the guard is shared.

    A cap of 0 stops the crawl before it commits a tile, checkpoints nothing,
    and exits 83 printing "re-run to resume" -- a loop the message actively
    encourages. The KartaView flag has refused it since #273; these two are new
    in #318 and carry the same download_common.positive_int, because a guard
    real on one copy of an argument and absent on the next is precisely the
    failure mode that produced that shared helper.

    Driven through run_cli rather than the parser alone, matching the KartaView
    test above: the property is that the refusal lands BEFORE any work, which a
    parser-only assertion cannot see.
    """
    conn, city_id, data_dir = catalog
    mapillary_configs(monkeypatch)
    calls = []

    async def never(**kwargs):
        calls.append(kwargs)
        raise AssertionError("no downloader call may happen on a refused value")

    monkeypatch.setattr(cli, f"download_{provider}_metadata_async", never)
    for bad in ("0", "-5"):
        with pytest.raises(SystemExit) as excinfo:
            run_cli(monkeypatch, city_id, data_dir, flag, bad, provider=provider)
        assert excinfo.value.code == 2
    assert calls == []


def test_a_paused_sweep_alongside_a_real_failure_exits_1_not_83(monkeypatch, catalog):
    """
    The same reasoning as the mixed-host case above: 83 tells the caller to just
    run it again, so an invocation where something ALSO genuinely broke must not
    wear it and have the real failure read as progress.

    NOTE WHAT THIS CAN AND CANNOT REACH TODAY. `--provider` takes one of
    {both, gsv, mapillary, kartaview} and `both` is gsv+mapillary, so kartaview
    always runs ALONE and the mixed case is currently unreachable through argv
    — the guard is `len(incomplete) == len(failed)`, which today is either
    trivially true or vacuous. It exists for #247, which makes `--provider all`
    collect every provider in one invocation and turns this into a live path.

    So this drives the aggregation directly, by stubbing the per-provider entry
    point rather than the downloaders. Testing it through a `both` run of two
    ordinary failures would exit 1 for reasons that have nothing to do with the
    branch under test, and would pass just as happily if the branch were
    deleted.
    """
    conn, city_id, data_dir = catalog
    gsv_configs(monkeypatch)

    async def one_pauses_one_breaks(conn_, args, city_row, run_date, provider, config, vis_path):
        if provider == "mapillary":
            raise SweepIncompleteError(
                "budget", checkpoint_path="/cp", units_done=2, unit_count=16, unit_name="tiles"
            )
        raise DownloadError("genuinely broken")

    monkeypatch.setattr(cli, "_collect_one_run", one_pauses_one_breaks)
    assert run_cli(monkeypatch, city_id, data_dir, provider="gsv,mapillary") == 1

    # ...and with the pause as the ONLY thing that went wrong, the same code
    # path reports it as progress.
    async def only_pauses(conn_, args, city_row, run_date, provider, config, vis_path):
        raise SweepIncompleteError(
            "budget", checkpoint_path="/cp", units_done=2, unit_count=16, unit_name="root cells"
        )

    monkeypatch.setattr(cli, "_collect_one_run", only_pauses)
    assert (
        run_cli(monkeypatch, city_id, data_dir, provider="gsv,mapillary")
        == SWEEP_INCOMPLETE_EXIT_CODE
    )


def test_a_paused_sweep_prints_paused_not_failed(monkeypatch, catalog, capsys):
    """
    The except clause calls a pause "progress, not breakage", so stdout must
    not announce FAILED and then contradict itself with PAUSED — a wrapper
    grepping stdout would escalate (or --force re-run) every legitimately
    budget-capped night of a multi-night sweep. The message also names the
    provider that actually paused rather than hardcoding KartaView
    (PR #251 review).
    """
    conn, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    error = SweepIncompleteError(
        "budget", checkpoint_path="/cp", units_done=2, unit_count=16, unit_name="root cells"
    )

    async def stub(**kwargs):
        raise error

    monkeypatch.setattr(cli, "download_kartaview_metadata_async", stub)
    assert (
        run_cli(monkeypatch, city_id, data_dir, provider="kartaview") == SWEEP_INCOMPLETE_EXIT_CODE
    )
    out = capsys.readouterr().out
    assert "PAUSED: kartaview checkpointed at 2/16 root cells" in out
    assert "FAILED" not in out


@pytest.mark.parametrize("stopped_by", ["clock", "requests"])
def test_the_grid_pause_line_names_the_ceiling_the_scheduler_reads_back(
    monkeypatch, catalog, caplog, stopped_by
):
    """
    Issue #344 review: the scheduler says WHICH ceiling paused a child by
    reading the child's own pause line (`_pause_stop_phrase`), so that line is
    a cross-process contract -- and the scheduler-side test feeds a hand-written
    one. This pins the REAL line cli.py logs, for both kinds.
    """
    from streetscape_metadata_tracker.download_common import SWEEP_STOP_PHRASES
    from streetscape_metadata_tracker.scheduler import _pause_stop_phrase

    conn, city_id, data_dir = catalog
    mapillary_configs(monkeypatch)
    error = SweepIncompleteError(
        "stopped",
        checkpoint_path="/cp",
        units_done=2,
        unit_count=16,
        unit_name="tiles",
        stopped_by=stopped_by,
    )

    async def stub(**kwargs):
        raise error

    monkeypatch.setattr(cli, "download_mapillary_metadata_async", stub)
    with caplog.at_level(logging.INFO):
        assert (
            run_cli(monkeypatch, city_id, data_dir, provider="mapillary")
            == SWEEP_INCOMPLETE_EXIT_CODE
        )
    assert _pause_stop_phrase(caplog.text) == SWEEP_STOP_PHRASES[stopped_by]


def test_the_checkpoint_is_discarded_only_after_the_runs_row_commits(monkeypatch, catalog):
    """
    The discard moved out of the downloader (PR #251 review): the CSV landing
    is not enough, because a crash between the CSV write and register_run
    leaves an orphan whose remedy is "delete it and re-run" — which must
    re-finalize from the checkpoint for ~0 requests, not re-pay the sweep. So
    the CLI discards, and only once the runs row is already in the catalog.
    """
    conn, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    inner = kartaview_stub()

    async def with_checkpoint(**kwargs):
        result = await inner(**kwargs)
        result["checkpoint_path"] = "/cp"
        return result

    monkeypatch.setattr(cli, "download_kartaview_metadata_async", with_checkpoint)
    seen = {}

    def fake_discard(path):
        seen["path"] = path
        seen["run_cataloged"] = db.get_latest_run(conn, city_id, provider="kartaview") is not None

    monkeypatch.setattr(cli, "discard_checkpoint", fake_discard)

    assert run_cli(monkeypatch, city_id, data_dir, provider="kartaview") == 0
    assert seen["path"] == "/cp"
    assert seen["run_cataloged"] is True, "discard must come after register_run, never before"


def test_a_register_run_failure_leaves_the_checkpoint_alive(monkeypatch, catalog):
    """
    The failure that motivated the move: the DB refusing the runs row (locked
    by a concurrent process, a schema migration mid-run — the class that cost
    the 611k-request Berlin walk its row). The CSV is on disk, nothing is
    cataloged, and the checkpoint must survive as the only thing that makes
    the re-run cheap.
    """
    conn, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    inner = kartaview_stub()

    async def with_checkpoint(**kwargs):
        result = await inner(**kwargs)
        result["checkpoint_path"] = "/cp"
        return result

    monkeypatch.setattr(cli, "download_kartaview_metadata_async", with_checkpoint)
    discarded = []
    monkeypatch.setattr(cli, "discard_checkpoint", lambda p: discarded.append(p))

    def boom(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(cli.db, "register_run", boom)
    assert run_cli(monkeypatch, city_id, data_dir, provider="kartaview") == 1
    assert discarded == []


def test_a_non_downloaderror_failure_with_a_spend_still_reaches_the_ledger(monkeypatch, catalog):
    """
    PR #251 review: a KartaView sweep whose post-fetch tail dies (ENOSPC on
    the gzip write) raises OSError, not DownloadError — and because the
    checkpoint survives and the resume re-finalizes for ~0 new requests, a
    spend missed here would never land in ANY api_usage row.
    """
    conn, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    error = OSError("No space left on device")
    error.api_requests = 9

    async def stub(**kwargs):
        raise error

    monkeypatch.setattr(cli, "download_kartaview_metadata_async", stub)
    assert run_cli(monkeypatch, city_id, data_dir, provider="kartaview") == 1
    assert db.get_api_usage(conn, RUN_DATE, provider="kartaview") == 9


def test_kartaview_gets_its_own_timeout_default(monkeypatch, catalog):
    """
    DEFAULT_REQUEST_TIMEOUT_S is 60 because nearby-photos is a database query
    whose heaviest documented shape is a 2,000-row page; passing the CLI's
    30 s default straight through silently halved it on every real sweep
    (PR #251 review). An explicit --timeout still wins.
    """
    conn, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    calls = []
    inner = kartaview_stub()

    async def capture(**kwargs):
        calls.append(kwargs)
        return await inner(**kwargs)

    monkeypatch.setattr(cli, "download_kartaview_metadata_async", capture)
    assert run_cli(monkeypatch, city_id, data_dir, provider="kartaview") == 0
    assert calls[0]["request_timeout"] == 60.0

    assert (
        run_cli(
            monkeypatch,
            city_id,
            data_dir,
            "--run-date",
            "2026-07-02",
            "--timeout",
            "45",
            "--force",
            provider="kartaview",
        )
        == 0
    )
    assert calls[-1]["request_timeout"] == 45.0

    gsv_calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(gsv_calls))
    assert run_cli(monkeypatch, city_id, data_dir, provider="gsv") == 0
    assert gsv_calls[0]["request_timeout"] == 30.0, "the other providers keep their 30 s default"


def test_kartaview_max_requests_refuses_nonpositive_values(monkeypatch, catalog):
    """
    `--kartaview-max-requests 0` used to spend the full calibration ladder,
    checkpoint roots_done=0, exit 83 and print "re-run the same command to
    resume" — an infinite loop the message actively encourages (PR #251
    review). Refused at parse time, before any work, following #214's posture
    for `run-due --limit`.
    """
    conn, city_id, data_dir = catalog
    kartaview_configs(monkeypatch)
    calls = []

    async def never(**kwargs):
        calls.append(kwargs)
        raise AssertionError("no downloader call may happen on a refused value")

    monkeypatch.setattr(cli, "download_kartaview_metadata_async", never)
    for bad in ("0", "-5"):
        with pytest.raises(SystemExit) as excinfo:
            run_cli(
                monkeypatch,
                city_id,
                data_dir,
                "--kartaview-max-requests",
                bad,
                provider="kartaview",
            )
        assert excinfo.value.code == 2
    assert calls == []


# ── --provider is a channel LIST (issue #247) ───────────────────────────────


def test_provider_default_is_the_two_production_channels():
    """
    Typing nothing must still mean gsv+mapillary, and must NOT acquire a third
    provider. This is the whole reason `both` became a stated list rather than
    a redefined keyword: `both` named two of two when it was written and names
    two of three now, so redefining it in place would have added KartaView's
    mandatory credential AND its 16 req/min serial sweep to every bare
    `streetscape_tracker.py "City"` invocation.
    """
    parser_default = cli.DEFAULT_PROVIDERS_ARG
    assert cli._parse_provider_list(parser_default) == ["gsv", "mapillary"]
    assert "kartaview" not in cli._parse_provider_list(parser_default)


def test_omitting_provider_runs_the_type_function_over_the_default(monkeypatch, catalog, capsys):
    """
    Typing nothing must land in async_main as the canonical parsed channel
    list, quietly.

    argparse runs `type` over a *string* default and hands a non-string default
    through untouched, so `default=DEFAULT_PROVIDERS_ARG` is load-bearing and
    invisible — `default=DEFAULT_PROVIDERS` (the tuple) skips the type function
    and delivers a tuple to code that has been told it holds a list. Nothing
    pinned any of it before, because run_cli always passed --provider, so the
    whole suite stayed green over a default the CLI never once parsed (PR #263
    review). Three things are asserted: the parse, the silence (a default of
    `both` would nag on every bare invocation), and the collection it drives.
    """
    monkeypatch.setattr(sys, "argv", ["streetscape_tracker.py", "Bend, Oregon"])
    assert cli.parse_args().provider == ["gsv", "mapillary"]
    assert "deprecated" not in capsys.readouterr().err

    conn, city_id, data_dir = catalog
    gsv_calls, mly_calls, kv_calls = [], [], []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(gsv_calls))
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", stub_downloader(mly_calls))
    monkeypatch.setattr(cli, "download_kartaview_metadata_async", stub_downloader(kv_calls))

    assert run_cli(monkeypatch, city_id, data_dir, provider=None) == 0
    assert len(gsv_calls) == 1 and len(mly_calls) == 1
    # The half that costs money if it regresses: no KartaView sweep for typing
    # nothing.
    assert kv_calls == []


def test_provider_all_covers_the_provider_the_default_leaves_out():
    """
    What `all` has to do that the default must not: reach KartaView.

    Asserted against the literal token rather than against KNOWN_PROVIDERS,
    which is what the previous version of this test did —
    `_parse_provider_list("all") == list(KNOWN_PROVIDERS)` restates the
    implementation (update from KNOWN_PROVIDERS, filter by KNOWN_PROVIDERS) and
    cannot fail (PR #263 review). The derivation is still what makes `all`
    correct for a FOURTH provider; the test that keeps that honest is
    test_every_known_provider_reaches_its_own_downloader, where set equality
    against KNOWN_PROVIDERS has something real to catch.
    """
    every = cli._parse_provider_list("all")
    default = cli._parse_provider_list(cli.DEFAULT_PROVIDERS_ARG)

    assert "kartaview" in every
    assert "kartaview" not in default
    assert set(default) < set(every)


def test_provider_both_is_accepted_and_warns(capsys):
    """
    Cron entries, shell history and `run_cities.py` pass-through arguments all
    carry the retired spelling, so it keeps working — it just says so. The
    notice goes to stderr because parse time is before logging is configured.

    The alias resolves through the DEFAULT_PROVIDERS tuple, not by re-splitting
    its argv spelling. That is the fix for a real narrowing: the string form is
    also help text, so reformatting it to "gsv, mapillary" is an ordinary edit,
    and the unstripped split this branch used to do then resolved `both` to
    ['gsv'] and exited 0 (PR #263 review).
    """
    assert cli._parse_provider_list("both") == ["gsv", "mapillary"]
    assert cli._parse_provider_list("both") == cli._parse_provider_list(cli.DEFAULT_PROVIDERS_ARG)
    err = capsys.readouterr().err
    assert "deprecated" in err
    assert cli.DEFAULT_PROVIDERS_ARG in err


def test_provider_list_collapses_duplicates_and_orders_canonically():
    """
    Ordered by KNOWN_PROVIDERS, not by what was typed — the same rule
    `scheduler._select_providers` follows when it filters out of
    `enabled_providers()`, so the canonical gsv-first ranking survives whatever
    order an operator types. Duplicates (including `all` beside a name it
    already covers) collapse rather than collecting a provider twice.
    """
    assert cli._parse_provider_list("mapillary,gsv") == ["gsv", "mapillary"]
    assert cli._parse_provider_list(" mapillary , gsv , gsv ") == ["gsv", "mapillary"]
    assert cli._parse_provider_list("all,gsv,both") == list(KNOWN_PROVIDERS)


@pytest.mark.parametrize("value", ["", ",", " , ", "bogus", "gsv,bogus", "gsv_streets"])
def test_provider_refuses_unusable_selections(monkeypatch, catalog, value):
    """
    An unknown name, and an empty selection, both exit 2 before any work.

    The empty cases are reachable — argparse hands the type function whatever
    string it was given — and falling through with an empty list would collect
    nothing while exiting 0. That is the zero-channel no-op
    `scheduler._select_providers` refuses for the nightly run, reached here
    through the sibling flag.

    `gsv_streets` is in the list on purpose: street channels are budget
    channels of `streetscape_street_analyzer.collect`, not grid providers, so
    naming one here is a mistake rather than a shorthand.
    """
    conn, city_id, data_dir = catalog
    calls = []

    async def never(**kwargs):
        calls.append(kwargs)
        raise AssertionError("no downloader call may happen on a refused selection")

    for attr in (
        "download_gsv_metadata_async",
        "download_mapillary_metadata_async",
        "download_kartaview_metadata_async",
    ):
        monkeypatch.setattr(cli, attr, never)

    with pytest.raises(SystemExit) as excinfo:
        run_cli(monkeypatch, city_id, data_dir, provider=value)
    assert excinfo.value.code == 2
    assert calls == []


def test_provider_all_fails_fast_on_every_credential(monkeypatch, catalog):
    """
    `all` means all: a missing credential for ANY named provider aborts before
    a single request, exactly as the two-provider default already did.

    Deliberate, and the alternative was live at plan time: `all` could have
    skipped a credential-less provider with a warning. It doesn't, because a
    run that silently collected two of three while exiting 0 is the same
    quiet-narrowing failure this codebase refuses everywhere else (a disabled
    channel in `_select_providers`, `--limit 0`, an unwired `[providers.*]`
    block). The escape hatch is naming the list instead.
    """
    conn, city_id, data_dir = catalog
    calls = []

    def configs(provider):
        if provider == "kartaview":
            raise ValueError("KARTAVIEW_ACCESS_TOKEN not set")
        return {"api_key": "k", "access_token": "t"}

    monkeypatch.setattr(cli, "load_config", configs)
    for attr in (
        "download_gsv_metadata_async",
        "download_mapillary_metadata_async",
        "download_kartaview_metadata_async",
    ):
        monkeypatch.setattr(cli, attr, stub_downloader(calls))

    with pytest.raises(SystemExit) as excinfo:
        run_cli(monkeypatch, city_id, data_dir, provider="all")
    assert excinfo.value.code == 1
    # The point of fail-fast: the two providers that DO have keys must not have
    # collected, or the series is left unpaired against the one that couldn't.
    assert calls == []


# The downloader each provider token must reach. Hand-kept ON PURPOSE — it is
# the half test_every_known_provider_reaches_its_own_downloader cannot derive,
# and its whole value is that adding a provider to naming.KNOWN_PROVIDERS fails
# the set-equality assertion until someone names a downloader for it here (at
# which point they find out whether one exists).
EXPECTED_DOWNLOADER = {
    "gsv": "download_gsv_metadata_async",
    "mapillary": "download_mapillary_metadata_async",
    "kartaview": "download_kartaview_metadata_async",
    "panoramax": "download_panoramax_metadata_async",
}


def test_every_known_provider_reaches_its_own_downloader(monkeypatch, catalog):
    """
    `_collect_one_run`'s dispatch must fail CLOSED on a token it doesn't wire.

    GSV used to be the `else` arm, so a provider added to KNOWN_PROVIDERS but
    not wired would have collected as GSV — a Google-keyed grid sweep written
    into a file named for the new provider, then cataloged, diffed and
    published as that provider's series in an immutable dated snapshot. Nobody
    had to type the new token to get there either, because `--provider all`
    expands from KNOWN_PROVIDERS: `all` is the fourth consumer of that tuple and
    was the only one without a reachability pin, where PROVIDER_RUN_DTYPES,
    vis.PROVIDER_DISPLAY and scheduler.CHANNEL_HOSTS each have one precisely so
    a token cannot fail open (PR #263 review).

    Set equality, following test_every_scheduled_channel_declares_its_per_ip_hosts
    and test_every_known_provider_has_a_run_schema.
    """
    assert set(EXPECTED_DOWNLOADER) == set(KNOWN_PROVIDERS)

    conn, city_id, data_dir = catalog
    gsv_configs(monkeypatch)

    for provider, expected in EXPECTED_DOWNLOADER.items():
        calls = {attr: [] for attr in EXPECTED_DOWNLOADER.values()}
        for attr, recorded in calls.items():
            monkeypatch.setattr(cli, attr, stub_downloader(recorded))

        assert run_cli(monkeypatch, city_id, data_dir, provider=provider) == 0
        called = [attr for attr, recorded in calls.items() if recorded]
        assert called == [expected], f"{provider} dispatched to {called}, expected [{expected}]"

        # Each provider is its own run series, so the next iteration would hit
        # the same-run-date dedup rather than the dispatch it means to test.
        os.remove(os.path.join(data_dir, run_filename(city_id, provider=provider)))
        conn.execute("DELETE FROM runs WHERE provider = ?", (provider,))
        conn.commit()


def test_an_unwired_provider_is_refused_rather_than_collected_as_gsv(monkeypatch, catalog, caplog):
    """
    The other direction, with the dispatch's own guard as the subject.

    test_every_known_provider_reaches_its_own_downloader keeps this branch
    unreachable; this one pins what happens if it ever is reached, because a
    fail-open dispatch is silent by construction — the failure it produces is a
    published snapshot, not an error. A wiring bug has to surface as a failed
    run instead.

    Both KNOWN_PROVIDERS bindings are patched — cli's for `--provider`, naming's
    for `generate_run_filename` — so the run gets far enough to reach the
    dispatch. The log assertion is what makes that load-bearing: without it this
    test would pass just as well on naming's own guard, several steps earlier.
    """
    conn, city_id, data_dir = catalog
    gsv_calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(gsv_calls))
    monkeypatch.setattr(cli, "KNOWN_PROVIDERS", (*KNOWN_PROVIDERS, "newprovider"))
    monkeypatch.setattr(naming, "KNOWN_PROVIDERS", (*KNOWN_PROVIDERS, "newprovider"))

    with caplog.at_level("ERROR"):
        assert run_cli(monkeypatch, city_id, data_dir, provider="newprovider") == 1
    assert "_collect_one_run has no arm for it" in caplog.text
    assert gsv_calls == []
    assert db.get_latest_run(conn, city_id, provider="newprovider") is None


def test_check_boundary_previews_without_any_credential(monkeypatch, catalog):
    """
    A boundary preview contacts no provider API — it geocodes and draws a
    rectangle — so it must not require the named providers' keys.

    It did: the credential check ran ahead of the early return, so
    `--provider all --check-boundary` demanded all three keys to preview a
    search area (PR #263 review). CLAUDE.md documents --check-boundary as the
    cheap way to see what a run would cover, which is exactly what an operator
    reaches for on a host that has not been given every credential yet.
    """
    conn, city_id, data_dir = catalog
    saved = []

    def refuse(provider):
        raise AssertionError(f"--check-boundary must not load {provider} credentials")

    class FakeMap:
        def save(self, path):
            saved.append(path)

    monkeypatch.setattr(cli, "load_config", refuse)
    monkeypatch.setattr(cli, "display_search_area", lambda *a, **k: FakeMap())
    monkeypatch.setattr(cli, "open_in_browser", lambda path: (True, ""))
    monkeypatch.setattr(cli, "get_default_vis_dir", lambda: data_dir)

    assert run_cli(monkeypatch, city_id, data_dir, "--check-boundary", provider="all") == 0
    assert len(saved) == 1


# ── The shared census cache, at the CLI seam (issue #290) ──────────────────


def _mapillary_downloader(calls, **result_overrides):
    """A Mapillary downloader double that also echoes the #290 provenance."""

    async def stub(**kwargs):
        calls.append(kwargs)
        path = kwargs["output_csv_gz_path"]
        write_city_csv_gz(make_mapillary_city_df([("m1", "2024-01-01")]), path)
        result = {
            "df": load_city_csv_file(path),
            "filename_with_path": path,
            "api_requests": 12,
            "api_requests_total": 12,
            "checkpoint_path": None,
            "census_fetched_by": "mapillary",
            "census_fetched_at": "2026-06-30T22:00:00+00:00",
            "census_reused": False,
            "num_flat_images": 0,
            "started_at": "2026-07-01T00:00:00+00:00",
            "finished_at": "2026-07-01T00:05:00+00:00",
        }
        result.update(result_overrides)
        return result

    return stub


def test_the_grid_run_hands_the_downloader_a_provider_keyed_cache_path(monkeypatch, catalog):
    """
    Built by the CALLER beside the checkpoint path, and keyed deliberately
    unlike it: no channel, no variant, no date. That is what lets the road walk,
    which sweeps this exact bbox minutes later, read this run's census instead of
    buying a second copy against the same per-IP limit.
    """
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", _mapillary_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir, provider="mapillary") == 0

    city = db.resolve_city(conn, city_id)
    bbox = grid_bbox(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    policy = calls[0]["census_cache"]
    assert policy.path == census_cache_path_for("mapillary", city_id, bbox)
    assert policy.path != calls[0]["checkpoint_path"]
    assert policy.reuse is True
    # The snapshot date travels with the policy, so an entry observed after a
    # backdated --run-date is refused at the loader rather than published.
    assert policy.run_date == RUN_DATE


def test_kartaview_gets_its_own_cache_path(monkeypatch, catalog):
    """Two providers share a bbox and nothing else — not even a part schema."""
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_kartaview_metadata_async", _mapillary_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir, provider="kartaview") == 0

    city = db.resolve_city(conn, city_id)
    bbox = grid_bbox(
        city.center_lat, city.center_lon, city.grid_width_m, city.grid_height_m, city.step_m
    )
    assert calls[0]["census_cache"].path == census_cache_path_for("kartaview", city_id, bbox)
    assert calls[0]["census_cache"].path != census_cache_path_for("mapillary", city_id, bbox)


def test_gsv_gets_no_cache_path(monkeypatch, catalog):
    """GSV queries per point; there is no census to share."""
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir, provider="gsv") == 0
    assert "census_cache" not in calls[0]


def test_refetch_census_threads_through_to_the_downloader(monkeypatch, catalog):
    """
    Deliberately separate from --force, which clears this run date's artifacts:
    a collection whose tail crashed after writing its CSV is re-run with --force
    and must re-finalize for zero requests rather than re-pay a census it
    already bought.
    """
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", _mapillary_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir, "--refetch-census", provider="mapillary") == 0
    assert calls[0]["census_cache"].reuse is False


def test_force_is_cache_transparent(monkeypatch, catalog):
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_mapillary_metadata_async", _mapillary_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir, "--force", provider="mapillary") == 0
    assert calls[0]["census_cache"].reuse is True


def test_the_runs_row_records_who_paid_for_the_census(monkeypatch, catalog):
    """
    A cross-channel reuse writes api_requests = 0 on a fully collected city.
    These two columns are the only thing that makes that legible rather than
    alarming — and the reason they are stored rather than derived is that the
    payer is a different channel and the observation is a different day.
    """
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        _mapillary_downloader(
            calls,
            api_requests=0,
            api_requests_total=0,
            census_fetched_by="mapillary_streets",
            census_fetched_at="2026-06-29T09:00:00+00:00",
            census_reused=True,
        ),
    )

    assert run_cli(monkeypatch, city_id, data_dir, provider="mapillary") == 0

    run = db.get_latest_run(conn, city_id, provider="mapillary")
    assert run.api_requests == 0
    assert run.census_fetched_by == "mapillary_streets"
    assert run.census_fetched_at == "2026-06-29T09:00:00+00:00"
    assert db.get_api_usage(conn, RUN_DATE, provider="mapillary") == 0


@pytest.mark.parametrize(
    "fetched_at, expected",
    [("2026-06-18T09:00:00+00:00", "2026-06-18"), ("2026-07-01T00:01:00+00:00", None)],
)
def test_the_live_run_publishes_its_census_window_in_the_summary(
    monkeypatch, catalog, fetched_at, expected
):
    """The collection path hands census_fetched_at to the per-run summary (#508).

    A crawl that began on an earlier UTC date than its run date publishes
    `run.observed_from`; one that began the same day publishes no key.
    """
    import gzip
    import json

    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        _mapillary_downloader(calls, census_fetched_at=fetched_at),
    )

    assert run_cli(monkeypatch, city_id, data_dir, provider="mapillary") == 0

    run = db.get_latest_run(conn, city_id, provider="mapillary")
    with gzip.open(os.path.join(data_dir, run.json_filename), "rt") as f:
        summary = json.load(f)
    assert summary["run"]["run_date"] == RUN_DATE.isoformat()
    assert summary["run"].get("observed_from") == expected
    assert ("observed_from" in summary["run"]) is (expected is not None)


def test_a_gsv_run_leaves_the_provenance_columns_null(monkeypatch, catalog):
    """NULL is the honest 'not measured', not a stand-in for 'itself'."""
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(cli, "download_gsv_metadata_async", stub_downloader(calls))

    assert run_cli(monkeypatch, city_id, data_dir, provider="gsv") == 0
    run = db.get_latest_run(conn, city_id, provider="gsv")
    assert run.census_fetched_by is None
    assert run.census_fetched_at is None


def test_a_reused_census_says_so_in_the_summary(monkeypatch, catalog, capsys):
    """
    A run that collected a whole city and issued no request is invisible in its
    artifact. The operator reading logs/collect_{city}_{channel}_{date}.log has
    to be told which collection's answers are being republished.
    """
    conn, city_id, data_dir = catalog
    calls = []
    gsv_configs(monkeypatch)
    monkeypatch.setattr(
        cli,
        "download_mapillary_metadata_async",
        _mapillary_downloader(calls, api_requests=0, census_reused=True),
    )

    assert run_cli(monkeypatch, city_id, data_dir, provider="mapillary") == 0
    out = capsys.readouterr().out
    assert "Census REUSED" in out
    assert "fetched by mapillary" in out


@pytest.mark.parametrize("provider", ["kartaview", "mapillary", "panoramax"])
def test_the_wall_clock_budget_reaches_its_own_downloader_as_a_deadline(
    monkeypatch, catalog, provider
):
    """
    ``--{provider}-max-seconds N`` must arrive as ``deadline_monotonic`` =
    PROCESS_STARTED_MONOTONIC + N, on THAT provider only (issue #344).

    Three cases per provider, because each pins a different wrong wiring: the
    flag reaching the downloader at all (not just parsing), measured from process
    start rather than from "now", and a SIBLING provider's flag not being read
    in its place -- the copy-paste shape three near-identical dispatch arms
    invite. Absent, it is None: a manual run has no clock stop.
    """
    conn, city_id, data_dir = catalog
    gsv_configs(monkeypatch)
    attr = EXPECTED_DOWNLOADER[provider]
    sibling = next(p for p in ("kartaview", "mapillary", "panoramax") if p != provider)

    def run(*extra, run_date):
        calls = []
        monkeypatch.setattr(cli, attr, stub_downloader(calls))
        # --force and a fresh date per call: the second run of one city inside
        # 80 days is otherwise a skip, which reaches no downloader at all.
        exit_code = run_cli(
            monkeypatch, city_id, data_dir, "--force", *extra, provider=provider, run_date=run_date
        )
        assert exit_code == 0
        return calls[0]["deadline_monotonic"]

    assert run(f"--{provider}-max-seconds", "30", run_date=date(2026, 7, 1)) == (
        PROCESS_STARTED_MONOTONIC + 30
    )
    assert run(run_date=date(2026, 7, 2)) is None
    assert run(f"--{sibling}-max-seconds", "30", run_date=date(2026, 7, 3)) is None


@pytest.mark.parametrize("provider", ["kartaview", "mapillary", "panoramax"])
def test_each_downloader_hands_its_deadline_to_the_crawl_it_wraps(tmp_path, monkeypatch, provider):
    """
    The hop BETWEEN the two tested layers (#344 review): the CLI test above
    stubs ``download_{provider}_metadata_async`` itself and the collector tests
    enter at ``fetch_city_images_async``, so deleting the one
    ``deadline_monotonic=`` line in the downloader left the suite green. Pinned
    here at the layer that consumes it, with a value no default could produce.
    """
    import importlib

    module = importlib.import_module(f"streetscape_metadata_tracker.download_{provider}")
    seen = {}

    class Reached(Exception):
        pass

    async def fake_fetch(*args, **kwargs):
        seen.update(kwargs)
        raise Reached

    monkeypatch.setattr(module, "fetch_city_images_async", fake_fetch)
    outer = getattr(module, f"download_{provider}_metadata_async")
    kwargs = {
        "city_name": "Bend",
        "center_lat": 44.05,
        "center_lon": -121.31,
        "grid_width": 1000,
        "grid_height": 1000,
        "step_length": 20,
        "output_csv_gz_path": str(tmp_path / "out.csv.gz"),
        "deadline_monotonic": 12_345.5,
        "checkpoint_path": str(tmp_path / "cp"),
    }
    if provider != "panoramax":  # the one credential-free provider
        kwargs["access_token"] = "tok"
    with pytest.raises(Reached):
        asyncio.run(outer(**kwargs))
    assert seen["deadline_monotonic"] == 12_345.5


@pytest.mark.parametrize("entry", ["cli", "collect"])
@pytest.mark.parametrize("provider", ["kartaview", "mapillary", "panoramax"])
def test_every_clock_flag_refuses_zero_at_parse_time(monkeypatch, entry, provider):
    """
    0 is not "off" on the clock any more than on a cap (#344 review): a crawl
    stopped before its first commit exits 83 printing "re-run to resume" -- a
    loop. Every `--*-max-seconds` flag on BOTH entry points must carry
    positive_int, so a `type=int` in the shared declaration fails here. 1 is
    accepted, which pins the boundary rather than a blanket refusal.
    """
    from streetscape_street_analyzer import collect

    flag = f"--{provider}-max-seconds"

    def parse(value):
        if entry == "cli":
            monkeypatch.setattr(sys, "argv", ["streetscape_tracker.py", "Bend, OR", flag, value])
            return cli.parse_args()
        return collect.build_parser().parse_args([flag, value, "--", "Bend, OR"])

    with pytest.raises(SystemExit) as excinfo:
        parse("0")
    assert excinfo.value.code == 2
    assert getattr(parse("1"), f"{provider}_max_seconds") == 1


# ── The Panoramax collapse guard's history (#407 review) ───────────────────


def _panoramax_capture(monkeypatch, calls):
    """Record what the CLI hands the Panoramax downloader, then stop."""

    class Reached(Exception):
        pass

    async def capture(**kwargs):
        calls.append(kwargs)
        raise Reached

    monkeypatch.setattr(cli, "download_panoramax_metadata_async", capture)


def _prior_panoramax_run(conn, city_id, **stats):
    prior = date(2026, 1, 1)
    db.register_run(
        conn,
        city_id=city_id,
        run_date=prior,
        csv_filename=run_filename(city_id, "panoramax", prior),
        provider="panoramax",
        **stats,
    )


@pytest.mark.parametrize(
    ("prior", "extra", "refuse"),
    [
        ({"unique_panos": 12, "status_ok": 30}, (), True),
        ({"num_flat_images": 4, "status_flat_only": 3}, (), True),
        ({"unique_panos": 12, "status_ok": 30}, ("--allow-panoramax-collapse",), False),
        ({"unique_panos": 0, "status_ok": 0, "status_zero_results": 25}, (), False),
        (None, (), False),
    ],
    ids=["prior-360", "prior-flat-only", "override", "prior-zero", "no-prior"],
)
def test_the_collapse_guard_is_armed_exactly_when_the_previous_run_held_imagery(
    monkeypatch, catalog, prior, extra, refuse
):
    """The downloader has no catalog, so the CLI decides: refuse an empty
    census only when the previous run of this (city, panoramax) series held
    imagery of either kind and the operator has not overridden it."""
    conn, city_id, data_dir = catalog
    if prior is not None:
        _prior_panoramax_run(conn, city_id, **prior)
    calls = []
    _panoramax_capture(monkeypatch, calls)
    run_cli(monkeypatch, city_id, data_dir, *extra, provider="panoramax")
    assert calls, "the Panoramax downloader was never reached"
    assert calls[0]["refuse_empty_census"] is refuse


def test_a_collapse_after_a_positive_run_exits_1_and_catalogs_nothing(monkeypatch, catalog):
    """
    End to end through the REAL downloader: every tile answers 204 and the
    previous run held imagery, so the run is refused -- exit 1, the ordinary
    failure family, because this is neither a per-IP refusal (that would trip
    the night's breaker for every other Panoramax city) nor a resumable pause
    (amnesty would hide a real collapse forever). Nothing is cataloged, and the
    spend still reaches the ledger.
    """
    from tests.test_panoramax_grid_run import _TileResponse, _TileSession

    conn, city_id, data_dir = catalog
    _prior_panoramax_run(conn, city_id, unique_panos=12, status_ok=30)
    monkeypatch.setattr(
        "aiohttp.ClientSession", lambda **kw: _TileSession(lambda url: _TileResponse(204))
    )
    assert run_cli(monkeypatch, city_id, data_dir, provider="panoramax") == 1
    assert db.get_latest_run(conn, city_id, "panoramax").run_date == "2026-01-01"
    assert db.get_api_usage(conn, RUN_DATE, provider="panoramax") > 0
