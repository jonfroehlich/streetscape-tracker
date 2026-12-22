"""scripts/pool_carryover_replay.py: the #497 Step A replay (read-only).

No production log has been pulled for this script, so EVERY log line here is
written in the scheduler's own format -- the f-string each names in
``streetscape_metadata_tracker/scheduler.py`` -- with values the scheduler can
produce. ``test_the_fixture_deferral_line_is_what_the_scheduler_writes``
rebuilds the host clause through the scheduler's own ``HostWindow.clause`` so a
reworded clause breaks this file rather than the parser silently matching
nothing on prod.

The replay arithmetic is checked against totals computed BY HAND in each
test's docstring, never by calling the replay a second time.
"""

import glob
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from scripts import pool_carryover_replay as replay
from streetscape_metadata_tracker import db
from streetscape_metadata_tracker.download_common import HOST_MAPILLARY_TILES
from streetscape_metadata_tracker.scheduler import (
    _STOP_REASON_ERROR,
    _STOP_REASON_SIGTERM,
    HostWindow,
    estimate_requests,
)

LABEL = "Mapillary's tile CDN (tiles.mapillary.com)"
PREFIX = " - streetscape_scheduler - INFO - "


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def line(stamp: str, message: str) -> str:
    """``stamp`` is the handler's asctime, ``YYYY-MM-DD HH:MM:SS,mmm``."""
    return f"{stamp}{PREFIX}{message}"


def resumable_deferral(city, channel, left, used, budget, since):
    """scheduler._run_city_channels' resumable arm:
    ``f"{city.city_id} [{provider}]: deferred — {plan.message}"``, where the
    floor skip's message is ``f"{request_cap:,} requests left in {host_clause}
    is under the {floor} needed to {floor_buys}; skipping (resumes tomorrow)."``.
    """
    return (
        f"{city} [{channel}]: deferred — {left:,} requests left in the rolling-24h budget of "
        f"{LABEL} ({used:,} of {budget:,} used since {since} UTC) is under the 5 needed to "
        f"commit a single tile; skipping (resumes tomorrow)."
    )


def sibling_deferral(city, channel, sibling):
    """scheduler._sweep_launch_plan's _SWEEP_SKIP_SIBLING message, logged as
    ``f"{city.city_id} [{provider}]: {plan.message}"``."""
    return (
        f"{city} [{channel}]: deferring — {sibling} has an in-flight checkpoint over the same "
        f"frozen bbox, and sweeping it twice would spend ~40 requests against the same host "
        f"for a census the cache will hand this walk for free once that sweep completes "
        f"(#290). Not a failure; it stays due."
    )


START = "120 cities due on 2026-12-04; processing up to 80 within daily budgets of 1,500 mapillary, 1,750 mapillary_streets requests; max_concurrent_channels=2"  # noqa: E501
RETRY = "End-of-night retry of 1 stranded walk(s) (issue #380)"
FILL = (
    "Fill: 3 cities are fill-eligible (every member channel not run tonight is >= 30 d old "
    "and not yet due, with no failure since); admitting cities the due phase partly ran "
    "first, then stalest-first, misaligned first among equals, while every channel fits"
)


def done(day, cities=5, rest=""):
    return f"Done: run-due {day}: 10/10 runs succeeded across {cities} cities in 1.00 h{rest}"


def night_1204(city_a="city-a", city_b="city-b", stopped=""):
    """The night every replay test reads: two pool deferrals, a sibling skip,
    the #380 retry, the fill (with a fill-phase deferral) and the Done line.

    The ``used`` figures agree with ``LEDGER_ROWS``: at 10:10:00.123 and at
    10:20:00.456 the window holds r2 + r3 + r4 + t1 = 40 + 20 + 10 + 28 = 98.
    """
    return [
        line("2026-12-04 10:00:05,000", START),
        line(
            "2026-12-04 10:10:00,123",
            resumable_deferral(city_a, "mapillary", 2, 98, 100, "2026-12-03 10:10"),
        ),
        line(
            "2026-12-04 10:20:00,456",
            resumable_deferral(city_b, "mapillary", 2, 98, 100, "2026-12-03 10:20"),
        ),
        line(
            "2026-12-04 10:22:00,000", sibling_deferral("city-c", "mapillary_streets", "mapillary")
        ),
        line(
            "2026-12-04 10:23:00,000",
            "city-d [gsv]: deferring — needs ~300 min and 200 min remain before the batch "
            "deadline; a clamped launch would be killed at the deadline and counted as a "
            "failure (#373). Not a failure; it stays due.",
        ),
        line("2026-12-04 10:25:00,000", RETRY),
        line("2026-12-04 10:30:00,000", "city-e [gsv_streets]: launching"),
        line("2026-12-04 10:45:00,000", FILL),
        line(
            "2026-12-04 10:50:00,000",
            resumable_deferral("city-f", "mapillary", 1, 99, 100, "2026-12-03 10:50"),
        ),
        line(
            "2026-12-04 11:00:00,000",
            done(
                "2026-12-04",
                rest=f"; 3 deferred for the rolling-24h budget of {LABEL}{stopped}",
            ),
        ),
    ]


def night_1203():
    """The night BEFORE: no pool deferral, then the lines ``_finish_batch``
    logs after ``Done:`` (scheduler._finish_batch's own literals). They open
    12-04's segment, ahead of its start line, exactly as on prod (issue #497
    review 1, B1)."""
    return [
        line("2026-12-03 10:00:05,000", START.replace("2026-12-04", "2026-12-03")),
        line("2026-12-03 10:10:00,000", "city-z [gsv]: launching"),
        line("2026-12-03 10:59:00,000", done("2026-12-03")),
        line("2026-12-03 10:59:01,000", "Regenerating aggregate cities.json.gz"),
        line("2026-12-03 10:59:30,000", "Regenerating driving_plan.json.gz"),
        line("2026-12-03 10:59:31,000", "Pruned 2 expired cached census(es)"),
        line("2026-12-03 10:59:32,000", "Pruned 4 host_usage row(s) older than 30 days"),
    ]


# The previous night (12-03) and tonight's one Mapillary crawl before the
# deferrals. Releases are one second past recorded_at + 24 h.
LEDGER_ROWS = [
    (utc("2026-12-03 10:00:00"), 30),  # r1 -- already out of every window below
    (utc("2026-12-03 10:30:00"), 40),  # r2 -- frees at 12-04 10:30:01
    (utc("2026-12-03 11:00:00"), 20),  # r3 -- frees at 12-04 11:00:01
    (utc("2026-12-03 12:00:00"), 10),  # r4 -- frees at 12-04 12:00:01
    (utc("2026-12-04 10:05:00"), 28),  # t1 -- tonight
]


# ── log-line parsers ──────────────────────────────────────────────────────


def test_the_fixture_deferral_line_is_what_the_scheduler_writes():
    """The fixture's host clause is HostWindow.clause() character for character."""
    clause = HostWindow(HOST_MAPILLARY_TILES, 98, 100, utc("2026-12-03 10:10:00"), 98).clause()
    assert clause in resumable_deferral("city-a", "mapillary", 2, 98, 100, "2026-12-03 10:10")


def test_a_resumable_pool_deferral_parses_with_its_logged_window():
    at, message = replay.parse_line(
        line(
            "2026-12-04 10:10:00,123",
            resumable_deferral("city-a", "mapillary", 2, 1198, 1200, "2026-12-03 10:10"),
        ),
        UTC,
    )
    assert at == utc("2026-12-04 10:10:00.123")
    d = replay.parse_pool_deferral(message, at)
    assert (d.city, d.channel, d.arm) == ("city-a", "mapillary", "resumable")
    assert (d.request_cap, d.used, d.budget, d.est) == (2, 1198, 1200, None)
    assert d.window_start == utc("2026-12-03 10:10:00")


def test_a_non_resumable_pool_deferral_parses_with_its_estimate():
    """scheduler._run_city_channels' non-resumable arm:
    ``f"{city.city_id} [{provider}] (~{est:,} req): deferred — {remainder.host_clause()}."``."""
    message = (
        f"city-c [mapillary_streets] (~1,234 req): deferred — the rolling-24h budget of "
        f"{LABEL} (1,150 of 1,200 used since 2026-12-03 09:41 UTC)."
    )
    d = replay.parse_pool_deferral(message, utc("2026-12-04 09:41:30"))
    assert (d.city, d.channel, d.arm) == ("city-c", "mapillary_streets", "non_resumable")
    assert (d.est, d.used, d.budget, d.request_cap) == (1234, 1150, 1200, None)


