"""
Pulling a not-due census walk into its grid run's night (issue #496).

A census provider's grid run and road walk read the SAME tile census or radius
sweep over the same frozen bbox, and since #290 the second of the two to run on
a night reuses the first one's census from ``census_cache/`` for 0 requests.
That only works while the two channels' clocks agree. Once they drift, each
falls due on its own night and each pays a full census of its own.

The pull-in heals that from the grid side: when a census grid channel succeeds
in the due phase, its walk -- a member, not due tonight, not failing or held,
on a frozen network -- is launched right after it, in REQUIRED-cache mode, so it
either reuses the census its grid just promoted or exits 91 having asked the
provider nothing. These tests pin, in order:

* the rule itself, for every census pair, and that gsv never pulls;
* every way the pull-in must decline, each with its exact `Done:` token;
* the accounting: no city slot, no budget gate, never stranded, exit 91 is
  refused rather than failed, `early_refreshes` carries floor_days = 1;
* the lanes, the fill, the other callers, the dry run and the argv hop.

The fake child stamps the census cache marker when a grid run "succeeds" and
records no spend for a walk launched in required mode. The no-spend guarantee
itself is a CHILD-side property and is pinned where the child is
(``test_census_cache.py``, ``test_streetwalk_collect.py``); asserting it here
would only test the fake.
"""

import json
import os
import threading
import time
from collections import namedtuple
from datetime import UTC, date, datetime, timedelta

import pytest

from streetscape_metadata_tracker import clock, db
from streetscape_metadata_tracker import scheduler as sched
from streetscape_metadata_tracker.checkpointing import (
    CENSUS_CACHE_MARKER,
    CENSUS_PROVIDERS,
    census_cache_marker,
    census_cache_path_for,
    checkpoint_path_for,
    frozen_bbox,
)
from streetscape_metadata_tracker.download_common import (
    HOST_BUSY_EXIT_CODES,
    HOST_KARTAVIEW,
    HOST_MAPILLARY_TILES,
    SWEEP_INCOMPLETE_EXIT_CODE,
)
from streetscape_metadata_tracker.scheduler import (
    CollectionOutcome,
    ProviderConfig,
    SchedulerConfig,
)

TODAY = date(2026, 10, 1)
NOW = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
MIDNIGHT = datetime(2026, 10, 1, tzinfo=UTC)
DUE = 85  # past the 83-day wall (cycle 90 - grace 7)
NOT_DUE = 40
# The child's exit status for "required census not cached". Spelled as a
# literal here rather than imported, so this module still collects against a
# tree without the constant; test_host_lock pins the constant to this number.
NOT_CACHED_EXIT = 91

# Every census provider's (grid, walk) pair, derived the way the plan says the
# code must derive it -- from STREET_CHANNELS and CENSUS_PROVIDERS, never
# spelled per provider. Built locally so a tree without sched.CENSUS_WALK_OF
# still collects; test_the_pairs_are_derived_not_spelled pins the two equal.
PAIRS = {grid: walk for walk, grid in sched.STREET_CHANNELS.items() if grid in CENSUS_PROVIDERS}

BUDGETS = {
    "gsv": 10_000_000,
    "gsv_streets": 10_000_000,
    "mapillary": 3_500,
    "mapillary_streets": 1_750,
    "kartaview": 10_000,
    "kartaview_streets": 10_000,
    "panoramax": 8_000,
    "panoramax_streets": 8_000,
}

Launch = namedtuple("Launch", "city_id provider required est")


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    """Freeze the UTC clock: the marker's stamps, `last_success_at` and the
    early-refresh row all read it, and a real clock would make the
    "succeeded today" comparison depend on wall time."""
    monkeypatch.setattr(clock, "_utc_clock", lambda: NOW)


def _register(conn, name, size=1000):
    return db.register_city(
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
        step_m=20,
    )


def _stamp(days_ago):
    return (MIDNIGHT - timedelta(days=days_ago)).isoformat()


def _seed(conn, city_id, provider, days_ago, *, failures=0):
    stamp = _stamp(days_ago)
    conn.execute(
        """INSERT INTO schedule_state
           (city_id, provider, day_of_cycle, last_attempt_at, last_success_at,
            consecutive_failures)
           VALUES (?, ?, 0, ?, ?, ?)
           ON CONFLICT(city_id, provider) DO UPDATE SET
             last_attempt_at = excluded.last_attempt_at,
             last_success_at = excluded.last_success_at,
             consecutive_failures = excluded.consecutive_failures""",
        (city_id, provider, stamp, stamp, failures),
    )
    conn.commit()


def _freeze_network(data_dir, city_id, network_type="drive"):
    path = sched.network_cache_path(city_id, data_dir, network_type)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("<graphml/>")


def _pair_city(
    conn, data_dir, name="Pair", *, grid="mapillary", walk_days=NOT_DUE, freeze=True, size=1000
):
    """A city due on gsv and on ``grid``, with ``grid``'s walk NOT due."""
    cid = _register(conn, name, size)
    walk = PAIRS[grid]
    for channel in (grid, walk):
        if sched.is_opt_in_channel(channel):
            db.set_channel_membership(conn, cid, channel, True, cycle_days=90)
    _seed(conn, cid, "gsv", DUE)
    _seed(conn, cid, grid, DUE)
    _seed(conn, cid, walk, walk_days)
    if freeze:
        _freeze_network(data_dir, cid)
    return cid


def _cfg(data_dir, channels=("gsv", "mapillary", "mapillary_streets"), **overrides):
    providers = {
        c: ProviderConfig(
            daily_request_budget=BUDGETS[c],
            # KartaView at the authenticated pace, so a 1 km city's sweep clears
            # the launch floor inside its per-city ceiling.
            max_requests_per_minute=16 if c.startswith("kartaview") else None,
        )
        for c in channels
    }
    overrides.setdefault("driving_plan", sched.DrivingPlanConfig(enabled=False))
    overrides.setdefault("max_cities_per_day", 40)
    overrides.setdefault("max_batch_hours", 12.0)
    return SchedulerConfig(
        providers=providers, publish_enabled=False, data_dir=data_dir, **overrides
    )


def _write_marker(
    city, provider, *, fetched_by=None, failed=(), variant=None, started_at=None, completed_at=None
):
    path = census_cache_path_for(provider, city.city_id, frozen_bbox(city))
    os.makedirs(path, exist_ok=True)
    marker = census_cache_marker(
        provider,
        fetched_by=fetched_by or provider,
        # A walk's own crawl carries its network type, as the promoter writes it.
        fetched_variant=variant
        or ("drive" if sched.is_street_channel(fetched_by or provider) else None),
        crawl_started_at=started_at if started_at is not None else clock.utc_now_iso(),
        api_requests_total=5,
        failed=list(failed),
    )
    if completed_at is not None:
        marker["completed_at"] = completed_at
    with open(os.path.join(path, CENSUS_CACHE_MARKER), "w", encoding="utf-8") as fh:
        json.dump(marker, fh)


