"""Tests for scripts/measure_world_copy_jump.py (issue #478)."""

import sqlite3
from pathlib import Path

import pytest

from scripts import measure_world_copy_jump as wcj

_CITY_JS = Path(__file__).resolve().parents[1] / "www" / "js" / "city.js"


def test_city_js_sets_the_option_where_the_script_removes_it():
    """The "off" variant is city.js with this line cut, so it must be there once.

    It is also the only check outside the advisory browser job that the city map
    sets ``worldCopyJump`` at all.
    """
    assert _CITY_JS.read_text(encoding="utf-8").count(wcj.OPTION_LINE) == 1


def test_seam_zoom_is_the_closest_view_that_shows_a_city_from_past_180(tmp_path):
    """Half of a 1,440 px map is 720 px: at zoom z a degree is 256 * 2^z / 360 px.

    On the equator, 1 degree-wide grids. "near" has a 4.5 degree gap: 410 px at
    zoom 7, 819 at zoom 8. "west", on the other side, has 58.5: 666 px at zoom 4.
    """
    path = tmp_path / "catalog.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE cities (city_id, center_lat, center_lon, grid_width_m)")
    con.executemany(
        "INSERT INTO cities VALUES (?, 0, ?, ?)",
        [("west", -121.0, 111_320), ("near", 175.0, 111_320), ("across", 179.9, 111_320)],
    )
    con.commit()
    con.close()

    out = wcj.seam_zooms(str(path), n=3)
    assert [c["city_id"] for c in out["nearest"]] == ["across", "near", "west"]
    assert [c["max_zoom_the_seam_can_show"] for c in out["nearest"]] == [None, 7, 4]
    assert out["nearest"][1]["gap_degrees"] == pytest.approx(4.5)
    assert out["nearest"][1]["city_width_px_there"] == pytest.approx(91.0, abs=0.1)
    assert (out["cities"], out["straddling"]) == (3, 1)
    assert out["cities_by_that_zoom"] == {"4": 1, "7": 1}