def test_a_sibling_skip_a_deadline_skip_and_another_hosts_deferral_are_not_pool_deferrals():
    at = utc("2026-12-04 10:22:00")
    sibling = sibling_deferral("city-c", "mapillary_streets", "mapillary")
    assert replay.parse_pool_deferral(sibling, at) is None
    s = replay.parse_sibling_deferral(sibling, at)
    assert (s.city, s.channel, s.sibling) == ("city-c", "mapillary_streets", "mapillary")

    deadline = "city-d [gsv]: deferring — needs ~300 min and 200 min remain before the batch"
    assert replay.parse_pool_deferral(deadline, at) is None
    assert replay.parse_sibling_deferral(deadline, at) is None

    panoramax = (
        "city-g [panoramax]: deferred — 3 requests left in the rolling-24h budget of the "
        "Panoramax meta-catalog (api.panoramax.xyz) (997 of 1,000 used since 2026-12-03 "
        "10:22 UTC) is under the 5 needed to commit a single tile; skipping (resumes tomorrow)."
    )
    assert replay.parse_pool_deferral(panoramax, at) is None


def test_log_times_are_converted_from_the_hosts_zone_and_checked_against_the_window():
    """02:10 PST is 10:10 UTC, which is 24 h after the line's own window start;
    read as UTC the same line is 8 h off, and the clock check says so."""
    raw = line(
        "2026-12-04 02:10:00,123",
        resumable_deferral("city-a", "mapillary", 2, 98, 100, "2026-12-03 10:10"),
    )
    la = replay.ZoneInfo("America/Los_Angeles")
    at, message = replay.parse_line(raw, la)
    assert at == utc("2026-12-04 10:10:00.123")
    assert replay.clock_agrees(replay.parse_pool_deferral(message, at))

    at_wrong, message = replay.parse_line(raw, UTC)
    assert not replay.clock_agrees(replay.parse_pool_deferral(message, at_wrong))


# ── the bound-from-next-line rule ─────────────────────────────────────────


def test_the_loop_end_and_the_retry_end_are_upper_bounds_from_the_next_line():
    ev = replay.night_events(night_1204(), UTC)

    assert [(d.city, d.channel) for d in ev.pool_deferrals] == [
        ("city-a", "mapillary"),
        ("city-b", "mapillary"),
    ]
    assert [(s.city, s.channel) for s in ev.sibling_deferrals] == [("city-c", "mapillary_streets")]
    # The fill's own deferral is after the retry's bound: it is the fill's,
    # never a due-phase deferral the pass would re-offer.
    assert [d.city for d in ev.fill_pool_deferrals] == ["city-f"]
    assert ev.done_line_pool_deferred == 3

    assert ev.start_at == utc("2026-12-04 10:00:05")
    assert ev.loop_end.upper_at == utc("2026-12-04 10:25:00")
    assert ev.loop_end.upper_from == "End-of-night retry"
    # The last line only the loop writes: city-d's deadline skip, not the
    # last pool deferral (S4).
    assert ev.loop_end.lower_at == utc("2026-12-04 10:23:00")
    assert ev.retry_ran and ev.retry_walks == 1
    assert ev.retry_end.upper_at == utc("2026-12-04 10:45:00")
    assert ev.retry_end.upper_from == "Fill:"
    # city-e's line inside the retry, not the retry's start line.
    assert ev.retry_end.lower_at == utc("2026-12-04 10:30:00")


@pytest.mark.parametrize(
    "marker, label",
    [
        (FILL, "Fill:"),
        ("Stopped early: city cap reached (80)", "Stopped early:"),
        (done("2026-12-04"), "Done:"),
    ],
)
def test_without_a_retry_the_first_fill_stopped_or_done_line_bounds_both_ends(marker, label):
    lines = [
        line("2026-12-04 10:00:05,000", START),
        line(
            "2026-12-04 10:10:00,123",
            resumable_deferral("city-a", "mapillary", 2, 98, 100, "2026-12-03 10:10"),
        ),
        line("2026-12-04 10:40:00,000", marker),
        line("2026-12-04 10:50:00,000", "Regenerating aggregate cities.json.gz"),
    ]
    if label != "Done:":
        lines.insert(3, line("2026-12-04 10:49:00,000", done("2026-12-04")))
    ev = replay.night_events(lines, UTC)
    assert not ev.retry_ran
    assert ev.loop_end.upper_at == ev.retry_end.upper_at == utc("2026-12-04 10:40:00")
    assert ev.loop_end.upper_from == ev.retry_end.upper_from == label
    assert ev.retry_end.lower_at == utc("2026-12-04 10:10:00.123")


# ── the ledger and the replay ─────────────────────────────────────────────


def test_the_rolling_window_counts_a_row_at_exactly_24_hours():
    """get_host_usage is INCLUSIVE at now - 24 h; a microsecond earlier is out,
    and a row past the cutoff has not happened yet in the replay."""
    ledger = replay.Ledger(
        [
            (utc("2026-12-03 10:44:59.999999"), 5),
            (utc("2026-12-03 10:45:00"), 7),
            (utc("2026-12-04 10:50:00"), 11),
        ]
    )
    at = utc("2026-12-04 10:45:00")
    assert ledger.used(at) == 7
    assert ledger.used(utc("2026-12-04 11:00:00"), cutoff=at) == 0
    assert ledger.used(utc("2026-12-04 11:00:00")) == 11


def test_each_row_is_released_one_second_past_its_own_24_hours():
    """Each release is ITS OWN row's recorded_at + 24 h + 1 s, inside (after,
    until], and a row stamped past the cutoff (the fill's, or later) never
    releases inside the replay."""
    ledger = replay.Ledger(LEDGER_ROWS)
    cutoff = utc("2026-12-04 10:45:00")
    assert ledger.releases(utc("2026-12-03 23:00:00"), utc("2026-12-04 12:00:01"), cutoff) == [
        utc("2026-12-04 10:00:01"),
        utc("2026-12-04 10:30:01"),
        utc("2026-12-04 11:00:01"),
        utc("2026-12-04 12:00:01"),
    ]
    assert ledger.releases(utc("2026-12-04 10:30:01"), utc("2026-12-04 12:00:00"), cutoff) == [
        utc("2026-12-04 11:00:01")
    ]
    later = (utc("2026-12-04 12:00:01"), utc("2026-12-06 00:00:00"))
    assert ledger.releases(*later, utc("2026-12-04 10:04:59")) == []
    assert ledger.releases(*later, utc("2026-12-04 10:05:00")) == [utc("2026-12-05 10:05:01")]


def test_a_row_at_exactly_24_hours_still_holds_the_room_in_a_replay():
    """Room 100 - 96 = 4, under the floor of 5: nothing is served. Counting the
    window exclusively would free the row and serve the whole 10."""
    ledger = replay.Ledger([(utc("2026-12-03 10:45:00"), 96)])
    result = replay.replay_pass(
        ledger,
        [replay.Entry("city-a", "mapillary", 10)],
        end_at=utc("2026-12-04 10:45:00"),
        cutoff=utc("2026-12-04 10:45:00"),
        wait_min=0,
        budget=100,
        floor=5,
        pace_per_min=40,
        deadline_at=utc("2026-12-04 22:00:00"),
    )
    assert result.served == 0


def _pass(end, wait, deadline="2026-12-04 22:00:05", entries=None):
    return replay.replay_pass(
        replay.Ledger(LEDGER_ROWS),
        entries
        or [replay.Entry("city-a", "mapillary", 30), replay.Entry("city-b", "mapillary", 25)],
        end_at=utc(end),
        cutoff=utc("2026-12-04 10:45:00"),
        wait_min=wait,
        budget=100,
        floor=5,
        pace_per_min=40,
        deadline_at=utc(deadline),
    )