def _install(
    monkeypatch,
    conn,
    *,
    outcome=None,
    stamp=True,
    stamp_by=None,
    stamp_variant=None,
    failed=(),
    record_usage=True,
    during=None,
):
    """Replace the child; return the list of launches it saw.

    A census GRID channel that "succeeds" promotes a census (a marker in the
    cache), unless ``stamp`` is False -- the grid that succeeded without
    promoting, which the plan says a success does not guarantee. A walk
    launched in required mode spends nothing; anything else spends its
    estimate, capped, so the budget gates see a real ledger.
    """
    ran: list[Launch] = []
    outcome = outcome or (lambda city, provider: True)

    def fake_run(
        cfg,
        city,
        run_today,
        provider="gsv",
        request_cap=None,
        estimated_requests=None,
        require_cached_census=False,
        **_,
    ):
        ran.append(Launch(city.city_id, provider, require_cached_census, estimated_requests))
        if during is not None:
            during(city, provider)
        result = outcome(city, provider)
        if record_usage and not require_cached_census:
            spend = sched.estimate_requests(city, provider)
            if request_cap is not None:
                spend = min(spend, request_cap)
            db.add_api_usage(conn, run_today, spend, provider)
        if bool(result) and stamp and provider in CENSUS_PROVIDERS:
            _write_marker(city, provider, fetched_by=stamp_by, failed=failed, variant=stamp_variant)
        return result

    monkeypatch.setattr(sched, "_run_one_city", fake_run)
    return ran


def _patch_night(monkeypatch, conn):
    monkeypatch.setattr(sched.db, "connect", lambda path: conn)
    monkeypatch.setattr(sched.time, "sleep", lambda s: None)
    monkeypatch.setattr(sched, "generate_aggregate_v2", lambda c, d: None)
    monkeypatch.setattr(sched, "generate_streetwalk_manifest", lambda c, d: {"walks": []})
    monkeypatch.setattr(sched, "send_alert", lambda *a, **k: None)


def _night(monkeypatch, conn, cfg, **kwargs):
    _patch_night(monkeypatch, conn)
    kwargs.setdefault("today", TODAY)
    return sched.cmd_run_due(cfg, **kwargs)


def _done_line(caplog):
    done = [r.message for r in caplog.records if r.message.startswith("Done: ")]
    assert len(done) == 1
    return done[0]


def _order(ran, city_id=None):
    return [r.provider for r in ran if city_id is None or r.city_id == city_id]


def _early_rows(conn):
    return sorted(
        (
            r["city_id"],
            r["channel"],
            r["run_date"],
            r["network_type"],
            r["prior_success_at"],
            r["floor_days"],
        )
        for r in conn.execute("SELECT * FROM early_refreshes")
    )


def _state(conn, city_id, provider):
    return conn.execute(
        "SELECT * FROM schedule_state WHERE city_id = ? AND provider = ?", (city_id, provider)
    ).fetchone()


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def test_a_due_grid_pulls_its_not_due_walk_into_the_same_night(conn, monkeypatch, data_dir):
    """THE behaviour. Also kills leaving the completion sort on
    ``providers.index``: the pulled walk is not in ``providers``, so the sort
    raises ValueError at one lane as well as two, and the night errors."""
    cid = _pair_city(conn, data_dir)
    ran = _install(monkeypatch, conn)

    assert _night(monkeypatch, conn, _cfg(data_dir)) == 0

    assert _order(ran) == ["gsv", "mapillary", "mapillary_streets"]
    walk = ran[-1]
    assert walk.required is True
    assert walk.est == 0
    assert all(r.required is False for r in ran[:-1])
    assert _state(conn, cid, "mapillary_streets")["last_success_at"][:10] == TODAY.isoformat()
    # Exactly one early refresh: the walk's, with the prior it was pulled from
    # and floor_days = 1 -- written with the fill OFF, where cfg.fill_min_days
    # is None and the NOT NULL column would refuse the fill's default.
    assert _early_rows(conn) == [
        (cid, "mapillary_streets", TODAY.isoformat(), "drive", _stamp(NOT_DUE), 1)
    ]


def test_a_due_walk_is_not_launched_in_required_mode(conn, monkeypatch, data_dir):
    """Kills "always pass the flag": a due walk may have to pay its census."""
    cid = _pair_city(conn, data_dir, walk_days=DUE)
    ran = _install(monkeypatch, conn)

    _night(monkeypatch, conn, _cfg(data_dir))

    assert _order(ran, cid) == ["gsv", "mapillary", "mapillary_streets"]
    assert [r.required for r in ran] == [False, False, False]
    assert _early_rows(conn) == []


def test_the_pulled_walk_runs_right_after_its_grid(conn, monkeypatch, data_dir):
    """Canonical rank, at one lane, with another provider also due: the walk
    goes between its grid and kartaview, so the census it reuses is minutes old
    rather than hours."""
    cid = _pair_city(conn, data_dir)
    db.set_channel_membership(conn, cid, "kartaview", True, cycle_days=90)
    _seed(conn, cid, "kartaview", DUE)
    ran = _install(monkeypatch, conn)

    _night(
        monkeypatch, conn, _cfg(data_dir, ("gsv", "mapillary", "mapillary_streets", "kartaview"))
    )

    assert _order(ran) == ["gsv", "mapillary", "mapillary_streets", "kartaview"]


def test_the_pairs_are_derived_not_spelled():
    """TRIPWIRE, not coverage: the pull-in's table is every census provider's
    walk, derived from STREET_CHANNELS. A provider added to CENSUS_PROVIDERS
    with a walk channel must arrive here without an edit."""
    assert sched.CENSUS_WALK_OF == PAIRS
    assert set(sched.CENSUS_WALK_OF) == set(CENSUS_PROVIDERS)


@pytest.mark.parametrize("enrolled", [True, False], ids=["walk-member", "walk-not-member"])
@pytest.mark.parametrize("grid", sorted(PAIRS))
def test_every_census_pair_pulls_and_respects_the_walks_own_membership(
    conn, monkeypatch, data_dir, grid, enrolled
):
    """The same rule for every census pair, each pair's membership respected
    separately: an opt-in walk is its own enrolment, and a default walk can be
    excluded."""
    walk = PAIRS[grid]
    cid = _pair_city(conn, data_dir, grid=grid)
    if not enrolled:
        db.set_channel_membership(conn, cid, walk, False, cycle_days=90)
    ran = _install(monkeypatch, conn)

    _night(monkeypatch, conn, _cfg(data_dir, ("gsv", grid, walk)))

    if enrolled:
        assert _order(ran) == ["gsv", grid, walk]
        assert ran[-1].required is True
    else:
        assert _order(ran) == ["gsv", grid]


def test_gsv_never_pulls_its_walk(conn, monkeypatch, data_dir, caplog):
    """gsv queries per point and promotes no census, so a not-due gsv_streets
    is never pulled -- it would pay its full sample count. The Done: line is
    asserted too: with gsv in the pull-in's table the marker check would still
    stop the launch, but count a "census not cached" decline (review 1 nit)."""
    caplog.set_level("INFO")
    cid = _register(conn, "Google")
    _seed(conn, cid, "gsv", DUE)
    _seed(conn, cid, "gsv_streets", NOT_DUE)
    _freeze_network(data_dir, cid)
    ran = _install(monkeypatch, conn)

    _night(monkeypatch, conn, _cfg(data_dir, ("gsv", "gsv_streets")))

    assert _order(ran) == ["gsv"]
    assert "re-pair" not in _done_line(caplog)


