"""The refresh-cycle study's analyzer (docs/experiments/refresh-cycle-180.md)."""

import importlib.util
import json
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def rca():
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "path", [str(_ROOT / "scripts"), *sys.path])
        spec = importlib.util.spec_from_file_location(
            "refresh_cycle_analyze", _ROOT / "scripts" / "refresh_cycle_analyze.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


DEFAULTS = ("gsv", "gsv_streets", "mapillary", "mapillary_streets")
COLUMNS = [
    "city_id",
    "provider",
    "member",
    "last_success_at",
    "enabled",
    "consecutive_failures",
    "crawl_hold",
]


def _catalog(rca, tmp_path, rows):
    """``rows``: (city, channel, last success, hold[, member[, failures]]); a member unless said."""
    table = {
        "columns": COLUMNS,
        "rows": [
            [c, p, (rest or [1])[0], at, 1, rest[1] if len(rest) > 1 else 0, hold]
            for c, p, at, hold, *rest in rows
        ],
    }
    tmp_path.mkdir(exist_ok=True)
    return rca.load_catalog({"schedule_state": table}, str(tmp_path / "extract.db"))


@pytest.mark.parametrize("clock", ["00:00:00", "09:30:00"])
def test_the_first_due_date_is_the_first_one_production_calls_due(rca, tmp_path, clock):
    """Both edges against ``db.get_due_cities``: due on the date, not the day before. A
    success at midnight is due a date earlier than one later that day. Killed by dropping
    the extra day, and by adding it always."""
    success = f"2026-09-01T{clock}+00:00"
    conn = _catalog(rca, tmp_path, [("a", "gsv", success, None)])
    day = rca.first_due(success, rca.NEW_WALL)
    assert "a" in rca.due_pairs(conn, day, rca.NEW_CYCLE)["gsv"]
    assert "a" not in rca.due_pairs(conn, day - timedelta(days=1), rca.NEW_CYCLE)["gsv"]


def test_only_resumable_paused_pairs_between_the_two_walls_are_counted(rca, tmp_path):
    """Killed by dropping either wall (Fresh, Old), the hold test (Held, still counted
    apart) or the outcome test (Done); by reading a pair's first launch instead of its
    newest (Done paused, then completed); by dropping the membership test (Left), the
    failure test (Failing) or the resumable test (Grid, a gsv launch);
    by counting a pause older than the last success (Since)."""
    in_band = "2026-09-20T09:00:00+00:00"
    rows = [
        ("Paused", "mapillary", in_band, None),
        ("Fresh", "mapillary", "2026-12-01T09:00:00+00:00", None),
        ("Old", "mapillary", "2026-06-01T09:00:00+00:00", None),
        ("Held", "mapillary", in_band, "stalled"),
        ("Done", "mapillary", in_band, None),
        ("Left", "mapillary", in_band, None, 0),
        ("Failing", "mapillary", in_band, None, 1, 2),
        ("Grid", "gsv", in_band, None),
        ("Since", "mapillary", in_band, None),
    ]
    conn = _catalog(rca, tmp_path, rows)

    def launch(city, day, mark, channel="mapillary"):
        at = f"2026-12-{day}T10:00:00+00:00"
        return {
            "city": city,
            "channel": channel,
            "date": at[:10],
            "header": at,
            "first": None,
            "last": None,
            "mtime": None,
            "marks": [mark],
            "units_done": 3,
            "unit_count": 10,
        }

    launches = [launch(city, 29, "paused", channel) for city, channel, *_ in rows]
    launches.append(launch("Done", 30, "completed"))
    # Since's last logged launch paused before its last success: finished by hand.
    since = next(x for x in launches if x["city"] == "Since")
    since |= {"date": "2026-09-01", "header": "2026-09-01T10:00:00+00:00"}
    got = rca.paused_pairs(conn, launches)
    assert [r["city"] for r in got["pairs"]] == ["Paused"]
    assert (got["resumable_pairs"], got["held_pairs"]) == (1, 1)
    assert got["units_left_by_channel"] == {"mapillary": 7}


def test_an_offset_stamp_is_read_in_utc(rca, tmp_path):
    """22:00 at -07:00 is 05:00 the next day in UTC. Killed by dropping the conversion."""
    success = "2026-09-01T22:00:00-07:00"
    conn = _catalog(rca, tmp_path, [("a", "gsv", success, None)])
    day = rca.first_due(success, rca.NEW_WALL)
    assert "a" in rca.due_pairs(conn, day, rca.NEW_CYCLE)["gsv"]
    assert "a" not in rca.due_pairs(conn, day - timedelta(days=1), rca.NEW_CYCLE)["gsv"]


def test_mapillary_only_due_leaves_out_what_gsv_brings_and_counts_a_city_once(rca, tmp_path):
    """Killed by counting a city gsv is due on (Both), by counting Pair's walk again, and
    by dropping the walks (Walk)."""
    old, fresh = "2026-09-20T09:00:00+00:00", "2026-12-20T09:00:00+00:00"
    # On DEFAULTS, in its order: a default member with no row at all is due.
    ages = {
        "Both": (old, fresh, old, old),
        "Pair": (fresh, fresh, old, old),
        "Walk": (fresh, fresh, fresh, old),
        "New": (None, fresh, fresh, fresh),
    }
    rows = [
        (c, p, at, None) for c, ats in ages.items() for p, at in zip(DEFAULTS, ats, strict=True)
    ]
    conn = _catalog(rca, tmp_path, rows)
    got = rca.due_summary(rca.due_pairs(conn, rca.SNAPSHOT_DAY, rca.OLD_CYCLE))
    assert got["mapillary_only_due"] == {"cities": 2, "grid": 1, "walk_only": 1}
    assert got["due"] == {"gsv": 2, "mapillary": 2, "mapillary_streets": 3}
    assert got["never_collected"] == {"gsv": 1}


def test_a_fill_candidate_is_between_the_floor_and_the_new_wall(rca, tmp_path):
    """100 days is past the old wall and short of the new one. Killed by asking at the old
    wall (Middle) and by ignoring the floor (Young) or the wall (Due)."""
    day = date(2027, 1, 4)
    rows = [
        (city, channel, f"{day - timedelta(days=age)}T00:00:00+00:00", None)
        for city, age in (("Young", 59), ("Middle", 100), ("Due", 173))
        for channel in DEFAULTS
    ]
    conn = _catalog(rca, tmp_path, rows)
    assert rca.fill_candidates(conn, 60, day) == 1
    assert rca.fill_candidates(conn, 101, day) == 0


def test_one_pass_prices_each_enabled_citys_latest_mapillary_grid_run_only(
    rca, tmp_path, monkeypatch
):
    """Through ``analyze``. Killed by summing every provider (gsv's 9,000), every run
    (the older 100) or a disabled city's (Off, 7,000); the cities the fill can never
    admit, by pricing the grid alone."""
    at = "2026-10-20T00:00:00+00:00"
    states = [
        [city, channel, 1, at, enabled, 0, None]
        for city, enabled in (("A", 1), ("Half", 1), ("Off", 0))
        for channel in rca.CHANNELS
    ]
    runs = [
        ["A", "mapillary", "2026-10-20", 1730],
        ["A", "mapillary", "2026-07-20", 100],
        ["A", "gsv", "2026-10-20", 9000],
        ["Half", "mapillary", "2026-10-20", 301],
        ["Off", "mapillary", "2026-10-20", 7000],
    ]
    catalog = {
        "schedule_state": {"columns": COLUMNS, "rows": states},
        "runs": {"columns": ["city_id", "provider", "run_date", "api_requests"], "rows": runs},
    }
    conn = rca.load_catalog(catalog, str(tmp_path / "extract.db"))
    monkeypatch.setattr(rca, "simulate", lambda *a, **k: {})  # not under test: a year of nights
    record = rca.analyze({"catalog": catalog, "extracted_at": at, "launches": []}, conn)
    assert record["snapshot"]["enabled_cities"] == 2
    assert record["snapshot"]["mapillary_one_pass"] == {
        "requests": 2031,
        "per_day_at_83": 24,
        "per_day_at_173": 12,
    }
    # Half's grid fits the 600; its grid and walk do not.
    assert record["snapshot"]["fill_can_never_admit"] == {
        "cities": 2,
        "tiles": 2031,
        "over_the_ceiling_on_the_grid_alone": 1,
    }


def _nights(rca, tmp_path, rows, price, *, days, first=date(2027, 1, 4), floor=60, **constants):
    """``play`` with no start delay unless given: [(cities, tiles, due), ...] and the intervals."""
    with pytest.MonkeyPatch.context() as mp:
        for name, value in ({"FIRST_NIGHT": first, "START_DELAY_MIN": 0} | constants).items():
            mp.setattr(rca, name, value)
        conn = _catalog(rca, tmp_path, rows)
        nights, intervals = rca.play(conn, price, wall=173, floor=floor, seed=0, days=days)
    return [(n[1], n[2], n[4]) for n in nights], intervals


def _aged(cities, channels, days, before=date(2027, 1, 4)):
    at = f"{before - timedelta(days=days)}T00:00:00+00:00"
    return [(c, p, at, None) for c in cities for p in channels]


PAIR = ("gsv", "mapillary")


def test_the_model_keeps_the_floor_the_sunday_rest_and_the_rolling_ceiling(rca, tmp_path):
    """Three cities of 400 tiles, 100 days old: one fits 600, the night after starts with
    that 400 still inside 24 h, so they run on days 1, 3 and 5 and again 60 days after.
    Killed by a ceiling refilled nightly, by ignoring the floor, and by filling a Sunday."""
    price = {(c, "mapillary"): 400 for c in "abc"}
    nights, intervals = _nights(rca, tmp_path, _aged("abc", PAIR, 100), price, days=66)
    ran = [i for i, night in enumerate(nights) if night[0]]
    assert ran == [0, 2, 4, 61, 63, 65]
    assert all(tiles in (0, 400) for _, tiles, _ in nights)
    assert min(intervals) > 60
    sunday, _ = _nights(
        rca, tmp_path / "b", _aged("a", PAIR, 100), price, days=2, first=date(2027, 1, 3)
    )
    assert [n[0] for n in sunday] == [0, 1]


def test_the_models_timer_delay_gives_back_some_of_last_nights_room(rca, tmp_path):
    """The one thing a seed moves. Ten 50-tile cities a night fit 600 at 2 x 50; a start
    later than last night's lets its first ones age out. Killed by dropping the delay."""
    cities = [f"c{i:02}" for i in range(40)]
    price = {(c, "mapillary"): 50 for c in cities}
    rows = _aged(cities, (*PAIR, "mapillary_streets"), 100)
    conn = _catalog(rca, tmp_path, rows)
    served = {
        tuple(n[2] for n in rca.play(conn, price, wall=173, floor=60, seed=seed, days=4)[0])
        for seed in range(5)
    }
    assert len(served) > 1


def test_the_models_due_crawl_pauses_at_the_pool_and_goes_on(rca, tmp_path):
    """A due city of 1,500 tiles: 1,200, then the 300 left, once the first night's have
    aged out; the fill is held behind it. Killed by bounding the due phase at the fill's
    ceiling, by starting it over, and by filling behind a due backlog (b, on night 1)."""
    rows = _aged("a", PAIR, 200) + _aged("b", PAIR, 100)
    price = {("a", "mapillary"): 1500, ("b", "mapillary"): 10}
    nights, _ = _nights(rca, tmp_path, rows, price, days=3)
    assert [n[1] for n in nights] == [1200, 0, 310]
    assert [n[2] for n in nights] == [1, 1, 1]


@pytest.mark.parametrize("bound", ["CITY_CAP", "WINDOW_MIN"])
def test_the_models_night_ends_at_the_city_cap_and_at_the_window(rca, tmp_path, bound):
    """Five due cities, two a night: by the cap, or by a 5-minute window at 3 minutes a
    city. Killed by dropping either."""
    limits = {"CITY_CAP": {"CITY_CAP": 2}, "WINDOW_MIN": {"WINDOW_MIN": 5}}[bound]
    nights, _ = _nights(rca, tmp_path, _aged("abcde", ("gsv",), 200), {}, days=4, **limits)
    assert [n[0] for n in nights] == [2, 2, 1, 0]


def test_a_city_that_costs_the_tile_cdn_nothing_still_rests_on_sunday(rca, tmp_path):
    """Killed by resting only what has a price."""
    rows = _aged("a", ("mapillary",), 200)
    nights, _ = _nights(rca, tmp_path, rows, {}, days=2, first=date(2027, 1, 3))
    assert [n[0] for n in nights] == [0, 1]


def test_a_due_panoramax_channel_left_over_holds_the_fill_off_it(rca, tmp_path):
    """Two due cities of 5,000 against a budget of 8,000: b waits a night, and the fill
    leaves c, a Panoramax member, alone that night. Killed by not counting the backlog."""
    rows = _aged("ab", ("panoramax",), 200) + _aged("c", ("gsv", "panoramax"), 100)
    price = {("a", "panoramax"): 5000, ("b", "panoramax"): 5000, ("c", "panoramax"): 10}
    nights, _ = _nights(rca, tmp_path, rows, price, days=2)
    assert [n[0] for n in nights] == [1, 2]


@pytest.mark.parametrize("due, served", [(1, 0), (2, 600)])
def test_the_model_reads_the_window_at_each_admission_and_stamps_a_childs_end(
    rca, tmp_path, due, served
):
    """Night 1 fills a, b and c, whose 200 tiles each end 15, 30 and 45 minutes in. Night 2
    starts exactly 24 h later behind ``due`` 10-minute cities: after one, nothing has aged
    out and the fill is over; after two, a's 200 has, then b's and c's as d, e and f run.
    Killed by reading the window at the night's start and by stamping a launch's start."""
    rows = _aged("abc", PAIR, 101) + _aged("def", PAIR, 100)
    # Due on night 2; until then a fresh walk keeps them out of the fill.
    late = [f"z{i}" for i in range(due)]
    rows += _aged(late, ("gsv",), 172) + _aged(late, ("gsv_streets",), 5)
    price = {(c, "mapillary"): 200 for c in "abcdef"}
    nights, _ = _nights(rca, tmp_path, rows, price, days=2, CITY_OVERHEAD_MIN=10)
    assert [n[1] for n in nights] == [600, served]


def test_the_models_fill_leaves_tomorrows_due_work_its_room(rca, tmp_path):
    """t's 200 tiles are due tomorrow, so the fill may spend 400: a's 200, and then not
    b's 300, though 400 of the ceiling is unspent. Killed by reserving nothing and by
    leaving what the fill has spent out of that sum."""
    rows = _aged("a", PAIR, 101) + _aged("b", PAIR, 100)
    rows += _aged("t", ("mapillary",), 172) + _aged("t", ("gsv",), 5)
    price = {("a", "mapillary"): 200, ("b", "mapillary"): 300, ("t", "mapillary"): 200}
    nights, _ = _nights(rca, tmp_path, rows, price, days=1)
    assert nights[0][1] == 200


def test_the_models_fill_runs_and_charges_only_the_channels_a_city_has(rca, tmp_path):
    """k has only a KartaView sweep too long for the fill, so it is not a city run; g is on
    neither Mapillary nor Panoramax, whatever it is priced at there; w is on one Panoramax
    channel, whose 5,000 fit the 8,000 once. Killed by each one's own omission."""
    rows = _aged("k", ("kartaview",), 103) + _aged("g", ("gsv",), 102)
    rows += _aged("w", ("panoramax_streets",), 101)
    price = {("k", "kartaview"): 38, ("g", "mapillary"): 50, ("g", "panoramax"): 8000}
    price["w", "panoramax"] = 5000
    nights, _ = _nights(rca, tmp_path, rows, price, days=1)
    assert nights[0][:2] == (2, 0)


def test_the_models_due_crawl_is_not_started_for_a_few_tiles(rca, tmp_path):
    """Killed by dropping the launch floor."""
    price = {("a", "mapillary"): 10}
    nights, _ = _nights(rca, tmp_path, _aged("a", ("mapillary",), 200), price, days=1, POOL=4)
    assert nights[0][:2] == (0, 0)


def test_a_stamp_with_no_offset_is_utc(rca, monkeypatch):
    """As SQLite's julianday() reads it, whatever this machine's own zone."""
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        assert rca.first_due("2026-09-01T20:00:00", 173) == date(2027, 2, 22)
        assert rca._utc("2026-09-01T20:00:00") == rca._utc("2026-09-01T20:00:00+00:00")
    finally:
        monkeypatch.undo()
        time.tzset()


def test_visits_sooner_than_the_old_cycle_are_counted_apart_from_those_under_60(rca, monkeypatch):
    """The column that separates a floor of 60 from one of 90. Killed by counting it
    under 60."""
    night = (date(2027, 1, 4), 1, 10, 1.0, 0)
    monkeypatch.setattr(rca, "play", lambda *a: ([night], [59.0, 61.0, 82.9, 83.0, 174.0]))
    row = rca.simulate(None, {}, wall=173, floor=60, seed=0)
    assert (row["intervals_under_60_days"], row["intervals_under_83_days"]) == (1, 3)


def test_a_model_figure_is_the_median_over_the_seeds(rca, monkeypatch):
    """Killed by the mean (4)."""
    monkeypatch.setattr(rca, "SEEDS", (0, 1, 2))
    monkeypatch.setattr(rca, "simulate", lambda *a: {"seed": a[-1], "x": (1, 9, 2)[a[-1]]})
    record = rca.model(None, {}, 173, 60)
    assert record["over_seeds"] == {"x": {"median": 2, "min": 1, "max": 9}}


def test_a_summary_of_no_visits_and_no_spring_is_empty_not_an_error(rca, tmp_path):
    conn = _catalog(rca, tmp_path, _aged("a", ("gsv",), 1))
    row = rca.simulate(conn, {}, wall=173, floor=60, seed=0, days=5)
    assert row["interval_days_p50"] is None and row["peak_due_cities_march_june"] is None
    assert row["mapillary_refreshes"] == 0


def test_a_run_that_read_the_cache_is_priced_at_the_last_one_that_paid(rca):
    """Killed by taking the latest run's 0."""
    columns = ["city_id", "provider", "run_date", "api_requests"]
    rows = [
        ["A", "mapillary", "2026-10-20", 0],
        ["A", "mapillary", "2026-07-20", 44],
        ["B", "mapillary", "2026-10-20", 0],
    ]
    price = rca.latest_price({"runs": {"columns": columns, "rows": rows}})
    assert price == {("A", "mapillary"): 44, ("B", "mapillary"): 0}


def test_the_writeup_quotes_its_record(rca):
    """The figures the decision rests on, read out of the committed JSON. Killed by
    editing either file alone."""
    docs = _ROOT / "docs" / "experiments"
    text = (docs / "refresh-cycle-180.md").read_text(encoding="utf-8")
    record = json.loads((docs / "refresh-cycle-180_metrics.json").read_text(encoding="utf-8"))
    snapshot = record["snapshot"]
    paused = snapshot["paused_in_the_band"]
    before = snapshot["due_on"]["2026-12-31"]["wall_83"]["mapillary_only_due"]
    after = snapshot["due_on"]["2026-12-31"]["wall_173"]["mapillary_only_due"]
    assert f"from {before['cities']} cities to {after['cities']}" in text
    assert f"{paused['resumable_pairs']} pairs in {paused['cities']} cities" in text
    for channel, first in snapshot["first_due_again"].items():
        assert f"| `{channel}` | {first['first']} | {first['pairs']:,} |" in text
    price = snapshot["mapillary_one_pass"]
    assert (
        f"is {price['requests']:,} Mapillary requests**: {price['per_day_at_83']} a day over "
        f"83 days, {price['per_day_at_173']} over 173" in text
    )
    left = paused["units_left_by_channel"]
    assert (
        f"have {left['mapillary'] + left['mapillary_streets']} Mapillary tiles, "
        f"{left['panoramax'] + left['panoramax_streets']} Panoramax tiles and "
        f"{left['kartaview']:,} KartaView cells left" in text
    )
    assert f"took {paused['kartaview_last_launch_minutes_total']} min" in text
    for day, walls in snapshot["due_on"].items():
        old, new = walls["wall_83"], walls["wall_173"]
        only = old["mapillary_only_due"]
        row = f"| {day} | {old['due']['gsv']} / {only['cities']} ({only['grid']}"
        assert row in text and f"| {new['due'].get('gsv', 0)} / 0 |" in text, row
    shown = ("2027-01-04", "2027-01-11", "2027-01-18", "2027-02-01", "2027-02-15", "2027-03-01")
    for floor, counts in snapshot["fill_candidates_with_no_fill_in_between"].items():
        assert "| " + " | ".join(f"{counts[day]:,}" for day in shown) + " |" in text, floor
    for run in record["model"]["runs"]:
        spread = run["over_seeds"]
        row = f"| {run['wall_days']} / {run['floor_days']} | " + " | ".join(
            _spread(spread[key])
            for key in (
                "idle_nights_first_60",
                "mapillary_requests_weeks_1_8",
                "mapillary_requests_180_nights",
                "interval_days_p50",
                "intervals_under_60_days",
                "intervals_under_83_days",
                "peak_due_cities_march_june",
            )
        )
        assert f"{row} |" in text, row
        assert [row["seed"] for row in run["seeds"]] == list(rca.SEEDS)
    big = snapshot["fill_can_never_admit"]
    assert f"never take {big['cities']} cities, holding {big['tiles']:,} of the" in text
    assert f"Only {big['over_the_ceiling_on_the_grid_alone']} of them are over 600" in text
    # The two cities the runbook finishes first, and the trade the floor is chosen on.
    two = [p for p in paused["pairs"] if p["city"].split("--")[0] in ("melbourne", "dar-es-salaam")]
    tiles, cells = (
        sum(p["units"] - p["units_done"] for p in two if p["channel"] == channel)
        for channel in ("mapillary", "kartaview")
    )
    assert (
        f"hold {len(two)} of the {paused['resumable_pairs']} pairs, {tiles} of the "
        f"{left['mapillary'] + left['mapillary_streets']} Mapillary tiles and {cells:,} of the "
        f"{left['kartaview']:,}" in text
    )
    at = {
        run["floor_days"]: {key: cell["median"] for key, cell in run["over_seeds"].items()}
        for run in record["model"]["runs"]
        if run["wall_days"] == 173
    }
    more = at[60]["mapillary_requests_weeks_1_8"] - at[90]["mapillary_requests_weeks_1_8"]
    assert f"about {round(more, -2):,.0f} more Mapillary requests in the first 8 weeks" in text
    early, visits = at[60]["intervals_under_83_days"], at[60]["mapillary_refreshes"]
    assert (
        f"about {round(early, -1):.0f} times a year out of {round(visits, -2):,.0f} visits" in text
    )
    assert f"needs about {paused['kartaview_most_launches_left']} launches" in text


def _spread(cell):
    """A model figure as the writeup prints it: ``median (min–max)``, or one number."""
    median, low, high = (
        f"{v:,.0f}" if float(v).is_integer() else f"{v:,.1f}"
        for v in (cell["median"], cell["min"], cell["max"])
    )
    return median if low == high else f"{median} ({low}–{high})"