def test_the_replay_serves_the_hand_computed_totals_at_each_end_of_the_bound():
    """Pool 100, floor 5, needs 30 (A) and 25 (B), cutoff 10:45 (the retry's bound).

    At the UPPER bound, 10:45: the window [12-03 10:45, 10:45] holds r3 + r4 +
    t1 = 58, so room 42. A takes 30 (room 12), B launches capped at 12. 42
    served, every entry asked, so no wait follows whatever the cap: 42 at
    every wait. The pass ends 42 / 40 min after 10:45 = 10:46:03.

    At the LOWER stamp, 10:25 (the retry's start line): the window also holds
    r2, so 98 and room 2, under the floor: A is not launched and the first
    sweep ends there. No wait: 0. With a wait: need = min(100, 30 + 25) = 55;
    r2 frees at 10:30:01 (room 42 < 55), r3 at 11:00:01 (room 62 >= 55), so the
    pass wakes at 11:00:01, A takes 30 and B 25: 55, at 60, 120 and 240 min,
    waited 35 min 1 s, ending 55 / 40 min later = 11:01:23.5.
    """
    upper = {w: _pass("2026-12-04 10:45:00", w) for w in (0, 60, 120, 240)}
    lower = {w: _pass("2026-12-04 10:25:00", w) for w in (0, 60, 120, 240)}

    assert {w: r.served for w, r in upper.items()} == {0: 42, 60: 42, 120: 42, 240: 42}
    assert all(r.wake_at is None for r in upper.values())
    assert upper[0].pass_end_at == utc("2026-12-04 10:46:03")

    assert {w: r.served for w, r in lower.items()} == {0: 0, 60: 55, 120: 55, 240: 55}
    assert lower[0].wake_at is None
    for w in (60, 120, 240):
        assert lower[w].wake_at == utc("2026-12-04 11:00:01")
        assert lower[w].waited_min == pytest.approx(35 + 1 / 60)
        assert lower[w].pass_end_at == utc("2026-12-04 11:01:23.500")


def test_a_wait_is_cut_by_the_deadline_less_the_crawl_margin_and_the_paced_spend():
    """Deadline 10:40:30: latest = deadline - 600 s - 55 / 40 min = 10:29:07.5,
    before r2 frees at 10:30:01, so no second sweep and nothing served. The
    margin ALONE would put latest at 10:30:30 and wake at r2 (room 42: 30 + 12).
    """
    result = _pass("2026-12-04 10:25:00", 60, deadline="2026-12-04 10:40:30")
    assert result.served == 0
    assert result.wake_at is None
    # One minute and a half later the paced spend fits too: r2 is reached.
    later = _pass("2026-12-04 10:25:00", 60, deadline="2026-12-04 10:42:00")
    assert (later.served, later.wake_at) == (42, utc("2026-12-04 10:30:01"))


def test_a_walk_deferred_beside_its_grid_prices_zero_and_a_retry_repeat_is_offered_once():
    at = utc("2026-12-04 10:10:00")

    def d(city, channel, est=None):
        return replay.PoolDeferral(
            at, city, channel, "resumable", 2, 98, 100, at - timedelta(hours=24), est
        )

    estimates = {("city-a", "mapillary"): 40, ("city-a", "mapillary_streets"): 40}
    entries = replay.price_entries(
        [
            d("city-a", "mapillary"),
            d("city-b", "mapillary_streets", est=7),
            d("city-a", "mapillary_streets"),
            d("city-a", "mapillary"),  # the #380 retry asked it again
            d("city-x", "mapillary"),  # no catalog row
        ],
        lambda city, channel: estimates.get((city, channel)),
        budget=100,
    )
    assert [(e.city, e.channel, e.need, e.unpriced) for e in entries] == [
        ("city-a", "mapillary", 40, False),
        ("city-a", "mapillary_streets", 0, False),
        ("city-b", "mapillary_streets", 7, False),
        ("city-x", "mapillary", 100, True),
    ]


# ── end to end through main(), against a catalog, a log and a TOML ─────────


def _register(conn, name):
    # 20 km x 20 km, so each city's tile census is well over the 100 pool
    # (asserted below): every replay figure is then set by the ROOM, which is
    # what makes the totals computable by hand without the tile count.
    return db.register_city(
        conn,
        city_name=name,
        state_name="Oregon",
        state_code="OR",
        country_name="United States",
        country_code="US",
        center_lat=44.0,
        center_lon=-121.0 if name == "Alpha" else -122.0,
        grid_width_m=20_000,
        grid_height_m=20_000,
        step_m=20,
    )


@pytest.fixture
def prod(tmp_path):
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    data_dir.mkdir()
    log_dir.mkdir()
    db_path = data_dir / "streetscape_tracker.db"
    conn = db.connect(str(db_path))
    a, b = _register(conn, "Alpha"), _register(conn, "Bravo")
    conn.execute(
        "INSERT INTO runs (city_id, provider, run_date, csv_filename, api_requests) "
        "VALUES (?, 'gsv', '2026-12-01', 'x.csv.gz', 1)",
        (a,),
    )
    for at, n in LEDGER_ROWS:
        conn.execute(
            "INSERT INTO host_usage (recorded_at, host, provider, requests) VALUES (?, ?, ?, ?)",
            (at.isoformat(), HOST_MAPILLARY_TILES, "mapillary", n),
        )
    conn.commit()
    (log_dir / "streetscape_scheduler.log").write_text(
        "\n".join(
            night_1203()
            + night_1204(a, b)
            + [
                line("2026-12-05 10:00:05,000", START.replace("2026-12-04", "2026-12-05")),
                line("2026-12-05 11:00:00,000", "Stopped early: city cap reached (80)"),
                line(
                    "2026-12-05 11:00:01,000",
                    done("2026-12-05", cities=80, rest="; stopped early (city cap reached (80))"),
                ),
            ]
        )
        + "\n"
    )
    cfg = tmp_path / "scheduler.toml"
    cfg.write_text(
        "[schedule]\ncycle_days = 90\ngrace_days = 7\nmax_cities_per_day = 80\n"
        "max_batch_hours = 12\n\n"
        "[providers.gsv]\nenabled = true\n\n"
        "[providers.mapillary]\nenabled = true\nmax_requests_per_minute = 40\n\n"
        "[providers.mapillary_streets]\nenabled = true\nmax_requests_per_minute = 40\n\n"
        "[hosts.mapillary_tiles]\nrolling_24h_request_budget = 100\n\n"
        f'[paths]\ndata_dir = "{data_dir}"\ndb_path = "{db_path}"\nlog_dir = "{log_dir}"\n'
    )
    cities = {c.city_id: c for c in db.get_all_cities(conn)}
    yield {
        "conn": conn,
        "db_path": db_path,
        "log_dir": log_dir,
        "cfg": cfg,
        "data": data_dir,
        "a": a,
        "b": b,
        "cities": cities,
    }
    conn.close()


def _run(prod, *extra, expect=0):
    out = prod["cfg"].parent / "replay.json"
    code = replay.main(
        [
            "--config",
            str(prod["cfg"]),
            "--since",
            "2026-12-04",
            "--until",
            "2026-12-05",
            "--log-tz",
            "UTC",
            "--json",
            str(out),
            *extra,
        ]
    )
    assert code == expect
    return json.loads(out.read_text())


