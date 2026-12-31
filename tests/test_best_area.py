"""Tests for streetscape_street_analyzer.best_area (issue #493): the largest
>= 90%-covered square of a road walk, and its age figures.

Two kinds of fixture:

- **Lattice fixtures** (`cell_features`) put one short diagonal edge, or a few,
  in the middle of chosen 250 m cells and set each edge's ``length_m`` and
  ``coverage_fraction`` directly. `find_best_square` reads only those two
  properties and the edge's midpoint, so the cell sums are exactly what the
  test writes down, and a boundary case (exactly 90%, exactly 360 km) can be
  hit to the decimetre. Every vertex sits 100-150 m into its cell, and the
  lattice origin is the south-west vertex, so every midpoint lies 25 m inside
  its cell and no float rounding can move it across a cell boundary.
- **Walk fixtures** (`walk`) are real road walks built by the collector's own
  functions -- `generate_samples`, `compute_streetwalk_coverage`,
  `build_streetwalk_geojson` -- on a synthetic block grid with a synthetic
  collected CSV, so the frame check and the age figures run against an
  artifact exactly as production writes one.

Each test names the mutation it kills.
"""

from __future__ import annotations

import gzip
import json
import math
import re
from datetime import date, timedelta
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString

from streetscape_street_analyzer import best_area as ba
from streetscape_street_analyzer import street_coverage as sc
from streetscape_street_analyzer.road_sampling import generate_samples

LAT0, LON0 = 47.60, -122.33
CELL = 250.0
GOLDEN = Path(__file__).parent / "fixtures" / "streetwalk_coverage_golden.json"


# ── Lattice fixtures ────────────────────────────────────────────────────────


def _project(segments):
    """Fixture metres -> (lon, lat), with the projection's mid-latitude chosen
    so the module's own (bbox mid-latitude) scale reproduces these metres."""
    ys = [y for (a, b, *_rest) in segments for (_, y) in (a, b)]
    lat_mid = LAT0 + (min(ys) + max(ys)) / 2.0 / ba.M_PER_DEG_LAT
    kx = ba.M_PER_DEG_LON_AT_EQUATOR * math.cos(math.radians(lat_mid))

    def lonlat(x, y):
        return [LON0 + x / kx, LAT0 + y / ba.M_PER_DEG_LAT]

    return lonlat


def cell_features(cells, extra=()):
    """GeoJSON features: for each ``(row, col) -> [(length_m, cov[, highway])]``,
    one diagonal edge per entry, 100-150 m into the cell (offset 5 m per extra
    entry, so the midpoint stays inside). ``extra`` is a list of
    ``((x1, y1), (x2, y2), length_m, cov, highway, edge_id)`` in fixture metres.
    """
    segments = []
    for (row, col), entries in cells.items():
        for i, entry in enumerate(entries):
            length, cov = entry[0], entry[1]
            highway = entry[2] if len(entry) > 2 else "residential"
            x0, y0 = CELL * col + 100 + 5 * i, CELL * row + 100
            segments.append(
                ((x0, y0), (x0 + 40, y0 + 50), length, cov, highway, f"e{row}_{col}_{i}")
            )
    segments.extend(extra)
    lonlat = _project(segments)
    return [
        {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": [lonlat(*a), lonlat(*b)]},
            "properties": {
                "edge_id": edge_id,
                "highway": highway,
                "length_m": round(float(length), 1),
                "coverage_fraction": round(float(cov), 4),
            },
        }
        for a, b, length, cov, highway, edge_id in segments
    ]


def grid(rows, cols, length=700.0, cov=0.0):
    return {(r, c): [(length, cov)] for r in range(rows) for c in range(cols)}


def lattice_lonlat(features, x, y):
    """(lon, lat) of a point in LATTICE metres (origin at the SW vertex)."""
    lattice = ba.build_lattice(features)
    return lattice.to_lonlat(x, y)


def assert_window(square, features, row, col, k):
    """The square's bounds and centre are exactly cells row..row+k-1, col..col+k-1."""
    west, south = lattice_lonlat(features, col * CELL, row * CELL)
    east, north = lattice_lonlat(features, (col + k) * CELL, (row + k) * CELL)
    assert square.bounds == pytest.approx((west, south, east, north), abs=1e-6)
    assert square.center_lon == pytest.approx((west + east) / 2, abs=1e-6)
    assert square.center_lat == pytest.approx((south + north) / 2, abs=1e-6)


# ── find_best_square ────────────────────────────────────────────────────────


def test_a_covered_3km_block_in_an_uncovered_8km_city():
    """Kills the ladder walked upward (it would stop at 2) and any centre or
    bound offset by half a cell."""
    cells = grid(32, 32, 700.0, 0.0)
    for r in range(10, 22):
        for c in range(14, 26):
            cells[(r, c)] = [(700.0, 1.0)]
    features = cell_features(cells)
    square = ba.find_best_square(features)
    assert square.status == ba.FOUND
    assert square.side_km == 3
    assert square.capped is False
    assert square.coverage_pct == 100.0
    assert square.length_km == pytest.approx(144 * 0.7)
    assert (square.row, square.col) == (10, 14)
    assert_window(square, features, 10, 14, 12)
    assert len(square.edge_ids) == 144


def test_a_thinned_block_is_below_threshold_or_no_urban_area_by_the_rest_of_the_city():
    """86.4 km of covered street in a 3 km block is under the 90 km floor. With
    the rest of the city dense, some window is dense and none covered:
    below_threshold. With the rest sparse, nothing is dense: no_urban_area.
    Kills dropping the density test (the block would be found) and collapsing
    the two statuses into one."""
    for rest_length, expected in ((700.0, ba.BELOW_THRESHOLD), (100.0, ba.NO_URBAN_AREA)):
        cells = grid(32, 32, rest_length, 0.0)
        for r in range(10, 22):
            for c in range(14, 26):
                cells[(r, c)] = [(600.0, 1.0)]
        square = ba.find_best_square(cell_features(cells))
        assert square.status == expected, rest_length
        assert square.side_km is None and square.coverage_pct is None