def test_every_census_walk_is_resumable():
    """TRIPWIRE: the deadline stranding loop needs no pulled-walk exclusion
    only because `lost_to_deadline` is filled by the NON-resumable deadline
    gate, and every census walk is resumable. A census walk that stopped being
    resumable would make that comment false (review 1 nit)."""
    assert all(sched.is_resumable_channel(w) for w in sched.CENSUS_WALK_OF.values())


# ---------------------------------------------------------------------------
# Every way it declines
# ---------------------------------------------------------------------------


def _paused(city, provider):
    if provider == "mapillary":
        return CollectionOutcome(False, "paused", exit_code=SWEEP_INCOMPLETE_EXIT_CODE)
    return True


@pytest.mark.parametrize(
    "case, token",
    [
        pytest.param("grid-paused", None, id="grid-exits-83"),
        pytest.param("no-marker", "census not cached 1", id="grid-succeeds-without-a-marker"),
        pytest.param("own-holes", "own census has holes 1", id="walks-own-entry-with-holes"),
        pytest.param("unfrozen", "network not frozen 1", id="network-not-frozen"),
        pytest.param("not-member", None, id="walk-member-0"),
        pytest.param("failing", "failing 1", id="walk-consecutive-failures-1"),
        pytest.param("today", None, id="walk-succeeded-today"),
        pytest.param("filtered", None, id="run-filtered-to-gsv-mapillary"),
        pytest.param("deadline", "deadline 1", id="600s-or-less-left"),
    ],
)
def test_nothing_is_pulled_when(conn, monkeypatch, data_dir, caplog, case, token):
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir, freeze=case != "unfrozen")
    install = {}
    night = {}
    cfg = _cfg(data_dir, max_batch_hours=2.0)
    if case == "grid-paused":
        install["outcome"] = _paused
    elif case == "no-marker":
        install["stamp"] = False
    elif case == "own-holes":
        install["stamp_by"] = "mapillary_streets"
        install["failed"] = [[2620, 5850]]
    elif case == "not-member":
        db.set_channel_membership(conn, cid, "mapillary_streets", False, cycle_days=90)
    elif case == "failing":
        _seed(conn, cid, "mapillary_streets", NOT_DUE, failures=1)
    elif case == "today":
        conn.execute(
            "UPDATE schedule_state SET last_success_at = ? WHERE city_id = ? AND provider = ?",
            (NOW.isoformat(), cid, "mapillary_streets"),
        )
        conn.commit()
    elif case == "filtered":
        night["requested_providers"] = ["gsv", "mapillary"]
    elif case == "deadline":
        # The grid run takes the night to 300 s before its deadline: the city
        # started with hours left, so only the walk meets the 600 s floor.
        real = time.monotonic
        offset = [0.0]
        monkeypatch.setattr(sched.time, "monotonic", lambda: real() + offset[0])

        def during(city, provider):
            if provider == "mapillary":
                offset[0] = cfg.max_batch_hours * 3600.0 - 300.0

        install["during"] = during
    ran = _install(monkeypatch, conn, **install)

    _night(monkeypatch, conn, cfg, **night)

    assert "mapillary_streets" not in _order(ran)
    done = _done_line(caplog)
    if token is None:
        assert "re-pair" not in done
    else:
        assert f"1 re-pair(s) not taken ({token})" in done
    assert "STRANDED" not in done
    assert "deferred for budget" not in done
    assert "deferred for the deadline" not in done


@pytest.mark.parametrize(
    "stamp_by, variant, failed",
    [
        # The GRID's entry with failed tiles inside its tolerance: the walk
        # inherits them as a cross-channel reuser. Kills skipping on any marker
        # with failed work, which would stop every such city's re-pair.
        pytest.param(None, None, [[2620, 5850]], id="grid-entry-with-holes"),
        # The walk's own entry, clean, and NEWER than its last success: a walk
        # whose census was promoted and whose tail then died. The child reuses
        # it as-is, and the city gains a walk it does not have. Kills skipping
        # on any own entry. An own entry the walk already succeeded from is
        # test_the_pull_needs_a_census_newer_than_the_walk's first case.
        pytest.param("mapillary_streets", "drive", [], id="own-entry-clean"),
        # The same CHANNEL's entry under another network type, with holes: not
        # this crawl (same_crawl compares channel AND variant), so it is reused
        # like a sibling's. Kills comparing fetched_by alone.
        pytest.param("mapillary_streets", "all_public", [[2620, 5850]], id="other-variant-holes"),
    ],
)
def test_a_marker_that_is_not_the_walks_own_holes_still_pulls(
    conn, monkeypatch, data_dir, caplog, stamp_by, variant, failed
):
    """S2 of review 1: positive controls for the own-holes check, which must
    decline ONLY this walk's own crawl with failed work."""
    caplog.set_level("INFO")
    _pair_city(conn, data_dir)
    ran = _install(monkeypatch, conn, stamp_by=stamp_by, stamp_variant=variant, failed=failed)

    _night(monkeypatch, conn, _cfg(data_dir))

    assert _order(ran) == ["gsv", "mapillary", "mapillary_streets"]
    assert "1 walk(s) re-paired" in _done_line(caplog)


NOT_NEWER = "census not newer than the walk"


@pytest.mark.parametrize(
    "walk_at, started_at, fetched_by, pulls",
    [
        # S1: the walk ran yesterday and PAID, and tonight's grid reuses that
        # entry. Its success is recorded after the crawl began, so a pull would
        # publish a second walk of the identical census.
        ("2026-09-30T10:00:00+00:00", "2026-09-30T09:00:00+00:00", "mapillary_streets", False),
        # S3: the walk completed a census of its own INSIDE the grid's ten-night
        # crawl, so the two walks' windows would overlap.
        ("2026-09-28T09:00:00+00:00", "2026-09-21T09:00:00+00:00", "mapillary", False),
        # One UTC date, the walk done BEFORE the crawl began: no overlap. Kills
        # comparing calendar dates.
        ("2026-09-30T01:00:00+00:00", "2026-09-30T09:00:00+00:00", "mapillary", True),
        # The same two instants spelled at another offset: as strings the
        # started_at sorts first. Kills comparing the text.
        ("2026-09-30T01:00:00+00:00", "2026-09-29T23:00:00-10:00", "mapillary", True),
        # The normal case behind a crawl of many nights: weeks between them.
        ("2026-08-22T00:00:00+00:00", "2026-09-19T09:00:00+00:00", "mapillary", True),
        # Equal instants decline.
        ("2026-09-30T09:00:00+00:00", "2026-09-30T09:00:00+00:00", "mapillary", False),
        # A naive stamp reads as UTC, on either side.
        ("2026-09-30T09:00:00", "2026-09-30T09:00:01+00:00", "mapillary", True),
        ("2026-09-30T09:00:01+00:00", "2026-09-30T09:00:00", "mapillary", False),
        # A damaged or foreign marker fails closed: a decline costs nothing.
        ("2026-08-22T00:00:00+00:00", "not a stamp", "mapillary", False),
        ("2026-08-22T00:00:00+00:00", 17, "mapillary", False),
    ],
    ids=[
        "own-census-already-walked",
        "walk-inside-the-crawls-window",
        "same-day-walk-before-crawl",
        "another-offset",
        "weeks-ago-multi-night-crawl",
        "equal",
        "naive-walk",
        "naive-crawl",
        "unreadable",
        "not-a-string",
    ],
)
def test_the_pull_needs_a_census_newer_than_the_walk(
    conn, monkeypatch, data_dir, caplog, walk_at, started_at, fetched_by, pulls
):
    """Review after merging main, S1 and S3: the pull is worth a walk only when
    the census BEGAN after the walk last succeeded. Otherwise it re-walks a
    census the walk already published, or publishes a window overlapping its
    previous run's. Compared as instants, failing closed. The grid runs
    in full and reuses or lands the entry either way."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)
    _set_state(conn, cid, "mapillary_streets", last_success_at=walk_at)
    before = _pair_state(conn, cid, "mapillary_streets")

    def during(city, provider):
        if provider == "mapillary":
            _write_marker(
                city,
                "mapillary",
                fetched_by=fetched_by,
                started_at=started_at,
                completed_at=NOW.isoformat(),
            )

    ran = _install(monkeypatch, conn, stamp=False, during=during)

    assert _night(monkeypatch, conn, _cfg(data_dir)) == 0

    done = _done_line(caplog)
    if pulls:
        assert _order(ran) == ["gsv", "mapillary", "mapillary_streets"]
        assert "1 walk(s) re-paired" in done and "not taken" not in done
        return
    assert _order(ran) == ["gsv", "mapillary"]
    assert f"1 re-pair(s) not taken ({NOT_NEWER} 1)" in done
    assert _pair_state(conn, cid, "mapillary_streets") == before
    assert _early_rows(conn) == []


def test_a_failed_grid_pulls_nothing(conn, monkeypatch, data_dir, caplog):
    """S2 of the same review: only a grid SUCCESS pulls. The grid runs and FAILS
    beside a usable entry two days old, newer than the walk, so every other
    check would pass. Kills calling `_pull_in_candidate` from the completion
    pass's failure branch."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)
    _write_marker(
        db.resolve_city(conn, cid), "mapillary", started_at=_stamp(2), completed_at=_stamp(2)
    )
    ran = _install(
        monkeypatch, conn, stamp=False, outcome=lambda city, provider: provider != "mapillary"
    )

    _night(monkeypatch, conn, _cfg(data_dir))

    assert _order(ran) == ["gsv", "mapillary"]
    assert _state(conn, cid, "mapillary")["consecutive_failures"] == 1
    assert "re-pair" not in _done_line(caplog)