def test_main_replays_a_room_bound_night_to_the_hand_computed_totals(prod, capsys):
    """Each city needs > 100, so every launch takes the whole room.

    Upper bound 10:45, room 42: A launches capped at 42; B meets room 0 and
    ends the sweep. No wait: 42. Wait 60 (to 11:45): need = min(100, ...) =
    100; r3 frees at 11:00:01, room 100 - 38 - 42 = 20, the last release by
    11:45, so B takes 20: 62. Wait 120 and 240: r4 frees at 12:00:01, room
    100 - 28 - 42 = 30: 72.

    Lower stamp 10:30:00 (city-e's line in the retry; r2, at exactly 24 h, is
    still in), room 2: nothing at no wait. Wait 60: r2 (room 42), r3 (room 62)
    by 11:30, so A takes 62: 62. Wait 120 and 240: r4 by 12:30, room 72: 72.
    """
    for cid in (prod["a"], prod["b"]):
        assert estimate_requests(prod["cities"][cid], "mapillary") > 100, "fixture too small"
    report = _run(prod)
    night = next(n for n in report["nights"] if n["date"] == "2026-12-04")

    assert night["pool_budget"] == 100
    assert [d["city"] for d in night["pool_deferrals"]] == [prod["a"], prod["b"]]
    assert night["sibling_deferrals"] == 1 and night["fill_pool_deferrals"] == 1
    assert night["clock_check_mismatches"] == 0
    assert night["ledger_check_mismatches"] == 0
    assert night["demand_upper_bound"] == sum(
        estimate_requests(prod["cities"][cid], "mapillary") for cid in (prod["a"], prod["b"])
    )
    assert night["retry_end"]["upper_bound_at"] == "2026-12-04T10:45:00+00:00"
    assert night["retry_end"]["upper_bound_from"] == "Fill:"
    # city-e's line at 10:30 is the last the retry wrote before the bound.
    assert night["retry_end"]["lower_bound_at"] == "2026-12-04T10:30:00+00:00"

    served = {
        w: (r["at_lower_bound"]["served"], r["at_upper_bound"]["served"])
        for w, r in night["replay"].items()
    }
    assert served == {"0": (0, 42), "60": (62, 62), "120": (72, 72), "240": (72, 72)}
    # Freed between the last pool deferral (10:20:00.456) and each end: r2 frees
    # at 10:30:01, after the lower stamp and before the upper bound.
    assert night["freed_since_last_deferral"] == {"at_lower_bound": 0, "at_upper_bound": 40}
    # Tonight's last ledgered tile request before the bound is t1 at 10:05; a
    # no-wait pass at 10:45 spends 42 at 40/min and ends 10:46:03.
    assert night["replay"]["0"]["at_upper_bound"]["extra_presence_min"] == pytest.approx(41.05)
    assert not night["ended_on_cap"]
    # Step B's test ledger: every row from the first deferral's window start
    # (12-03 10:10:00.123) to the bound -- r2, r3, r4 and t1, never r1.
    assert night["ledger_rows"] == [[at.isoformat(), n, "mapillary"] for at, n in LEDGER_ROWS[1:]]

    cap_night = next(n for n in report["nights"] if n["date"] == "2026-12-05")
    assert cap_night["ended_on_cap"]
    summary = report["summary"]
    assert summary["nights_ended_on_cap"] == 1
    assert summary["waits"]["0"]["served_at_upper_bound"] == 42
    assert summary["waits"]["0"]["served_at_lower_bound"] == 0
    # The cap night is totalled APART (S2), so 12-04 is the one night in both
    # denominators: 42 / 100.
    assert summary["active_nights_not_cap_ended"] == 1
    assert summary["waits"]["0"]["share_of_pool_upper_bound"] == 0.42
    assert summary["waits"]["0"]["share_of_pool_upper_bound_deferral_nights"] == 0.42
    assert summary["cap_nights"]["nights"] == 1 and summary["cap_nights"]["pool_summed"] == 100
    assert summary["nights_left_out"] == {}
    assert report["log_tz"] == "UTC"

    assert "upper bound" in report["bounds_note"] and "not stamps" in report["bounds_note"]
    text = capsys.readouterr().out
    assert "not stamps" in text


def test_retention_is_checked_and_the_ledger_pruning_is_stated(prod):
    report = _run(prod, "--since", "2026-12-01")
    ret = report["retention"]
    assert ret["host_usage_retention_days"] == 30
    assert ret["log_earliest_line_at"] == "2026-12-03T10:00:05+00:00"
    assert ret["log_covers_since"] is False
    assert ret["nights_missing_from_log"] == ["2026-12-01", "2026-12-02"]
    night = next(n for n in report["nights"] if n["date"] == "2026-12-04")
    # The earliest ledger row (12-03 10:00) is before the first deferral's
    # window start (12-03 10:10:00.123): the window is fully on record.
    assert night["ledger_complete"] is True
    # ...and the replay of this night becomes impossible once that window
    # start is 30 days old.
    assert night["ledger_pruned_from"] == "2027-01-02"


def test_a_window_start_before_the_earliest_ledger_row_is_flagged(prod):
    prod["conn"].execute("DELETE FROM host_usage WHERE requests = 30")
    prod["conn"].commit()
    report = _run(prod, expect=1)
    night = next(n for n in report["nights"] if n["date"] == "2026-12-04")
    assert night["ledger_complete"] is False
    assert report["summary"]["nights_left_out"] == {
        "2026-12-04": ["ledger incomplete: rows before the first deferral's window are gone"]
    }


def test_a_night_the_tile_cdn_refused_is_left_out_of_the_totals(prod):
    path = prod["log_dir"] / "streetscape_scheduler.log"
    path.write_text(
        path.read_text().replace(
            f"; 3 deferred for the rolling-24h budget of {LABEL}",
            f"; 3 deferred for the rolling-24h budget of {LABEL}; {LABEL} refused this host "
            "then recovered on re-check",
        )
    )
    report = _run(prod)
    night = next(n for n in report["nights"] if n["date"] == "2026-12-04")
    assert night["tile_cdn_latched"] is True
    assert report["summary"]["waits"]["0"]["served_at_upper_bound"] == 0
    assert report["summary"]["nights_latched"] == ["2026-12-04"]


def test_the_catalog_is_opened_read_only_and_an_older_schema_is_refused(prod, capsys):
    conn = prod["conn"]
    conn.execute("PRAGMA user_version = 21")
    conn.commit()
    before = prod["db_path"].read_bytes()
    code = replay.main(["--config", str(prod["cfg"]), "--since", "2026-12-04"])
    assert code == 2
    assert "schema version 21" in capsys.readouterr().err
    assert prod["db_path"].read_bytes() == before
    check = sqlite3.connect(prod["db_path"])
    assert check.execute("PRAGMA user_version").fetchone()[0] == 21
    check.close()


def test_a_current_catalog_is_read_and_left_byte_identical(prod):
    before = prod["db_path"].read_bytes()
    _run(prod)
    assert prod["db_path"].read_bytes() == before


def test_it_never_lists_the_data_directory(prod, monkeypatch):
    seen = []
    real_glob, real_listdir, real_scandir = glob.glob, os.listdir, os.scandir

    def spy(fn):
        def inner(path=".", *a, **k):
            seen.append(str(path))
            return fn(path, *a, **k)

        return inner

    monkeypatch.setattr(glob, "glob", spy(real_glob))
    monkeypatch.setattr(os, "listdir", spy(real_listdir))
    monkeypatch.setattr(os, "scandir", spy(real_scandir))
    _run(prod)
    assert seen, "the spy saw nothing; the test would pass vacuously"
    assert not [p for p in seen if p.startswith(str(prod["data"]))]


# ── review 1 of PR #498: each test below fails on the reviewed head ────────


def _write_log(prod, lines):
    (prod["log_dir"] / "streetscape_scheduler.log").write_text("\n".join(lines) + "\n")


def _night(report, day):
    return next(n for n in report["nights"] if n["date"] == day)


def test_the_previous_runs_tail_is_never_read_as_tonights_marker():
    """B1: the 12-03 tail (Regenerating..., Pruned...) opens 12-04's segment.
    Read as a marker it filed every 12-04 deferral as the fill's (0/3)."""
    segments = replay.nightly_segments(night_1203() + night_1204())
    _, seg = segments["2026-12-04"]
    assert "Regenerating aggregate" in seg[0], "the fixture no longer has the tail in place"
    ev = replay.night_events(seg, UTC)
    assert [d.city for d in ev.pool_deferrals] == ["city-a", "city-b"]
    assert [d.city for d in ev.fill_pool_deferrals] == ["city-f"]
    assert ev.start_at == utc("2026-12-04 10:00:05")
    assert ev.retry_end.upper_at == utc("2026-12-04 10:45:00")
    assert ev.retry_end.lower_at <= ev.retry_end.upper_at
    assert ev.deferral_lines == ev.done_line_pool_deferred == 3


def test_the_regenerate_line_is_not_a_marker_even_inside_a_segment():
    """It follows Done:, so a run's own segment never holds it; a run that died
    in the tail would otherwise bound its loop at the regenerate line."""
    lines = [
        line("2026-12-04 10:00:05,000", START),
        line("2026-12-04 10:40:00,000", "Regenerating aggregate cities.json.gz"),
        line("2026-12-04 10:50:00,000", done("2026-12-04")),
    ]
    ev = replay.night_events(lines, UTC)
    assert (ev.loop_end.upper_at, ev.loop_end.upper_from) == (utc("2026-12-04 10:50:00"), "Done:")


def test_a_done_count_that_disagrees_with_the_parsed_lines_leaves_the_night_out(prod, capsys):
    """B1's cross-check: the Done: line counts every deferral LINE. Its table
    and JSON are still written, and the exit status is 1."""
    _write_log(
        prod,
        [
            ln.replace("; 3 deferred for", "; 4 deferred for")
            for ln in night_1203() + night_1204(prod["a"], prod["b"])
        ],
    )
    report = _run(prod, expect=1)
    night = _night(report, "2026-12-04")
    assert night["left_out_for"] == ["deferral count: 3 line(s) parsed, the Done: line says 4"]
    assert report["summary"]["active_nights_not_cap_ended"] == 0
    assert report["summary"]["waits"]["0"]["served_at_upper_bound"] == 0
    captured = capsys.readouterr()
    assert "LEFT OUT: deferral count" in captured.out
    assert "2026-12-04: deferral count" in captured.err


