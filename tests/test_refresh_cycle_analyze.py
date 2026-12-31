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
    """``rows``: (city, channel, last success, hold); an opt-in channel is a member here."""
    table = {
        "columns": COLUMNS,
        "rows": [[c, p, 1, at, 1, 0, hold] for c, p, at, hold in rows],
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
    newest (Done paused, then completed)."""
    in_band = "2026-09-20T09:00:00+00:00"
    rows = [
        ("Paused", "mapillary", in_band, None),
        ("Fresh", "mapillary", "2026-12-01T09:00:00+00:00", None),
        ("Old", "mapillary", "2026-06-01T09:00:00+00:00", None),
        ("Held", "mapillary", in_band, "stalled"),
        ("Done", "mapillary", in_band, None),
    ]
    conn = _catalog(rca, tmp_path, rows)

    def launch(city, day, mark):
        at = f"2026-12-{day}T10:00:00+00:00"
        return {
            "city": city,
            "channel": "mapillary",
            "date": at[:10],
            "header": at,
            "first": None,
            "last": None,
            "mtime": None,
            "marks": [mark],
            "units_done": 3,
            "unit_count": 10,
        }

    launches = [launch(city, 29, "paused") for city, *_ in rows]
    launches.append(launch("Done", 30, "completed"))
    got = rca.paused_pairs(conn, launches)
    assert [r["city"] for r in got["pairs"]] == ["Paused"]
    assert (got["resumable_pairs"], got["held_pairs"]) == (1, 1)
    assert got["units_left_by_channel"] == {"mapillary": 7}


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
    for run in record["model"]["runs"]:
        p5, p50, p90 = run["interval_days_p5_p50_p90"]
        row = (
            f"| {run['wall_days']} / {run['floor_days']} | {run['idle_nights_first_60']} "
            f"| {run['mapillary_requests_weeks_1_8']:,} | {p5} / {p50} / {p90} "
            f"| {run['intervals_under_60_days']} | {run['peak_due_cities_march_june']} |"
        )
        assert row in text, row