def test_the_cap_and_a_5km_town():
    """A fully covered 8 km city is side 6, capped; a 5 km one is side 5, not
    capped. Kills `capped = True` and a ladder that stops at 5."""
    big = ba.find_best_square(cell_features(grid(32, 32, 700.0, 1.0)))
    assert (big.status, big.side_km, big.capped) == (ba.FOUND, 6, True)
    small = ba.find_best_square(cell_features(grid(20, 20, 700.0, 1.0)))
    assert (small.status, small.side_km, small.capped) == (ba.FOUND, 5, False)


def test_motorways_are_excluded_both_ways():
    """A covered motorway through an uncovered dense grid finds nothing; the
    same edges retagged primary are found. The both-ways form keeps the test
    from passing on the grid alone. Kills removing the exclusion."""

    def city(highway):
        cells = grid(32, 32, 625.0, 0.0)
        for r in range(12, 20):
            cells[(r, 16)] = [(625.0, 0.0), (500_000.0, 1.0, highway)]
        return cell_features(cells)

    assert ba.find_best_square(city("motorway")).status == ba.BELOW_THRESHOLD
    assert ba.find_best_square(city("primary")).status == ba.FOUND
    # Only motorway is excluded: a trunk road counts (kills a wider exclusion).
    assert ba.find_best_square(city("trunk")).status == ba.FOUND


def test_an_edge_bins_by_its_true_midpoint_not_its_end_vertex():
    """A two-vertex edge from column 4 to column 8 has its midpoint in column 6
    and its end vertex (the pilot's ``co[len(co)//2]``) in column 8. The
    window over columns 0-7 is dense and 100% covered only if the edge counts
    in column 6; counted in column 8 it joins the window over columns 1-8,
    which is 88% covered. Kills the middle-vertex rule."""
    cells = {(r, c): [(600.0, 1.0)] for r in range(8) for c in range(8)}
    for r in range(8):
        cells[(r, 8)] = [(600.0, 0.0)]
    y = CELL * 3 + 130
    edge = ((CELL * 4 + 130, y), (CELL * 8 + 130, y), 2000.0, 1.0, "primary", "long")
    features = cell_features(cells, extra=[edge])
    lattice = ba.build_lattice(features)
    i = lattice.edge_ids.index("long")
    assert (lattice.edge_row[i], lattice.edge_col[i]) == (3, 6)
    square = ba.find_best_square(features)
    assert (square.status, square.side_km, square.col) == (ba.FOUND, 2, 0)
    assert square.coverage_pct == 100.0


def test_tie_breaks():
    """Kills argmax by float noise and a swapped key order."""
    # Two 100% windows: the one with more street wins, even to the east.
    cells = grid(8, 9, 650.0, 1.0)
    for r in range(8):
        cells[(r, 8)] = [(700.0, 1.0)]
    square = ba.find_best_square(cell_features(cells))
    assert (square.side_km, square.row, square.col) == (2, 0, 1)

    # Identical windows in one row at columns 0 and 1: west wins (kills east
    # first).
    square = ba.find_best_square(cell_features(grid(8, 9, 650.0, 1.0)))
    assert (square.side_km, square.row, square.col) == (2, 0, 0)

    # Identical windows at (row 0, col 1) and (row 1, col 0): south wins before
    # west. (0, 0) and (1, 1) each hold an uncovered corner and lose.
    cells = grid(9, 9, 650.0, 1.0)
    cells[(0, 0)] = [(650.0, 0.0)]
    cells[(8, 8)] = [(650.0, 0.0)]
    square = ba.find_best_square(cell_features(cells))
    assert (square.side_km, square.row, square.col) == (2, 0, 1)

    # 100% with less street beats 99.9% with more.
    cells = grid(8, 9, 650.0, 1.0)
    for r in range(8):
        cells[(r, 8)] = [(1000.0, 0.9955)]
    square = ba.find_best_square(cell_features(cells))
    assert (square.side_km, square.col, square.coverage_pct) == (2, 0, 100.0)


def test_the_threshold_is_inclusive_to_the_decimetre():
    """Exactly 90% qualifies; one covered decimetre fewer does not. The window
    is also exactly at the 40 km density floor. Kills `>` for `>=`, in either
    the coverage or the density test."""

    def city(covered_m, uncovered_m):
        cells = {(r, c): [(625.0, 0.0)] for r in range(8) for c in range(8)}
        for rc in sorted(cells)[:57]:
            cells[rc] = [(625.0, 1.0)]
        cells[sorted(cells)[57]] = [(covered_m, 1.0), (uncovered_m, 0.0)]
        return cell_features(cells)

    at = ba.find_best_square(city(375.0, 250.0))
    assert at.status == ba.FOUND
    assert (at.length_dm, at.covered) == (400_000, 360_000 * 10_000)
    below = ba.find_best_square(city(374.9, 250.1))
    assert below.status == ba.BELOW_THRESHOLD