def test_the_pulled_walks_marker_is_probed_once(conn, monkeypatch, data_dir):
    """N2 of the same review: the marker the launch checks judged is the one the
    price reads. A second probe could answer differently and price a census the
    checks never saw. Kills dropping `cached=True` from the estimate."""
    _pair_city(conn, data_dir)
    probes = []
    real = sched.channel_census_cache_marker

    def spy(city, channel, **kw):
        probes.append(channel)
        return real(city, channel, **kw)

    monkeypatch.setattr(sched, "channel_census_cache_marker", spy)
    ran = _install(monkeypatch, conn)

    _night(monkeypatch, conn, _cfg(data_dir))

    assert _order(ran) == ["gsv", "mapillary", "mapillary_streets"]
    assert probes.count("mapillary_streets") == 1


def test_a_walk_that_succeeded_yesterday_is_pulled(conn, monkeypatch, data_dir, caplog):
    """The other side of the "succeeded today" case: the floor is ONE day,
    compared by UTC date, so yesterday evening's walk is pulled this morning.
    The Done: line counts it ONCE, as re-paired and in no other tally (review
    2, S-A)."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)
    yesterday_evening = (MIDNIGHT - timedelta(hours=3)).isoformat()
    conn.execute(
        "UPDATE schedule_state SET last_success_at = ? WHERE city_id = ? AND provider = ?",
        (yesterday_evening, cid, "mapillary_streets"),
    )
    conn.commit()
    ran = _install(monkeypatch, conn)

    _night(monkeypatch, conn, _cfg(data_dir))

    assert _order(ran) == ["gsv", "mapillary", "mapillary_streets"]
    done = _done_line(caplog)
    assert "1 walk(s) re-paired" in done
    assert "not taken" not in done and "re-pair(s) failed" not in done


def test_a_big_kartaview_city_is_still_pulled_early_in_the_night(conn, monkeypatch, data_dir):
    """A city whose last KartaView sweep cost 50,000 requests is ~550 h at the
    anonymous pace, so any CACHE-BLIND predictor of the walk's need defers it
    on every night there is. The walk spends nothing: the deadline gate is the
    flat 600 s floor, and hours remain here. Kills a return to the cache-blind
    predictor."""
    cid = _pair_city(conn, data_dir, grid="kartaview")
    monkeypatch.setattr(
        sched, "_prior_kartaview_spend", lambda c, city_id: 50_000 if city_id == cid else None
    )
    # The grid reuses a census promoted earlier today, so it too prices at 0
    # and launches; otherwise its own sweep would be skipped as unfinishable.
    _write_marker(db.resolve_city(conn, cid), "kartaview")
    ran = _install(monkeypatch, conn)
    cfg = _cfg(data_dir, ("gsv", "kartaview", "kartaview_streets"))
    city = db.resolve_city(conn, cid)
    assert sched.city_timeout_estimate_seconds(cfg, city, "kartaview_streets", conn) > (
        cfg.max_batch_hours * 3600
    ), "the fixture must be a city a cache-blind predictor defers"

    _night(monkeypatch, conn, cfg)

    assert _order(ran) == ["gsv", "kartaview", "kartaview_streets"]
    assert ran[-1].required is True


# ---------------------------------------------------------------------------
# The accounting
# ---------------------------------------------------------------------------


def test_exit_91_is_refused_not_failed(conn, monkeypatch, data_dir, caplog):
    """The cache entry was refused by the child's loader at launch (a torn
    part, a newer own checkpoint). Nothing was asked of the provider, so it is
    neither a failure nor an attempt: the walk keeps its clock and its
    failure count, the run count excludes it, and the night is healthy."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)
    before = _state(conn, cid, "mapillary_streets")

    def outcome(city, provider):
        if provider == "mapillary_streets":
            return CollectionOutcome(False, "exited 91", exit_code=NOT_CACHED_EXIT)
        return True

    ran = _install(monkeypatch, conn, outcome=outcome)
    rc = _night(monkeypatch, conn, _cfg(data_dir))

    assert _order(ran) == ["gsv", "mapillary", "mapillary_streets"]
    after = _state(conn, cid, "mapillary_streets")
    assert after["consecutive_failures"] == 0
    assert after["last_attempt_at"] == before["last_attempt_at"]
    assert after["last_success_at"] == before["last_success_at"]
    done = _done_line(caplog)
    assert ": 2/2 runs succeeded" in done
    assert "1 re-pair(s) not taken (census unusable at launch 1)" in done
    assert "STRANDED" not in done
    assert rc == 0
    assert _early_rows(conn) == []