def test_a_done_line_with_no_pool_clause_means_zero_and_is_compared(prod):
    _write_log(
        prod,
        [
            ln.replace(f"; 3 deferred for the rolling-24h budget of {LABEL}", "")
            for ln in night_1204(prod["a"], prod["b"])
        ],
    )
    night = _night(_run(prod, "--until", "2026-12-04", expect=1), "2026-12-04")
    assert night["done_line_pool_deferred"] == 0
    assert night["left_out_for"] == ["deferral count: 3 line(s) parsed, the Done: line says 0"]


def test_the_count_check_counts_lines_before_the_dedupe(prod):
    """A grid deferred in the loop and again in the #380 retry is two lines and
    two counts; price_entries offers it once."""
    lines = night_1204(prod["a"], prod["b"])
    retry_at = next(i for i, ln in enumerate(lines) if RETRY in ln)
    lines.insert(
        retry_at + 1,
        line(
            "2026-12-04 10:26:00,000",
            resumable_deferral(prod["a"], "mapillary", 2, 98, 100, "2026-12-03 10:26"),
        ),
    )
    lines = [ln.replace("; 3 deferred for", "; 4 deferred for") for ln in lines]
    _write_log(prod, lines)
    night = _night(_run(prod, "--until", "2026-12-04"), "2026-12-04")
    assert night["left_out_for"] == []
    assert len(night["pool_deferrals"]) == 3 and night["deferral_lines"] == 4
    # The retry's own deferral is the last line it wrote before city-e's.
    assert night["retry_end"]["lower_bound_at"] == "2026-12-04T10:30:00+00:00"


def test_a_run_whose_start_line_rotated_out_is_left_out_and_says_why(prod):
    _write_log(prod, night_1204(prod["a"], prod["b"])[1:])
    report = _run(prod, "--until", "2026-12-04", expect=1)
    assert _night(report, "2026-12-04")["left_out_for"][0].startswith("no start line")


def test_a_retry_deferral_is_the_due_phases_and_moves_the_retrys_lower_stamp():
    lines = night_1204()
    lines.insert(
        6,
        line(
            "2026-12-04 10:26:00,000",
            resumable_deferral("city-g", "mapillary", 2, 98, 100, "2026-12-03 10:26"),
        ),
    )
    del lines[7]  # city-e's line, so the deferral is the retry's last
    ev = replay.night_events(lines, UTC)
    assert [d.city for d in ev.pool_deferrals] == ["city-a", "city-b", "city-g"]
    assert ev.retry_end.lower_at == utc("2026-12-04 10:26:00")


def test_a_fill_phase_sibling_skip_is_not_counted():
    lines = night_1204()
    lines.insert(
        -1,
        line(
            "2026-12-04 10:55:00,000", sibling_deferral("city-h", "mapillary_streets", "mapillary")
        ),
    )
    ev = replay.night_events(lines, UTC)
    assert [s.city for s in ev.sibling_deferrals] == ["city-c"]


def test_the_first_sweep_stops_where_the_loop_stops_starting_cities():
    """S1: the loop starts nothing with <= _MIN_PACED_LAUNCH_S (600 s) left,
    and a launch spends only what the pace affords before deadline - 600 s.
    Room is 100 - t1 = 72 (every 12-03 row has left); needs 30 + 25."""
    deadline = "2026-12-04 22:00:05"
    assert _pass("2026-12-04 21:50:05", 0, deadline=deadline).served == 0
    assert _pass("2026-12-04 21:55:00", 0, deadline=deadline).served == 0
    # 601 s left: 1 s of clock past the margin affords 0 requests at 40/min.
    assert _pass("2026-12-04 21:50:04", 0, deadline=deadline).served == 0
    # 665 s left: 65 s affords int(43.3) = 43, so A 30 and B capped at 13.
    assert _pass("2026-12-04 21:49:00", 0, deadline=deadline).served == 43
    # 785 s left: 185 s affords 123, more than the room: 30 + 25.
    assert _pass("2026-12-04 21:47:00", 0, deadline=deadline).served == 55


def test_a_night_whose_loop_stopped_on_the_deadline_serves_nothing(prod):
    """S1: no Fill: line, and the Done: line's stop is the deadline, so the pass
    (inside the loop's try, behind the same stop) never ran."""
    stop = "batch deadline reached (12 h); 40 due cities not attempted"
    lines = [
        ln
        for ln in night_1204(prod["a"], prod["b"], stopped=f"; stopped early ({stop})")
        if FILL not in ln and "city-f" not in ln
    ]
    lines = [ln.replace("; 3 deferred for", "; 2 deferred for") for ln in lines]
    lines.insert(-1, line("2026-12-04 10:59:00,000", f"Stopped early: {stop}"))
    _write_log(prod, lines)
    report = _run(prod, "--until", "2026-12-04")
    night = _night(report, "2026-12-04")
    assert night["pass_blocked_by"] == "batch deadline reached"
    assert all(side["served"] == 0 for r in night["replay"].values() for side in r.values())
    assert report["summary"]["nights_pass_blocked"] == ["2026-12-04"]
    assert report["summary"]["active_nights_not_cap_ended"] == 1


def test_the_lower_end_moves_past_any_ledger_row_stamped_before_the_bound(prod):
    """S4: a crawl ledgered at 10:40 (between city-e's 10:30 line and the 10:45
    bound) was still running at 10:30, so the lower end is 10:40. There the
    window holds r3 + r4 + t1 + 5 = 63, room 37: A takes it all. The reviewed
    head replayed 10:25 against rows to 10:45: room 2, nothing."""
    prod["conn"].execute(
        "INSERT INTO host_usage (recorded_at, host, provider, requests) VALUES (?, ?, ?, ?)",
        ("2026-12-04T10:40:00+00:00", HOST_MAPILLARY_TILES, "mapillary_streets", 5),
    )
    prod["conn"].commit()
    night = _night(_run(prod), "2026-12-04")
    lower = night["replay"]["0"]["at_lower_bound"]
    assert lower["end_at"] == "2026-12-04T10:40:00+00:00"
    assert (lower["served"], night["replay"]["0"]["at_upper_bound"]["served"]) == (37, 37)
    # 37 at 40/min from 10:40 is 55.5 s past the night's last row, which is 10:40.
    assert lower["extra_presence_min"] == pytest.approx(0.93)


def test_a_wrong_log_zone_leaves_every_night_out_and_exits_1(prod):
    """S5: read in Los Angeles time, a UTC log is 8 h off its own window starts."""
    report = _run(prod, "--log-tz", "America/Los_Angeles", expect=1)
    night = _night(report, "2026-12-04")
    assert night["clock_check_mismatches"] == 3  # the fill's deferral too
    assert night["left_out_for"][0].startswith("clock: 3 deferral(s)")
    assert report["summary"]["clock_check_mismatches"] == 3
    assert report["summary"]["waits"]["0"]["served_at_upper_bound"] == 0
    assert report["log_tz"] == "America/Los_Angeles"


def test_a_used_figure_the_ledger_does_not_hold_leaves_the_night_out(prod):
    prod["conn"].execute("UPDATE host_usage SET requests = 27 WHERE requests = 28")
    prod["conn"].commit()
    report = _run(prod, expect=1)
    night = _night(report, "2026-12-04")
    assert night["ledger_check_mismatches"] == 2
    assert report["summary"]["ledger_check_mismatches"] == 2
    assert "2026-12-04" in report["summary"]["nights_left_out"]


def test_the_pool_budget_is_the_lines_not_the_configs(prod):
    prod["cfg"].write_text(
        prod["cfg"]
        .read_text()
        .replace("rolling_24h_request_budget = 100", "rolling_24h_request_budget = 150")
    )
    night = _night(_run(prod), "2026-12-04")
    assert night["pool_budget"] == 100
    assert night["replay"]["0"]["at_upper_bound"]["served"] == 42


def test_only_nights_inside_since_and_until_are_reported(prod):
    assert [n["date"] for n in _run(prod)["nights"]] == ["2026-12-04", "2026-12-05"]
    assert [
        n["date"] for n in _run(prod, "--since", "2026-12-03", "--until", "2026-12-03")["nights"]
    ] == ["2026-12-03"]