def test_a_lattice_smaller_than_the_window():
    """A 23-cell town (narrower than the 24-cell 6 km window) holding 360 km
    of street is side 6, its square centred on the lattice; at 359 km it is
    side 5. Kills scaling the density area down to the extent, and anchoring
    the reported square at the origin."""

    def town(last_cell_m):
        cells = grid(23, 23, 678.0, 1.0)
        cells[(22, 22)] = [(last_cell_m, 1.0)]
        return cell_features(cells)

    features = town(2016.0)
    lattice = ba.build_lattice(features)
    assert (lattice.nx, lattice.ny) == (23, 23)
    assert ba.cells_per_side(6, ba.CELL_M) == 24
    assert lattice.total_length_dm == 3_600_000
    square = ba.find_best_square(features)
    assert (square.status, square.side_km, square.capped) == (ba.FOUND, 6, True)
    centre = 23 * CELL / 2
    lon_c, lat_c = lattice.to_lonlat(centre, centre)
    assert (square.center_lon, square.center_lat) == pytest.approx((lon_c, lat_c), abs=1e-6)
    west, south = lattice.to_lonlat(centre - 3000, centre - 3000)
    east, north = lattice.to_lonlat(centre + 3000, centre + 3000)
    assert square.bounds == pytest.approx((west, south, east, north), abs=1e-6)

    assert ba.find_best_square(town(1016.0)).side_km == 5


def test_motorway_only_and_empty_walks_are_no_urban_area():
    """Kills raising on a walk with nothing to bin."""
    motorways = cell_features(
        {(r, c): [(5000.0, 1.0, "motorway")] for r in range(8) for c in range(8)}
    )
    assert ba.find_best_square(motorways).status == ba.NO_URBAN_AREA
    assert ba.find_best_square([]).status == ba.NO_URBAN_AREA
    assert ba.build_lattice(motorways) is None


def test_non_default_parameters_reach_the_search():
    """Kills a find_best_square that ignores its keyword arguments."""
    # 85% covered and 12 km/km^2: found at 80%, not at 90%.
    cells = grid(32, 32, 750.0, 0.85)
    assert ba.find_best_square(cell_features(cells)).status == ba.BELOW_THRESHOLD
    assert ba.find_best_square(cell_features(cells), threshold_pct=80).status == ba.FOUND
    # 8 km/km^2: dense at 5, not at the default 10.
    sparse = cell_features(grid(32, 32, 500.0, 1.0))
    assert ba.find_best_square(sparse).status == ba.NO_URBAN_AREA
    assert ba.find_best_square(sparse, min_density=5).side_km == 6
    assert ba.find_best_square(cell_features(grid(32, 32, 700.0, 1.0)), min_density=15).status == (
        ba.NO_URBAN_AREA
    )
    # A 4.5 km town: side 4 on the default ladder, 3 on (2, 3), 2 on (2,).
    # `capped` is against the ladder passed: side 3 is the top of (2, 3)
    # (kills a cap read from the default ladder).
    town = cell_features(grid(18, 18, 700.0, 1.0))
    assert ba.find_best_square(town).side_km == 4
    assert ba.find_best_square(town).capped is False
    on_two_three = ba.find_best_square(town, sides_km=(2, 3))
    assert (on_two_three.side_km, on_two_three.capped) == (3, True)
    assert ba.find_best_square(town, sides_km=(2,)).side_km == 2
    with pytest.raises(ValueError, match="empty"):
        ba.find_best_square(town, sides_km=())
    with pytest.raises(ValueError, match="empty"):
        ba.find_best_square([], sides_km=())


def test_a_decimal_density_is_compared_exactly():
    """51.3 km of street in a 3 km window is exactly 5.7 km/km^2, which
    qualifies; in binary floats 5.7 * 3 * 3 * 10,000 is 513,000.00000000006
    and it would not. Kills a float comparison of a non-integer parameter."""
    cells = {(r, c): [(356.2, 1.0)] for r in range(12) for c in range(12)}
    cells[(11, 11)] = [(363.4, 1.0)]  # 143 x 356.2 + 363.4 = 51,300.0 m
    features = cell_features(cells)
    assert ba.build_lattice(features).total_length_dm == 513_000
    square = ba.find_best_square(features, sides_km=(3,), min_density=5.7)
    assert square.status == ba.FOUND
    assert ba.find_best_square(features, sides_km=(3,), min_density=5.7001).status == (
        ba.NO_URBAN_AREA
    )
    with pytest.raises(ValueError, match="decimal places"):
        ba.find_best_square(features, min_density=5.70001)
    # The guard counts decimal places, not the reduced denominator: 5.00025
    # is 20001/4000, which a denominator test would accept.
    with pytest.raises(ValueError, match="decimal places"):
        ba.find_best_square(features, min_density=5.00025)


def test_a_decimal_threshold_is_compared_exactly():
    """A 73 km window exactly 90.01% covered (65,707.3 m) qualifies at 90.01
    and not at 90.0101; in binary floats 90.01 * 730,000 * 10,000 is
    657,073,000,000.0001 and the window would not qualify. Kills the float
    product, a dropped or misplaced denominator, and an unguarded threshold."""
    cells = {(r, c): [(1140.6, 0.0)] for r in range(8) for c in range(8)}
    keys = sorted(cells)
    for rc in keys[:57]:
        cells[rc] = [(1140.6, 1.0)]
    cells[keys[57]] = [(693.1, 1.0), (447.5, 0.0)]
    cells[keys[63]] = [(1142.2, 0.0)]  # 63 x 1,140.6 + 1,142.2 = 73,000.0 m
    features = cell_features(cells)
    lattice = ba.build_lattice(features)
    assert (lattice.total_length_dm, lattice.total_covered) == (730_000, 657_073 * 10_000)
    assert ba.find_best_square(features, sides_km=(2,), threshold_pct=90.01).status == ba.FOUND
    assert ba.find_best_square(features, sides_km=(2,), threshold_pct=90.0101).status == (
        ba.BELOW_THRESHOLD
    )
    with pytest.raises(ValueError, match="decimal places"):
        ba.find_best_square(features, threshold_pct=90.00001)


