"""
Many-city pano spacing study (scripts/pano_spacing_cities_*.py). Network-free.

What these pin, and why each would otherwise fail silently:

- The one-sequence estimators never read across sequences, and the two-sided
  gap is taken only where the two nearest neighbours are on opposite sides.
- The pooled measure counts per LOCATION and per PASS: two sequences one
  contributor uploaded on one day are one view, not two.
- A distinct pano at an identical position counts as a neighbour at 0 m (the
  earlier study's pooled estimator silently skipped those).
- City selection, the city draw and the tile lattice are deterministic, so the
  committed manifests replicate.
- The GSV collector sends nothing without the checklist flag, and its output
  can never be parsed as a production run file.
"""

import importlib.util
import json
import os
import sqlite3
import sys

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_ROOT, "scripts"))


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(PROJECT_ROOT, "scripts", name + ".py")
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sel = _load("pano_spacing_cities_select")
ana = _load("pano_spacing_cities_analyze")
tiles = _load("pano_spacing_cities_tiles")
col = _load("pano_spacing_cities_collect")
gsv = _load("pano_spacing_cities_gsv_analyze")


def test_two_nearest_gives_nn_and_a_two_sided_gap_only_for_interior_points():
    nn, gap = ana.two_nearest(np.array([0.0, 4.0, 10.0, 19.0]), np.zeros(4))
    assert nn.tolist() == [4.0, 4.0, 6.0, 9.0]
    # Endpoints have both nearest neighbours on ONE side, so no gap is reported.
    assert np.isnan(gap[0]) and np.isnan(gap[3])
    assert gap[1] == 5.0 and gap[2] == 7.5


def test_two_nearest_reports_no_gap_for_a_stationary_pair():
    nn, gap = ana.two_nearest(np.array([0.0, 0.0, 5.0]), np.zeros(3))
    assert nn[0] == 0.0 and np.isnan(gap[0])


def test_within_sequence_never_reads_across_sequences():
    # Two parallel drives 1 m apart, each at 10 m spacing: pooled NN would be 1 m.
    x = np.concatenate([np.arange(5) * 10.0, np.arange(5) * 10.0])
    y = np.concatenate([np.zeros(5), np.ones(5)])
    seq = np.array([0] * 5 + [1] * 5)
    nn, gap = ana.within_sequence(x, y, seq)
    assert np.all(nn == 10.0)
    assert np.nanmedian(gap) == 10.0


def test_within_sequence_leaves_short_sequences_unmeasured():
    nn, _ = ana.within_sequence(
        np.array([0.0, 5.0, 0.0, 5.0, 9.0]), np.zeros(5), np.array([0, 0, 1, 1, 1])
    )
    assert np.isnan(nn[:2]).all() and np.isfinite(nn[2:]).all()


def test_cell_stats_counts_passes_not_sequences_or_panos():
    # One 10 m cell, four panos, three sequences, but only two passes.
    x = np.array([1.0, 2.0, 3.0, 4.0])
    out = ana.cell_stats(x, np.ones(4), seq=np.array([0, 0, 1, 2]), passes=np.array([0, 0, 0, 1]))
    assert out["n_cells"] == 1
    assert out["panos_per_cell"]["p50"] == 4.0
    assert out["sequences_per_cell"]["p50"] == 3.0
    assert out["passes_per_cell"]["p50"] == 2.0
    assert out["cells_ge2_passes_pct"] == 100.0 and out["cells_ge3_passes_pct"] == 0.0
    assert sum(out["passes_hist"]) == 1 and out["passes_hist"][2] == 1


def test_pooled_sample_counts_a_distinct_pano_at_the_same_position():
    x = np.array([0.0, 0.0, 3.0, 50.0])
    out = ana.pooled_sample(x, np.zeros(4), np.array([0, 1, 2, 3]), np.random.default_rng(0))
    assert out["n_sampled"] == 4
    assert out["nn_zero_pct"] == 50.0  # the two coincident panos see each other at 0 m
    assert out["nn_beyond_10m_pct"] == 25.0  # the lone pano at 50 m


def test_pooled_sample_query_mask_limits_queries_not_neighbours():
    x = np.array([0.0, 2.0, 100.0])
    out = ana.pooled_sample(
        x,
        np.zeros(3),
        np.array([0, 1, 2]),
        np.random.default_rng(0),
        query_mask=np.array([True, False, False]),
    )
    assert out["n_sampled"] == 1 and out["nn_m"]["p50"] == 2.0