def test_a_filtered_run_earlier_on_the_date_is_never_the_nightly(prod):
    filtered = START.replace(
        "120 cities due on 2026-12-04", "12 cities due on 2026-12-04 [--provider mapillary]"
    )
    _write_log(
        prod,
        [
            line("2026-12-04 00:30:00,000", filtered),
            # Both lines carry cmd_run_due's filter_note.
            line(
                "2026-12-04 00:40:00,000",
                done("2026-12-04", cities=12).replace(
                    "2026-12-04:", "2026-12-04 [--provider mapillary]:"
                ),
            ),
            *night_1204(prod["a"], prod["b"]),
        ],
    )
    night = _night(_run(prod, "--until", "2026-12-04"), "2026-12-04")
    assert len(night["pool_deferrals"]) == 2
    assert night["start_at"] == "2026-12-04T10:00:05+00:00"


def test_a_second_start_line_closes_a_dead_run_so_a_limit_run_after_it_is_narrowed(prod):
    """The night report's rule: a bare --limit run (cap 5 < due 120) beside a
    full run on the same date (here one that died) is a hand run, not the
    nightly. Unsplit, the dead run would vanish and the --limit run be picked."""
    _write_log(
        prod,
        [
            line("2026-12-04 10:00:05,000", START),
            line("2026-12-04 10:10:00,000", "city-z [gsv]: launching"),
            line(
                "2026-12-04 12:00:05,000",
                START.replace("processing up to 80", "processing up to 5"),
            ),
            line("2026-12-04 12:30:00,000", done("2026-12-04")),
        ],
    )
    report = _run(prod, "--until", "2026-12-04")
    assert report["nights"] == []
    assert report["retention"]["nights_missing_from_log"] == ["2026-12-04"]


def test_freed_keeps_a_row_at_exactly_24_hours():
    ledger = replay.Ledger(
        [(utc("2026-12-03 09:59:59.999999"), 3), (utc("2026-12-03 10:00:00"), 5)]
    )
    assert ledger.freed(utc("2026-12-04 09:00:00"), utc("2026-12-04 10:00:00")) == 3


def test_the_clock_check_allows_its_minute_and_no_more():
    def at(offset_s):
        ws = utc("2026-12-03 10:10:00")
        return replay.PoolDeferral(
            ws + timedelta(hours=24, seconds=offset_s),
            "c",
            "mapillary",
            "resumable",
            2,
            98,
            100,
            ws,
            None,
        )

    assert replay.clock_agrees(at(60.9))
    assert not replay.clock_agrees(at(61))
    assert not replay.clock_agrees(at(120))
    assert replay.clock_agrees(at(-1))
    assert not replay.clock_agrees(at(-1.001))


def test_the_wake_subtracts_the_first_sweeps_own_spend():
    """End 10:45, room 42: A takes 40, room 2 stops B (need 30). At r3's release
    (11:00:01) the window frees to 62, but A's 40 is not in the ledger: 22 is
    left, under 30, so the pass waits for r4 (12:00:01, 32) and B takes 30."""
    result = _pass(
        "2026-12-04 10:45:00",
        120,
        entries=[replay.Entry("a", "mapillary", 40), replay.Entry("b", "mapillary", 30)],
    )
    assert (result.first_sweep, result.second_sweep) == (40, 30)
    assert result.wake_at == utc("2026-12-04 12:00:01")


def test_the_waits_need_is_capped_at_the_pool():
    """Needs 150 + 150 against a pool of 100: the wait looks for 100, so its
    paced term is 100 / 40 = 2.5 min. Deadline 11:14: latest = 11:14 - 10 min -
    2.5 min = 11:01:30, which reaches the second release (11:00:01, room 100).
    Uncapped (300, 7.5 min) latest would be 10:56:30 and stop at the first (62).
    """
    ledger = replay.Ledger([(utc("2026-12-03 10:30:00"), 60), (utc("2026-12-03 11:00:00"), 38)])
    result = replay.replay_pass(
        ledger,
        [replay.Entry("a", "mapillary", 150), replay.Entry("b", "mapillary", 150)],
        end_at=utc("2026-12-04 10:25:00"),
        cutoff=utc("2026-12-04 10:45:00"),
        wait_min=240,
        budget=100,
        floor=5,
        pace_per_min=40,
        deadline_at=utc("2026-12-04 11:14:00"),
    )
    assert (result.served, result.wake_at) == (100, utc("2026-12-04 11:00:01"))


def _single_entry_pass(rows, need, wait=60):
    return replay.replay_pass(
        replay.Ledger(rows),
        [replay.Entry("a", "mapillary", need)],
        end_at=utc("2026-12-04 10:25:00"),
        cutoff=utc("2026-12-04 10:45:00"),
        wait_min=wait,
        budget=100,
        floor=5,
        pace_per_min=40,
        deadline_at=utc("2026-12-04 22:00:00"),
    )


def test_a_wake_whose_room_is_under_the_floor_is_no_wake():
    """Room 1 at 10:25 (1 + 98); r frees at 10:30:01 to 2, under the floor."""
    rows = [(utc("2026-12-03 10:30:00"), 1), (utc("2026-12-04 10:05:00"), 98)]
    result = _single_entry_pass(rows, 50)
    assert (result.served, result.wake_at, result.waited_min) == (0, None, None)


def test_a_need_under_the_floor_waits_for_a_launchable_room():
    """Need 3, floor 5. Room 2 at 10:25; the 10:30:01 release lifts it to 4
    (covers 3, under the floor), 11:00:01 to 9. The search must not stop at 4."""
    rows = [
        (utc("2026-12-03 10:30:00"), 2),
        (utc("2026-12-03 11:00:00"), 5),
        (utc("2026-12-04 10:05:00"), 91),
    ]
    result = _single_entry_pass(rows, 3)
    assert (result.served, result.wake_at) == (3, utc("2026-12-04 11:00:01"))


def test_the_pass_end_never_moves_backwards():
    """First sweep at 10:59:59 spends 40 (1 min, to 11:00:59); r3 frees at
    11:00:01, while A is still spending, so B's 20 starts at 11:00:59 and the
    pass ends 30 s later, at 11:01:29 (review 2, SF2)."""
    result = replay.replay_pass(
        replay.Ledger(LEDGER_ROWS),
        [replay.Entry("a", "mapillary", 40), replay.Entry("b", "mapillary", 20)],
        end_at=utc("2026-12-04 10:59:59"),
        cutoff=utc("2026-12-04 10:59:59"),
        wait_min=60,
        budget=100,
        floor=5,
        pace_per_min=40,
        deadline_at=utc("2026-12-04 22:00:00"),
    )
    assert result.wake_at == utc("2026-12-04 11:00:01") and result.second_sweep == 20
    assert result.pass_end_at == utc("2026-12-04 11:01:29")


def test_a_non_resumable_entry_launches_only_when_its_whole_need_fits():
    """Room 42 at 10:45: the loop's `est > remaining` arm defers 50 outright."""
    entry = replay.Entry("a", "mapillary_streets", 50, resumable=False)
    assert _pass("2026-12-04 10:45:00", 0, entries=[entry]).served == 0
    entry.need = 42
    assert _pass("2026-12-04 10:45:00", 0, entries=[entry]).served == 42


def _summary_night(day, *, deferred=True, served=10, **flags):
    side = {"served": served, "extra_presence_min": 1.0}
    night = {
        "date": day,
        "pool_budget": 100,
        "pool_deferrals": [{}] if deferred else [],
        "replay": {
            str(w): {"at_lower_bound": side, "at_upper_bound": side} for w in replay.WAITS_MIN
        }
        if deferred
        else None,
        "left_out_for": [],
        "tile_cdn_latched": False,
        "tile_cdn_held": None,
        "ended_on_cap": False,
        "pass_blocked_by": None,
        "clock_check_mismatches": 0,
        "ledger_check_mismatches": 0,
    }
    night.update(flags)
    return night


def test_held_and_cap_nights_are_counted_consistently():
    """A held night with nothing deferred is in no denominator; a held night
    with a deferral (the hold ended mid-night) is in both, so no share can
    exceed 1. A cap night is totalled apart."""
    s = replay._summary(
        [
            _summary_night("2026-12-01"),
            _summary_night("2026-12-02", deferred=False, tile_cdn_held="rest night"),
            _summary_night("2026-12-03", served=90, tile_cdn_held="cooldown"),
            _summary_night("2026-12-04", served=50, ended_on_cap=True),
        ]
    )
    assert s["active_nights_not_cap_ended"] == 2
    assert s["pool_summed_over_active_nights_not_cap_ended"] == 200
    assert s["waits"]["0"]["share_of_pool_upper_bound"] == 0.5
    assert s["nights_held"] == ["2026-12-02", "2026-12-03"]
    assert s["cap_nights"]["waits"]["0"]["served_at_upper_bound"] == 50
    assert s["nights_ended_on_cap_dates"] == ["2026-12-04"]


