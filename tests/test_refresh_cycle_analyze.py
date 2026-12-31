"""The refresh-cycle study's analyzer (docs/experiments/refresh-cycle-180.md)."""

import importlib.util
import json
import sys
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
    failure test (Failing) or the resumable test (Grid, a gsv launch)."""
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
    (the older 100) or a disabled city's (Off, 7,000)."""
    at = "2026-10-20T00:00:00+00:00"
    states = [
        [city, channel, 1, at, enabled, 0, None]
        for city, enabled in (("A", 1), ("Off", 0))
        for channel in rca.CHANNELS
    ]
    runs = [
        ["A", "mapillary", "2026-10-20", 1730],
        ["A", "mapillary", "2026-07-20", 100],
        ["A", "gsv", "2026-10-20", 9000],
        ["Off", "mapillary", "2026-10-20", 7000],
    ]
    catalog = {
        "schedule_state": {"columns": COLUMNS, "rows": states},
        "runs": {"columns": ["city_id", "provider", "run_date", "api_requests"], "rows": runs},
    }
    conn = rca.load_catalog(catalog, str(tmp_path / "extract.db"))
    monkeypatch.setattr(rca, "simulate", lambda *a, **k: {})  # not under test: a year of nights
    record = rca.analyze({"catalog": catalog, "extracted_at": at, "launches": []}, conn)
    assert record["snapshot"]["enabled_cities"] == 1
    assert record["snapshot"]["mapillary_one_pass"] == {
        "requests": 1730,
        "per_day_at_83": 21,
        "per_day_at_173": 10,
    }


def test_the_model_keeps_the_floor_the_sunday_rest_and_the_fill_ceiling(rca, tmp_path):
    """Three aligned cities, 100 days old, at 400 tiles each: the fill's 600 takes one a
    night, never on a Sunday, and none again before the floor. Killed by filling on the
    rest day, by filling to the pool, and by ignoring the floor."""
    at = "2026-09-26T00:00:00+00:00"
    conn = _catalog(rca, tmp_path, [(c, p, at, None) for c in "abc" for p in ("gsv", "mapillary")])
    price = {(c, "mapillary"): 400 for c in "abc"}
    assert rca.FIRST_NIGHT == date(2027, 1, 4), "a Monday"
    run = rca.simulate(conn, price, wall=173, floor=60, days=70)
    # Jan 4, 5, 6; then nothing until each city is 60 whole days old again.
    assert run["mapillary_requests_weeks_1_2"] == 1200
    assert run["mapillary_requests_weeks_1_8"] == 1200
    assert run["mapillary_refreshes"] == 6
    assert run["idle_nights_first_60"] == 57
    # Started on a Sunday: that night is idle too, like the eight after it.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(rca, "FIRST_NIGHT", date(2027, 1, 3))
        sunday = rca.simulate(conn, price, wall=173, floor=60, days=60)
    assert (sunday["mapillary_refreshes"], sunday["of_which_sundays"]) == (3, 9)


def test_the_writeup_quotes_its_record():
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
        p5, p50, p90 = run["interval_days_p5_p50_p90"]
        row = (
            f"| {run['wall_days']} / {run['floor_days']} | {run['idle_nights_first_60']} "
            f"| {run['mapillary_requests_weeks_1_8']:,} | {p5} / {p50} / {p90} "
            f"| {run['intervals_under_60_days']} | {run['peak_due_cities_march_june']} |"
        )
        assert row in text, row