def test_a_pulled_walk_launches_though_the_pool_and_its_budget_are_spent(
    conn, monkeypatch, data_dir, caplog
):
    """The grid's own spend empties the tile CDN's rolling pool, and the walk's
    daily budget was spent before the night began. Neither gate applies to a
    walk that spends nothing. Scoped to the gates: that it really spends
    nothing is the child's guarantee, pinned there."""
    caplog.set_level("INFO")
    _pair_city(conn, data_dir)
    spent_before = BUDGETS["mapillary_streets"] + 10
    db.add_api_usage(conn, TODAY, spent_before, "mapillary_streets")
    pool = spent_before + 1_000
    cfg = _cfg(data_dir, host_budgets={HOST_MAPILLARY_TILES: pool})

    def drain_the_pool(city, provider):
        if provider == "mapillary":
            # The grid's crawl takes whatever the pool has left.
            db.add_api_usage(conn, TODAY, 1_000, "mapillary")

    ran = _install(monkeypatch, conn, during=drain_the_pool, record_usage=False)

    _night(monkeypatch, conn, cfg)

    assert _order(ran) == ["gsv", "mapillary", "mapillary_streets"]
    done = _done_line(caplog)
    assert "deferred for budget" not in done
    assert "rolling-24h budget" not in done
    assert "1 walk(s) re-paired" in done


@pytest.mark.parametrize("how", ["failed", "busy"])
def test_a_failed_or_busy_pulled_walk_is_never_stranded(conn, monkeypatch, data_dir, caplog, how):
    """A pulled walk was not due: the city is no further from its next walk
    than it was before the night, so it is not stranded. A busy skip of a DUE
    walk whose grid landed is (issue #341), which is what the exclusion
    separates. A real failure is recorded, as today's attempt."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)

    def outcome(city, provider):
        if provider != "mapillary_streets":
            return True
        if how == "busy":
            return CollectionOutcome(
                False, "busy", exit_code=HOST_BUSY_EXIT_CODES[HOST_MAPILLARY_TILES]
            )
        return CollectionOutcome(False, "exited 1", exit_code=1)

    _install(monkeypatch, conn, outcome=outcome)
    _night(monkeypatch, conn, _cfg(data_dir))

    done = _done_line(caplog)
    assert "STRANDED" not in done
    if how == "failed":
        assert _state(conn, cid, "mapillary_streets")["consecutive_failures"] == 1
        assert "1 re-pair(s) failed" in done
        # Counted ONCE (review 2, S-A): a failure is not also "not taken".
        assert "not taken" not in done
    else:
        assert _state(conn, cid, "mapillary_streets")["consecutive_failures"] == 0
        assert f"1 re-pair(s) not taken ({sched.PULL_IN_MISSED_SKIPPED} 1)" in done


def test_the_pull_in_runs_through_two_lanes(conn, monkeypatch, data_dir):
    """At two lanes the walk still launches after its grid, still in required
    mode, and never beside another street child (affinity: the walk shares
    Overpass with gsv_streets and the tile CDN with its grid, and the
    streetwalks.json.gz writer ordering assumes one street child at a time)."""
    cid = _register(conn, "Lanes")
    for channel in ("gsv", "gsv_streets", "mapillary"):
        _seed(conn, cid, channel, DUE)
    _seed(conn, cid, "mapillary_streets", NOT_DUE)
    _freeze_network(data_dir, cid)
    live: set[str] = set()
    lock = threading.Lock()
    overlaps = []

    def during(city, provider):
        with lock:
            if provider in sched.CHANNEL_HOSTS and any(
                set(sched.CHANNEL_HOSTS[provider]) & set(sched.CHANNEL_HOSTS[other])
                for other in live
            ):
                overlaps.append((provider, sorted(live)))
            live.add(provider)
        time.sleep(0.02)
        with lock:
            live.discard(provider)

    ran = _install(monkeypatch, conn, record_usage=False, during=during)
    cfg = _cfg(
        data_dir,
        ("gsv", "gsv_streets", "mapillary", "mapillary_streets"),
        max_concurrent_channels=2,
    )

    assert _night(monkeypatch, conn, cfg) == 0

    order = _order(ran)
    assert sorted(order) == ["gsv", "gsv_streets", "mapillary", "mapillary_streets"]
    assert order.index("mapillary_streets") > order.index("mapillary")
    assert [r.required for r in ran if r.provider == "mapillary_streets"] == [True]
    assert overlaps == []
    assert [r[1] for r in _early_rows(conn)] == ["mapillary_streets"]


def test_a_pulled_walk_waits_for_a_street_child_in_flight(conn, monkeypatch, data_dir, caplog):
    """S3 of review 1: the pulled walk takes the affinity deferral like any
    channel. gsv_streets (Overpass) is held in flight past the moment the grid
    completes and pulls the walk, which also needs Overpass: the walk must wait
    for it. Kills exempting pulled walks from the affinity gate -- the walk
    would launch beside gsv_streets inside the hold window."""
    cid = _register(conn, "Affinity")
    for channel in ("gsv", "gsv_streets", "mapillary"):
        _seed(conn, cid, channel, DUE)
    _seed(conn, cid, "mapillary_streets", NOT_DUE)
    _freeze_network(data_dir, cid)
    live: set[str] = set()
    lock = threading.Lock()
    overlaps = []
    grid_done = threading.Event()
    walk_started = threading.Event()
    queued_in_flight = threading.Event()
    caplog.set_level("INFO")

    def during(city, provider):
        with lock:
            for other in live:
                if set(sched.CHANNEL_HOSTS[provider]) & set(sched.CHANNEL_HOSTS[other]):
                    overlaps.append((provider, other))
            live.add(provider)
        if provider == "mapillary_streets":
            walk_started.set()
        if provider == "gsv_streets":
            # Still talking to Overpass when the grid lands and the walk is
            # pulled; released early only if the walk (wrongly) starts. Wait
            # for the pull itself (its "queued" line), so a slow machine cannot
            # let the window expire before the walk is even queued -- which
            # would pass vacuously (review 2, Gemini 2).
            grid_done.wait(timeout=5.0)
            gate = threading.Event()
            for _ in range(500):
                if any("queued to launch" in r.getMessage() for r in list(caplog.records)):
                    queued_in_flight.set()
                    break
                gate.wait(0.01)
            walk_started.wait(timeout=0.5)
        with lock:
            live.discard(provider)
        if provider == "mapillary":
            grid_done.set()

    ran = _install(monkeypatch, conn, record_usage=False, during=during)
    cfg = _cfg(
        data_dir,
        ("gsv", "gsv_streets", "mapillary", "mapillary_streets"),
        max_concurrent_channels=2,
    )

    assert _night(monkeypatch, conn, cfg) == 0

    assert sorted(_order(ran)) == ["gsv", "gsv_streets", "mapillary", "mapillary_streets"]
    assert grid_done.is_set(), "the grid never completed while gsv_streets was in flight"
    assert queued_in_flight.is_set(), "the walk was not pulled while gsv_streets was in flight"
    assert overlaps == []


def _direct(cfg, conn, city, providers, **kwargs):
    kwargs.setdefault("blocked_hosts", sched.HostBreaker())
    return sched._run_city_channels(
        cfg,
        conn,
        city,
        TODAY,
        providers,
        busy_hosts=sched.Counter(),
        deferred_channels=sched.Counter(),
        deferred_host_budget=sched.Counter(),
        rejected_argv=sched.ArgvRejections(),
        deadline_deferred=sched.Counter(),
        ceiling_skipped=sched.Counter(),
        batch_deadline=None,
        **kwargs,
    )


def test_a_stop_after_the_grid_counts_the_pulled_walk_and_names_it_nowhere(
    conn, monkeypatch, data_dir, caplog
):
    """S4 of review 1: a stop requested while the grid runs leaves the pulled
    walk un-launched. It was never owed tonight, so it is counted `stopped`
    and logged on its own line -- never named among the declined DUE channels.
    Kills deleting the block that drops pulled walks from `pending`."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)
    city = db.resolve_city(conn, cid)
    stop = threading.Event()
    ran = _install(monkeypatch, conn, during=lambda c, p: stop.set() if p == "mapillary" else None)
    pull_in = sched.WalkPullIns(channels=frozenset(("gsv", "mapillary", "mapillary_streets")))

    _direct(_cfg(data_dir), conn, city, ["gsv", "mapillary"], stop_requested=stop, pull_in=pull_in)

    assert _order(ran) == ["gsv", "mapillary"]
    assert pull_in.missed == {"stopped": 1}
    declined = [r.message for r in caplog.records if "stop requested" in r.message]
    assert not any("mapillary_streets" in m for m in declined)
    assert any("mapillary_streets" in r.message and "stop" in r.message for r in caplog.records), (
        "the un-launched pulled walk gets a line of its own"
    )