def test_a_negative_request_cap_is_read():
    """A capped night ends over its budget on purpose, so the line can read -12."""
    message = resumable_deferral("city-a", "mapillary", -12, 1212, 1200, "2026-12-03 10:10")
    assert replay.parse_pool_deferral(message, utc("2026-12-04 10:10:00")).request_cap == -12


def test_help_shows_the_summary_paragraph(capsys):
    with pytest.raises(SystemExit):
        replay.main(["--help"])
    out = capsys.readouterr().out
    assert "Pool carry-over replay" in out
    assert "python scripts/pool_carryover_replay.py" not in out


def test_the_default_log_zone_is_recorded_by_name():
    assert replay._resolved_zone(replay.ZoneInfo("America/Los_Angeles")) == "America/Los_Angeles"
    local = replay._resolved_zone(None)
    assert local.startswith("local (") and "UTC" in local


def test_the_caveats_are_printed_with_the_figures(prod, capsys):
    """S3: nights are replayed independently, which under-states the wait."""
    report = _run(prod)
    assert "under-state the wait" in report["independence_note"]
    out = capsys.readouterr().out
    assert report["independence_note"] in out and replay.CAP_NOTE in out


def test_an_assess_city_run_between_nights_is_not_tonights():
    """Every subcommand logs to the scheduler log (``main`` calls
    ``setup_logging``), and ``assess-city`` launches through
    ``_run_city_channels`` with no ``cities due on`` line: its pool deferral
    lands in the NEXT nightly's segment, ahead of its start line."""
    hand = line(
        "2026-12-03 20:00:00,000",
        resumable_deferral("city-q", "mapillary", 3, 97, 100, "2026-12-02 20:00"),
    )
    _, seg = replay.nightly_segments([*night_1203(), hand, *night_1204()])["2026-12-04"]
    assert hand in seg, "the fixture no longer puts the hand run inside 12-04's segment"
    ev = replay.night_events(seg, UTC)
    assert [d.city for d in ev.pool_deferrals] == ["city-a", "city-b"]
    assert ev.deferral_lines == ev.done_line_pool_deferred == 3


# ── review 2 of PR #498 ─────────────────────────────────────────────────────

FILL_BACKLOG = (
    "city-k [mapillary]: due and not attempted, but its census needs ~900 requests and "
    "the night's remainder affords 40; it does not hold the fill"
)  # scheduler._fill_backlog's f-string


def _with_fill_backlog(lines):
    """``_fill_backlog``'s line at 10:44:59, ahead of the fixture's Fill: line:
    with no reserve and no resumer it is the fill's first line."""
    at = next(i for i, ln in enumerate(lines) if FILL in ln)
    return [*lines[:at], line("2026-12-04 10:44:59,000", FILL_BACKLOG), *lines[at:]]


def test_the_fills_backlog_line_bounds_the_retry_and_is_never_its_last_line():
    """SF1: read as a retry line it was the lower stamp (10:44:59, after the
    retry's real end); it is the fill's, so it is the upper bound instead."""
    ev = replay.night_events(_with_fill_backlog(night_1204()), UTC)
    assert ev.retry_end.lower_at == utc("2026-12-04 10:30:00")
    assert ev.retry_end.upper_at == utc("2026-12-04 10:44:59")
    assert ev.retry_end.upper_from == "Fill backlog"
    assert ev.fill_ran


def test_the_fills_backlog_line_leaves_wait_0_at_its_lower_end_unserved(prod):
    """SF1 end to end: lower end 10:30 (room 2) serves 0 at no wait, the upper
    bound 10:44:59 (r3 + r4 + t1 = 58, room 42) serves 42. It read 42 / 42."""
    _write_log(prod, _with_fill_backlog(night_1203() + night_1204(prod["a"], prod["b"])))
    night = _night(_run(prod), "2026-12-04")
    wait0 = night["replay"]["0"]
    assert (wait0["at_lower_bound"]["served"], wait0["at_upper_bound"]["served"]) == (0, 42)


def test_a_night_hands_its_own_deadline_to_the_pass(prod):
    """SF3: max_batch_hours 0.75 puts the deadline at 10:45:05. The upper end
    (10:45) is inside the last 600 s: 0. The lower end (10:30) has room 2; a
    wait's latest is 10:45:05 - 600 s - 100 / 40 min = 10:32:35, so it wakes at
    r2 (10:30:01, room 42) and A takes 42."""
    prod["cfg"].write_text(
        prod["cfg"].read_text().replace("max_batch_hours = 12", "max_batch_hours = 0.75")
    )
    night = _night(_run(prod), "2026-12-04")
    served = {
        w: (r["at_lower_bound"]["served"], r["at_upper_bound"]["served"])
        for w, r in night["replay"].items()
    }
    assert served == {"0": (0, 0), "60": (42, 0), "120": (42, 0), "240": (42, 0)}


@pytest.mark.parametrize(
    "stop",
    [
        "batch deadline reached (12 h); 40 due cities not attempted",
        _STOP_REASON_SIGTERM,
        _STOP_REASON_ERROR,
        # Combined: the Done: line's copy is cut at the first ")" by the night
        # report's parser, so only the Stopped early: line reads the second half.
        "city cap reached (80); batch deadline reached (12 h) during the end-of-night retry; "
        "1 stranded walk(s) not retried",
    ],
)
def test_every_loop_stop_that_ends_the_night_blocks_the_pass(prod, stop):
    """SF3: each stop the pass sits behind, read from the Stopped early: line."""
    lines = [
        ln
        for ln in night_1204(prod["a"], prod["b"], stopped=f"; stopped early ({stop})")
        if FILL not in ln and "city-f" not in ln
    ]
    lines = [ln.replace("; 3 deferred for", "; 2 deferred for") for ln in lines]
    lines.insert(-1, line("2026-12-04 10:59:00,000", f"Stopped early: {stop}"))
    _write_log(prod, lines)
    night = _night(_run(prod, "--until", "2026-12-04"), "2026-12-04")
    assert night["pass_blocked_by"] is not None
    assert night["stop_reason"] == stop
    assert all(side["served"] == 0 for r in night["replay"].values() for side in r.values())


def test_a_sigterm_the_fill_took_does_not_block_the_pass(prod):
    """The fill runs only behind a loop that ended on its own; a SIGTERM it took
    later stopped nothing the pass sat behind."""
    stop = _STOP_REASON_SIGTERM
    lines = night_1204(prod["a"], prod["b"], stopped=f"; stopped early ({stop})")
    lines.insert(-1, line("2026-12-04 10:59:00,000", f"Stopped early: {stop}"))
    _write_log(prod, lines)
    night = _night(_run(prod, "--until", "2026-12-04"), "2026-12-04")
    assert night["pass_blocked_by"] is None
    assert night["replay"]["0"]["at_upper_bound"]["served"] == 42


def test_the_two_pool_share_denominators_differ():
    """SF4: one night served 10 of 100 with deferrals, one deferred nothing:
    10 / 200 over active nights, 10 / 100 over deferral nights."""
    s = replay._summary(
        [_summary_night("2026-12-01"), _summary_night("2026-12-02", deferred=False)]
    )
    row = s["waits"]["0"]
    assert row["share_of_pool_upper_bound"] == 0.05
    assert row["share_of_pool_upper_bound_deferral_nights"] == 0.1


def test_the_replays_lower_end_is_the_logs_lower_stamp(prod):
    """SF4: the ledger's last row tonight is t1 at 10:05, earlier than city-e's
    10:30 line, so the lower end is the log's stamp."""
    night = _night(_run(prod), "2026-12-04")
    assert night["replay"]["0"]["at_lower_bound"]["end_at"] == "2026-12-04T10:30:00+00:00"


def test_a_throttled_tile_cdn_latches_the_night_too(prod):
    path = prod["log_dir"] / "streetscape_scheduler.log"
    path.write_text(
        path.read_text().replace(
            f"; 3 deferred for the rolling-24h budget of {LABEL}",
            f"; 3 deferred for the rolling-24h budget of {LABEL}; {LABEL} THROTTLED",
        )
    )
    report = _run(prod)
    assert _night(report, "2026-12-04")["tile_cdn_latched"] is True
    assert report["summary"]["nights_latched"] == ["2026-12-04"]