def test_parameters_are_validated_before_the_empty_walk_returns():
    """An empty walk refuses a bad parameter exactly as a walk with edges does."""
    for walk_features in ([], cell_features(grid(8, 8, 700.0, 1.0))):
        with pytest.raises(ValueError, match="decimal places"):
            ba.find_best_square(walk_features, min_density=5.00001)
        with pytest.raises(ValueError, match="finite"):
            ba.find_best_square(walk_features, threshold_pct=float("nan"))


def test_a_walk_too_long_for_int64_is_refused():
    """Past the bound numpy wraps silently, and a 100%-covered walk reads below
    threshold. At 9.3 million km and a 4-place threshold the products leave
    int64; the walk is refused instead."""
    features = cell_features({(0, 0): [(9.3e10, 1.0)], (0, 8): [(0.0, 0.0)]})
    with pytest.raises(ValueError, match="int64"):
        ba.find_best_square(features, sides_km=(2,), threshold_pct=90.0001)
    # The same walk at an integer threshold is inside the bound and is found.
    assert ba.find_best_square(features, sides_km=(2,)).status == ba.FOUND


def test_the_coverage_fraction_is_rounded_not_truncated():
    """0.0003 x 10,000 is 2.9999999999999996 in floats: truncated it would be 2
    units, rounded 3. Kills int() for round() on the fraction (573 of the
    10,001 four-place fractions truncate)."""
    lattice = ba.build_lattice(cell_features({(0, 0): [(100.0, 0.0003)]}))
    assert lattice.total_covered == 1000 * 3


def test_a_prebuilt_lattice_must_match_the_cell_size():
    lattice = ba.build_lattice(cell_features(grid(8, 8, 700.0, 1.0)))
    assert ba.find_best_square(lattice).status == ba.FOUND
    with pytest.raises(ValueError):
        ba.find_best_square(lattice, cell_m=500)


# ── Walk fixtures (real artifacts) ──────────────────────────────────────────