def test_a_pulled_walk_skipped_by_the_breaker_is_counted(conn, monkeypatch, data_dir):
    """Review 1 nit: a pulled walk the launch skips for its host (here the
    tile CDN, latched while the grid ran) is counted, not silently dropped."""
    cid = _pair_city(conn, data_dir)
    city = db.resolve_city(conn, cid)
    breaker = sched.HostBreaker()
    ran = _install(
        monkeypatch,
        conn,
        during=lambda c, p: breaker.add(HOST_MAPILLARY_TILES) if p == "mapillary" else None,
    )
    pull_in = sched.WalkPullIns(channels=frozenset(("gsv", "mapillary", "mapillary_streets")))

    _direct(
        _cfg(data_dir),
        conn,
        city,
        ["gsv", "mapillary"],
        blocked_hosts=breaker,
        stop_requested=None,
        pull_in=pull_in,
    )

    assert _order(ran) == ["gsv", "mapillary"]
    assert sum(pull_in.missed.values()) == 1, "the skipped pulled walk was not counted"
    assert pull_in.missed == {sched.PULL_IN_MISSED_SKIPPED: 1}
    assert pull_in.repaired == {} and pull_in.failed == 0


def test_exit_91_from_a_channel_that_was_not_pulled_is_an_error(
    conn, monkeypatch, data_dir, caplog
):
    """Review 1 nit: only a pulled walk passes the flag, so a 91 from anything
    else is a leak. Still amnestied (keyed on the code), but logged at ERROR."""
    cid = _pair_city(conn, data_dir, walk_days=DUE)

    def outcome(city, provider):
        if provider == "mapillary_streets":
            return CollectionOutcome(False, "not cached", exit_code=NOT_CACHED_EXIT)
        return True

    _install(monkeypatch, conn, outcome=outcome)
    _night(monkeypatch, conn, _cfg(data_dir))

    assert _state(conn, cid, "mapillary_streets")["consecutive_failures"] == 0
    errors = [r for r in caplog.records if r.levelname == "ERROR" and "91" in r.message]
    assert any("mapillary_streets" in r.message for r in errors)


def test_other_callers_never_pull(conn, monkeypatch, data_dir):
    """`assess-city`, the stranded-walk retry and the fill call
    `_run_city_channels` without a pull-in; nothing beyond their list runs."""
    cid = _pair_city(conn, data_dir)
    ran = _install(monkeypatch, conn)
    city = db.resolve_city(conn, cid)

    sched._run_city_channels(
        _cfg(data_dir),
        conn,
        city,
        TODAY,
        ["gsv", "mapillary"],
        blocked_hosts=sched.HostBreaker(),
        busy_hosts=sched.Counter(),
        deferred_channels=sched.Counter(),
        deferred_host_budget=sched.Counter(),
        rejected_argv=sched.ArgvRejections(),
        deadline_deferred=sched.Counter(),
        ceiling_skipped=sched.Counter(),
        batch_deadline=None,
        stop_requested=None,
    )

    assert _order(ran) == ["gsv", "mapillary"]


def test_a_pulled_walk_takes_no_city_slot(conn, monkeypatch, data_dir, caplog):
    """N cities that each pull their walk, under a cap of N: all N run whole.
    The city is already on the slate; its walk adds runs, not cities."""
    caplog.set_level("INFO")
    cids = [_pair_city(conn, data_dir, f"City{i}") for i in range(3)]
    ran = _install(monkeypatch, conn)

    _night(monkeypatch, conn, _cfg(data_dir, max_cities_per_day=3))

    for cid in cids:
        assert _order(ran, cid) == ["gsv", "mapillary", "mapillary_streets"]
    done = _done_line(caplog)
    assert "9/9 runs succeeded across 3 cities" in done
    assert "3 walk(s) re-paired with their grid run for 0 requests (mapillary_streets 3)" in done


def test_the_fill_does_not_rerun_a_pulled_walk(conn, monkeypatch, data_dir):
    """With the fill on, a city the due phase ran is on tonight's date on every
    channel once its walk is pulled, so the fill has nothing to re-align and
    the walk runs exactly once -- the pulled launch."""
    cid = _pair_city(conn, data_dir)
    ran = _install(monkeypatch, conn)

    _night(monkeypatch, conn, _cfg(data_dir, fill_min_days=30))

    walks = [r for r in ran if r.city_id == cid and r.provider == "mapillary_streets"]
    assert [w.required for w in walks] == [True]


def test_the_unpaired_count_falls_after_a_night(conn, monkeypatch, data_dir, caplog):
    """The issue's success measure: the night report's `walk_clock_unpaired`."""
    from scripts.mapillary_night_report import mapillary_only_due

    caplog.set_level("INFO")
    _pair_city(conn, data_dir)
    cfg = _cfg(data_dir)
    assert mapillary_only_due(conn, cfg, TODAY)["walk_clock_unpaired"] == 1
    _install(monkeypatch, conn)

    _night(monkeypatch, conn, cfg)

    assert mapillary_only_due(conn, cfg, TODAY)["walk_clock_unpaired"] == 0
    assert "; 1 walk(s) re-paired with their grid run for 0 requests" in _done_line(caplog)


def test_the_dry_run_names_the_walks_it_would_re_pair(conn, monkeypatch, data_dir, capsys):
    cid = _pair_city(conn, data_dir)
    other = _pair_city(conn, data_dir, "Unfrozen", freeze=False)
    _patch_night(monkeypatch, conn)

    assert sched.cmd_run_due(_cfg(data_dir), dry_run=True, today=TODAY) == 0

    lines = capsys.readouterr().out.splitlines()
    repair = [ln for ln in lines if "re-pair" in ln.lower()]
    assert any(cid in ln and "mapillary_streets" in ln for ln in repair)
    assert not any(other in ln for ln in repair), "an unfrozen network is never pulled"
    assert _early_rows(conn) == []


