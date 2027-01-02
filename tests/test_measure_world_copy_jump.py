"""Tests for scripts/measure_world_copy_jump.py (issue #478)."""

import sqlite3
from pathlib import Path

from scripts import measure_world_copy_jump as wcj

_CITY_JS = Path(__file__).resolve().parents[1] / "www" / "js" / "city.js"


def test_city_js_returns_to_the_city_copy_where_the_script_cuts_it():
    """The script's "main" variant is city.js with these two lines cut, one per
    handler, and its ``worldCopyJump`` one adds to these map options, once.

    It is also the only check outside the advisory browser job that the city
    map's moveend and click handlers call ``returnToCityCopy`` at all.
    """
    city_js = _CITY_JS.read_text(encoding="utf-8")
    assert [city_js.count(line) for line in wcj.RETURN_LINES] == [1, 1]
    assert city_js.count(wcj.MAP_OPTIONS) == 1


def test_a_view_is_wrapped_away_only_from_a_city_it_then_loses(tmp_path):
    """Half of a 1,440 px map is 1,012.5 degrees at zoom 0, halving per zoom.

    On the equator, 1 degree-wide grids. "near" has a 4.5 degree gap: under the
    7.9 of zoom 7, over the 3.96 of zoom 8. "west", on the other side, has 58.5:
    zoom 4. "middle" has 179.5, so only zoom 2 (253) shows it from +-180, and
    from the other side its far edge is 179.5 away too, so the view never loses
    it. The path holds a "#", which an unescaped SQLite URI would cut at.
    """
    path = tmp_path / "a#b.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE cities (city_id, center_lat, center_lon, grid_width_m)")
    con.executemany(
        "INSERT INTO cities VALUES (?, 0, ?, 111320)",
        [("west", -121.0), ("near", 175.0), ("across", 179.9), ("middle", 0.0)],
    )
    con.commit()
    con.close()

    out = wcj.wrapped_away_zooms(str(path), n=3)
    assert [(c["city_id"], c["closest_zoom"]) for c in out["nearest"]] == [
        ("near", 7),
        ("west", 4),
        ("middle", None),
    ]
    assert out["nearest"][0]["gap_degrees"] == 4.5
    assert (out["cities"], out["straddling"], out["never"]) == (4, 1, 1)
    assert out["cities_by_closest_zoom"] == {"4": 1, "7": 1}
