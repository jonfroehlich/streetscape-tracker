"""
The late pass over tonight's pool-deferred Mapillary launches (issue #497, Step B).

``[hosts.mapillary_tiles].rolling_24h_request_budget`` defers a launch it cannot
fund, and nothing asked again that night although last night's spend keeps
leaving the window. With ``late_pass_max_wait_minutes`` set, the due phase ends
by offering those launches once more, with at most one bounded wait.

Every config here is loaded THROUGH the loader from a temp TOML, and every night
runs the real ``cmd_run_due`` down to the launch gate: the seams are
``_run_one_city`` (the child), ``_wait_for_pool_release`` (the wait), the UTC
clock and ``time.monotonic``.
"""

import json
import logging
import os
import re
import sqlite3
import threading
from collections import Counter, namedtuple
from datetime import UTC, date, datetime, timedelta

import pytest

from scripts import mapillary_night_report as night_report
from streetscape_metadata_tracker import clock, db
from streetscape_metadata_tracker import scheduler as sched
from streetscape_metadata_tracker.checkpointing import (
    CENSUS_CACHE_MARKER,
    census_cache_marker,
    census_cache_path_for,
    checkpoint_path_for,
    frozen_bbox,
    load_census_cache_marker,
)
from streetscape_metadata_tracker.download_common import (
    ARGV_REJECTED_EXIT_CODE,
    HOST_BUSY_EXIT_CODES,
    HOST_EXIT_CODES,
    HOST_KARTAVIEW,
    HOST_LABELS,
    HOST_MAPILLARY_TILES,
    HOST_OVERPASS,
    HOST_PANORAMAX,
    HOST_THROTTLED_EXIT_CODES,
    SWEEP_INCOMPLETE_EXIT_CODE,
)
from streetscape_metadata_tracker.scheduler import CollectionOutcome, load_scheduler_config

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Bound at import, before any stand-in replaces them.
_REAL_WAIT = getattr(sched, "_wait_for_pool_release", None)
_REAL_CONNECT = db.connect
PROD_CONFIG = os.path.join(_PROJECT_ROOT, "config", "scheduler.makelab1.toml")
REPO_CONFIG = os.path.join(_PROJECT_ROOT, "config", "scheduler.toml")
LOGGER = "streetscape_scheduler"
POOL = 1200
TILES = HOST_LABELS[HOST_MAPILLARY_TILES]
# A Friday, and the start of the night the ledger below was read from.
TODAY = date(2026, 12, 4)
NOW = datetime(2026, 12, 4, 10, 12, tzinfo=UTC)
NOT_DUE = 40  # days since the last success; the due wall is 83
S_PER_REQUEST = 1.5  # 40 tile requests a minute


def _cfg(
    tmp_path,
    *,
    wait=None,
    pool=POOL,
    hosts=None,
    tiles_extra="",
    schedule="",
    rate=40,
    walks=False,
    walk_rate=40,
):
    """gsv + Mapillary from a temp TOML; ``wait`` sets the key under test.

    Both reservations are 0, so the slate is stalest-first with gsv-due cities
    ahead of Mapillary-only ones, unless ``schedule`` sets its own.
    """
    if hosts is None:
        hosts = f"[hosts.mapillary_tiles]\nrolling_24h_request_budget = {pool}\n{tiles_extra}"
        if wait is not None:
            hosts += f"late_pass_max_wait_minutes = {wait}\n"
    path = tmp_path / "late_pass.toml"
    path.write_text(
        "[schedule]\nmax_batch_hours = 12\n"
        + (schedule or "opt_in_cities_per_day = 0\nrefresh_slots = 0\n")
        + "\n[download]\nsleep_between_cities_s = 7\n\n"
        "[providers.gsv]\nenabled = true\ndaily_request_budget = 10000000\n\n"
        f"[providers.mapillary]\nenabled = true\ndaily_request_budget = 5000\n"
        f"max_requests_per_minute = {rate}\n\n"
        f"[providers.mapillary_streets]\nenabled = {str(walks).lower()}\ndaily_request_budget = 5000\n"
        f"max_requests_per_minute = {walk_rate}\n\n"
        f'[paths]\ndata_dir = "{tmp_path / "data"}"\nlog_dir = "{tmp_path / "logs"}"\n'
        f'backup_dir = "{tmp_path / "backups"}"\n\n' + hosts
    )
    return load_scheduler_config(str(path))


# ── the config key ───────────────────────────────────────────────────────


def test_the_wait_bound_loads_for_the_tile_cdn(tmp_path):
    """Mutation: `_host_settings` never stores the key, or the loader never
    passes `late_pass_minutes` on to SchedulerConfig."""
    cfg = _cfg(tmp_path, wait=120)
    assert cfg.host_budget_errors == []
    assert cfg.host_late_pass_minutes == {HOST_MAPILLARY_TILES: 120.0}
    assert cfg.host_budgets == {HOST_MAPILLARY_TILES: POOL}


def test_the_key_unset_is_no_pass(tmp_path):
    cfg = _cfg(tmp_path)
    assert cfg.host_budget_errors == []
    assert cfg.host_late_pass_minutes == {}


_TILES = "[hosts.mapillary_tiles]\nrolling_24h_request_budget = 1200\n"


@pytest.mark.parametrize(
    "hosts, why",
    [
        (_TILES + "late_pass_max_wait_minutes = 0\n", "is not a number of minutes"),
        (_TILES + "late_pass_max_wait_minutes = -5\n", "is not a number of minutes"),
        (_TILES + "late_pass_max_wait_minutes = true\n", "is not a number of minutes"),
        (_TILES + 'late_pass_max_wait_minutes = "120"\n', "is not a number of minutes"),
        (_TILES + "late_pass_max_wait_minutes = nan\n", "is not a number of minutes"),
        (_TILES + "late_pass_max_wait_minutes = 1441\n", "is not a number of minutes"),
        ("[hosts.mapillary_tiles]\nlate_pass_max_wait_minutes = 120\n", "beside it"),
        (
            "[hosts.panoramax]\nrolling_24h_request_budget = 8000\n"
            "late_pass_max_wait_minutes = 120\n",
            "is accepted only on mapillary_tiles",
        ),
    ],
    ids=["zero", "negative", "bool", "string", "nan", "over-a-day", "no-budget", "panoramax"],
)
def test_an_invalid_wait_bound_is_refused(conn, monkeypatch, tmp_path, caplog, hosts, why):
    """Recorded, the whole section dropped, and both channel-running commands
    exit 64 before connecting.
    Mutation: accept `<= 0` or a bool, drop the upper bound, drop the
    `_LATE_PASS_HOSTS` test, or drop the budget requirement."""
    cfg = _cfg(tmp_path, hosts=hosts)
    assert cfg.host_late_pass_minutes == {}
    assert cfg.host_budgets == {}
    assert len(cfg.host_budget_errors) == 1
    assert "late_pass_max_wait_minutes" in cfg.host_budget_errors[0]
    assert why in cfg.host_budget_errors[0]
    connected = []
    monkeypatch.setattr(sched.db, "connect", lambda path: connected.append(path) or conn)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert sched.cmd_run_due(cfg) == sched.USAGE_EXIT_CODE
        assert sched.cmd_assess_city(cfg, "Albany, Oregon") == sched.USAGE_EXIT_CODE
    assert sum("late_pass_max_wait_minutes" in r.getMessage() for r in caplog.records) == 2
    assert connected == []


def test_the_shipped_configs_leave_the_pass_off_and_document_it(tmp_path):
    """The PR is inert on merge: production does not set the key. The commented
    line must also WORK when uncommented where it stands.
    Mutation: uncomment `late_pass_max_wait_minutes` in the prod config."""
    for path in (PROD_CONFIG, REPO_CONFIG):
        cfg = load_scheduler_config(path)
        assert cfg.host_budget_errors == []
        assert cfg.host_late_pass_minutes == {}
    with open(PROD_CONFIG) as fh:
        text = fh.read()
    commented = "# late_pass_max_wait_minutes = 120\n"
    assert text.count(commented) == 1
    enabled = tmp_path / "enabled.toml"
    enabled.write_text(text.replace(commented, commented.removeprefix("# ")))
    cfg = load_scheduler_config(str(enabled))
    assert cfg.host_budget_errors == []
    assert cfg.host_late_pass_minutes == {HOST_MAPILLARY_TILES: 120.0}


# ── the harness ──────────────────────────────────────────────────────────

Launch = namedtuple("Launch", "city provider cap est required at")
Night = namedtuple("Night", "rc ran waits done alerts text sleeps")


class SimClock:
    """One clock behind both ``clock._utc_clock`` and ``time.monotonic``."""

    def __init__(self, now=NOW):
        self.now = now

    def utc(self):
        return self.now

    def monotonic(self):
        return 1_000_000.0 + (self.now - NOW).total_seconds()

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def sim(monkeypatch):
    fake = SimClock()
    monkeypatch.setattr(clock, "_utc_clock", fake.utc)
    monkeypatch.setattr(sched.time, "monotonic", fake.monotonic)
    return fake


def _city(conn, name, *, size=10_000, **due_days):
    """A city due on each channel named with a day count over 83, stalest first.

    A channel left out succeeded NOT_DUE days ago. 10 km is 49 tiles.
    """
    cid = db.register_city(
        conn,
        city_name=name,
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.0,
        center_lon=-121.0,
        grid_width_m=size,
        grid_height_m=size,
        step_m=200,
    )
    for channel in ("gsv", "gsv_streets", "mapillary", "mapillary_streets"):
        stamp = (NOW - timedelta(days=due_days.get(channel, NOT_DUE))).isoformat()
        conn.execute(
            "INSERT INTO schedule_state (city_id, provider, day_of_cycle, last_attempt_at, "
            "last_success_at, consecutive_failures) VALUES (?, ?, 0, ?, ?, 0)",
            (cid, channel, stamp, stamp),
        )
    conn.commit()
    return cid


def _spend(conn, at, requests):
    """One row of last night's tile-CDN spend, stamped ``at``."""
    conn.execute(
        "INSERT INTO host_usage (recorded_at, host, provider, requests) VALUES (?, ?, ?, ?)",
        (at.isoformat(), HOST_MAPILLARY_TILES, "mapillary", requests),
    )
    conn.commit()


def _frees_in(conn, minutes, requests):
    """Spend that leaves the window ``minutes`` (and one second) after NOW."""
    _spend(conn, NOW - timedelta(hours=24) + timedelta(minutes=minutes), requests)


def _checkpoint(city, channel, *, done, total, created_at):
    path = checkpoint_path_for(city.city_id, frozen_bbox(city), channel)
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "state.json"), "w", encoding="utf-8") as fh:
        json.dump(
            {
                "tile_count": total,
                "done_tiles": [[x, 0, 1] for x in range(done)],
                "created_at": created_at,
            },
            fh,
        )
    return path


def _promote(city, channel):
    """The marker a completed crawl leaves in ``census_cache/``, by its real builder."""
    path = census_cache_path_for("mapillary", city.city_id, frozen_bbox(city))
    os.makedirs(path, exist_ok=True)
    marker = census_cache_marker(
        "mapillary",
        fetched_by=channel,
        fetched_variant="drive" if sched.is_street_channel(channel) else None,
        crawl_started_at=clock.utc_now_iso(),
        api_requests_total=5,
        failed=[],
    )
    with open(os.path.join(path, CENSUS_CACHE_MARKER), "w", encoding="utf-8") as fh:
        json.dump(marker, fh)


