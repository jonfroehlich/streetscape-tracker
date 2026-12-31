"""The spacing figures behind the wide view's square size (scripts/measure_square_spacing.py, #77)."""

import math

import numpy as np
import pandas as pd
import pytest

from scripts import measure_square_spacing as mss
from streetscape_metadata_tracker.download_common import lonlat_to_tile_frac

# One slippy-map cell's side at level 20 on the equator: 38.2 m, or 360/2^20 degrees.
CELL_DEG = 360 / 2**20


def _brute(lat, lon):
    x = np.radians(lon) * mss.EARTH_R_M * math.cos(math.radians(float(np.median(lat))))
    y = np.radians(lat) * mss.EARTH_R_M
    d = np.hypot(x[:, None] - x[None], y[:, None] - y[None])
    np.fill_diagonal(d, np.inf)
    d[d > mss.NEAR_M] = np.inf
    return np.sort(d, axis=1)[:, :2]


def test_the_two_nearest_are_those_of_a_brute_force_search():
    """Killed by stopping at the first radius, or by counting the point itself."""
    rng = np.random.default_rng(7)
    lat = 40 + rng.uniform(0, 0.003, 400)
    lon = -80 + rng.uniform(0, 0.003, 400)
    index, dist = mss.nearest_two(lat, lon)
    want = _brute(lat, lon)
    assert dist == pytest.approx(want)
    assert np.isinf(want).any() and np.isfinite(want).any(), "precondition: both kinds"
    assert (index[np.isfinite(dist[:, 0]), 0] != np.arange(400)[np.isfinite(dist[:, 0])]).all()


def test_the_cell_is_the_repos_tile():
    lat, lon = np.array([61.2, -33.4]), np.array([-149.9, 151.2])
    x, y = mss.tile_cells(lat, lon, 21)
    for k in range(2):
        fx, fy = lonlat_to_tile_frac(lon[k], lat[k], 21)
        assert (x[k], y[k]) == (int(fx), int(fy))


def test_cells_that_share_a_corner_touch_and_cells_with_one_between_do_not():
    """Three points on the equator in cells 0, 1 and 2 of one row (killed by calling
    adjacent cells apart, or cells two away touching)."""
    unit = CELL_DEG / 2  # a level-21 cell, 19.1 m
    lon = np.array([0.95, 1.05, 2.15]) * unit
    lat = np.zeros(3)
    index, dist = mss.nearest_two(lat, lon)
    # Nearest pairs: 0-1 (cells 0, 1), 1-0, 2-1 (cells 2, 1): all touch.
    row = mss.level_row(lat, lon, index, dist, 21)
    assert row["nearest_not_touching_pct"] == 0.0
    # Second nearest within 25 m: 1-2 (touch) and 0-2 (1.2 cells, 22.9 m; cells 0, 2).
    assert row["second_nearest_not_touching_pct"] == pytest.approx(66.7)
    assert row["cell_m"] == 19.1


def test_only_dated_360_panos_count_once():
    frame = pd.DataFrame(
        {
            "pano_id": ["a", "a", "b", "c", None],
            "pano_lat": ["1"] * 5,
            "pano_lon": ["2"] * 5,
            "capture_date": ["2020-01-01", "2020-01-01", "2020-01-01", None, "2020-01-01"],
            "is_pano": ["True", "True", "False", "True", "True"],
        }
    )
    assert list(mss.dated_panos(frame)["pano_id"]) == ["a"]
    assert list(mss.dated_panos(frame.drop(columns="is_pano"))["pano_id"]) == ["a", "b"]