def _census_csv(path, rows):
    cols = ["query_lat", "query_lon", "pano_lat", "pano_lon", "pano_id", "capture_date", "status",
            "creator_id", "organization_id", "sequence_id", "is_pano", "on_foot"]  # fmt: skip
    pd.DataFrame(rows, columns=cols).to_csv(path, index=False)


def test_load_panos_keeps_only_present_360_rows_and_dedupes_by_image_id(tmp_path):
    p = tmp_path / "c.csv.gz"
    _census_csv(p, [
        (1, 1, 47.0, -122.0, "11", "2024-01-01", "OK", "c1", None, "s1", True, False),
        (1, 1, 47.0, -122.0, "11", "2024-01-01", "OK", "c1", None, "s1", True, False),  # duplicate id
        (1, 1, 47.1, -122.0, "12", None, "NO_DATE", "c1", None, "s1", True, None),
        (1, 1, 47.2, -122.0, "13", "2024-01-01", "OK", "c1", None, "s1", False, False),  # flat
        (1, 1, None, None, None, None, "ZERO_RESULTS", None, None, None, None, None),
    ])  # fmt: skip
    df = ana.load_panos(str(p), chunksize=2)
    assert sorted(df["pano_id"]) == ["11", "12"]


def test_load_panos_skips_a_pre_extras_run_instead_of_aborting(tmp_path):
    p = tmp_path / "old.csv.gz"
    pd.DataFrame({"pano_lat": [1.0], "pano_lon": [1.0], "status": ["OK"]}).to_csv(p, index=False)
    with pytest.raises(ana.SkipCity):
        ana.load_panos(str(p))


def test_weighted_quantile_and_creator_bootstrap_are_deterministic():
    v = np.array([1.0, 2.0, 3.0, 4.0])
    assert ana.weighted_quantile(v, np.ones(4), 0.5) == 2.0
    assert ana.weighted_quantile(v, np.array([1.0, 1.0, 1.0, 10.0]), 0.5) == 4.0
    # 200 distinct values in 200 clusters: the interval's endpoints move with the
    # RNG draw, so an unseeded bootstrap would not return one answer 20 times.
    v = np.arange(1.0, 201.0)
    cl = np.array([f"c{i}" for i in range(200)], dtype=object)
    cis = {tuple(ana.clustered_ci(v, np.ones(200), cl)) for _ in range(20)}
    assert len(cis) == 1


def test_creator_bootstrap_resamples_whole_creators_not_sequences():
    # Every sequence from ONE contributor: each replicate redraws that contributor
    # whole, so the interval collapses onto the median. Resampling sequences
    # instead would give a wide interval around it.
    v = np.arange(1.0, 201.0)
    one = np.array(["c"] * 200, dtype=object)
    assert ana.clustered_ci(v, np.ones(200), one) == [100.0, 100.0]