def _freeze_network(tmp_path, city_id):
    path = sched.network_cache_path(city_id, str(tmp_path / "data"), "drive")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("<graphml/>")


def _night(
    monkeypatch,
    conn,
    sim,
    cfg,
    caplog,
    *,
    outcome=None,
    demand=None,
    gsv_s=0.0,
    on_wait=None,
    today=TODAY,
    **kwargs,
):
    """The real ``cmd_run_due`` over a fake child that spends and takes time.

    A Mapillary child spends ``min(cap, demand)`` (``demand``: city id ->
    requests; the estimate otherwise), at 40 a minute, stamps the ledger as it
    FINISHES and promotes its census when it completed or pauses (exit 83) when
    capped. ``outcome(city_id, provider)`` returning anything but None replaces
    all of that. The wait seam advances the clock by what was asked.
    """
    ran, waits, alerts, sleeps = [], [], [], []
    catalog = conn.execute("PRAGMA database_list").fetchone()["file"]

    def child(
        cfg_,
        city,
        run_today,
        provider="gsv",
        *,
        request_cap=None,
        estimated_requests=None,
        require_cached_census=False,
        **_,
    ):
        ran.append(
            Launch(
                city.city_id,
                provider,
                request_cap,
                estimated_requests,
                require_cached_census,
                sim.utc(),
            )
        )
        result = outcome(city.city_id, provider) if outcome is not None else None
        if result is not None:
            return result
        if not provider.startswith("mapillary"):
            sim.advance(gsv_s)
            return True
        if estimated_requests == 0:
            return True  # its grid's census, read from the cache
        wanted = (demand or {}).get(city.city_id, estimated_requests)
        spent = min(wanted, request_cap)
        sim.advance(spent * S_PER_REQUEST)
        if threading.current_thread() is threading.main_thread():
            db.add_api_usage(conn, run_today, spent, provider)
        else:  # a lane's worker, which may not use the main thread's connection
            own = _REAL_CONNECT(catalog)
            db.add_api_usage(own, run_today, spent, provider)
            own.close()
        if spent < wanted:
            return CollectionOutcome(False, "paused", exit_code=SWEEP_INCOMPLETE_EXIT_CODE)
        _promote(city, provider)
        return True

    def wait(stop, seconds):
        waits.append(seconds)
        sim.advance(seconds)
        if on_wait is not None:
            on_wait(stop)
        return stop.is_set()

    ask, asks = sched._run_city_channels, []

    def counted_ask(*args, **kwargs):
        # A pass that never stops asking must FAIL a test, not hang the suite.
        asks.append(args[2].city_id)
        assert len(asks) < 200, "the night never stops asking"
        return ask(*args, **kwargs)

    monkeypatch.setattr(sched, "_run_city_channels", counted_ask)
    monkeypatch.setattr(sched, "_run_one_city", child)
    monkeypatch.setattr(sched, "_wait_for_pool_release", wait, raising=False)
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", sleeps.append)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    monkeypatch.setattr(sched, "_publish", lambda cfg, summary, **kw: 0)
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: alerts.append(a))
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=LOGGER):
        rc = sched.cmd_run_due(cfg, today=today, **kwargs)
    monkeypatch.setattr(sched, "_run_city_channels", ask)
    done = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Done: ")]
    assert len(done) == 1, done
    return Night(rc, ran, waits, done[0], alerts, caplog.text, sleeps)


def _pairs(ran):
    return [(r.city, r.provider) for r in ran]


def _clause(done):
    """The late pool pass's own clause of the ``Done:`` line, or None."""
    found = re.findall(r"; (late pool pass on [^;]*)", done)
    assert len(found) <= 1
    return found[0] if found else None


def _last_success(conn, cid, channel):
    return conn.execute(
        "SELECT last_success_at FROM schedule_state WHERE city_id = ? AND provider = ?",
        (cid, channel),
    ).fetchone()[0]


# ── what is recorded and re-offered ──────────────────────────────────────


@pytest.mark.parametrize("arm", ["resumable", "non-resumable"])
def test_a_launch_the_pool_deferred_is_offered_again_once_room_frees(
    conn, monkeypatch, tmp_path, sim, caplog, arm
):
    """THE behaviour, from both deferral arms. The pool is full for one more
    hour; the city defers in the loop, the pass waits that hour and launches it.
    No metered channel takes the non-resumable arm today, so that arm is reached
    by saying the channel cannot pause.
    Mutation: drop the `pool_deferred` recording at either site."""
    if arm == "non-resumable":
        monkeypatch.setattr(sched, "is_resumable_channel", lambda provider: False)
    cid = _city(conn, "Alpha", mapillary=90)
    _frees_in(conn, 60, POOL)

    def child(city, provider):
        if arm == "resumable":
            return None
        sim.advance(49 * S_PER_REQUEST)
        db.add_api_usage(conn, TODAY, 49, provider)
        return True

    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog, outcome=child)

    assert _pairs(night.ran) == [(cid, "mapillary")]
    assert night.waits == [3601.0]
    assert night.ran[0].at == NOW + timedelta(seconds=3601)
    assert night.rc == 0
    assert "1/1 runs succeeded across 1 cities" in night.done
    assert _clause(night.done) == (
        f"late pool pass on {TILES}: 1 of 1 deferred launch(es) re-launched "
        f"(+0 sibling walk(s)), 49 request(s), waited 60 min, ended by done"
    )
    # Under the night's own date, never re-derived.
    assert conn.execute("SELECT usage_date FROM api_usage").fetchall()[0][0] == TODAY.isoformat()


def test_unset_nothing_waits_and_the_night_is_todays(conn, monkeypatch, tmp_path, sim, caplog):
    """A REGRESSION PIN: it passes on the code before the pass, by design.
    Mutation it kills: running the pass whether or not the key is set."""
    cid = _city(conn, "Alpha", gsv=90, mapillary=90)
    _frees_in(conn, 60, POOL)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path), caplog)
    assert _pairs(night.ran) == [(cid, "gsv")]
    assert night.waits == []
    assert night.done == (
        "Done: run-due 2026-12-04: 1/1 runs succeeded across 1 cities in 0.00 h"
        f"; 1 deferred for the rolling-24h budget of {TILES}"
    )


def test_a_grid_with_an_old_checkpoint_brings_its_deferred_walk_along(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """The grid is pool-deferred with a paused checkpoint, so its walk stands
    down as a SIBLING deferral, not a pool one. Both are offered again in one
    call, and the walk reads the census the grid lands.
    Mutations: do not record the sibling deferral; leave it out of the offer."""
    cid = _city(conn, "Alpha", mapillary=90, mapillary_streets=90)
    city = db.resolve_city(conn, cid)
    _checkpoint(
        city, "mapillary", done=20, total=49, created_at=(NOW - timedelta(days=2)).isoformat()
    )
    _frees_in(conn, 30, POOL)
    calls = []
    real = sched._run_city_channels

    def spy(cfg, conn_, city_, today, providers, **kw):
        calls.append(list(providers))
        return real(cfg, conn_, city_, today, providers, **kw)

    monkeypatch.setattr(sched, "_run_city_channels", spy)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120, walks=True), caplog)

    # Asked by the loop, by the first sweep (no room yet), and after the wait.
    assert calls == [["mapillary", "mapillary_streets"]] * 3
    assert _pairs(night.ran) == [(cid, "mapillary"), (cid, "mapillary_streets")]
    assert night.ran[1].est == 0
    assert _clause(night.done) == (
        f"late pool pass on {TILES}: 1 of 1 deferred launch(es) re-launched "
        f"(+1 sibling walk(s)), 49 request(s), waited 30 min, ended by done"
    )
    # The loop's own count of the deferral stands, once.
    assert "1 walk(s) deferred behind a paused sibling sweep" in night.done


def test_a_deferred_pair_is_offered_together_and_the_walk_is_free(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """Both channels were pool-deferred; offered in one call, grid first, the
    walk prices 0 from the entry the grid promoted.
    Mutation: offer each deferred channel in a call of its own, or walk first."""
    cid = _city(conn, "Alpha", mapillary=90, mapillary_streets=90)
    _frees_in(conn, 30, POOL)
    calls = []
    real = sched._run_city_channels

    def spy(cfg, conn_, city_, today, providers, **kw):
        calls.append(list(providers))
        return real(cfg, conn_, city_, today, providers, **kw)

    monkeypatch.setattr(sched, "_run_city_channels", spy)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120, walks=True), caplog)
    assert calls == [["mapillary", "mapillary_streets"]] * 3
    assert _pairs(night.ran) == [(cid, "mapillary"), (cid, "mapillary_streets")]
    assert [r.est for r in night.ran] == [49, 0]
    assert (
        "2 of 2 deferred launch(es) re-launched (+0 sibling walk(s)), 49 request(s)" in night.done
    )


def test_a_grid_the_pass_lands_pulls_its_not_due_walk(conn, monkeypatch, tmp_path, sim, caplog):
    """The walk pull-in (#496) reaches the pass, and is tallied on the night's
    ONE WalkPullIns, beside a re-pair the due loop made.
    Mutation: pass no `pull_in`, or a second instance of it."""
    first = _city(conn, "Alpha", mapillary=100)
    second = _city(conn, "Beta", mapillary=95)
    for cid in (first, second):
        _freeze_network(tmp_path, cid)
    _frees_in(conn, 30, POOL - 49)  # room for Alpha alone
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120, walks=True), caplog)
    assert _pairs(night.ran) == [
        (first, "mapillary"),
        (first, "mapillary_streets"),
        (second, "mapillary"),
        (second, "mapillary_streets"),
    ]
    assert [r.required for r in night.ran] == [False, True, False, True]
    assert "2 walk(s) re-paired with their grid run for 0 requests (mapillary_streets 2)" in (
        night.done
    )
    # A pulled walk was never deferred, so it is neither an N nor a K.
    # 49 requests, not 98: Alpha's crawl was stamped at the instant the pass began.
    assert "1 of 1 deferred launch(es) re-launched (+0 sibling walk(s)), 49 request(s)" in (
        night.done
    )


def test_a_held_grid_and_its_waiting_walk_are_never_offered(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """A crawl HELD by #508 is the operator's to release. Its walk waits behind
    it as a sibling deferral while another city is pool-deferred, and the pass
    launches the other city only.
    Mutation: offer every sibling-deferred walk, not only one whose city the
    pool deferred too."""
    held = _city(conn, "Alpha", mapillary=100, mapillary_streets=100)
    other = _city(conn, "Beta", mapillary=95)
    city = db.resolve_city(conn, held)
    path = _checkpoint(
        city, "mapillary", done=20, total=49, created_at=(NOW - timedelta(days=2)).isoformat()
    )
    db.hold_crawl(conn, held, "mapillary", reason=db.CRAWL_HOLD_STALLED, error="held")
    _frees_in(conn, 30, POOL)
    asked = []
    real = sched._run_city_channels

    def spy(cfg, conn_, city_, today, providers, **kw):
        asked.append(city_.city_id)
        return real(cfg, conn_, city_, today, providers, **kw)

    monkeypatch.setattr(sched, "_run_city_channels", spy)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120, walks=True), caplog)
    # The walk is on another channel's list, so its city follows.
    assert asked == [other, held, other, other]
    assert _pairs(night.ran) == [(other, "mapillary")]
    assert "is held with a checkpoint" in night.text
    assert os.path.isdir(path)
    assert "late pool pass" in night.done