def test_the_fills_own_retry_is_not_the_due_phases():
    """The fill logs the same retry start line after its Fill: line."""
    lines = night_1204()
    lines.insert(-1, line("2026-12-04 10:55:00,000", RETRY.replace("of 1 ", "of 4 ")))
    ev = replay.night_events(lines, UTC)
    assert ev.retry_walks == 1
    assert ev.loop_end.upper_at == utc("2026-12-04 10:25:00")


@pytest.mark.parametrize("held", [27, 29])
def test_a_ledger_holding_less_or_more_than_quoted_is_a_mismatch(prod, held):
    prod["conn"].execute("UPDATE host_usage SET requests = ? WHERE requests = 28", (held,))
    prod["conn"].commit()
    assert _night(_run(prod, expect=1), "2026-12-04")["ledger_check_mismatches"] == 2


def test_a_wake_whose_sweep_launches_nothing_is_no_wake():
    """A 30-minute wait reaches only r2 (10:30:01, room 42 >= the floor), and a
    non-resumable 50 does not fit it: nothing launched, so no wait is reported."""
    entry = replay.Entry("a", "mapillary_streets", 50, resumable=False)
    result = _pass("2026-12-04 10:25:00", 30, entries=[entry])
    assert (result.served, result.wake_at, result.waited_min) == (0, None, None)


def test_the_tz_variable_names_the_local_zone(monkeypatch):
    import time

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        assert replay._resolved_zone(None) == "local (UTC, UTC+0000)"
    finally:
        monkeypatch.undo()
        time.tzset()


def test_cap_night_figures_are_labelled_as_cap_nights(prod, capsys):
    _run(prod)
    out = capsys.readouterr().out
    cap_part = out.split("City-cap nights (1:")[1]
    assert "share of the pool over cap nights" in cap_part
    assert "over active nights" not in cap_part.split("Retention:")[0]


def test_a_small_non_resumable_entry_launches_on_a_wake_under_the_floor():
    """The loop's non-resumable arm asks only `est > remaining`, never the
    floor: a 30-minute wait reaches 10:30:01 (room 4, under the floor of 5),
    and a non-resumable 3 fits it."""
    rows = [
        (utc("2026-12-03 10:30:00"), 2),
        (utc("2026-12-03 11:00:00"), 5),
        (utc("2026-12-04 10:05:00"), 91),
    ]
    result = replay.replay_pass(
        replay.Ledger(rows),
        [replay.Entry("a", "mapillary_streets", 3, resumable=False)],
        end_at=utc("2026-12-04 10:25:00"),
        cutoff=utc("2026-12-04 10:45:00"),
        wait_min=30,
        budget=100,
        floor=5,
        pace_per_min=40,
        deadline_at=utc("2026-12-04 22:00:00"),
    )
    assert (result.served, result.wake_at) == (3, utc("2026-12-04 10:30:01"))


def test_derived_metrics_keep_the_totals_and_spread_only_the_totalled_nights():
    """Four nights: two gain (10 and 30), one gains nothing, one is a rest night
    whose 999 must reach no spread. The ledger keeps 12-02's rows only."""

    def night(day, served, waited, rows=()):
        bound = {"served": served, "waited_min": waited, "extra_presence_min": served / 10}
        return {
            "date": day,
            "pool_deferrals": [{}, {}],
            "loop_end": {"upper_bound_at": f"{day}T16:00:00+00:00"},
            "ledger_rows": list(rows),
            "replay": {"120": {"at_lower_bound": bound, "at_upper_bound": bound}},
        }

    report = {
        "generated_at": "g",
        "since": "2026-12-01",
        "until": "2026-12-04",
        "log_tz": "UTC",
        "host": "mapillary_tiles",
        "waits_min": [120],
        "launch_floor": 5,
        "pace_per_min": 40,
        "max_batch_hours": 12,
        "bounds_note": "b",
        "independence_note": "i",
        "cap_note": "c",
        "summary": {
            "nights_left_out": {},
            "nights_latched": [],
            "nights_held": ["2026-12-04"],
            "nights_ended_on_cap_dates": [],
        },
        "nights": [
            night("2026-12-01", 10, 20.0),
            night(
                "2026-12-02",
                30,
                None,
                [
                    ["2026-12-01T17:00:00.5+00:00", 7, "mapillary"],
                    ["2026-12-02T13:39:32.8+00:00", 14, "mapillary"],
                ],
            ),
            night("2026-12-03", 0, None),
            night("2026-12-04", 999, 1.0),
        ],
    }
    out = replay.derive_metrics([("raw.json", report)], ledger_date="2026-12-02")
    assert out["ledger"] == {
        "date": "2026-12-02",
        "rows_utc_time_and_requests": [["13:39:32", 14]],
    }
    (read,) = out["reads"]
    assert read["source"] == "raw.json" and read["summary"] is report["summary"]
    assert [n["totalled"] for n in read["nights"]] == [True, True, True, False]
    spread = read["spreads"]["120"]["at_upper_bound"]
    every = {"n": 3, "min": 0, "p25": 5.0, "median": 10.0, "p75": 20.0, "max": 30}
    assert spread["served_per_active_night"] == every
    gained = {"n": 2, "min": 10, "p25": 15.0, "median": 20.0, "p75": 25.0, "max": 30}
    assert spread["served_per_night_that_gains"] == gained
    # A night served without waiting waited 0, it is not missing.
    assert spread["waited_min_per_night_that_gains"]["min"] == 0.0
    with pytest.raises(ValueError, match="2026-11-01"):
        replay.derive_metrics([("raw.json", report)], ledger_date="2026-11-01")


def test_derived_metrics_do_not_depend_on_the_order_the_reports_are_named():
    """Mutation: write them as given, or sort on `since` alone, which leaves two
    reads of one start as given; the committed file then depends on argv."""

    def report(since, until="2026-12-21"):
        keys = "generated_at log_tz host launch_floor pace_per_min max_batch_hours"
        keys += " bounds_note independence_note cap_note"
        apart = ("nights_left_out", "nights_latched", "nights_held", "nights_ended_on_cap_dates")
        night = {
            "date": since,
            "pool_deferrals": [],
            "loop_end": {"upper_bound_at": None},
            "ledger_rows": [],
            "replay": None,
        }
        return {
            **dict.fromkeys(keys.split(), "x"),
            "since": since,
            "until": until,
            "waits_min": [],
            "summary": {k: [] for k in apart},
            "nights": [night],
        }

    raws = [("late.json", report("2026-12-01")), ("early.json", report("2026-11-23"))]
    out = replay.derive_metrics(raws, ledger_date="2026-12-01")
    assert [read["source"] for read in out["reads"]] == ["early.json", "late.json"]
    assert out == replay.derive_metrics(raws[::-1], ledger_date="2026-12-01")

    same_start = [
        ("a.json", report("2026-12-01")),
        ("c.json", report("2026-12-01")),
        ("b.json", report("2026-12-01", until="2026-12-10")),
    ]
    out = replay.derive_metrics(same_start, ledger_date="2026-12-01")
    assert [read["source"] for read in out["reads"]] == ["b.json", "a.json", "c.json"]
    assert out == replay.derive_metrics(same_start[::-1], ledger_date="2026-12-01")


def test_the_committed_metrics_are_what_the_derivation_names():
    """The figures the writeup, the config comment and the loader's refusal of 0 rest on."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "docs", "experiments", "pool-carryover_metrics.json")
    with open(path, encoding="utf-8") as fh:
        metrics = json.load(fh)
    assert metrics["generated_by"].startswith("scripts/pool_carryover_replay.py")
    summary = metrics["reads"][0]["summary"]
    assert summary["pool_summed_over_active_nights_not_cap_ended"] == 27_600
    ends = {
        w: (row["served_at_lower_bound"], row["served_at_upper_bound"])
        for w, row in summary["waits"].items()
    }
    assert ends == {
        "0": (0, 315),
        "60": (2_328, 2_372),
        "120": (2_800, 2_800),
        "240": (2_800, 2_800),
    }


@pytest.mark.parametrize(
    "argv",
    [[], ["--from-json", "raw.json"], ["--config", "c", "--from-json", "r", "--metrics", "m"]],
    ids=["neither", "no-metrics", "both"],
)
def test_the_two_modes_are_not_mixed(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        replay.main(argv)
    assert exc.value.code == 2
