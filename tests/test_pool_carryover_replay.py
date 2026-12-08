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
from streetscape_metadata_tracker.scheduler import HostWindow, estimate_requests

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
    assert ev.loop_end.lower_at == utc("2026-12-04 10:20:00.456")
    assert ev.retry_ran and ev.retry_walks == 1
    assert ev.retry_end.upper_at == utc("2026-12-04 10:45:00")
    assert ev.retry_end.upper_from == "Fill:"
    assert ev.retry_end.lower_at == utc("2026-12-04 10:25:00")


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
    """Deadline 10:39:22.5: latest = deadline - 600 s - 55 / 40 min = 10:28:00,
    before r2 frees at 10:30:01, so no second sweep and nothing served."""
    result = _pass("2026-12-04 10:25:00", 60, deadline="2026-12-04 10:39:22.500")
    assert result.served == 0
    assert result.wake_at is None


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
            night_1204(a, b)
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


def _run(prod, *extra):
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
    assert code == 0
    return json.loads(out.read_text())


def test_main_replays_a_room_bound_night_to_the_hand_computed_totals(prod, capsys):
    """Each city needs > 100, so every launch takes the whole room.

    Upper bound 10:45, room 42: A launches capped at 42; B meets room 0 and
    ends the sweep. No wait: 42. Wait 60 (to 11:45): need = min(100, ...) =
    100; r3 frees at 11:00:01, room 100 - 38 - 42 = 20, the last release by
    11:45, so B takes 20: 62. Wait 120 and 240: r4 frees at 12:00:01, room
    100 - 28 - 42 = 30: 72.

    Lower stamp 10:25, room 2: nothing at no wait. Wait 60: r2 (room 42), r3
    (room 62) by 11:25, so A takes 62: 62. Wait 120 and 240: r4 by 12:25,
    room 72: 72.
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
    assert night["retry_end"]["lower_bound_at"] == "2026-12-04T10:25:00+00:00"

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
    assert report["summary"]["nights_ended_on_cap"] == 1
    assert report["summary"]["waits"]["0"]["served_at_upper_bound"] == 42
    assert report["summary"]["waits"]["0"]["served_at_lower_bound"] == 0
    # 42 over the two active nights' pool (200), and over the one deferral night's (100).
    assert report["summary"]["waits"]["0"]["share_of_pool_upper_bound"] == 0.21
    assert report["summary"]["waits"]["0"]["share_of_pool_upper_bound_deferral_nights"] == 0.42

    assert "upper bound" in report["bounds_note"] and "not stamps" in report["bounds_note"]
    text = capsys.readouterr().out
    assert "not stamps" in text


def test_retention_is_checked_and_the_ledger_pruning_is_stated(prod):
    report = _run(prod, "--since", "2026-12-01")
    ret = report["retention"]
    assert ret["host_usage_retention_days"] == 30
    assert ret["log_earliest_line_at"] == "2026-12-04T10:00:05+00:00"
    assert ret["log_covers_since"] is False
    assert "2026-12-01" in ret["nights_missing_from_log"]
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
    night = next(n for n in _run(prod)["nights"] if n["date"] == "2026-12-04")
    assert night["ledger_complete"] is False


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