def _catalog(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE cities (city_id TEXT, country_code TEXT);
        CREATE TABLE runs (city_id TEXT, provider TEXT, run_date TEXT, csv_filename TEXT,
                           unique_panos INTEGER, coverage_rate_pct REAL);
        INSERT INTO cities VALUES ('a','us'),('b','DE'),('c','US');
        INSERT INTO runs VALUES
          ('a','mapillary','2026-08-01','a_m_old.csv.gz',99999,NULL),
          ('a','mapillary','2026-09-01','a_m_new.csv.gz',20000,NULL),
          ('a','gsv','2026-09-02','a_g.csv.gz',5,61.5),
          ('b','mapillary','2026-09-01','b_m.csv.gz',9999,NULL),
          ('c','mapillary','2026-07-01','c_m.csv.gz',50000,NULL);
        """
    )
    conn.commit()
    conn.close()


def test_select_pins_the_latest_run_and_applies_the_frame(tmp_path):
    db = str(tmp_path / "cat.db")
    _catalog(db)
    rows = sel.select_rows(db, sel.DEFAULT_SINCE, sel.DEFAULT_MIN_PANOS)
    # b is under the pano floor; c's only run predates the extras columns.
    assert rows == [
        ("a", "US", "2026-09-01", "a_m_new.csv.gz", 20000, "2026-09-02", "a_g.csv.gz", 61.5)
    ]


def test_select_opens_the_catalog_read_only(tmp_path):
    db = str(tmp_path / "cat.db")
    _catalog(db)
    before = os.path.getmtime(db), os.path.getsize(db)
    sel.select_rows(db, sel.DEFAULT_SINCE, 1)
    assert (os.path.getmtime(db), os.path.getsize(db)) == before
    assert not os.path.exists(db + "-wal")


def test_select_never_creates_a_catalog(tmp_path):
    # A read-write open of a wrong path creates an empty database there; read-only refuses.
    db = str(tmp_path / "typo.db")
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        sel.select_rows(db, sel.DEFAULT_SINCE, 1)
    assert not os.path.exists(db)


def test_files_from_adds_gsv_runs_only_for_named_cities():
    m = [
        {"city_id": "a", "mapillary_csv": "am", "gsv_csv": "ag"},
        {"city_id": "b", "mapillary_csv": "bm", "gsv_csv": "bg"},
        {"city_id": "c", "mapillary_csv": "cm", "gsv_csv": ""},  # no GSV run in the catalog
    ]
    assert sel.files_from(m) == ["am", "bm", "cm"]
    # A city without a GSV run adds no blank line to the rsync --files-from list.
    assert sel.files_from(m, {"b", "c"}) == ["am", "bm", "cm", "bg"]


def _manifest(n_us=30, countries=("DE", "FR", "CA", "MX", "BR", "IT", "ES", "NL", "BE", "CH", "AT", "SE",
                                  "DK", "PT", "CZ", "HU", "AU", "NZ", "IN", "ID")):  # fmt: skip
    rows = [
        {"city_id": f"us{i}", "country_code": "US", "gsv_csv": "g", "gsv_coverage_pct": "50"}
        for i in range(n_us)
    ]
    for c in countries:
        rows += [
            {"city_id": f"{c}{i}", "country_code": c, "gsv_csv": "g", "gsv_coverage_pct": "50"}
            for i in range(2)
        ]
    rows.append({"city_id": "thin", "country_code": "US", "gsv_csv": "g", "gsv_coverage_pct": "5"})
    return rows


def test_pick_cities_is_stratified_and_independent_of_manifest_order():
    m = _manifest()
    picked = tiles.pick_cities(m)
    assert [c["city_id"] for c in picked] == [
        c["city_id"] for c in tiles.pick_cities(list(reversed(m)))
    ]
    us = [c for c in picked if c["stratum"] == "us"]
    non_us = [c for c in picked if c["stratum"] == "non_us"]
    assert len(us) == tiles.N_US + tiles.RESERVES_PER_STRATUM
    assert len(non_us) == tiles.N_NON_US + tiles.RESERVES_PER_STRATUM
    assert len({c["country_code"] for c in non_us}) == len(non_us)  # one city per country
    assert "thin" not in {c["city_id"] for c in picked}  # under the GSV coverage floor


def test_eligible_cells_requires_both_providers_and_a_whole_cell():
    g = np.arange(10.0, 1000.0, 20.0)
    gx, gy = [a.ravel() for a in np.meshgrid(g, g)]
    full = len(gx)
    # Cell (0,0): full 20 m grid, all covered, 600 Mapillary panos -> eligible.
    # Cell (1,0): only a strip of grid points (the grid edge) -> not eligible.
    # Cell (0,1): full grid, all covered, but 400 Mapillary panos -> not eligible.
    # Cell (1,1): full grid, 600 Mapillary panos, but 20% GSV coverage -> not eligible.
    grid_x = np.concatenate([gx, np.full(50, 1010.0), gx, gx + 1000.0])
    grid_y = np.concatenate([gy, g, gy + 1000.0, gy + 1000.0])
    present = np.concatenate(
        [np.ones(full + 50 + full, dtype=bool), np.arange(full) % 5 == 0]  # 1 in 5 covered
    )
    # Mapillary panos at each cell's centre, in the same cell order.
    counts = (600, 600, 400, 600)
    centres = ((500.0, 500.0), (1500.0, 500.0), (500.0, 1500.0), (1500.0, 1500.0))
    mx = np.concatenate([np.full(n, c[0]) for n, c in zip(counts, centres, strict=True)])
    my = np.concatenate([np.full(n, c[1]) for n, c in zip(counts, centres, strict=True)])
    out = tiles.eligible_cells(mx, my, grid_x, grid_y, present)
    assert out[["cx", "cy"]].values.tolist() == [[0, 0]]


TILE = {
    "city_id": "x--y",
    "utm_epsg": "32610",
    "x0_m": "550000",
    "y0_m": "5270000",
    "tile_m": "1000",
}


def test_tile_lattice_is_a_5m_square_including_both_edges():
    pts = col.tile_lattice(TILE)
    assert len(pts) == 201 * 201
    assert (pts[0][2], pts[0][3]) == (0, 0) and (pts[-1][2], pts[-1][3]) == (200, 200)
    from pyproj import Transformer

    x, y = Transformer.from_crs(4326, 32610, always_xy=True).transform(pts[-1][1], pts[-1][0])
    assert abs(x - 551000) < 0.01 and abs(y - 5271000) < 0.01


def test_collector_output_is_not_a_run_filename():
    from streetscape_metadata_tracker import naming

    name = os.path.basename(col.snapshot_path("/tmp", "seattle--washington--united-states"))
    with pytest.raises(ValueError):
        naming.parse_filename(name)


def test_collector_sends_nothing_without_the_checklist_flag(tmp_path, monkeypatch):
    t = tmp_path / "tiles.csv"
    pd.DataFrame([TILE]).to_csv(t, index=False)

    def boom(*a, **k):
        raise AssertionError("a request was about to be sent")

    monkeypatch.setattr(col, "collect_points_async", boom)
    monkeypatch.setattr(col, "load_config", boom)
    with pytest.raises(SystemExit):
        col.main(["--tiles", str(t), "--out-dir", str(tmp_path / "o")])
    assert col.main(["--tiles", str(t), "--estimate"]) == 0
    assert not (tmp_path / "o").exists()


def _gsv_panos(xs, ys, months):
    from pyproj import Transformer

    lon, lat = Transformer.from_crs(32610, 4326, always_xy=True).transform(
        np.asarray(xs), np.asarray(ys)
    )
    return pd.DataFrame(
        {
            "city_id": "x--y",
            "pano_lat": lat,
            "pano_lon": lon,
            "capture_month": months,
            "swept_on": "2026-11-13",
        }
    )


def test_gsv_tile_measures_only_the_interior_but_uses_outside_panos_as_neighbours():
    # A street at 10 m spacing running through and beyond the tile.
    xs = 550000 + np.arange(
        -45, 1060, 10.0
    )  # off the guard line, so float round-trip cannot flip it
    out = gsv.gsv_tile(TILE, _gsv_panos(xs, np.full(len(xs), 5270500.0), ["2024-05"] * len(xs)))
    assert out["n_panos_found"] == len(xs)
    assert out["n_panos_measured"] == int(((xs >= 550060) & (xs <= 550940)).sum())
    assert out["pooled_nn_m"]["p50"] == 10.0 and out["pooled_gap_m"]["p50"] == 10.0
    assert out["pooled_shares"]["band_9_11_pct"] == 100.0
    # The first and last measured panos have their outer neighbour beyond the
    # guard line; only if outside panos count as neighbours is their gap defined.
    assert out["pooled_gap_m"]["n"] == out["n_panos_measured"]


def test_gsv_one_pass_separates_two_drives_from_different_months():
    xs = 550000 + np.arange(100, 900, 10.0)
    both = np.concatenate([xs, xs + 2.5])  # a second drive offset 2.5 m along the same street
    months = ["2022-06"] * len(xs) + ["2024-06"] * len(xs)
    out = gsv.gsv_tile(TILE, _gsv_panos(both, np.full(len(both), 5270500.0), months))
    assert out["pooled_nn_m"]["p50"] == 2.5
    assert out["one_pass_nn_m"]["p50"] == 10.0
    assert out["n_capture_months"] == 2


def test_pooled_gap_is_two_sided_across_sequences():
    # Three panos from three different sequences along a line: the middle one's
    # pooled gap is the mean of its two opposite neighbours; the ends have none.
    x = np.array([0.0, 3.0, 8.0])
    out = ana.pooled_sample(x, np.zeros(3), np.array([0, 1, 2]), np.random.default_rng(0))
    assert out["gap_m"] == {"n": 1, "p25": 4.0, "p50": 4.0, "p75": 4.0, "p90": 4.0, "p95": 4.0}
    assert sum(out["nn_hist"]) == 3 and sum(out["gap_hist"]) == 1


def test_pooled_spacing_weights_cities_by_population_not_sample_size():
    def city(nn_value, population):
        hist = np.zeros(len(ana.POOLED_EDGES))
        hist[int(nn_value / ana.POOLED_BIN_M)] = 10
        return {
            "pooled_sample": {
                "n_sampled": 10, "n_population": population, "nn_hist": hist.tolist(), "nn_zero_pct": 0.0,
                "gap_hist": hist.tolist(), "gap_m": {"n": 10},
            }
        }  # fmt: skip

    out = ana.pooled_spacing([city(1.0, 100), city(5.0, 900)])
    assert out["n_panos"] == 1000
    assert 5.0 <= out["nn_m"]["p50"] < 5.25  # the big city sets the median
    assert 1.0 <= out["nn_m"]["p10"] <= 1.25


def test_pooled_sample_reads_each_neighbour_cell_once():
    # One occupied cell: the eight absent neighbour cells must not alias onto it.
    x = np.array([1.0, 2.0, 3.0])
    out = ana.pooled_sample(x, np.ones(3), np.array([0, 1, 2]), np.random.default_rng(0))
    assert out["others_within_10m"]["p50"] == 2.0
    assert out["other_sequences_within_10m"]["p50"] == 2.0


def test_gsv_all_panos_counts_each_measured_pano_once_across_tiles():
    """The all-panos row is pano-weighted: a big tile outweighs a small one."""
    big = {"nn": np.full(90, 10.0), "gap": np.full(90, 10.0), "nn_month": np.full(90, 10.0)}
    small = {"nn": np.full(10, 3.0), "gap": np.full(10, np.nan), "nn_month": np.full(10, 3.0)}
    out = gsv.gsv_all_panos([big, None, small])
    assert out["n_tiles"] == 2
    assert out["pooled_nn_m"]["n"] == 100 and out["pooled_nn_m"]["p50"] == 10.0
    assert out["pooled_gap_m"]["n"] == 90
    assert out["pooled_shares"]["sub_5_pct"] == 10.0


def test_two_nearest_needs_more_than_120_degrees_for_a_gap():
    # Point 0's two neighbours are both 4 m away, at an angle of 110 or 130 degrees.
    for degrees, has_gap in ((110, False), (130, True)):
        a = np.radians(degrees)
        _, gap = ana.two_nearest(
            np.array([0.0, 4.0, 4 * np.cos(a)]), np.array([0.0, 0.0, 4 * np.sin(a)])
        )
        assert np.isfinite(gap[0]) == has_gap, degrees


def test_pass_codes_are_one_contributor_on_one_date():
    codes = ana.pass_codes(
        pd.Series(["a", "a", "a", "b"]), pd.Series(["2024-01-01", "2024-01-01", "2024-02-01", "2024-01-01"])
    )  # fmt: skip
    assert codes[0] == codes[1]  # same contributor, same day: one pass
    assert len({codes[0], codes[2], codes[3]}) == 3  # another day, or another contributor


def _utm_to_latlon(xs, ys, epsg=32610):
    from pyproj import Transformer

    lon, lat = Transformer.from_crs(epsg, 4326, always_xy=True).transform(
        np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
    )
    return np.asarray(lat), np.asarray(lon)


def test_analyze_city_builds_passes_from_contributor_and_date(tmp_path):
    """
    The pass rule at its construction site, end to end: four sequences in one
    10 m cell. s1 and s2 are one contributor's re-upload on one day, s3 the same
    contributor a month later, s4 another contributor that day at s1's exact
    positions. That is three passes, not four (sequences) and not two
    (contributors); only the re-upload's three panos are same-pass duplicates,
    though s4's share their positions too.
    """
    xs, ys = 550005.0 + np.array([-2.0, 0.0, 2.0]), np.full(3, 5270005.0)
    lat, lon = _utm_to_latlon(xs, ys)
    lat2, lon2 = _utm_to_latlon(xs + 0.5, ys + 1.0)
    rows = []
    for k, (seq, day, la, lo, creator) in enumerate(
        [("s1", "2024-01-01", lat, lon, "c1"), ("s2", "2024-01-01", lat, lon, "c1"),
         ("s3", "2024-02-01", lat2, lon2, "c1"), ("s4", "2024-01-01", lat, lon, "c2")]
    ):  # fmt: skip
        for m in range(3):
            rows.append(
                (1, 1, la[m], lo[m], str(10 * k + m), day, "OK", creator, None, seq, True, False)
            )
    p = tmp_path / "city.csv.gz"
    _census_csv(p, rows)
    row, _, _ = ana.analyze_city(str(p), "x--y")
    cells = row["pooled_cells"]
    assert cells["n_cells"] == 1
    assert cells["passes_per_cell"]["p50"] == 3.0
    assert cells["sequences_per_cell"]["p50"] == 4.0
    assert row["same_pass_duplicates_pct"] == round(100.0 * 3 / 12, 2)
    assert row["exact_position_shared_pct"] == round(100.0 * 9 / 12, 2)
    assert row["pooled_sample_collapsed"]["n_population"] == 9


def test_hist_summary_counts_cells_at_or_above_each_threshold():
    hist = np.zeros(ana.PASS_HIST_MAX + 1)
    hist[1], hist[2] = 3, 1  # three one-pass cells, one two-pass cell
    out = ana.hist_summary(hist)
    assert out["n_cells"] == 4 and out["p50"] == 1 and out["p90"] == 2
    assert out["cells_ge2_passes_pct"] == 25.0 and out["cells_ge3_passes_pct"] == 0.0


def test_pooled_spacing_weights_zero_share_and_scales_gap_by_its_defined_share():
    def city(zero_pct, population, gap_n):
        hist = np.zeros(len(ana.POOLED_EDGES))
        hist[4] = 10
        return {
            "pooled_sample": {
                "n_sampled": 10, "n_population": population, "nn_hist": hist.tolist(),
                "nn_zero_pct": zero_pct, "gap_hist": hist.tolist(), "gap_m": {"n": gap_n},
            }
        }  # fmt: skip

    out = ana.pooled_spacing([city(0.0, 100, 10), city(100.0, 900, 5)])
    assert out["nn_m"]["zero_pct"] == 90.0  # pano-weighted, not the mean of 0 and 100
    assert out["gap_m"]["defined_for_pct"] == round(100.0 * (100 + 450) / 1000, 2)


def _line_rows(seq, creator, x0, y0, n, first_id, spacing=4.0):
    lat, lon = _utm_to_latlon(x0 + spacing * np.arange(n), np.full(n, y0))
    return [
        (1, 1, lat[k], lon[k], str(first_id + k), "2024-05-01", "OK", creator, None, seq, True, False)
        for k in range(n)
    ]  # fmt: skip


def test_aggregate_dedupes_sequences_and_drops_a_city_nested_in_a_larger_one(tmp_path):
    """
    City "big" holds two 12-pano sequences and a 5-pano one; city "inner" holds
    one of big's sequences, the same images. inner is owned by big, so it is
    left out of every all-pano sum, the shared sequence is counted once, and the
    5-pano sequence is under the headline floor.
    """
    s1 = _line_rows("s1", "c1", 550000.0, 5270000.0, 12, 0)
    s2 = _line_rows("s2", "c2", 550000.0, 5270100.0, 12, 100)
    s3 = _line_rows("s3", "c3", 550000.0, 5270200.0, 5, 200)
    cache = tmp_path / "cache"
    cache.mkdir()
    for city, rows in (("big", s1 + s2 + s3), ("inner", s1)):
        _census_csv(tmp_path / f"{city}.csv.gz", rows)
        assert ana._worker((city, str(tmp_path / f"{city}.csv.gz"), str(cache))) == (city, None)
    rows = [json.loads((cache / f"{c}.json").read_text()) for c in ("big", "inner")]
    manifest = [
        {"city_id": "big", "country_code": "US"},
        {"city_id": "inner", "country_code": "US"},
    ]
    rec = ana.aggregate(rows, str(cache), manifest, {})
    assert rec["frame"]["n_panos_sum_over_cities"] == 41
    assert rec["frame"]["n_panos_distinct"] == 29
    assert rec["frame"]["n_cities_mostly_inside_a_larger_city"] == 1
    assert {r["city_id"]: r["in_larger_city_pct"] for r in rows} == {"big": 0.0, "inner": 100.0}
    assert rec["one_sequence"]["n_sequence_rows_before_dedup"] == 4
    assert rec["one_sequence"]["nn_m"]["all"]["n_sequences"] == 2  # s1 once; s3 under the floor
    assert rec["all_sources_pooled"]["cities_summed"] == 1
    assert rec["all_sources_pooled"]["spacing"]["all"]["n_panos"] == 29
    assert rec["frame"]["position_quantization_m"]["n_cities"] == 2
    assert set(rec["frame"]["position_quantization_m"]) == {"n_cities", "p5", "p50", "p95"}


def test_aggregate_wires_the_collapsed_row_and_weights_by_panos(tmp_path):
    """
    "big" holds s1, s2 and s4, a same-day re-upload of three of s2's panos by
    s2's contributor. "half" holds big's s1 plus a sequence of its own, so half
    its panos are big's: it is still summed, and those 12 count as shared.
    """
    s1 = _line_rows("s1", "c1", 550000.0, 5270000.0, 12, 0)
    s2 = _line_rows("s2", "c2", 550000.0, 5270100.0, 12, 100)
    s4 = [(*r[:4], str(300 + k), *r[5:9], "s4", *r[10:]) for k, r in enumerate(s2[:3])]
    s6 = _line_rows("s6", "c6", 550000.0, 5270300.0, 12, 600)
    cache = tmp_path / "cache"
    cache.mkdir()
    for city, rows in (("big", s1 + s2 + s4), ("half", s1 + s6)):
        _census_csv(tmp_path / f"{city}.csv.gz", rows)
        assert ana._worker((city, str(tmp_path / f"{city}.csv.gz"), str(cache))) == (city, None)
    rows = [json.loads((cache / f"{c}.json").read_text()) for c in ("big", "half")]
    manifest = [{"city_id": c, "country_code": "US"} for c in ("big", "half")]
    pooled = ana.aggregate(rows, str(cache), manifest, {})["all_sources_pooled"]
    assert pooled["cities_summed"] == 2
    assert pooled["n_panos_summed"] == 51
    assert pooled["n_panos_also_in_a_larger_city"] == 12
    assert pooled["spacing"]["all"]["n_panos"] == 51
    assert pooled["spacing"]["same_pass_duplicates_collapsed"]["n_panos"] == 48
    # Pano-weighted over the summed cities; the mean of big's and half's shares differs.
    assert abs(pooled["exact_positions"]["same_pass_duplicates_pct"] - 100.0 * 3 / 51) < 0.01
    assert abs(pooled["exact_positions"]["shared_with_another_pano_pct"] - 100.0 * 6 / 51) < 0.01


def _sweep_csv(path, rows):
    cols = ["query_lat", "query_lon", "query_timestamp", "pano_lat", "pano_lon", "pano_id",
            "capture_date", "copyright_info", "status"]  # fmt: skip
    pd.DataFrame(rows, columns=cols).to_csv(path, index=False)


def test_derive_publishes_no_pano_id_drops_third_party_and_flags_the_10m_sublattice(tmp_path):
    nodes = {(0, 0): 0, (1, 0): 0, (2, 1): 0, (1, 2): 0, (2, 0): 0, (2, 2): 0, (3, 3): 0}
    lat, lon = _utm_to_latlon(
        [550000 + 5 * i for i, _ in nodes], [5270000 + 5 * j for _, j in nodes]
    )
    q = dict(zip(nodes, zip(lat, lon, strict=True), strict=True))
    ts = "2026-11-13T21:00:00+00:00"

    def r(node, pano_id, copyright_info, status="OK", where=(47.6, -122.3)):
        return (*q[node], ts, *where, pano_id, "2024-06-01", copyright_info, status)

    _sweep_csv(
        col.snapshot_path(str(tmp_path), "x--y"),
        [
            r((0, 0), "A", "© Google"),  # official, on the 10 m sub-lattice
            r((1, 0), "A", "© Google"),  # the same pano again from a 5 m node
            # Official, found only at nodes with ONE odd index (on a 10 m line, not a node).
            r((2, 1), "B", "© 2026 Google", where=(47.7, -122.3)),
            r((1, 2), "B", "© 2026 Google", where=(47.7, -122.3)),
            r((2, 0), "C", "© A Photographer", where=(47.8, -122.3)),  # third party
            (*q[(2, 2)], ts, None, None, None, None, None, "ZERO_RESULTS"),
            (*q[(3, 3)], ts, None, None, None, None, None, "UNKNOWN_ERROR"),  # failed
        ],
    )
    table = gsv.derive_panos([TILE], str(tmp_path))
    assert list(table.columns) == [
        "city_id", "pano_lat", "pano_lon", "capture_month", "swept_on", "found_by_10m_sublattice"
    ]  # fmt: skip
    assert table["pano_lat"].tolist() == [47.6, 47.7]  # C (third party) is gone, A once
    assert table["found_by_10m_sublattice"].tolist() == [1, 0]

    (tmp_path / "collect_log.json").write_text(
        json.dumps({"tiles": {"x--y": {"started_at": ts, "finished_at": ts,
                                        "max_requests_per_minute": 100, "api_requests": 8, "points": 7}}})
    )  # fmt: skip
    sw = gsv.derive_sweeps([TILE], str(tmp_path)).iloc[0]
    assert (sw["failed_points"], sw["present_answers"], sw["official_answers"]) == (1, 5, 4)
    assert (sw["third_party_answers"], sw["official_panos"]) == (1, 2)
    assert sw["official_panos_on_10m_sublattice"] == 1 and sw["api_requests"] == 8


def test_committed_gsv_pano_table_carries_no_pano_id():
    path = os.path.join(gsv.DOCS_DIR, gsv.PANOS_TABLE)
    cols = pd.read_csv(path, nrows=0).columns.tolist()
    assert cols == [
        "city_id", "pano_lat", "pano_lon", "capture_month", "swept_on", "found_by_10m_sublattice"
    ]  # fmt: skip


def test_committed_gsv_figures_rederive_from_the_committed_tables(tmp_path):
    """The GSV half of the record re-runs from git alone, and gives what it says."""
    with open(os.path.join(gsv.DOCS_DIR, f"{gsv.TOPIC}_tiles_metrics.json")) as f:
        record = json.load(f)
    assert gsv.main(["--gsv-only", "--in-dir", str(tmp_path)]) == 0
    with open(tmp_path / "working_tiles_metrics.json") as f:
        fresh = json.load(f)
    assert fresh["gsv_sweep"] == record["gsv_sweep"]
    assert fresh["gsv_all_panos"] == record["gsv_all_panos"]
    for new, old in zip(fresh["tiles"], record["tiles"], strict=True):
        assert new["city_id"] == old["city_id"]
        for key in ("gsv", "sweep", "sublattice_10m"):
            assert new[key] == old[key], (old["city_id"], key)
    for block in ("all", "us", "non_us"):
        for k, v in record["across_tiles"][block].items():
            if k.startswith("gsv_"):
                assert fresh["across_tiles"][block][k] == v, (block, k)


def test_gsv_only_refuses_to_write_the_record(tmp_path):
    with pytest.raises(SystemExit):
        gsv.main(["--gsv-only", "--in-dir", str(tmp_path), "--docs-dir", str(tmp_path)])
    assert not list(tmp_path.iterdir())


def test_gsv_only_creates_a_missing_in_dir(tmp_path):
    """The documented ``--gsv-only --in-dir <path>`` must not need ``mkdir -p`` first."""
    out = tmp_path / "not" / "yet" / "there"
    assert gsv.main(["--gsv-only", "--in-dir", str(out)]) == 0
    assert (out / "working_tiles_metrics.json").is_file()
    assert (out / "working_tiles_summary.csv").is_file()


def test_lattice_index_rounds_to_the_nearest_node():
    # Projection round trips land a millimetre either side of a node.
    lat, lon = _utm_to_latlon(
        [550010.0 - 0.001, 550010.0 + 0.001], [5270005.0 + 0.001, 5270005.0 - 0.001]
    )
    i, j = gsv.lattice_index(TILE, lat, lon)
    assert i.tolist() == [2, 2] and j.tolist() == [1, 1]


def test_sweep_record_counts_a_rejected_tile():
    sweeps = pd.DataFrame(
        {
            "city_id": ["a", "b"], "started_at": ["2026-11-13T21:00:00+00:00"] * 2,
            "finished_at": ["2026-11-13T21:01:00+00:00", "2026-11-13T21:02:30+00:00"],
            "max_requests_per_minute": [24000, 24000], "api_requests": [10, 12],
            "lattice_points": [10, 10], "rejected": ["", "90% REQUEST_DENIED"], "failed_points": [0, 2],
        }
    )  # fmt: skip
    out = gsv.sweep_record(sweeps)
    assert out["rejected_tiles"] == 1 and out["minutes"] == 2.5 and out["api_requests"] == 22
    assert out["failed_points_by_tile"] == {"b": {"n": 2, "pct_of_lattice": 20.0}}


def test_same_pass_duplicates_need_the_same_pass_and_both_coordinates():
    passes = np.array([0, 0, 0, 1])
    lat = np.array([47.0, 47.0, 47.0, 47.0])
    lon = np.array([-122.0, -122.0, -122.1, -122.0])
    # Row 1 copies row 0. Row 2 shares only the latitude; row 3 is another pass.
    assert ana.same_pass_duplicates(passes, lat, lon).tolist() == [False, True, False, False]