@pytest.mark.parametrize(
    "started_at, failed, reason",
    [
        ("2026-09-30T09:00:00+00:00", [], NOT_NEWER),
        ("2026-09-30T11:00:00+00:00", [[2620, 5850]], "own census has holes"),
        # Both conditions: the holes are the reason counted. Kills asking
        # not-newer first.
        ("2026-09-30T09:00:00+00:00", [[2620, 5850]], "own census has holes"),
        # The positive control: a census begun after the walk's success.
        ("2026-09-30T11:00:00+00:00", [], None),
    ],
    ids=["not-newer", "own-holes", "both", "newer"],
)
def test_the_dry_run_agrees_with_the_night_on_a_census_already_on_hand(
    conn, monkeypatch, data_dir, capsys, caplog, started_at, failed, reason
):
    """R1 and N2 of review 2 of the merge round: the grid is priced at 0 off
    the walk's own entry, so the preview holds the marker the walk's launch
    will judge, and must name the same decline the night counts."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)
    _set_state(conn, cid, "mapillary_streets", last_success_at="2026-09-30T10:00:00+00:00")
    _write_marker(
        db.resolve_city(conn, cid),
        "mapillary",
        fetched_by="mapillary_streets",
        started_at=started_at,
        failed=failed,
    )
    _patch_night(monkeypatch, conn)

    assert sched.cmd_run_due(_cfg(data_dir), dry_run=True, today=TODAY) == 0

    out = capsys.readouterr().out
    assert "cached census from mapillary_streets" in out
    promised = "re-pair with mapillary if its census lands" in out
    ran = _install(monkeypatch, conn, stamp=False)
    assert _night(monkeypatch, conn, _cfg(data_dir)) == 0
    if reason is None:
        assert promised and "not re-paired" not in out
        assert _order(ran) == ["gsv", "mapillary", "mapillary_streets"]
        return
    assert not promised
    assert f"not re-paired with mapillary: {reason} (last 2026-09-30; #496)" in out
    assert _order(ran) == ["gsv", "mapillary"]
    assert f"1 re-pair(s) not taken ({reason} 1)" in _done_line(caplog)


def test_the_dry_run_names_no_walk_outside_the_runs_channel_set(
    conn, monkeypatch, data_dir, capsys
):
    """S5 of review 1: a filtered preview (`--provider gsv,mapillary`) names no
    re-pair, as the night it previews pulls none. Kills passing every channel
    to `_pull_in_static` in the preview."""
    _pair_city(conn, data_dir)
    _patch_night(monkeypatch, conn)

    sched.cmd_run_due(
        _cfg(data_dir), dry_run=True, today=TODAY, requested_providers=["gsv", "mapillary"]
    )

    assert not [ln for ln in capsys.readouterr().out.splitlines() if "re-pair" in ln.lower()]


@pytest.mark.parametrize(
    "arm, shown",
    [
        # The channel budget is spent: the grid is deferred under the launch floor.
        ("spent", "deferred"),
        # The tile CDN rests today (TODAY is a Thursday): the grid is held.
        ("rest", "HELD"),
        # A 40 km grid with 10 requests of budget left: launched CAPPED, so its
        # crawl pauses and no census is promoted tonight.
        ("capped", "capped"),
        # KartaView's night allowance is spent by an earlier city: the grid is
        # HELD at the hold check, with the first city as the positive control.
        # The post-plan fallthrough HELD (#477, defensive since #508) is
        # pinned in tests/test_kartaview_night_allowance.py.
        ("allowance", "HELD (night allowance spent)"),
    ],
)
def test_the_dry_run_names_no_re_pair_for_a_grid_it_shows_will_not_finish(
    conn, monkeypatch, data_dir, capsys, arm, shown
):
    """S6 of review 1, on all three arms (review 2, S-B): a grid the preview
    shows as skipped, held or capped lands no census, so no walk can be
    re-paired with it. Naming one anyway contradicts the preview's own line."""
    overrides = {}
    if arm == "allowance":
        first = _pair_city(conn, data_dir, "First", grid="kartaview")
        cid = _pair_city(conn, data_dir, "Second", grid="kartaview")
        overrides["host_night_minutes"] = {HOST_KARTAVIEW: 0.01}
        channels = ("gsv", "kartaview", "kartaview_streets")
    else:
        cid = _pair_city(conn, data_dir, size=40_000 if arm == "capped" else 1000)
        channels = ("gsv", "mapillary", "mapillary_streets")
    grid_name = channels[1]
    if arm == "spent":
        db.add_api_usage(conn, TODAY, BUDGETS["mapillary"], "mapillary")
    elif arm == "capped":
        db.add_api_usage(conn, TODAY, BUDGETS["mapillary"] - 10, "mapillary")
    elif arm == "rest":
        assert TODAY.strftime("%a") == "Thu"
        overrides["host_rest_weekdays"] = {HOST_MAPILLARY_TILES: ("Thu",)}
    _patch_night(monkeypatch, conn)

    sched.cmd_run_due(_cfg(data_dir, channels, **overrides), dry_run=True, today=TODAY)

    lines = capsys.readouterr().out.splitlines()
    grid = [ln for ln in lines if cid in ln and f" {grid_name} " in ln]
    assert grid and shown in grid[0], f"the grid row shows the {arm} arm: {grid}"
    repair = [ln for ln in lines if "re-pair" in ln.lower()]
    if arm == "allowance":
        # The positive control on the same night: the first city's grid runs
        # in full, so its walk IS named.
        assert [first in ln for ln in repair] == [True], repair
    else:
        assert not repair


# ---------------------------------------------------------------------------
# Beside the crawl holds (issue #508)
# ---------------------------------------------------------------------------


@pytest.fixture
def cp_dir(tmp_path, monkeypatch):
    path = tmp_path / "checkpoints"
    monkeypatch.setenv("STREETSCAPE_CHECKPOINT_DIR", str(path))
    return path


def _checkpoint(conn, cid, channel, *, days_ago=20):
    """A real paused checkpoint for the pair, 3 of 9 tiles; returns its path.

    A walk's store carries its network type in the path, a grid run's does not.
    """
    city = db.resolve_city(conn, cid)
    variant = "drive" if sched.is_street_channel(channel) else None
    path = checkpoint_path_for(city.city_id, frozen_bbox(city), channel, variant)
    os.makedirs(path)
    with open(os.path.join(path, "state.json"), "w", encoding="utf-8") as fh:
        json.dump(
            {
                "tile_count": 9,
                "done_tiles": [[x, 0, 1] for x in range(3)],
                "created_at": _stamp(days_ago),
            },
            fh,
        )
    return path


def _pair_state(conn, cid, channel):
    """The pair's row less `day_of_cycle`, which every night re-assigns."""
    row = dict(_state(conn, cid, channel))
    del row["day_of_cycle"]
    return row


def _set_state(conn, cid, channel, **columns):
    sets = ", ".join(f"{c} = ?" for c in columns)
    conn.execute(
        f"UPDATE schedule_state SET {sets} WHERE city_id = ? AND provider = ?",
        (*columns.values(), cid, channel),
    )
    conn.commit()