def block_grid(lon0, lat0, size_m, block_m, *, extra=()):
    """A square street grid as the collector's edge frame: every block side is
    one two-vertex edge with a ``length`` of exactly ``block_m``. ``extra`` adds
    ``(edge_id, highway, [(lon, lat), ...])`` edges."""
    kx = 111_320.0 * math.cos(math.radians(lat0))
    n = int(size_m // block_m)

    def ll(i, j):
        return (lon0 + i * block_m / kx, lat0 + j * block_m / 110_540.0)

    rows = []
    for i in range(n + 1):
        for j in range(n):
            rows.append(
                (f"v{i}_{j}", "residential", float(block_m), LineString([ll(i, j), ll(i, j + 1)]))
            )
            rows.append(
                (f"h{j}_{i}", "residential", float(block_m), LineString([ll(j, i), ll(j + 1, i)]))
            )
    for edge_id, highway, coords in extra:
        rows.append((edge_id, highway, None, LineString(coords)))
    frame = gpd.GeoDataFrame(
        {
            "edge_id": [r[0] for r in rows],
            "highway": [r[1] for r in rows],
            "length": [r[2] for r in rows],
        },
        geometry=[r[3] for r in rows],
        crs="EPSG:4326",
    )
    return frame


def collected_for(
    samples, covered=lambda s: True, date_for=lambda s: "2025-06-01", provider="mapillary"
):
    """A collected CSV frame answering every sample: a pano on the spot when
    ``covered(sample)``, else ZERO_RESULTS. ``date_for`` may return None (an
    undated, NO_DATE pano)."""
    rows = []
    for s in samples.itertuples():
        cov = covered(s)
        when = date_for(s) if cov else None
        rows.append(
            {
                "query_lat": s.lat,
                "query_lon": s.lon,
                "pano_id": "p" if cov else None,
                "pano_lat": s.lat if cov else None,
                "pano_lon": s.lon if cov else None,
                "capture_date": when,
                "copyright_info": ("© Google" if provider == "gsv" else None) if cov else None,
                "status": ("OK" if when else "NO_DATE") if cov else "ZERO_RESULTS",
                "query_timestamp": "2026-07-08T00:00:00Z",
            }
        )
    return pd.DataFrame(rows)


def walk(
    edges, collected_fn, *, run_date="2026-07-08", provider="mapillary", spacing=50, match=25.0
):
    """Build a walk exactly as collect.py does; returns (features, collected)."""
    samples = generate_samples(edges, spacing)
    collected = collected_fn(samples)
    covered = sc.compute_streetwalk_coverage(edges, samples, collected, run_date, provider, match)
    geojson = sc.build_streetwalk_geojson(
        covered,
        city_id="test-city",
        provider=provider,
        run_date=run_date,
        spacing_m=spacing,
        match_dist_m=match,
        source_csv="x.csv.gz",
    )
    return json.loads(json.dumps(geojson))["features"], collected


def best(features, collected, *, run_date="2026-07-08", provider="mapillary", verify_frame="found"):
    return ba.compute_best_area(
        features,
        collected,
        run_date=run_date,
        provider=provider,
        spacing_m=50,
        match_dist_m=25.0,
        verify_frame=verify_frame,
    )


def _fresh_or_old(s):
    """Each 100 m edge has two samples: the first is fresh, the second old."""
    return "2025-06-01" if s.sample_idx == 0 else "2019-06-01"


def test_a_found_walk_carries_the_full_block():
    edges = block_grid(LON0, LAT0, 2000, 100)
    features, collected = walk(edges, lambda s: collected_for(s, date_for=_fresh_or_old))
    block = best(features, collected)
    assert set(block) == {
        "definition",
        "status",
        "side_km",
        "capped",
        "coverage_pct",
        "length_km",
        "center_lat",
        "center_lon",
        "bounds",
        "median_age_years",
        "fresh_pct",
        "dated_pct",
    }
    assert (block["definition"], block["status"], block["side_km"]) == (1, "found", 2)
    assert block["coverage_pct"] == 100.0
    assert block["fresh_pct"] == 50.0
    assert block["dated_pct"] == 100.0
    # Lower weighted median of two equal halves: the younger one.
    young = (pd.Timestamp("2026-07-08") - pd.Timestamp("2025-06-01")).total_seconds()
    assert block["median_age_years"] == round(young / (365.25 * 24 * 3600), 2)
    assert len(block["bounds"]) == 4


def test_regeneration_keeps_the_collection_zone():
    """The non-motorway grid sits just west of the -120 deg UTM boundary
    (zone 10) and a motorway runs 40 km east of it, so the whole frame's
    estimated zone is 11. The seam must regenerate in the zone the collector
    used -- the whole frame's -- bit for bit. Kills estimating the zone from
    the lattice box or from the member edges."""
    lat0 = 45.0
    motorway = ("m1", "motorway", [(-120.02, lat0 + 0.009), (-119.5, lat0 + 0.009)])
    edges = block_grid(-120.045, lat0, 2000, 100, extra=[motorway])
    non_motorway = edges[edges["highway"] != "motorway"]
    assert edges.estimate_utm_crs() != non_motorway.estimate_utm_crs()

    collector = generate_samples(edges, 50)
    features, collected = walk(edges, lambda s: collected_for(s))
    regenerated, _ = ba.regenerate_samples(features, 50)
    for column in ("edge_id", "sample_idx", "lat", "lon"):
        assert regenerated[column].tolist() == collector[column].tolist(), column

    subset = generate_samples(non_motorway, 50).set_index(["edge_id", "sample_idx"])
    joined = collector.set_index(["edge_id", "sample_idx"]).join(
        subset, rsuffix="_sub", how="inner"
    )
    assert ((joined["lat"] != joined["lat_sub"]) | (joined["lon"] != joined["lon_sub"])).any(), (
        "a subset-zone regeneration must differ, or this test pins nothing"
    )
    assert best(features, collected, verify_frame="all")["status"] == "found"


def _half_covered(samples):
    return collected_for(samples, covered=lambda s: s.sample_idx == 0)


def test_verify_frame_all_checks_every_status():
    """A stale artifact (one edge's covered_samples altered) of a
    below_threshold walk: "all" raises, "found" does not need the samples and
    returns the block. On a valid frame the two modes agree, for both a found
    and a below_threshold walk."""
    edges = block_grid(LON0, LAT0, 2000, 100)
    features, collected = walk(edges, _half_covered)
    assert best(features, collected)["status"] == "below_threshold"
    assert best(features, collected) == best(features, collected, verify_frame="all")

    stale = json.loads(json.dumps(features))
    stale[0]["properties"]["covered_samples"] += 1
    assert best(stale, collected) == {"definition": 1, "status": "below_threshold"}
    with pytest.raises(ba.BestAreaFrameError) as err:
        best(stale, collected, verify_frame="all")
    assert err.value.reason == ba.COVERED_COUNT_MISMATCH

    found, found_csv = walk(edges, lambda s: collected_for(s))
    assert best(found, found_csv) == best(found, found_csv, verify_frame="all")


def test_the_frame_check_covers_the_whole_walk():
    """A found walk whose stale edge lies OUTSIDE the square still raises in
    the default mode. Kills a check over the square's members only."""
    motorway = ("m1", "motorway", [(LON0 + 0.001, LAT0 + 0.001), (LON0 + 0.02, LAT0 + 0.001)])
    edges = block_grid(LON0, LAT0, 2000, 100, extra=[motorway])
    features, collected = walk(edges, lambda s: collected_for(s))
    square = ba.find_best_square(features)
    assert square.status == ba.FOUND and "m1" not in square.edge_ids
    stale = json.loads(json.dumps(features))
    i = next(i for i, f in enumerate(stale) if f["properties"]["edge_id"] == "m1")
    stale[i]["properties"]["covered_samples"] -= 1
    with pytest.raises(ba.BestAreaFrameError):
        best(stale, collected)


def test_the_frame_check_refuses_a_missing_sample_or_an_altered_count():
    edges = block_grid(LON0, LAT0, 2000, 100)
    features, collected = walk(edges, lambda s: collected_for(s))
    with pytest.raises(ba.BestAreaFrameError) as err:
        best(features, collected.iloc[1:])
    assert err.value.reason == ba.MISSING_SAMPLE_KEY

    stale = json.loads(json.dumps(features))
    stale[5]["properties"]["total_samples"] += 1
    with pytest.raises(ba.BestAreaFrameError) as err:
        best(stale, collected)
    assert err.value.reason == ba.SAMPLE_COUNT_MISMATCH

    stale = json.loads(json.dumps(features))
    stale[5]["properties"]["covered_samples"] -= 1
    with pytest.raises(ba.BestAreaFrameError) as err:
        best(stale, collected)
    assert err.value.reason == ba.COVERED_COUNT_MISMATCH


def test_verify_frame_rejects_an_unknown_mode():
    with pytest.raises(ValueError):
        best([], pd.DataFrame(), verify_frame="some")


# ── age_figures ─────────────────────────────────────────────────────────────


def _scored(rows):
    """rows: (edge_id, covered, capture_date or None)."""
    run = pd.Timestamp(RUN_LEAP)
    frame = pd.DataFrame(rows, columns=["edge_id", "covered_sample", "capture_date"])
    frame["capture"] = pd.to_datetime(frame["capture_date"])
    frame["age_years"] = (run - frame["capture"]).dt.total_seconds() / (365.25 * 24 * 3600)
    return frame


def _features(edges):
    """edges: edge_id -> (length_m, total_samples)."""
    return [
        {"properties": {"edge_id": e, "length_m": length, "total_samples": n}}
        for e, (length, n) in edges.items()
    ]


RUN_LEAP = "2028-03-01"


def test_fresh_is_two_calendar_years_inclusive_across_a_leap_day():
    """2026-03-01 is exactly two calendar years before 2028-03-01 (731 days,
    across 2028-02-29) and counts; 2026-02-28 does not. Kills the 365.25-day
    float cutoff (which drops 2026-03-01) and `>` for `>=`."""
    scored = _scored([("a", True, "2026-03-01"), ("b", True, "2026-02-28")])
    figures = ba.age_figures(
        scored, _features({"a": (100.0, 1), "b": (100.0, 1)}), {"a", "b"}, RUN_LEAP
    )
    assert figures["fresh_pct"] == 50.0


def test_fresh_share_is_length_weighted():
    """A 10 m one-sample fresh edge beside a 1,000 m ten-sample old edge is
    1.0% fresh, not 50% (per edge) or 9.1% (per sample). Kills the
    unweighted mean."""
    rows = [("short", True, "2027-06-01")] + [("long", True, "2020-06-01")] * 10
    figures = ba.age_figures(
        _scored(rows),
        _features({"short": (10.0, 1), "long": (1000.0, 10)}),
        {"short", "long"},
        RUN_LEAP,
    )
    assert figures["fresh_pct"] == 1.0


def test_undated_coverage_lowers_fresh_and_dated_but_not_the_median():
    dated = [
        ("a", True, "2027-06-01"),
        ("a", True, "2027-06-01"),
        ("b", True, "2021-06-01"),
        ("b", True, "2021-06-01"),
    ]
    edges = {"a": (100.0, 2), "b": (100.0, 2), "c": (100.0, 2)}
    before = ba.age_figures(_scored(dated), _features(edges), {"a", "b", "c"}, RUN_LEAP)
    after = ba.age_figures(
        _scored(dated + [("c", True, None), ("c", True, None)]),
        _features(edges),
        {"a", "b", "c"},
        RUN_LEAP,
    )
    assert (before["fresh_pct"], before["dated_pct"]) == (50.0, 100.0)
    assert (after["fresh_pct"], after["dated_pct"]) == (33.3, 66.7)
    assert after["median_age_years"] == before["median_age_years"]


def test_the_median_is_the_lower_weighted_median():
    """Two equal weights at ages ~1 and ~3: the lower one, not their mean; and
    a heavier old edge pulls it. Kills an interpolated or unweighted median."""
    edges = {"a": (100.0, 1), "b": (100.0, 1)}
    figures = ba.age_figures(
        _scored([("a", True, "2027-03-01"), ("b", True, "2025-03-01")]),
        _features(edges),
        {"a", "b"},
        RUN_LEAP,
    )
    young = (pd.Timestamp(RUN_LEAP) - pd.Timestamp("2027-03-01")).total_seconds() / (
        365.25 * 24 * 3600
    )
    assert figures["median_age_years"] == round(young, 2)
    heavy = ba.age_figures(
        _scored([("a", True, "2027-03-01"), ("b", True, "2025-03-01")]),
        _features({"a": (100.0, 1), "b": (300.0, 1)}),
        {"a", "b"},
        RUN_LEAP,
    )
    assert heavy["median_age_years"] > 2.9


def test_only_member_edges_and_covered_samples_count():
    scored = _scored([("a", True, "2027-06-01"), ("a", False, None), ("x", True, "2020-01-01")])
    figures = ba.age_figures(scored, _features({"a": (100.0, 2), "x": (100.0, 1)}), {"a"}, RUN_LEAP)
    assert (figures["fresh_pct"], figures["dated_pct"]) == (100.0, 100.0)


def test_no_dated_coverage_gives_a_null_median_never_zero():
    scored = _scored([("a", True, None)])
    figures = ba.age_figures(scored, _features({"a": (100.0, 1)}), {"a"}, RUN_LEAP)
    assert figures == {"median_age_years": None, "fresh_pct": 0.0, "dated_pct": 0.0}


# ── The score_walk_samples extraction ───────────────────────────────────────


def golden_inputs():
    """A walk mixing every per-sample case the scorer distinguishes: dated and
    undated present panos, a flat-only row, a pano past the match distance,
    a non-Google copyright, a duplicate CSV row and an unanswered sample."""
    edges = block_grid(LON0, LAT0, 400, 100)
    samples = generate_samples(edges, 30)
    rows = []
    for i, s in enumerate(samples.itertuples()):
        kind = i % 7
        base = {"query_lat": s.lat, "query_lon": s.lon, "query_timestamp": "2026-07-08T00:00:00Z"}
        if kind == 6:
            continue  # unanswered: no row at all
        rows.append(
            {
                **base,
                "pano_id": "p",
                "pano_lat": s.lat + (0.001 if kind == 3 else 0.0),
                "pano_lon": s.lon,
                "capture_date": None
                if kind in (1, 2)
                else (date(2020, 1, 1) + timedelta(days=37 * i)).isoformat(),
                "copyright_info": "© Someone Else" if kind == 4 else "© 2026 Google",
                "status": {1: "NO_DATE", 2: "FLAT_ONLY"}.get(kind, "OK"),
            }
        )
        if kind == 5:
            rows.append({**rows[-1], "capture_date": "2001-01-01"})  # a duplicate, dropped
    return edges, samples, pd.DataFrame(rows)


def golden_frame(provider):
    edges, samples, collected = golden_inputs()
    out = sc.compute_streetwalk_coverage(edges, samples, collected, "2026-07-08", provider, 25.0)
    columns = [c for c in out.columns if c != "geometry"]
    return json.loads(out[columns].to_json(orient="records"))


def test_compute_streetwalk_coverage_is_unchanged_by_the_extraction():
    """The committed golden frame was produced by compute_streetwalk_coverage
    BEFORE score_walk_samples was extracted from it (regenerate it only for a
    deliberate definition change, never to make this pass)."""
    golden = json.loads(GOLDEN.read_text())
    for provider in ("gsv", "mapillary"):
        assert golden_frame(provider) == golden[provider], provider


def test_the_scorer_is_shared_not_copied():
    """A tripwire, not a behaviour test: best_area imports the collector's
    scorer rather than defining its own. A later copy would break this."""
    assert ba.score_walk_samples is sc.score_walk_samples


# ── Review round 1 (PR #494): inputs the first suite did not reach ──────────


def _raw_features(edges):
    """GeoJSON features from ``(edge_id, [(lon, lat), ...], length_m, cov)``."""
    return [
        {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": [list(c) for c in coords]},
            "properties": {
                "edge_id": edge_id,
                "highway": "residential",
                "length_m": length,
                "coverage_fraction": cov,
            },
        }
        for edge_id, coords, length, cov in edges
    ]


def test_the_lattice_reads_coverage_fraction_not_the_any_imagery_share():
    """A dense grid with no 360-degree coverage but full any-imagery coverage
    is below threshold. Kills reading ``coverage_fraction_any``."""
    features = cell_features(grid(8, 8, 700.0, 0.0))
    for f in features:
        f["properties"]["coverage_fraction_any"] = 1.0
    assert ba.find_best_square(features).status == ba.BELOW_THRESHOLD


def test_a_bent_edge_bins_at_half_its_length_along_the_line():
    """An L-shaped edge (0,0) -> (600,0) -> (600,1400) m is 2,000 m long; half
    of it is 400 m up the second leg, at (600, 400): row 1, column 2. The
    chord midpoint and the bbox centre are (300, 700), row 2 column 1; a
    lost ``before`` offset gives (600, 1000), row 4; ``t = 0.5`` gives
    (600, 700), row 2. Kills each of those four midpoint rules."""
    lonlat = _project([((0.0, 0.0), (0.0, 1400.0))])
    coords = [lonlat(0.0, 0.0), lonlat(600.0, 0.0), lonlat(600.0, 1400.0)]
    lattice = ba.build_lattice(_raw_features([("bent", coords, 2000.0, 1.0)]))
    assert (lattice.edge_row[0], lattice.edge_col[0]) == (1, 2)


def test_the_projection_constants_at_60_north():
    """The lattice's own scale, pinned with literal coordinates. The lattice
    spans 60.0-60.5 N, so its mid-latitude is 60.25 and a degree of longitude
    is 111,320 * cos(60.25) = 55,239 m: 0.045077 deg east is 2,490 m, column 9
    (the south edge's 55,660 m would make it 2,509 m, column 10). A degree of
    latitude is 110,540 m: 0.022526 deg north is 2,490 m, row 9 (111,320 m
    would make it 2,508 m, row 10). Kills ``lat_mid = lat0`` and a wrong
    latitude scale."""
    d = 0.000005

    def tick(lon, lat):
        return [(lon - d, lat - d), (lon + d, lat + d)]

    features = _raw_features(
        [
            ("origin", [(10.0, 60.0), (10.0 + 2 * d, 60.0 + 2 * d)], 1.0, 1.0),
            ("north", tick(10.0001, 60.5 - d), 1.0, 1.0),
            ("east", tick(10.0 + d + 0.045077, 60.0001), 1.0, 1.0),
            ("up", tick(10.0001, 60.0 + d + 0.022526), 1.0, 1.0),
        ]
    )
    lattice = ba.build_lattice(features)
    east = lattice.edge_ids.index("east")
    up = lattice.edge_ids.index("up")
    assert lattice.edge_col[east] == 9
    assert lattice.edge_row[up] == 9


def test_coverage_ties_are_broken_on_the_exact_fraction():
    """A 5e11 m edge fully covered, alone in window A, against the same edge
    plus 0.1 m at 99.99% in window B. B's coverage is short of A's by 2e-17
    of itself -- under half a float ULP (and B's covered sum, 5e16 + 9,999,
    is not even a double), so in floats the two tie and B, with more street,
    wins. Exactly, A's 100% wins. The sums stay inside int64 (100 x 5e16).
    Kills a float key."""
    giant = (5.0e11, 1.0, "residential")
    cells = {(0, 1): [giant], (0, 0): [(0.1, 0.9999)], (0, 8): [(0.0, 0.0)]}
    square = ba.find_best_square(cell_features(cells), sides_km=(2,))
    assert (square.status, square.col, square.coverage_pct) == (ba.FOUND, 1, 100.0)


def test_compute_best_area_uses_the_committed_threshold():
    """An 89.5%-covered dense grid is below threshold; nothing is scored, so
    no CSV is needed. Kills a compute_best_area that passes its own
    parameters to the search."""
    block = ba.compute_best_area(
        cell_features(grid(8, 8, 700.0, 0.895)),
        None,
        run_date="2026-07-08",
        provider="mapillary",
        spacing_m=50,
        match_dist_m=25.0,
    )
    assert block == {"definition": ba.DEFINITION, "status": ba.BELOW_THRESHOLD}


def test_compute_best_area_passes_the_walks_own_parameters_to_the_scorer():
    """A GSV walk at spacing 30 m and match 40 m, run 2027-07-08: one sample's
    pano is 30 m off (covered at 40 m, not at 25 m) and one is third-party
    (not covered for gsv, covered for any other provider). The frame check
    passes only if the seam regenerates at 30 m, matches at 40 m and scores
    as gsv; the 2025-06-01 captures are 2.1 years old on the walk's own run
    date (stale) and 1.1 on 2026-07-08 (fresh). Kills hard-coded spacing,
    match distance, provider and run date in score_walk."""
    run_date = "2027-07-08"
    edges = block_grid(LON0, LAT0, 2000, 100)

    def collected_fn(samples):
        frame = collected_for(samples, date_for=lambda s: "2025-06-01", provider="gsv")
        frame.loc[0, "pano_lat"] = frame.loc[0, "query_lat"] + 30 / 110_540
        frame.loc[1, "copyright_info"] = "© A Photographer"
        return frame

    features, collected = walk(
        edges, collected_fn, run_date=run_date, provider="gsv", spacing=30, match=40.0
    )
    total = sum(f["properties"]["total_samples"] for f in features)
    covered = sum(f["properties"]["covered_samples"] for f in features)
    assert covered == total - 1  # the 30 m pano counts, the third-party one does not
    block = ba.compute_best_area(
        features,
        collected,
        run_date=run_date,
        provider="gsv",
        spacing_m=30,
        match_dist_m=40.0,
        verify_frame="all",
    )
    assert block["status"] == ba.FOUND
    assert block["fresh_pct"] == 0.0
    assert block["median_age_years"] == pytest.approx(2.1, abs=0.01)


def test_the_median_survives_a_float_sum_landing_one_ulp_short():
    """Weights 0.3, 0.1 and 0.2: half the total is exactly the first weight,
    but in floats 0.3 + 0.1 + 0.2 halves to 0.30000000000000004, one ULP past
    0.3. The lower median is the youngest sample. Kills dropping the epsilon."""
    figures = ba.age_figures(
        _scored([("a", True, "2027-03-01"), ("b", True, "2026-03-01"), ("c", True, "2025-03-01")]),
        _features({"a": (0.3, 1), "b": (0.1, 1), "c": (0.2, 1)}),
        {"a", "b", "c"},
        RUN_LEAP,
    )
    young = (pd.Timestamp(RUN_LEAP) - pd.Timestamp("2027-03-01")).total_seconds() / (
        365.25 * 24 * 3600
    )
    assert figures["median_age_years"] == round(young, 2)


def test_a_dated_sample_with_no_street_gives_no_median():
    """Only a zero-length edge is dated: the median has no weight to stand on."""
    figures = ba.age_figures(
        _scored([("a", True, None), ("b", True, "2027-03-01")]),
        _features({"a": (100.0, 1), "b": (0.0, 1)}),
        {"a", "b"},
        RUN_LEAP,
    )
    assert figures == {"median_age_years": None, "fresh_pct": 0.0, "dated_pct": 0.0}


def test_load_features_refuses_a_non_object_root(tmp_path):
    path = tmp_path / "list.json.gz"
    with gzip.open(path, "wt") as fh:
        json.dump([1, 2], fh)
    with pytest.raises(ValueError, match="not a GeoJSON object"):
        ba.load_features(str(path))


@pytest.mark.parametrize("value", [123, 0, {}])
def test_load_features_refuses_features_that_are_not_a_list(tmp_path, value):
    """0 and {} would otherwise read as an empty walk, and 123 as a walk."""
    path = tmp_path / "bad.json.gz"
    with gzip.open(path, "wt") as fh:
        json.dump({"features": value}, fh)
    with pytest.raises(ValueError, match="not a list"):
        ba.load_features(str(path))


def test_load_features_reads_a_missing_features_key_as_no_features(tmp_path):
    path = tmp_path / "none.json.gz"
    with gzip.open(path, "wt") as fh:
        json.dump({"type": "FeatureCollection"}, fh)
    assert ba.load_features(str(path)) == []


def test_the_pages_state_the_definition_the_module_computes():
    """The pages spell the threshold, the smallest side and the freshness window
    in their wording ("none ≥ 90%"), and no published block carries them. A
    changed definition must not leave the site describing the old one."""
    www = Path(__file__).resolve().parent.parent / "www"
    source = (www / "js" / "streetscape-utils.js").read_text(encoding="utf-8")
    declared = re.search(r"const BEST_AREA = \{(.*?)\};", source, re.S)
    assert declared, "streetscape-utils.js no longer declares BEST_AREA"
    fields = {k: int(v) for k, v in re.findall(r"(\w+): (\d+)", declared.group(1))}
    assert fields == {
        "thresholdPct": ba.THRESHOLD_PCT,
        "minSideKm": min(ba.SIDES_KM),
        "maxSideKm": max(ba.SIDES_KM),
        "freshYears": ba.FRESH_YEARS,
    }

    # The help paragraph spells them out in HTML, where no constant reaches.
    page = (www / "streets.html").read_text(encoding="utf-8")
    help_text = re.search(r'<p id="streets-best-area-help" hidden>(.*?)</p>', page, re.S)
    assert help_text, "streets.html no longer has its best-area help"
    words = " ".join(help_text.group(1).split())
    lo, hi = min(ba.SIDES_KM), max(ba.SIDES_KM)
    assert f"{lo} to {hi} km a side" in words
    assert f"at least {ba.THRESHOLD_PCT}% of the street length" in words
    assert f"{hi}+ km&quot;" in words
    assert f"None &ge; {ba.THRESHOLD_PCT}%" in words
    # And say where the columns are, since the default view does not have them.
    assert "&quot;Best area&quot; under Columns" in words