# ── the order ────────────────────────────────────────────────────────────


def test_the_pass_offers_cities_in_slate_order(conn, monkeypatch, tmp_path, sim, caplog):
    """Room frees for two of three: the first two of the slate get it, although
    the third already ran gsv tonight.
    Mutation: reverse the offers, or put the cities partly collected first."""
    a = _city(conn, "Alpha", mapillary=100)
    b = _city(conn, "Beta", mapillary=95)
    c = _city(conn, "Gamma", mapillary=90, gsv=90)
    _frees_in(conn, 30, 98)
    _frees_in(conn, 600, POOL - 98)
    # The hoist leads with the Mapillary-only cities.
    cfg = _cfg(tmp_path, wait=120, schedule="opt_in_cities_per_day = 2\nrefresh_slots = 0\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog)
    assert _pairs(night.ran) == [(c, "gsv"), (a, "mapillary"), (b, "mapillary")]
    assert "2 of 3 deferred launch(es) re-launched" in night.done
    assert night.done.count("ended by no room") == 1


def test_a_hoisted_city_deferred_night_after_night_is_reached(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """The hoisted Mapillary-only city leads the slate, asks before last night's
    spend has aged out, and defers every night the pass is off. On, it is
    reached although a gsv-due city behind it also deferred.
    Mutation: put tonight's partly collected cities ahead of the slate."""
    hoisted = _city(conn, "Alpha", mapillary=100)
    schedule = "opt_in_cities_per_day = 1\nrefresh_slots = 0\n"
    for index in range(2):
        behind = _city(conn, f"Behind {index}", gsv=90, mapillary=90)
        sim.now = NOW + timedelta(days=index)
        conn.execute("DELETE FROM host_usage")
        _spend(conn, sim.now - timedelta(hours=23), POOL)
        night = _night(
            monkeypatch,
            conn,
            sim,
            _cfg(tmp_path, schedule=schedule),
            caplog,
            today=TODAY + timedelta(days=index),
        )
        assert _pairs(night.ran) == [(behind, "gsv")]
        assert hoisted in night.text
    sim.now = NOW + timedelta(days=2)
    conn.execute("DELETE FROM host_usage")
    _spend(conn, sim.now - timedelta(hours=23), 49)
    _spend(conn, sim.now - timedelta(hours=10), POOL - 49)
    last = _city(conn, "Behind 2", gsv=90, mapillary=90)
    night = _night(
        monkeypatch,
        conn,
        sim,
        _cfg(tmp_path, wait=120, schedule=schedule),
        caplog,
        today=TODAY + timedelta(days=2),
    )
    assert _pairs(night.ran) == [(last, "gsv"), (hoisted, "mapillary")]


# ── the one wait ─────────────────────────────────────────────────────────


def _at(minutes=0, seconds=0):
    return NOW + timedelta(minutes=minutes, seconds=seconds)


_DAY = timedelta(hours=24)


@pytest.mark.parametrize(
    "rows, room, need, latest, expected",
    [
        # The first release that covers the need, not the first and not the last.
        ([(10, 5), (20, 40), (30, 40)], 0, 42, _at(120), _at(20, 1)),
        # Room already on hand counts toward the need.
        ([(10, 5), (20, 40)], 37, 42, _at(120), _at(10, 1)),
        # The need is never covered by `latest`: the LAST release by then.
        ([(10, 5), (20, 40), (130, 1000)], 0, 1000, _at(120), _at(20, 1)),
        # `latest` is inclusive, to the second.
        ([(20, 42)], 0, 42, _at(20, 1), _at(20, 1)),
        ([(20, 42)], 0, 42, _at(20, 0), None),
        # A row at exactly now - 24 h still counts in the window (get_host_usage
        # is inclusive), so it frees one second from now.
        ([(0, 42)], 0, 42, _at(120), _at(0, 1)),
        # One already out of the window is in `room` already, never twice.
        ([(-1, 42), (20, 42)], 0, 42, _at(120), _at(20, 1)),
        # Under the launch floor even at the last release: nothing to wake for.
        ([(20, 4)], 0, 42, _at(120), None),
        ([(20, 5)], 0, 42, _at(120), _at(20, 1)),
        # A soft-ceiling overshoot leaves room negative, and is paid back first.
        ([(20, 42)], -20, 42, _at(120), _at(20, 1)),
        ([(20, 20)], -20, 42, _at(120), None),
        # Nothing on the ledger.
        ([], 0, 42, _at(120), None),
    ],
)
def test_the_release_instant_is_exact(rows, room, need, latest, expected):
    """Mutations: 24 h without the second; `>` for `>=` on the need; `latest`
    exclusive; the first or the last row returned whatever the need; the floor
    ignored; a row already out of the window counted."""
    ledger = [(_at(minutes) - _DAY, requests) for minutes, requests in rows]
    assert sched._pool_release_at(ledger, NOW, room, need, latest, floor=5) == expected


def test_the_ledger_reader_is_ascending_and_inclusive(conn):
    """Mutation: `>` for `>=`, no ORDER BY, or no host filter. The index is
    dropped because it returns the rows in order whether or not they are asked
    for in order."""
    conn.execute("DROP INDEX host_usage_host_time")
    _spend(conn, _at(5), 7)
    _spend(conn, _at(0), 3)
    _spend(conn, _at(0, -1), 99)
    db.add_api_usage(conn, TODAY, 50, "panoramax")
    rows = db.get_host_usage_rows(conn, HOST_MAPILLARY_TILES, NOW)
    assert rows == [(_at(0), 3), (_at(5), 7)]


def test_two_releases_are_waited_for_once(conn, monkeypatch, tmp_path, sim, caplog):
    """Room for the first city frees at 30 min and for the second at 130:
    past the bound now, inside a second one. The
    pass waits once, inside its bound, and never a second time.
    Mutation: loop the wait until the offers run out."""
    a = _city(conn, "Alpha", mapillary=100)
    _city(conn, "Beta", mapillary=95)
    _frees_in(conn, 30, 49)
    _frees_in(conn, 130, POOL - 49)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog)
    assert night.waits == [1801.0]
    assert _pairs(night.ran) == [(a, "mapillary")]
    assert "1 of 2 deferred launch(es) re-launched" in night.done
    assert "waited 30 min, ended by no room" in night.done


def test_room_that_frees_during_the_loop_is_used_without_waiting(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """The Mapillary-only city asks first and defers; a gsv run then takes long
    enough for its room to free, so the first sweep serves it.
    Mutation: wait before the first sweep."""
    a = _city(conn, "Alpha", mapillary=100)
    b = _city(conn, "Beta", gsv=90)
    _frees_in(conn, 30, POOL)
    cfg = _cfg(tmp_path, wait=120, schedule="opt_in_cities_per_day = 1\nrefresh_slots = 0\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, gsv_s=3600)
    assert _pairs(night.ran) == [(b, "gsv"), (a, "mapillary")]
    assert night.waits == []
    assert "waited 0 min, ended by done" in night.done


def test_a_crawl_that_will_resume_is_priced_by_what_is_left_of_it(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """552 tiles, 540 of them committed: 12 requests are needed, and the pass
    wakes at the release that covers 12, not at the later one that covers 552.
    Mutation: price a resuming crawl at its whole estimate."""
    cid = _city(conn, "Alpha", size=40_000, mapillary=100)
    city = db.resolve_city(conn, cid)
    assert sched.estimate_requests(city, "mapillary") == 552
    _checkpoint(
        city, "mapillary", done=540, total=552, created_at=(NOW - timedelta(days=2)).isoformat()
    )
    _frees_in(conn, 20, 12)
    _frees_in(conn, 90, POOL - 12)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog, demand={cid: 12})
    assert night.waits == [1201.0]
    assert night.ran[0].cap == 12


def test_a_walk_offered_with_its_grid_adds_nothing_to_the_need(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """The pair needs 49 requests, not 98: the walk reads its grid's census.
    Mutation: price the walk beside its grid."""
    _city(conn, "Alpha", mapillary=100, mapillary_streets=100)
    _frees_in(conn, 20, 49)
    _frees_in(conn, 90, POOL - 49)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120, walks=True), caplog)
    assert night.waits == [1201.0]


def test_the_latest_wake_leaves_the_clock_a_launch_needs(conn, monkeypatch, tmp_path, sim, caplog):
    """The release lands on the last instant the pass may still wake at: the
    deadline less the 600 s crawl margin less the paced time of the whole need.
    The real `_sweep_launch_plan` must then launch it UNCAPPED.

    552 requests at 40/min x 0.8 achieved are 1,035 s, plus 600 and the one
    second of rounding slack: 1,636 s before the deadline.
    Mutation: leave the margin, the paced time or the achieved fraction out of
    `latest` -- the later rows below then wake it too late to launch whole."""
    cid = _city(conn, "Alpha", size=40_000, mapillary=100)
    cfg = _cfg(tmp_path, wait=1440)
    last = 12 * 3600 - 1636
    _spend(conn, NOW - _DAY + timedelta(seconds=last - 1), 400)
    # Freed any later than `latest`, so never waited for.
    _spend(conn, NOW - _DAY + timedelta(seconds=last), 800)
    night = _night(monkeypatch, conn, sim, cfg, caplog, demand={cid: 400})
    assert night.waits == [float(last)]
    assert _pairs(night.ran) == [(cid, "mapillary")]
    assert night.ran[0].cap == 400
    # And with the whole need freed at that instant, the clock is not what caps it.
    plan = sched._sweep_launch_plan(
        cfg,
        db.resolve_city(conn, cid),
        "mapillary",
        conn,
        est=552,
        remaining=POOL,
        remaining_s=1636.0,
        city_channels=["mapillary"],
    )
    assert plan.skip is None and plan.request_cap >= 552


def test_a_deadline_too_close_to_wait_is_not_waited_for(conn, monkeypatch, tmp_path, sim, caplog):
    """Room frees 30 min on, but the night ends 20 min on.
    Mutation: bound the wait by the configured minutes alone."""
    _city(conn, "Alpha", mapillary=100)
    b = _city(conn, "Beta", gsv=90)
    _frees_in(conn, 12 * 60 - 20 + 30, POOL)
    cfg = _cfg(tmp_path, wait=120, schedule="opt_in_cities_per_day = 1\nrefresh_slots = 0\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, gsv_s=(12 * 60 - 20) * 60)
    assert _pairs(night.ran) == [(b, "gsv")]
    assert night.waits == []
    assert "waited 0 min, ended by no room" in night.done
    assert "stopped early" not in night.done


def test_a_stop_during_the_wait_ends_the_night_and_still_publishes(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """Mutation: drop the stop check at the top of the sweep."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    night = _night(
        monkeypatch,
        conn,
        sim,
        _cfg(tmp_path, wait=120),
        caplog,
        on_wait=lambda stop: stop.set(),
    )
    assert night.ran == []
    assert night.waits == [1801.0]
    # Not asked and refused one by one: the night report reads each such line as
    # a channel the wind-down cut.
    assert "not starting" not in night.text
    assert f"stopped early ({sched._STOP_REASON_SIGTERM})" in night.done
    assert "ended by the stop signal" in night.done


def test_the_real_wait_seam_returns_the_moment_a_stop_arrives():
    """`Event.wait`, never `time.sleep`, which resumes after a signal handler.
    Restores the real function over the suite-wide stand-in."""
    stop = threading.Event()
    stop.set()
    assert _REAL_WAIT(stop, 3600.0) is True
    assert _REAL_WAIT(threading.Event(), 0.0) is False


# ── how the pass ends, and what it leaves alone ──────────────────────────


def test_a_pass_that_ends_with_no_room_still_reaches_the_fill(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """The pass's own end is reporting. Returned as the night's stop reason it
    would switch the fill off on every night the pass runs.
    Mutation: return the report's `ended` as the stop reason."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 600, POOL)
    reached = []
    monkeypatch.setattr(
        sched, "_run_fill", lambda *a, **k: reached.append(k["processed"]) or sched.FillReport()
    )
    cfg = _cfg(
        tmp_path,
        wait=120,
        schedule="opt_in_cities_per_day = 0\nrefresh_slots = 0\nfill_min_days = 30\n"
        "fill_host_ceilings = { mapillary_tiles = 600 }\n",
    )
    night = _night(monkeypatch, conn, sim, cfg, caplog)
    assert "ended by no room" in night.done
    assert reached == [0]
    assert "stopped early" not in night.done


@pytest.mark.parametrize("family", ["refused", "throttled"])
def test_a_tile_cdn_that_refuses_the_pass_ends_it(conn, monkeypatch, tmp_path, sim, caplog, family):
    """The first re-offered crawl is refused (or throttled): nothing else is
    launched, nothing waits, and the breaker's skip counters stay at 0.
    Mutation: carry on to the next city; count its skip."""
    codes = HOST_EXIT_CODES if family == "refused" else HOST_THROTTLED_EXIT_CODES
    a = _city(conn, "Alpha", mapillary=100)
    _city(conn, "Beta", mapillary=95)
    _frees_in(conn, 30, POOL)

    night = _night(
        monkeypatch,
        conn,
        sim,
        _cfg(tmp_path, wait=120),
        caplog,
        outcome=lambda city, provider: CollectionOutcome(
            False, "no", exit_code=codes[HOST_MAPILLARY_TILES]
        ),
    )
    assert _pairs(night.ran) == [(a, "mapillary")]
    assert len(night.waits) == 1
    assert "ended by host latched" in night.done
    assert "skipped while latched" not in night.done
    assert "stopped early" not in night.done
    # Neither city is charged with it.
    assert conn.execute("SELECT SUM(consecutive_failures) FROM schedule_state").fetchone()[0] == 0


def test_a_refusal_of_the_last_launch_offered_is_not_reported_as_done(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """Mutation: read an empty list as "done" without asking the breaker."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    refused = CollectionOutcome(False, "no", exit_code=HOST_EXIT_CODES[HOST_MAPILLARY_TILES])
    night = _night(
        monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog, outcome=lambda c, p: refused
    )
    assert "1 of 1 deferred launch(es) re-launched" in night.done
    assert "ended by host latched" in night.done


def test_the_pass_spaces_its_cities_as_the_loop_does(conn, monkeypatch, tmp_path, sim, caplog):
    """The loop launched nothing, so the one pause is between the pass's two
    cities. Mutation: no inter-city sleep, or one after the last city."""
    _city(conn, "Alpha", mapillary=100)
    _city(conn, "Beta", mapillary=95)
    _frees_in(conn, 30, POOL)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog)
    assert len(night.ran) == 2
    assert night.sleeps == [7]


@pytest.mark.parametrize("fill", [False, True])
def test_only_the_due_phase_records_what_the_pass_offers(conn, tmp_path, sim, fill):
    """A fill crawl is not due, so nothing owes it a second ask tonight.
    Mutation: record a pool deferral whatever `fill` is."""
    cid = _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    cfg = _cfg(tmp_path, wait=120, walks=True)
    breaker = sched.HostBreaker()
    breaker.add(HOST_OVERPASS)
    breaker.add(HOST_KARTAVIEW)  # a grid it skips is no walk, and is not recorded
    sched._run_city_channels(
        cfg,
        conn,
        db.resolve_city(conn, cid),
        TODAY,
        ["mapillary", "mapillary_streets", "kartaview"],
        blocked_hosts=breaker,
        busy_hosts=Counter(),
        deferred_channels=Counter(),
        deferred_host_budget=Counter(),
        rejected_argv=sched.ArgvRejections(),
        deadline_deferred=Counter(),
        ceiling_skipped=Counter(),
        batch_deadline=sim.monotonic() + 12 * 3600,
        stop_requested=threading.Event(),
        fill=fill,
    )
    assert breaker.pool_deferred == ({} if fill else {cid: [("mapillary", HOST_MAPILLARY_TILES)]})
    assert breaker.walks_skipped == ({} if fill else {cid: ["mapillary_streets"]})


@pytest.mark.parametrize("why", ["latched", "rest", "cooldown"])
def test_the_pass_never_asks_a_latched_or_held_tile_cdn(conn, tmp_path, sim, monkeypatch, why):
    """Asked directly with a deferral already recorded, because the loop never
    records one on a held host. Zero child calls, zero waits, every skip and
    hold counter as it was.
    Mutation: drop the latch check or the hold check from the sweep."""
    cid = _city(conn, "Alpha", mapillary=100)
    extra = {"rest": 'rest_weekdays = ["Fri"]\n', "cooldown": "refusal_cooldown_h = 36\n"}
    cfg = _cfg(tmp_path, wait=120, tiles_extra=extra.get(why, ""))
    if why == "cooldown":
        db.record_host_verdict(conn, HOST_MAPILLARY_TILES, db.HOST_REFUSED, source="run-due")
    breaker = sched.HostBreaker(holds=sched._host_holds(cfg, TODAY, conn))
    if why == "latched":
        breaker.add(HOST_MAPILLARY_TILES)
    breaker.pool_deferred[cid] = [("mapillary", HOST_MAPILLARY_TILES)]
    ran, waits = [], []
    # The city is not even asked: asking its walk could spend an Overpass re-check.
    monkeypatch.setattr(sched, "_run_city_channels", lambda *a, **k: ran.append(a) or (0, 0, 0))
    monkeypatch.setattr(sched, "_wait_for_pool_release", lambda stop, s: waits.append(s))
    tally = Counter()
    stop = sched._reoffer_pool_deferrals(
        cfg,
        conn,
        TODAY,
        {cid: db.resolve_city(conn, cid)},
        {cid: ["mapillary"]},
        HOST_MAPILLARY_TILES,
        blocked_hosts=breaker,
        busy_hosts=Counter(),
        rejected_argv=sched.ArgvRejections(),
        deadline_deferred=Counter(),
        ceiling_skipped=Counter(),
        batch_deadline=sim.monotonic() + 12 * 3600,
        sigterm_seen=threading.Event(),
        counted=set(),
        max_cities=80,
        tally=tally,
        pull_in=None,
    )
    assert stop is None
    assert (ran, waits, tally) == ([], [], Counter())
    assert breaker.skipped == Counter() and breaker.skipped_launches == 0
    assert breaker.held_skipped == Counter() and breaker.held_launches == 0
    (report,) = breaker.late_passes
    assert report.ended == ("host latched" if why == "latched" else "host held")
    assert (report.offered, report.relaunched) == (1, 0)
    assert breaker.pool_deferred == {}


def test_a_latched_overpass_costs_the_walk_not_the_grid(conn, monkeypatch, tmp_path, sim, caplog):
    """Overpass latches after Alpha's pair deferred. At the pass Alpha's grid
    still launches; its walk (network not frozen) is skipped, STRANDS, and the
    pass's own retry walks it once the re-check says Overpass serves again.
    The first sweep finds no room and Overpass's breaker skips the walk there,
    so the walk is on neither deferral list when the pass wakes.
    Mutation: drop the whole city when any of its hosts is latched; carry only
    the channels the pool named into the second sweep; drop the second
    stranded-walk retry; leave the skip counted."""
    a = _city(conn, "Alpha", gsv=100, mapillary=100, mapillary_streets=100)
    b = _city(conn, "Beta", gsv=90, gsv_streets=90)
    _frees_in(conn, 30, POOL)
    monkeypatch.setattr(sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setattr(sched, "HOST_RECHECKS_PER_NIGHT", 20)
    # Overpass serves again only once the pass has stranded Alpha's walk.
    monkeypatch.setitem(
        sched.HOST_RECHECKS,
        HOST_OVERPASS,
        lambda: f"{a} [mapillary_streets]: STRANDED" in caplog.text,
    )
    cfg = _cfg(tmp_path, wait=120, walks=True)
    cfg.providers["gsv_streets"] = sched.ProviderConfig(daily_request_budget=10_000_000)

    def child(city, provider):
        if provider == "gsv_streets":
            return CollectionOutcome(False, "refused", exit_code=HOST_EXIT_CODES[HOST_OVERPASS])
        return None

    night = _night(monkeypatch, conn, sim, cfg, caplog, outcome=child)
    assert _pairs(night.ran) == [
        (a, "gsv"),
        (b, "gsv"),
        (b, "gsv_streets"),
        (a, "mapillary"),
        (a, "mapillary_streets"),
    ]
    assert night.ran[-1].est == 0
    assert f"{a} [mapillary_streets]: RECOVERED by the end-of-night retry" in night.text
    assert "1 stranded walk(s) recovered by the end-of-night retry" in night.done
    assert f"{b} (gsv_streets)" in night.alerts[0][-1]
    assert "launch(es) skipped while latched" not in night.done


def test_a_city_the_pass_launches_takes_a_city_slot(conn, monkeypatch, tmp_path, sim, caplog):
    """Cap 2. Beta, hoisted, was deferred whole and takes the second slot in the
    pass; Alpha ran gsv in the loop and is already counted, so its crawl is
    still launched with the cap full; Gamma, uncounted, is skipped at the cap
    and the night's stop reason says so.
    Mutation: never count a city the pass launched; count Alpha twice; ignore
    the cap; skip a counted city at it."""
    a = _city(conn, "Alpha", gsv=100, mapillary=100)
    b = _city(conn, "Beta", mapillary=95)
    c = _city(conn, "Gamma", mapillary=90)
    _frees_in(conn, 30, POOL)
    cfg = _cfg(
        tmp_path,
        wait=120,
        schedule="max_cities_per_day = 2\nopt_in_cities_per_day = 1\nrefresh_slots = 0\n",
    )
    night = _night(monkeypatch, conn, sim, cfg, caplog)
    assert _pairs(night.ran) == [(a, "gsv"), (b, "mapillary"), (a, "mapillary")]
    assert "3/3 runs succeeded across 2 cities" in night.done
    assert "stopped early (city cap reached (2))" in night.done
    assert _last_success(conn, c, "mapillary") < TODAY.isoformat()
    assert "2 of 3 deferred launch(es) re-launched" in night.done


def test_no_wait_is_spent_on_cities_the_cap_would_skip(conn, monkeypatch, tmp_path, sim, caplog):
    """The one slot went to gsv, and only an uncounted city deferred.
    Mutation: wait before asking whether anything may still launch."""
    a = _city(conn, "Alpha", gsv=100)
    _city(conn, "Beta", mapillary=95)
    _frees_in(conn, 30, POOL)
    cfg = _cfg(
        tmp_path,
        wait=120,
        schedule="max_cities_per_day = 1\nopt_in_cities_per_day = 1\nrefresh_slots = 0\n",
    )
    night = _night(monkeypatch, conn, sim, cfg, caplog)
    assert _pairs(night.ran) == [(a, "gsv")]
    assert night.waits == []
    assert "stopped early (city cap reached (1))" in night.done
    assert "ended by the city cap" in night.done


def test_the_first_ask_count_is_unchanged_and_still_parses(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """Two launches deferred in the loop; Beta defers again in the pass. The
    `Done:` line still counts two, and the night report reads every field.
    Mutation: hand the pass the night's own `deferred_host_budget`."""
    _city(conn, "Alpha", mapillary=100)
    _city(conn, "Beta", mapillary=95)
    _frees_in(conn, 30, 49)
    _frees_in(conn, 200, POOL - 49)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog)
    assert f"; 2 deferred for the rolling-24h budget of {TILES}" in night.done
    run = night_report.LogRun(date="2026-12-04", filtered=False, done=True)
    night_report.parse_done_rest(run, night.done)
    assert run.pool_deferred == 2
    assert (run.pool_relaunched, run.pool_late_requests, run.pool_wait_min) == (1, 49, 30)
    assert run.pool_pass_ended == "no room"


def test_a_done_line_without_the_clause_reads_na_never_zero(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """Mutation: default the four fields to 0 or ``""``."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path), caplog)
    run = night_report.LogRun(date="2026-12-04", filtered=False, done=True)
    night_report.parse_done_rest(run, night.done)
    assert run.pool_deferred == 1
    assert run.pool_relaunched is run.pool_late_requests is run.pool_wait_min is None
    assert run.pool_pass_ended is None


def test_the_clause_is_not_taken_for_the_fills_end(conn, monkeypatch, tmp_path, sim, caplog):
    """The fill's own "; ended by" still reads as the fill's, and the pass's
    reason as the pass's, on a night whose line carries both.
    Mutation: `.+` for `[^;]+` in `_LATE_PASS_RE`."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 600, POOL)
    cfg = _cfg(
        tmp_path,
        wait=120,
        schedule="opt_in_cities_per_day = 0\nrefresh_slots = 0\nfill_min_days = 30\n"
        "fill_host_ceilings = { mapillary_tiles = 600 }\n",
    )
    night = _night(monkeypatch, conn, sim, cfg, caplog)
    run = night_report.LogRun(date="2026-12-04", filtered=False, done=True)
    night_report.parse_done_rest(run, night.done)
    assert run.pool_pass_ended == "no room"
    assert run.fill is not None and "no room" not in run.fill


def test_a_deadline_that_ends_everything_is_named_once(conn, monkeypatch, tmp_path, sim, caplog):
    """The pass's grid lands and its walk strands on a latched Overpass; then
    the clock runs out, so the pass and its own stranded-walk retry both stop on
    the batch deadline. One stop reason.
    Mutation: append the second deadline stop."""
    a = _city(conn, "Alpha", gsv=100, mapillary=100, mapillary_streets=100)
    _city(conn, "Beta", mapillary=95)
    _city(conn, "Gamma", gsv=90, gsv_streets=90)
    _frees_in(conn, 30, POOL)
    cfg = _cfg(tmp_path, wait=120, walks=True)
    cfg.providers["gsv_streets"] = sched.ProviderConfig(daily_request_budget=10_000_000)

    def child(city, provider):
        if provider == "gsv_streets":
            return CollectionOutcome(False, "refused", exit_code=HOST_EXIT_CODES[HOST_OVERPASS])
        if (city, provider) == (a, "mapillary"):
            sim.advance(12 * 3600)
            return True
        return None

    night = _night(monkeypatch, conn, sim, cfg, caplog, outcome=child)
    assert night.done.count("batch deadline reached") == 1
    assert "during the late pool pass" in night.done
    assert "ended by the batch deadline" in night.done
    assert "2 city(ies) STRANDED un-walked" in night.done
    assert (a, "mapillary_streets") not in _pairs(night.ran)


def test_an_error_in_the_pass_still_reaches_the_tail(conn, monkeypatch, tmp_path, sim, caplog):
    """Mutation: call the pass outside the city loop's `try`."""
    a = _city(conn, "Alpha", gsv=100, mapillary=100)
    _frees_in(conn, 30, POOL)
    monkeypatch.setattr(sched, "_pool_release_at", lambda *a, **k: 1 / 0, raising=False)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog)
    assert _pairs(night.ran) == [(a, "gsv")]
    assert "1/1 runs succeeded across 1 cities" in night.done
    assert f"stopped early ({sched._STOP_REASON_ERROR})" in night.done
    assert "ended by an unexpected error" in night.done
    assert night.rc != 0


# ── the walks the loop skipped for another reason ────────────────────────


def _overpass_refuses(city, provider):
    if provider == "gsv_streets":
        return CollectionOutcome(False, "refused", exit_code=HOST_EXIT_CODES[HOST_OVERPASS])
    return None


@pytest.mark.parametrize("room", ["from the start", "only for the pass"])
def test_a_walk_overpass_cost_the_loop_is_stranded_like_any_other(
    conn, monkeypatch, tmp_path, sim, caplog, room
):
    """Overpass latches on Beta BEFORE Alpha is asked, so Alpha's walk is skipped
    by the breaker beside a pool-deferred grid. The night reports exactly what it
    does when the loop itself had the room: the walk stranded, retried, named in
    the alert with its command, and its skip counted once.
    Mutation: do not record the breaker's skip; leave its skip counted twice."""
    _city(conn, "Beta", gsv=100, gsv_streets=100)
    a = _city(conn, "Alpha", gsv=90, mapillary=90, mapillary_streets=90)
    if room == "only for the pass":
        _frees_in(conn, 30, POOL)
    monkeypatch.setitem(sched.HOST_RECHECKS, HOST_OVERPASS, lambda: False)
    cfg = _cfg(tmp_path, wait=120, walks=True)
    cfg.providers["gsv_streets"] = sched.ProviderConfig(daily_request_budget=10_000_000)
    night = _night(monkeypatch, conn, sim, cfg, caplog, outcome=_overpass_refuses)
    assert (a, "mapillary") in _pairs(night.ran)
    assert (a, "mapillary_streets") not in _pairs(night.ran)
    assert night.text.count(f"{a} [mapillary_streets]: STRANDED") == 1
    assert "2 city(ies) STRANDED un-walked" in night.done
    assert "1 launch(es) skipped while latched" in night.done
    assert f"{a} (mapillary_streets)" in night.alerts[0][-1]
    # It was due, so it is no re-pair and no re-pair declined.
    assert "re-pair" not in night.done


def test_a_walk_overpass_cost_the_loop_is_walked_when_overpass_serves_again(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """The same night with Overpass back by the pass: the pair lands together.
    Mutation: offer the grid alone."""
    _city(conn, "Beta", gsv=100, gsv_streets=100)
    a = _city(conn, "Alpha", gsv=90, mapillary=90, mapillary_streets=90)
    _frees_in(conn, 30, POOL)
    monkeypatch.setattr(sched, "HOST_RECHECK_COOLDOWN_S", 0)
    monkeypatch.setattr(sched, "HOST_RECHECKS_PER_NIGHT", 20)
    monkeypatch.setitem(
        sched.HOST_RECHECKS, HOST_OVERPASS, lambda: sim.utc() > NOW + timedelta(minutes=20)
    )
    cfg = _cfg(tmp_path, wait=120, walks=True)
    cfg.providers["gsv_streets"] = sched.ProviderConfig(daily_request_budget=10_000_000)
    night = _night(monkeypatch, conn, sim, cfg, caplog, outcome=_overpass_refuses)
    assert _pairs(night.ran)[-2:] == [(a, "mapillary"), (a, "mapillary_streets")]
    assert night.ran[-1].est == 0
    assert "(+1 sibling walk(s))" in night.done
    # The loop's one skip, however often the pass asked again meanwhile.
    assert "(1 launch(es) were skipped while it was latched)" in night.text


def test_a_grid_that_failed_in_the_pass_is_not_asked_again(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """Room for one crawl frees while the loop runs. The grid takes it and fails,
    so the walk has no census and no room; after the wait it goes alone.
    Mutation: offer again the channels that already started."""
    a = _city(conn, "Alpha", mapillary=100, mapillary_streets=100)
    b = _city(conn, "Beta", gsv=90)
    _frees_in(conn, 30, 49)
    _frees_in(conn, 90, POOL - 49)
    cfg = _cfg(
        tmp_path, wait=120, walks=True, schedule="opt_in_cities_per_day = 1\nrefresh_slots = 0\n"
    )

    def grid_fails(_city, provider):
        if provider != "mapillary":
            return None
        sim.advance(49 * S_PER_REQUEST)
        db.add_api_usage(conn, TODAY, 49, provider)
        return CollectionOutcome(False, "boom", exit_code=1)

    night = _night(monkeypatch, conn, sim, cfg, caplog, gsv_s=3600, outcome=grid_fails)
    assert _pairs(night.ran) == [(b, "gsv"), (a, "mapillary"), (a, "mapillary_streets")]
    assert len(night.waits) == 1


def test_a_due_walk_out_of_its_own_budget_runs_as_due_once_it_is_free(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """The walk's own daily budget is spent, so the loop skipped it for budget
    while its grid waited on the pool. The grid the pass lands makes it free, and
    it launches as the DUE walk it is, spending nothing: never as a pull-in "not
    due (last succeeded ...)" in required-cache mode.
    Mutation: do not record the budget skip."""
    a = _city(conn, "Alpha", mapillary=90, mapillary_streets=90)
    _freeze_network(tmp_path, a)
    _frees_in(conn, 30, POOL)
    db.add_api_usage(conn, TODAY, 5000, "mapillary_streets")
    conn.execute("DELETE FROM host_usage WHERE provider = 'mapillary_streets'")
    conn.commit()
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120, walks=True), caplog)
    assert [(r.provider, r.required, r.est) for r in night.ran] == [
        ("mapillary", False, 49),
        ("mapillary_streets", False, 0),
    ]
    assert "re-pair" not in night.done and "not due (last" not in night.text


def test_a_walk_the_loop_put_on_hold_is_not_brought_along(conn, monkeypatch, tmp_path, sim, caplog):
    """The walk's own crawl has stalled out, so the loop HOLDS it (#508) while
    its grid is pool-deferred. The grid the pass lands would price it at 0 and
    launch it, and that success would clear a hold nobody looked at.
    Mutation: offer every due walk of the city, whatever skipped it; let the pass
    judge due-ness from the channels it offers."""
    a = _city(conn, "Alpha", mapillary=90, mapillary_streets=90)
    _freeze_network(tmp_path, a)
    city = db.resolve_city(conn, a)
    walk_store = checkpoint_path_for(a, frozen_bbox(city), "mapillary_streets", "drive")
    grid_store = _checkpoint(
        city, "mapillary", done=20, total=49, created_at=(NOW - timedelta(days=2)).isoformat()
    )
    os.makedirs(os.path.dirname(walk_store), exist_ok=True)
    os.rename(grid_store, walk_store)
    conn.execute(
        "UPDATE schedule_state SET stalled_pauses = 3 WHERE provider = 'mapillary_streets'"
    )
    conn.commit()
    _frees_in(conn, 30, POOL)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120, walks=True), caplog)
    assert _pairs(night.ran) == [(a, "mapillary")]
    hold = "SELECT crawl_hold FROM schedule_state WHERE provider = 'mapillary_streets'"
    assert conn.execute(hold).fetchone()[0] == db.CRAWL_HOLD_STALLED
    assert "re-pair" not in night.done


def test_two_lanes_never_run_a_grid_beside_its_walk(conn, monkeypatch, tmp_path, sim, caplog):
    """Production's `max_concurrent_channels = 2`, the children on real worker
    threads: the walk still waits for its grid's census and reads it for 0.
    Mutation: launch a channel whose host a sibling in flight is talking to."""
    a = _city(conn, "Alpha", gsv=90, mapillary=90, mapillary_streets=90)
    _frees_in(conn, 30, POOL)
    threads = []

    def child(_city, _provider):
        threads.append(threading.current_thread() is threading.main_thread())

    cfg = _cfg(tmp_path, wait=120, walks=True, schedule="max_concurrent_channels = 2\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, outcome=child)
    assert _pairs(night.ran) == [(a, "gsv"), (a, "mapillary"), (a, "mapillary_streets")]
    assert [r.est for r in night.ran[1:]] == [49, 0]
    assert threads == [False] * 3
    assert "2 of 2 deferred launch(es) re-launched" in night.done
    assert db.get_host_usage(conn, HOST_MAPILLARY_TILES, NOW) == 49


def test_only_this_hosts_deferrals_and_their_own_walks_are_taken():
    """Another budgeted host's deferral is not this pass's, and a walk comes with
    ITS grid only. Mutation: drop the host test, or the grid test."""
    breaker = sched.HostBreaker()
    order = ["mapillary", "mapillary_streets", "kartaview", "kartaview_streets", "panoramax"]
    breaker.pool_deferred = {
        "other": [("panoramax", HOST_PANORAMAX)],
        "mine": [("panoramax", HOST_PANORAMAX), ("mapillary", HOST_MAPILLARY_TILES)],
    }
    breaker.walks_skipped = {"mine": ["kartaview_streets", "mapillary_streets"]}
    offers, pooled = sched._take_pool_deferrals(
        breaker, HOST_MAPILLARY_TILES, {"other": order, "mine": order}
    )
    assert offers == [("mine", ["mapillary", "mapillary_streets"])]
    assert pooled == {("mine", "mapillary")}
    assert not breaker.pool_deferred and not breaker.walks_skipped


# ── a refusal somebody else met ──────────────────────────────────────────


def _refused_elsewhere(conn):
    db.record_host_verdict(conn, HOST_MAPILLARY_TILES, db.HOST_REFUSED, source="run-due")


@pytest.mark.parametrize("ignore", [False, True], ids=["holds", "holds-ignored"])
def test_a_refusal_recorded_during_the_wait_is_seen(
    conn, monkeypatch, tmp_path, sim, caplog, ignore
):
    """Another run-due on this host is refused while this one idles. The pass
    wakes, reads it, asks nothing, and leaves the catalog as it found it. The
    same under --ignore-host-holds, which lifted the holds standing at the start
    and says nothing about one met since.
    Mutation: read the refusals at the run's start alone."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    cfg = _cfg(tmp_path, wait=120, tiles_extra="refusal_cooldown_h = 36\n")
    dump = []

    def on_wait(_stop):
        _refused_elsewhere(conn)
        dump.append(conn.execute("SELECT * FROM host_refusals").fetchall())
        dump.append(conn.execute("SELECT * FROM schedule_state").fetchall())

    night = _night(monkeypatch, conn, sim, cfg, caplog, on_wait=on_wait, ignore_host_holds=ignore)
    assert night.ran == []
    assert "0 of 1 deferred launch(es) re-launched" in night.done
    assert "ended by host held" in night.done
    assert "stopped early" not in night.done
    assert list(map(tuple, dump[0])) == [
        tuple(r) for r in conn.execute("SELECT * FROM host_refusals")
    ]
    assert list(map(tuple, dump[1])) == [
        tuple(r) for r in conn.execute("SELECT * FROM schedule_state")
    ]


@pytest.mark.parametrize("frees_min", [30, 90], ids=["room-by-the-pass", "room-after-a-wait"])
def test_a_refusal_recorded_during_the_loop_is_seen_before_anything_is_asked(
    conn, monkeypatch, tmp_path, sim, caplog, frees_min
):
    """Another run-due is refused during Beta's hour of gsv. The pass reads it as
    it starts: it neither launches into the room on hand nor idles for more.
    Mutation: read the refusals again only after the wait."""
    _city(conn, "Alpha", mapillary=100)
    b = _city(conn, "Beta", gsv=90)
    _frees_in(conn, frees_min, POOL)

    def child(_city, provider):
        if provider == "gsv":
            _refused_elsewhere(conn)

    cfg = _cfg(
        tmp_path,
        wait=120,
        tiles_extra="refusal_cooldown_h = 36\n",
        schedule="opt_in_cities_per_day = 1\nrefresh_slots = 0\n",
    )
    night = _night(monkeypatch, conn, sim, cfg, caplog, gsv_s=3600, outcome=child)
    assert _pairs(night.ran) == [(b, "gsv")]
    assert night.waits == []
    assert "ended by host held" in night.done and "stopped early" not in night.done


def test_the_runs_own_refusal_stays_the_breakers(conn, monkeypatch, tmp_path, sim, caplog):
    """Beta is refused in the loop, so the host is latched and its row is on
    record. The pass ends on the latch and starts no hold beside it, which would
    report the night's own refusal as a standing one.
    Mutation: read the refusals again whatever the breaker says."""
    _city(conn, "Alpha", mapillary=100)
    b = _city(conn, "Beta", gsv=90, mapillary=90)
    _frees_in(conn, 30, POOL)
    breakers, real = [], sched._reoffer_pool_deferrals

    def spy(*args, **kwargs):
        breakers.append(kwargs["blocked_hosts"])
        return real(*args, **kwargs)

    def child(_city, provider):
        if provider == "gsv":
            sim.advance(3600)
            return True
        return CollectionOutcome(False, "no", exit_code=HOST_EXIT_CODES[HOST_MAPILLARY_TILES])

    monkeypatch.setattr(sched, "_reoffer_pool_deferrals", spy)
    cfg = _cfg(
        tmp_path,
        wait=120,
        tiles_extra="refusal_cooldown_h = 36\n",
        schedule="opt_in_cities_per_day = 1\nrefresh_slots = 0\n",
    )
    night = _night(monkeypatch, conn, sim, cfg, caplog, outcome=child)
    assert _pairs(night.ran) == [(b, "gsv"), (b, "mapillary")]
    assert "ended by host latched" in night.done
    assert breakers[0].holds.active(HOST_MAPILLARY_TILES) is None


def test_a_refusal_behind_the_runs_first_read_is_seen(conn, monkeypatch, tmp_path, sim, caplog):
    """It is committed just after the run read `host_refusals` for its holds.
    Mutation: stamp when the holds were read after reading them."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    real, reads = db.newest_host_verdict, []

    def read(*args, **kwargs):
        row = real(*args, **kwargs)
        reads.append(row)
        if len(reads) == 1:
            _refused_elsewhere(conn)
            sim.advance(0.001)
        return row

    monkeypatch.setattr(db, "newest_host_verdict", read)
    cfg = _cfg(tmp_path, wait=120, tiles_extra="refusal_cooldown_h = 36\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog)
    assert reads[0] is None and night.ran == []
    assert "ended by host held" in night.done


def test_a_refusal_at_the_very_instant_the_holds_were_read_counts(conn, tmp_path, sim):
    """With the holds lifted, one a microsecond older is the operator's call.
    Mutation: `>` for `>=`."""
    cfg = _cfg(tmp_path, wait=120, tiles_extra="refusal_cooldown_h = 36\n")
    for early, held in ((1, False), (0, True)):
        holds = sched._host_holds(cfg, TODAY, conn, ignore=True)
        sim.now = NOW - timedelta(microseconds=early)
        _refused_elsewhere(conn)
        sim.now = NOW
        holds.renew(conn, HOST_MAPILLARY_TILES, 36)
        assert (holds.active(HOST_MAPILLARY_TILES) is not None) is held


def test_a_stamp_with_no_offset_is_read_as_utc(conn, tmp_path, sim):
    """Mutation: compare it as it stands, which raises."""
    _refused_elsewhere(conn)
    conn.execute(
        "UPDATE host_refusals SET recorded_at = ?", (NOW.replace(tzinfo=None).isoformat(),)
    )
    conn.commit()
    cfg = _cfg(tmp_path, wait=120, tiles_extra="refusal_cooldown_h = 36\n")
    sim.advance(36 * 3600 - 1)
    holds = sched._host_holds(cfg, TODAY, conn)
    assert holds.active(HOST_MAPILLARY_TILES) is not None
    sim.advance(1)
    assert holds.active(HOST_MAPILLARY_TILES) is None


def test_a_refusal_met_since_the_start_holds_the_fill_too(conn, monkeypatch, tmp_path, sim, caplog):
    """Mutation: end the pass without telling the breaker's holds."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    seen = []

    def fill(*args, **kwargs):
        seen.append(kwargs["blocked_hosts"].holds.active(HOST_MAPILLARY_TILES))
        return sched.FillReport()

    monkeypatch.setattr(sched, "_run_fill", fill)
    cfg = _cfg(
        tmp_path,
        wait=120,
        tiles_extra="refusal_cooldown_h = 36\n",
        schedule="opt_in_cities_per_day = 0\nrefresh_slots = 0\nfill_min_days = 30\n"
        "fill_host_ceilings = { mapillary_tiles = 600 }\n",
    )
    _night(monkeypatch, conn, sim, cfg, caplog, on_wait=lambda _stop: _refused_elsewhere(conn))
    assert [hold.reason for hold in seen] == [sched.HOLD_COOLDOWN]


def test_a_refusal_from_before_the_run_is_judged_by_the_run_alone(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """Refused 1 h before the start and the operator lifted the holds: the pass
    keeps to that. Mutation: re-read refusals from before the run."""
    a = _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    sim.now = NOW - timedelta(hours=1)
    _refused_elsewhere(conn)
    sim.now = NOW
    cfg = _cfg(tmp_path, wait=120, tiles_extra="refusal_cooldown_h = 36\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, ignore_host_holds=True)
    assert _pairs(night.ran) == [(a, "mapillary")]


def test_no_configured_cooldown_means_none_is_applied(conn, monkeypatch, tmp_path, sim, caplog):
    """`refusal_cooldown_h` unset: the config says a refusal holds nothing.
    Mutation: fall back to a cooldown of our own."""
    a = _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    night = _night(
        monkeypatch,
        conn,
        sim,
        _cfg(tmp_path, wait=120),
        caplog,
        on_wait=lambda _stop: _refused_elsewhere(conn),
    )
    assert _pairs(night.ran) == [(a, "mapillary")]


def test_an_unreadable_refusal_record_launches_nothing(conn, monkeypatch, tmp_path, sim, caplog):
    """Fails CLOSED: the error ends the city loop, so neither the pass nor the
    fill asks the host, and the night is unhealthy and still published.
    Mutation: swallow the error and launch."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    real = db.newest_host_verdict

    def broken(_stop):
        def read(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(db, "newest_host_verdict", read)

    cfg = _cfg(tmp_path, wait=120, tiles_extra="refusal_cooldown_h = 36\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, on_wait=broken)
    monkeypatch.setattr(db, "newest_host_verdict", real)
    assert night.ran == []
    assert f"stopped early ({sched._STOP_REASON_ERROR})" in night.done
    assert night.rc != 0


def test_a_stop_in_the_wait_outranks_an_unreadable_refusal_record(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """Mutation: read the refusals before looking at the stop flag."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)

    def stop_and_break(stop):
        stop.set()

        def read(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(db, "newest_host_verdict", read)

    cfg = _cfg(tmp_path, wait=120, tiles_extra="refusal_cooldown_h = 36\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, on_wait=stop_and_break)
    assert night.ran == []
    assert "ended by the stop signal" in night.done
    assert f"stopped early ({sched._STOP_REASON_SIGTERM})" in night.done


# ── the run's own UTC date ───────────────────────────────────────────────


def test_the_pass_never_crosses_the_runs_utc_date(conn, monkeypatch, tmp_path, sim, caplog):
    """A hand run at 23:00 UTC, with room at 00:10. A grid finished tomorrow
    cannot hand its census to a walk dated today (`load_census_cache_marker`),
    which would sweep the bbox a second time, so the pass does not wait for it.
    Mutation: bound the wait by the batch deadline alone."""
    sim.now = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
    a = _city(conn, "Alpha", mapillary=90, mapillary_streets=90)
    _spend(conn, sim.now - _DAY + timedelta(minutes=70), POOL)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120, walks=True), caplog)
    assert night.ran == [] and night.waits == []
    assert "ended by no room" in night.done and "stopped early" not in night.done

    # The rule that makes it matter, on the real reader.
    sim.now = datetime(2026, 12, 5, 0, 12, tzinfo=UTC)
    city = db.resolve_city(conn, a)
    _promote(city, "mapillary")
    path = census_cache_path_for("mapillary", a, frozen_bbox(city))
    assert load_census_cache_marker(path, run_date=TODAY) is None
    assert load_census_cache_marker(path, run_date=TODAY + timedelta(days=1)) is not None


def test_a_crawl_the_pass_starts_must_finish_on_the_runs_date(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """Room at 23:20: 40 min to midnight afford (2400 - 1 - 600) s at 32 a
    minute, 959 requests, of a pool that has 1,200.
    Mutation: hand the launch the batch deadline."""
    sim.now = datetime(2026, 12, 4, 22, 30, tzinfo=UTC)
    a = _city(conn, "Alpha", size=40_000, mapillary=90)
    _spend(conn, sim.now - _DAY + timedelta(minutes=50), POOL)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog, demand={a: 10**6})
    assert [(r.provider, r.cap) for r in night.ran] == [("mapillary", 959)]


def test_a_pass_reached_after_midnight_asks_nothing(conn, monkeypatch, tmp_path, sim, caplog):
    """The loop itself ran past midnight. The pass ends without a stop reason:
    the night was not cut short, the pass was. Mutation: report it as one."""
    sim.now = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
    _city(conn, "Alpha", mapillary=100)
    b = _city(conn, "Beta", gsv=90)
    _spend(conn, sim.now - _DAY + timedelta(minutes=70), POOL)
    cfg = _cfg(tmp_path, wait=120, schedule="opt_in_cities_per_day = 1\nrefresh_slots = 0\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, gsv_s=2 * 3600)
    assert _pairs(night.ran) == [(b, "gsv")]
    assert "ended by the end of its UTC date" in night.done
    assert "stopped early" not in night.done


def test_the_date_end_leaves_the_margin_a_crawl_needs(conn, monkeypatch, tmp_path, sim, caplog):
    """300 s before midnight no crawl fits, and the clause says why.
    Mutation: test the date's end at 0, which asks, launches nothing and
    reports "done"."""
    sim.now = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
    _city(conn, "Alpha", mapillary=100)
    b = _city(conn, "Beta", gsv=90)
    _spend(conn, sim.now - _DAY + timedelta(minutes=10), POOL)
    cfg = _cfg(tmp_path, wait=120, schedule="opt_in_cities_per_day = 1\nrefresh_slots = 0\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, gsv_s=3300)
    assert _pairs(night.ran) == [(b, "gsv")]
    assert "ended by the end of its UTC date" in night.done


def test_the_batch_deadline_is_never_reported_as_the_dates_end(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """601 s are left at the pass's first look and 599 at its next: on a nightly
    the two limits are the same instant, so one look must answer for both.
    Mutation: read the clock once for each."""
    _city(conn, "Alpha", mapillary=100)
    _city(conn, "Beta", gsv=90)
    _frees_in(conn, 30, POOL)
    looks = []

    def monotonic():
        now = sim.monotonic()
        if "Late pool pass: offering" in caplog.text and not looks:
            looks.append(now)
            sim.advance(2)
        return now

    monkeypatch.setattr(sched.time, "monotonic", monotonic)
    cfg = _cfg(tmp_path, wait=120, schedule="opt_in_cities_per_day = 1\nrefresh_slots = 0\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, gsv_s=12 * 3600 - 601)
    assert looks and _clause(night.done) is not None
    assert "the end of its UTC date" not in night.done


# ── what the pass hands each launch, and what it hands back ──────────────


def test_a_pass_launch_is_clamped_to_the_batch_deadline(conn, monkeypatch, tmp_path, sim, caplog):
    """1,636 s are left when the pass starts and the whole pool is free, so the
    clock caps the crawl: (1636 - 600) s at 32 a minute is 552.
    Mutation: no `batch_deadline` in the pass's call."""
    a = _city(conn, "Alpha", size=40_000, mapillary=100)
    _city(conn, "Beta", gsv=90)
    _frees_in(conn, 30, POOL)
    cfg = _cfg(tmp_path, wait=120, schedule="opt_in_cities_per_day = 1\nrefresh_slots = 0\n")
    night = _night(monkeypatch, conn, sim, cfg, caplog, gsv_s=12 * 3600 - 1636, demand={a: 10**6})
    assert [(r.provider, r.cap) for r in night.ran] == [("gsv", None), ("mapillary", 552)]


@pytest.mark.parametrize("landed", [True, False], ids=["grid-landed", "grid-killed"])
def test_a_stop_inside_a_pass_city_is_honoured(conn, monkeypatch, tmp_path, sim, caplog, landed):
    """SIGTERM arrives while the pass's grid runs: its walk is not started, a
    child the stop killed is no failure, and the night's reason is the stop.
    Mutation: no `stop_requested` in the call; no stop check after the sweep, or
    one that returns no reason."""
    a = _city(conn, "Alpha", mapillary=100, mapillary_streets=100)
    _frees_in(conn, 30, POOL)
    stops = []

    def child(city, provider):
        stops[0].set()
        return True if landed else CollectionOutcome(False, "killed", exit_code=-15)

    night = _night(
        monkeypatch,
        conn,
        sim,
        _cfg(tmp_path, wait=120, walks=True),
        caplog,
        outcome=child,
        on_wait=stops.append,
    )
    assert _pairs(night.ran) == [(a, "mapillary")]
    assert conn.execute("SELECT SUM(consecutive_failures) FROM schedule_state").fetchone()[0] == 0
    assert f"stopped early ({sched._STOP_REASON_SIGTERM})" in night.done
    assert "ended by the stop signal" in night.done


@pytest.mark.parametrize("how", ["busy", "argv"])
def test_a_skip_inside_the_pass_is_reported(conn, monkeypatch, tmp_path, sim, caplog, how):
    """Mutation: scratch `busy_hosts` or `rejected_argv`."""
    a = _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30, POOL)
    code = HOST_BUSY_EXIT_CODES[HOST_MAPILLARY_TILES] if how == "busy" else ARGV_REJECTED_EXIT_CODE
    night = _night(
        monkeypatch,
        conn,
        sim,
        _cfg(tmp_path, wait=120),
        caplog,
        outcome=lambda c, p: CollectionOutcome(False, "no", exit_code=code),
    )
    assert _pairs(night.ran) == [(a, "mapillary")]
    assert ("busy" if how == "busy" else "REJECTED") in night.done
    assert night.rc != 0 and len(night.alerts) == 1


def test_a_stop_in_the_passes_own_retry_is_the_nights_reason(
    conn, monkeypatch, tmp_path, sim, caplog
):
    """The pass strands Alpha's walk, and SIGTERM arrives while its retry waits
    for Overpass's next re-check. Mutation: drop that retry's stop reason."""
    _city(conn, "Beta", gsv=100, gsv_streets=100)
    a = _city(conn, "Alpha", gsv=90, mapillary=90, mapillary_streets=90)
    _frees_in(conn, 30, POOL)
    monkeypatch.setitem(sched.HOST_RECHECKS, HOST_OVERPASS, lambda: False)

    def recheck_wait(stop, _seconds):
        if f"{a} [mapillary_streets]: STRANDED" in caplog.text:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(sched, "_wait_out_recheck_cooldown", recheck_wait)
    cfg = _cfg(tmp_path, wait=120, walks=True)
    cfg.providers["gsv_streets"] = sched.ProviderConfig(daily_request_budget=10_000_000)
    night = _night(monkeypatch, conn, sim, cfg, caplog, outcome=_overpass_refuses)
    assert "ended by done" in night.done
    assert f"stopped early ({sched._STOP_REASON_SIGTERM})" in night.done


def test_nothing_deferred_leaves_no_clause(conn, monkeypatch, tmp_path, sim, caplog):
    """Mutation: report "0 of 0", which the night report would read as a 0."""
    a = _city(conn, "Alpha", mapillary=100)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog)
    assert _pairs(night.ran) == [(a, "mapillary")]
    assert _clause(night.done) is None


def test_the_cap_and_the_deadline_can_both_end_it(conn, monkeypatch, tmp_path, sim, caplog):
    """300 s are left, under the 600 s no crawl can use, and the one slot is
    taken: uncounted Alpha is out of slots and counted Beta out of time.
    Mutation: test the deadline at 0; return the deadline without the cap."""
    _city(conn, "Alpha", mapillary=100)
    b = _city(conn, "Beta", gsv=90, mapillary=90)
    _frees_in(conn, 12 * 60 - 1, POOL)
    cfg = _cfg(
        tmp_path,
        wait=120,
        schedule="max_cities_per_day = 1\nopt_in_cities_per_day = 1\nrefresh_slots = 0\n",
    )
    night = _night(monkeypatch, conn, sim, cfg, caplog, gsv_s=12 * 3600 - 300)
    assert _pairs(night.ran) == [(b, "gsv")]
    assert "ended by the batch deadline" in night.done
    assert "stopped early (city cap reached (1); batch deadline reached (12 h) during" in night.done


@pytest.mark.parametrize(
    "first, second, merged",
    [
        (None, None, None),
        ("cap", None, "cap"),
        (None, "stop", "stop"),
        ("cap", "stop", "cap; stop"),
        ("cap; stop", "stop", "cap; stop"),
        ("cap; batch deadline reached (12 h)", "batch deadline reached (12 h) in x", None),
    ],
)
def test_two_stop_reasons_merge(first, second, merged):
    """Mutation: compare for equality, or look for the deadline at the start only."""
    merged = first if merged is None else merged
    assert sched._merge_stop_reasons(first, second) == merged


# ── what the wait is priced from ─────────────────────────────────────────


def test_the_need_is_capped_at_the_pool(conn, monkeypatch, tmp_path, sim, caplog):
    """Three crawls price at 1,656; the pool can never free more than 1,200, whose
    launch takes 600 + 2,250 + 1 s. Room lands on the last instant that leaves.
    Mutation: size the launch from the 1,656."""
    for i in range(3):
        _city(conn, f"City {i}", size=40_000, mapillary=100 - i)
    last = 12 * 3600 - 2851
    _spend(conn, NOW - _DAY + timedelta(seconds=last - 1), POOL)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=1440), caplog)
    assert night.waits == [float(last)]


def test_the_need_is_at_least_a_launch_floor(conn, monkeypatch, tmp_path, sim, caplog):
    """A 2-tile city needs the 5 a launch does, so the release of 2 is slept
    through. Mutation: need only the 2, which wakes for a room nothing launches in."""
    a = _city(conn, "Alpha", size=1000, mapillary=100)
    assert sched.estimate_requests(db.resolve_city(conn, a), "mapillary") == 2
    _frees_in(conn, 20, 2)
    _frees_in(conn, 40, POOL - 2)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog)
    assert night.waits == [2401.0]
    assert _pairs(night.ran) == [(a, "mapillary")]


def test_an_overshot_pool_is_paid_back_before_the_need(conn, monkeypatch, tmp_path, sim, caplog):
    """1,240 are in the window of 1,200 (the cap is soft), so 49 at 20 min leave
    9, not 49. Mutation: start the count from 0 instead of the room on hand."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 20, 49)
    _frees_in(conn, 60, POOL + 40 - 49)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog)
    assert night.waits == [3601.0]


def test_a_resumed_price_is_rounded_up(conn, monkeypatch, tmp_path, sim, caplog):
    """12 of 550 tiles left of an estimate of 552 is 12.04 requests: 13.
    Mutation: round down, and wake one release early."""
    cid = _city(conn, "Alpha", size=40_000, mapillary=100)
    created = (NOW - timedelta(days=2)).isoformat()
    _checkpoint(db.resolve_city(conn, cid), "mapillary", done=538, total=550, created_at=created)
    _frees_in(conn, 20, 12)
    _frees_in(conn, 40, POOL - 12)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog)
    assert night.waits == [2401.0]


def test_the_slower_channel_sizes_the_launch(conn, monkeypatch, tmp_path, sim, caplog):
    """The pair needs 49; at the walk's 20 a minute that is 600 + 184 + 1 s, at
    the grid's 40 it is 92 s fewer. Room lands between the two.
    Mutation: size the launch from the faster channel."""
    _city(conn, "Alpha", mapillary=100, mapillary_streets=100)
    _frees_in(conn, (12 * 3600 - 740) / 60, POOL)
    cfg = _cfg(tmp_path, wait=1440, walks=True, walk_rate=20)
    night = _night(monkeypatch, conn, sim, cfg, caplog)
    assert night.waits == []


def test_the_clause_rounds_the_wait(conn, monkeypatch, tmp_path, sim, caplog):
    """30 min 43 s reads as 31. Mutation: cut the seconds off."""
    _city(conn, "Alpha", mapillary=100)
    _frees_in(conn, 30.7, POOL)
    night = _night(monkeypatch, conn, sim, _cfg(tmp_path, wait=120), caplog)
    assert "waited 31 min" in night.done


# ── five nights on the ledger of 2026-12-03 ──────────────────────────────

# The tile CDN's `host_usage` rows of the 2026-12-03 production night: UTC time,
# to the second, and requests. 23 rows, 1,200 in all.
LEDGER_12_03 = (
    ("13:39:32", 14),
    ("14:34:40", 125),
    ("15:01:48", 83),
    ("15:13:59", 42),
    ("15:23:33", 64),
    ("15:30:44", 63),
    ("15:41:58", 49),
    ("15:51:30", 143),
    ("16:07:16", 42),
    ("16:24:12", 170),
    ("16:47:54", 56),
    ("17:00:36", 81),
    ("17:18:01", 120),
    ("17:39:38", 9),
    ("17:42:45", 54),
    ("17:49:54", 12),
    ("17:51:22", 9),
    ("17:51:40", 1),
    ("17:52:28", 20),
    ("17:52:55", 4),
    ("17:53:10", 4),
    ("17:53:26", 4),
    ("17:54:39", 31),
)
METRICS = os.path.join(_PROJECT_ROOT, "docs", "experiments", "pool-carryover_metrics.json")
GSV_CITIES = 6
GSV_S = 58 * 60


def test_the_test_ledger_is_the_committed_one():
    """Mutation: any row edited here."""
    with open(METRICS, encoding="utf-8") as fh:
        ledger = json.load(fh)["ledger"]
    assert ledger["date"] == "2026-12-03"
    assert tuple(map(tuple, ledger["rows_utc_time_and_requests"])) == LEDGER_12_03
    assert sum(n for _at, n in LEDGER_12_03) == POOL


def _five_nights(monkeypatch, conn, tmp_path, sim, caplog, *, wait, nights, rest):
    """``nights`` real nights from 2026-12-04 10:12 UTC, seeded with 12-03.

    Six cities due on gsv and Mapillary, 58 min of gsv each, then six due on
    Mapillary alone, every one a backlog deeper than the pool, all due again
    each night. Returns ``[(requests served, last stamp HH:MM:SS.s or None)]``
    and checks the rolling-24h ceiling at every stamp.
    """
    for at, requests in LEDGER_12_03:
        _spend(conn, datetime.fromisoformat(f"2026-12-03T{at}+00:00"), requests)
    for i in range(GSV_CITIES):
        _city(conn, f"Pair {i}", size=40_000, gsv=100 - i, mapillary=100 - i)
    for i in range(6):
        _city(conn, f"Tail {i}", size=40_000, mapillary=100 - i)
    conn.execute("CREATE TEMP TABLE due_again AS SELECT * FROM schedule_state")
    demand = Counter({c.city_id: 10**6 for c in db.get_all_cities(conn)})
    cfg = _cfg(tmp_path, wait=wait, tiles_extra=f"rest_weekdays = {rest}\n")
    out = []
    for k in range(nights):
        sim.now = NOW + timedelta(days=k)
        # Every clock, count and hold as it was: the backlog never drains.
        conn.execute("DELETE FROM schedule_state")
        conn.execute("INSERT INTO schedule_state SELECT * FROM due_again")
        conn.commit()
        _night(
            monkeypatch,
            conn,
            sim,
            cfg,
            caplog,
            demand=demand,
            gsv_s=GSV_S,
            today=TODAY + timedelta(days=k),
        )
        rows = db.get_host_usage_rows(conn, HOST_MAPILLARY_TILES, NOW + timedelta(days=k))
        last = rows[-1][0].strftime("%H:%M:%S.%f")[:10] if rows else None
        out.append((sum(n for _at, n in rows), last))
    ledger = db.get_host_usage_rows(conn, HOST_MAPILLARY_TILES, NOW - _DAY)
    for at, _requests in ledger:
        assert sum(n for t, n in ledger if at - _DAY <= t <= at) <= POOL
    return out


# Computed by hand from the ledger above; `_pool_release_at` plays no part.
#
# Night 1, either arm. Six gsv runs of 58 min start at 10:12, and each city's
# crawl then spends what is free at 1.5 s a request. The last ask of the loop is
# at 16:15:37.5, when every row through 16:07:16 has left the window (14 + 125 +
# 83 + 42 + 64 + 63 + 49 + 143 + 42 = 625) and the 170 of 16:24:12 has not.
# Production served 622 on 2026-12-04; 625 is what this schedule gives.
# With the wait: the last release by 18:15:37.5 is 17:54:39 + 24 h + 1 s, which
# frees the other 575, and 575 x 1.5 s from 17:54:40 ends at 18:09:02.5.
UNSET_5 = [
    (625, "16:15:37.5"),
    (1200, "16:30:00.0"),
    (797, "16:19:55.5"),
    (1200, "16:30:00.0"),
    (992, "16:24:48.0"),
]
WAIT_5 = [
    (1200, "18:09:02.5"),
    (625, "16:25:43.0"),
    (1200, "16:35:48.5"),
    (1200, "16:51:06.0"),
    (1200, "17:06:44.5"),
]
# With the Sunday rest (2026-12-06) the window is empty on night 4, so each
# night's crawls run straight through and both arms serve the pool.
AFTER_REST = [
    (0, None),
    (1200, "11:40:00.0"),
    (1200, "12:38:00.0"),
    (1200, "13:36:00.0"),
    (1200, "14:34:00.0"),
]


@pytest.mark.parametrize(
    "nights, rest, unset, wait",
    [
        (5, "[]", UNSET_5, WAIT_5),
        (7, '["Sun"]', UNSET_5[:2] + AFTER_REST, WAIT_5[:2] + AFTER_REST),
    ],
    ids=["no-rest", "sunday-rest"],
)
def test_five_nights_on_the_12_03_ledger_serve_the_hand_computed_totals(
    monkeypatch, tmp_path, caplog, nights, rest, unset, wait
):
    """The gate #497 set the pass: no arm serves less than the unset one, or has
    more nights under 75% of the pool.
    Mutation: no wait, a wait to the first release, or a release off by 24 h."""
    served = {}
    for name, minutes in (("unset", None), ("wait", 120)):
        fake = SimClock()
        monkeypatch.setattr(clock, "_utc_clock", fake.utc)
        monkeypatch.setattr(sched.time, "monotonic", fake.monotonic)
        arm_dir = tmp_path / name
        (arm_dir / "data").mkdir(parents=True)
        monkeypatch.setenv("STREETSCAPE_CHECKPOINT_DIR", str(arm_dir / "checkpoints"))
        monkeypatch.setenv("STREETSCAPE_CENSUS_CACHE_DIR", str(arm_dir / "census_cache"))
        conn = _REAL_CONNECT(str(arm_dir / "data" / "streetscape_tracker.db"))
        served[name] = _five_nights(
            monkeypatch, conn, arm_dir, fake, caplog, wait=minutes, nights=nights, rest=rest
        )
        conn.close()
    assert served == {"unset": unset, "wait": wait}

    def total(arm):
        return sum(n for n, _last in served[arm])

    def short(arm):
        return sum(1 for n, last in served[arm] if last and n < 0.75 * POOL)

    assert total("wait") >= total("unset")
    assert short("wait") <= short("unset")