@pytest.mark.parametrize("walk_days", [NOT_DUE, DUE], ids=["clock-not-due", "clock-past-due"])
@pytest.mark.parametrize("reason", db.CRAWL_HOLD_REASONS)
def test_a_held_walk_is_never_pulled(
    conn, monkeypatch, data_dir, cp_dir, caplog, reason, walk_days
):
    """A HELD walk (#508) recorded no failure, so the failing check does not see
    it, and it prices at 0 behind its grid's fresh census, so the launch plan's
    hold arm (est > 0) does not either. Pulled, its success would clear the hold
    and the alert stamp with no operator involved. A hold is released by
    `reset-failures` alone. Past due is the usual shape: the hold is what keeps
    the pair off the due list. Kills dropping the hold check from
    `_pull_in_static`."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir, walk_days=walk_days)
    path = _checkpoint(conn, cid, "mapillary_streets")
    _set_state(
        conn,
        cid,
        "mapillary_streets",
        crawl_hold=reason,
        stalled_pauses=3,
        quarantine_alerted_at=_stamp(2),
    )
    before = _pair_state(conn, cid, "mapillary_streets")
    ran = _install(monkeypatch, conn)

    assert _night(monkeypatch, conn, _cfg(data_dir)) == 0

    assert _order(ran) == ["gsv", "mapillary"]
    assert _pair_state(conn, cid, "mapillary_streets") == before
    assert os.path.isdir(path), "the held checkpoint is kept"
    done = _done_line(caplog)
    assert "1 re-pair(s) not taken (crawl held 1)" in done
    assert "quarantined: 1 (mapillary_streets 1, 1 held)" in done
    assert any(
        f"reset-failures {cid} --channel mapillary_streets" in r.message for r in caplog.records
    ), "the decline names its release"


def test_the_dry_run_names_no_re_pair_for_a_held_walk(conn, monkeypatch, data_dir, capsys):
    """The preview reads the same static rule, so it promises no launch the
    night refuses. Kills checking the hold on the launch path alone."""
    cid = _pair_city(conn, data_dir)
    _set_state(conn, cid, "mapillary_streets", crawl_hold=db.CRAWL_HOLD_STALLED)
    _patch_night(monkeypatch, conn)

    sched.cmd_run_due(_cfg(data_dir), dry_run=True, today=TODAY)

    out = capsys.readouterr().out
    assert f"  {cid}" in out
    assert "re-pair" not in out.lower()


def test_a_quarantined_walk_is_never_pulled(conn, monkeypatch, data_dir, caplog):
    """At the failure cap the pair is quarantined and its alert already sent: a
    pull would clear both with one success. Kills dropping the failing check."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)
    cfg = _cfg(data_dir)
    _set_state(
        conn,
        cid,
        "mapillary_streets",
        consecutive_failures=cfg.max_consecutive_failures,
        quarantine_alerted_at=_stamp(2),
    )
    before = _pair_state(conn, cid, "mapillary_streets")
    ran = _install(monkeypatch, conn)

    _night(monkeypatch, conn, cfg)

    assert _order(ran) == ["gsv", "mapillary"]
    assert _pair_state(conn, cid, "mapillary_streets") == before
    assert "1 re-pair(s) not taken (failing 1)" in _done_line(caplog)


@pytest.mark.parametrize("how", ["already-held", "held-at-launch"])
def test_a_held_grid_pulls_nothing(conn, monkeypatch, data_dir, cp_dir, caplog, how):
    """Only a grid SUCCESS pulls. A held grid is off the due list, and one the
    launch plan holds tonight (its checkpoint predates its last success) never
    runs. Kills pulling on any grid the city loop passes rather than on a
    success."""
    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)
    _checkpoint(conn, cid, "mapillary", days_ago=DUE + 5)
    if how == "already-held":
        _set_state(conn, cid, "mapillary", crawl_hold=db.CRAWL_HOLD_SUPERSEDED)
    ran = _install(monkeypatch, conn)

    _night(monkeypatch, conn, _cfg(data_dir))

    assert _order(ran) == ["gsv"]
    assert _state(conn, cid, "mapillary")["crawl_hold"] == db.CRAWL_HOLD_SUPERSEDED
    assert "re-pair" not in _done_line(caplog)


@pytest.mark.parametrize(
    "how, stalls, held",
    [
        # Not a launch: the pull was declined before the child.
        ("no-marker", 2, None),
        # Launched and refused with nothing asked: 91 is not a pause.
        ("exit-91", 2, None),
        # A success clears the count, as any success does.
        ("success", 0, None),
        # A pause that committed nothing counts, as any launch's does (#508),
        # and the third one holds the pair.
        ("paused-no-unit", 3, db.CRAWL_HOLD_STALLED),
        # A pause that committed a unit clears it.
        ("paused-one-unit", 0, None),
    ],
)
def test_a_pull_moves_the_stall_count_only_as_a_launch_does(
    conn, monkeypatch, data_dir, cp_dir, caplog, how, stalls, held
):
    """`stalled_pauses` counts LAUNCHES that paused. A declined pull and an exit
    91 leave it alone; a launch through the pull counts like any other. Required
    mode never crawls, so the pause arms are defensive: they pin that the pulled
    launch hands its pre-launch checkpoint to the same comparison. Kills
    counting a stall on 91, and exempting pulled walks from the pause branch."""
    from tests.test_crawl_holds import _advance

    caplog.set_level("INFO")
    cid = _pair_city(conn, data_dir)
    path = _checkpoint(conn, cid, "mapillary_streets")
    _set_state(conn, cid, "mapillary_streets", stalled_pauses=2)

    def outcome(city, provider):
        if provider != "mapillary_streets" or how == "success":
            return True
        if how == "exit-91":
            return CollectionOutcome(False, "exited 91", exit_code=NOT_CACHED_EXIT)
        if how == "paused-one-unit":
            _advance(path)
        return CollectionOutcome(False, "paused", exit_code=SWEEP_INCOMPLETE_EXIT_CODE)

    ran = _install(monkeypatch, conn, outcome=outcome, stamp=how != "no-marker")

    _night(monkeypatch, conn, _cfg(data_dir))

    assert ("mapillary_streets" in _order(ran)) is (how != "no-marker")
    state = _state(conn, cid, "mapillary_streets")
    assert (state["stalled_pauses"], state["crawl_hold"]) == (stalls, held)
    assert state["consecutive_failures"] == 0


# ---------------------------------------------------------------------------
# The argv hop
# ---------------------------------------------------------------------------


def test_the_real_run_one_city_puts_the_flag_in_argv(conn, monkeypatch, data_dir):
    """The middle hop, `_run_one_city`, with only the subprocess stubbed."""
    cid = _pair_city(conn, data_dir)
    city = db.resolve_city(conn, cid)
    cmds = []

    def fake_subprocess(cfg, cmd, timeout_s, city, provider, today):
        cmds.append(cmd)
        return CollectionOutcome(True)

    monkeypatch.setattr(sched, "_run_collection_subprocess", fake_subprocess)
    cfg = _cfg(data_dir)
    for required in (True, False):
        sched._run_one_city(
            cfg,
            city,
            TODAY,
            "mapillary_streets",
            connection_limit=5,
            daily_budget=100,
            timeout_s=900,
            estimated_requests=0,
            **({"require_cached_census": True} if required else {}),
        )
    assert ("--require-cached-census" in cmds[0]) is True
    assert ("--require-cached-census" in cmds[1]) is False


@pytest.mark.parametrize("walk", sorted(PAIRS.values()))
def test_the_walk_argv_carries_the_flag_only_when_asked(conn, data_dir, walk):
    cid = _register(conn, "Argv")
    city = db.resolve_city(conn, cid)
    cfg = _cfg(data_dir, ("gsv", walk))
    asked = sched._street_collect_cmd(cfg, city, TODAY, walk, 5, 100, require_cached_census=True)
    plain = sched._street_collect_cmd(cfg, city, TODAY, walk, 5, 100)
    assert "--require-cached-census" in asked
    assert asked.index("--require-cached-census") < asked.index("--"), "a flag, not the city"
    assert "--require-cached-census" not in plain
