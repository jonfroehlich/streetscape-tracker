"""
Issue #223: what Seattle's sub-5 m GSV panos are (scripts/grid_density_attribute.py).

Network-free and synthetic, except that the committed record is checked against
the writeup and, for the three tiles whose panos are in git, against the data.
"""

import json
import os
import re
import sys

import geopandas as gpd
import numpy as np
import osmnx as ox
import pandas as pd
import pytest
from shapely.geometry import LineString, Point

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCS = os.path.join(PROJECT_ROOT, "docs", "experiments")
sys.path.insert(0, os.path.join(PROJECT_ROOT, "scripts"))

import grid_density_analyze as ga  # noqa: E402
import grid_density_attribute as att  # noqa: E402


def _network(**tags):
    """One 200 m two-way street along y=0: a 3-way node at each end, a 2-way one mid-street."""
    edges = gpd.GeoDataFrame(
        {"oneway": [False], **{k: [v] for k, v in tags.items()}},
        geometry=[LineString([(0, 0), (200, 0)])],
    )
    nodes = gpd.GeoDataFrame(
        {"street_count": [3, 2, 3]}, geometry=[Point(0, 0), Point(100, 0), Point(200, 0)]
    )
    return nodes, edges


def _months(n, month="2020-01"):
    return np.array([month] * n, dtype=object)


def test_an_off_network_pano_is_counted_off_and_reaches_no_tag_share():
    # Two pairs, each 3 m apart along x: one on the street, one 100 m north of it.
    x = np.array([100.0, 103.0, 100.0, 103.0])
    y = np.array([0.0, 0.0, 100.0, 100.0])
    s = att.describe_area(x, y, _months(4), *_network(bridge="yes"))["sub5"]
    assert s["n"] == 4
    assert s["off_network_25m"] == {"n": 2, "pct": 50.0}
    assert s["off_network_50m"] == {"n": 2, "pct": 50.0}
    on = s["on_network"]
    assert on["n"] == 2
    assert on["oneway_false"] == {"n": 2, "pct": 100.0}
    assert on["bridge"] == {"n": 2, "pct": 100.0}
    assert on["tunnel"] == {"n": 0, "pct": 0.0}  # the column is absent, as in Adrian's graph


def test_bearing_is_taken_from_the_edge_tangent():
    # A neighbour 3 m across the street, then one 3 m along it.
    across = att.describe_area(
        np.array([100.0, 100.0]), np.array([0.0, 3.0]), _months(2), *_network()
    )
    along = att.describe_area(
        np.array([100.0, 103.0]), np.array([0.0, 0.0]), _months(2), *_network()
    )
    for deg in (30, 45):
        assert across["sub5"]["on_network"][f"neighbour_over_{deg}deg_off_edge"]["pct"] == 100.0
        assert along["sub5"]["on_network"][f"neighbour_over_{deg}deg_off_edge"]["pct"] == 0.0


def test_describe_area_against_hand_counted_figures():
    """A street with three ordinary panos and close ones, and a second month's track off it."""
    street = {10: "2020-01", 20: "2020-01", 30: "2020-01"}  # 10 m apart
    street |= {100: "2020-01", 103: "2019-07"}  # a pair from two months, at the 2-way node
    street |= {150: "", 153: "", 156: ""}  # undated: must not pass for a track
    street |= {190: "2020-01", 194: "2020-01"}  # a pair near a 3-way node
    track = [30, 34, 36, 41.6, 60, 63.2]  # metres north of the street, at uneven gaps
    x = np.r_[list(street), np.full(6, 100)].astype(float)
    y = np.r_[np.zeros(10), track]
    month = np.array([*street.values(), *["2016-04"] * 6], dtype=object)
    r = att.describe_area(x, y, month, *_network())

    def n(count, of):
        return {"n": count, "pct": round(100 * count / of, 1)}

    s, b = r["sub5"], r["band_9_11"]
    assert (r["n_panos"], r["n_undated"], s["n"], b["n"]) == (16, 3, 12, 3)
    # Close: seven on the street, and five of the track's six (41.6 is 5.6 m from its neighbour).
    assert s["edge_distance_p50_m"] == 0.0  # the mean would be 18.6
    assert s["off_network_25m"] == n(5, 12)
    assert s["off_network_50m"] == n(2, 12)
    assert s["in_modal_month"] == n(5, 12)
    assert b["in_modal_month"] == n(0, 3)
    # Opposite: 34, 36 and 60 on the track, 190 on the street. Only 34 has both under 5 m.
    assert s["opposite_sides"] == n(4, 12)
    assert s["opposite_sides_both_under_5m"] == n(1, 12)
    on = s["on_network"]
    assert on["n"] == 7
    assert on["neighbour_other_month"] == n(2, 7)
    assert on["neighbour_month_unknown"] == n(3, 7)
    assert on["within_15m_of_3way_node"] == n(2, 7)
    assert b["on_network"]["within_15m_of_3way_node"] == n(1, 3)
    for deg in (30, 45):  # the track runs square to the street, but is not on it
        assert on[f"neighbour_over_{deg}deg_off_edge"] == n(0, 7)
    assert r["modal_month"] == {
        "month": "2016-04",
        "n_panos": 6,
        "off_network_25m": n(6, 6),
        "edge_distance_min_m": 30.0,
        "edge_distance_max_m": 63.2,
        "sub5_opposite_sides": n(3, 5),
        "sub5_opposite_sides_both_under_5m": n(1, 5),
        # Gaps 3, 3.8 and 10.8 m: the means of the distances ahead and behind.
        "two_sided_gap_m": {"n": 3, "p10": 3.2, "p25": 3.4, "p50": 3.8, "p75": 7.3, "p90": 9.4},
    }


def test_opposite_sides_tells_one_track_from_two_parallel_ones():
    n = 40
    single = att.describe_area(np.arange(n) * 3.0, np.zeros(n), _months(n), *_network())["sub5"]
    # Every pano but the two ends has one neighbour ahead and one behind.
    assert single["opposite_sides"]["n"] == n - 2
    assert single["opposite_sides_both_under_5m"]["n"] == n - 2

    # Two passes 3 m apart, each at 10 m: the second nearest is ahead or behind, not opposite.
    px = np.tile(np.arange(n) * 10.0, 2)
    py = np.repeat([0.0, 3.0], n)
    parallel = att.describe_area(px, py, _months(2 * n), *_network())["sub5"]
    assert parallel["n"] == 2 * n
    assert parallel["opposite_sides"]["n"] == 0


def test_opposite_sides_reads_only_the_panos_own_month():
    # One month at 6 m; another month's panos sit between them at 3 m.
    month = np.where(np.arange(20) % 2 == 0, "2016-04", "2019-07").astype(object)
    s = att.describe_area(np.arange(20) * 3.0, np.zeros(20), month, *_network())["sub5"]
    assert s["n"] == 20
    assert s["opposite_sides"]["n"] == 16
    assert s["opposite_sides_both_under_5m"]["n"] == 0


def test_an_undated_pano_is_never_from_a_different_month():
    # Three separate pairs: different months, one undated, both undated.
    x = np.array([10.0, 13.0, 60.0, 63.0, 110.0, 113.0])
    month = np.array(["2016-04", "2019-07", "2016-04", "", "", ""], dtype=object)
    s = att.describe_area(x, np.zeros(6), month, *_network())["sub5"]
    for block in (s, s["on_network"]):
        assert block["neighbour_other_month"] == {"n": 2, "pct": 33.3}
        assert block["neighbour_month_unknown"] == {"n": 4, "pct": 66.7}
    # The panos' own months, read off a frame: a missing date is "" and not the text "NaT".
    dates = pd.to_datetime(pd.Series(["2016-04-01", None]))
    assert att.capture_months(dates).tolist() == ["2016-04", ""]


def test_population_edges_match_the_writeups_histogram_bins():
    nn = np.array([0.0, 4.99, 5.0, 8.99, 9.0, 10.99, 11.0])
    pops = att.populations(nn)
    assert nn[pops["sub5"]].tolist() == [0.0, 4.99]
    assert nn[pops["band_9_11"]].tolist() == [9.0, 10.99]
    hist = ga.distance_histogram(nn, ga.NN_HIST_EDGES_M)
    shares = ga.spacing_shares(hist)
    assert shares["sub5_pct"] == pytest.approx(100 * pops["sub5"].mean())
    assert shares["band_9_11_pct"] == pytest.approx(100 * pops["band_9_11"].mean())


def test_removing_the_modal_month_measures_spacing_again():
    # A 10 m street, plus one month's panos beside its first five.
    x = np.r_[np.arange(10) * 10.0, np.arange(5) * 10.0 + 3.0]
    month = np.r_[_months(10), _months(5, "2016-04")]
    r = att.describe_area(x, np.zeros(15), month, *_network())
    assert r["sub5"]["n"] == 10
    assert r["modal_month"]["month"] == "2016-04"  # tied 5 to 5 with 2020-01: the earlier
    assert r["without_modal_month"] == {
        "n_panos": 10,
        "sub5": {"n": 0, "pct": 0.0},
        "band_9_11": {"n": 10, "pct": 100.0},
    }


def test_a_missing_network_is_refused_and_never_downloaded(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("tried to download a street network")

    from streetscape_street_analyzer import download_street_network as dsn

    for mod, names in (
        (ox, [n for n in dir(ox) if n.startswith("graph_from_") and n != "graph_from_gdfs"]),
        (dsn, ["fetch_graph", "fetch_street_edges"]),
    ):
        for name in names:
            monkeypatch.setattr(mod, name, boom)
    with pytest.raises(FileNotFoundError, match="adrian--oregon--united-states_streets_network"):
        att.load_network(str(tmp_path), "adrian--oregon--united-states")
    with pytest.raises(SystemExit):
        att.main(
            ["--raw-dir", str(tmp_path), "--osm-dir", str(tmp_path), "--docs-dir", str(tmp_path)]
        )
    assert not list(tmp_path.iterdir())


# ---- the committed record ----


@pytest.fixture(scope="module")
def record():
    with open(os.path.join(DOCS, att.RECORD_NAME), encoding="utf-8") as f:
        return json.load(f)


def test_record_agrees_with_the_studys_own_metrics(record):
    with open(os.path.join(DOCS, "grid-density_metrics.json"), encoding="utf-8") as f:
        study = json.load(f)["areas"]
    assert set(record["areas"]) == set(study)
    for key, area in record["areas"].items():
        hist = study[key]["distributions"]["pano_nearest_neighbor_m"]
        counts, edges = np.array(hist["counts"]), np.array(hist["bin_edges"][:-1])
        assert area["n_panos"] == study[key]["offsets"]["n_unique_official_panos"]
        assert area["sub5"]["n"] == counts[edges < 5].sum()
        assert area["band_9_11"]["n"] == counts[(edges >= 9) & (edges < 11)].sum()


def test_committed_tiles_rederive_from_the_committed_panos(record):
    assert att.tiles_block() == record["tiles"]
    with open(os.path.join(DOCS, "pano-spacing-cities_tiles_metrics.json"), encoding="utf-8") as f:
        published = {t["city_id"]: t["gsv"] for t in json.load(f)["tiles"]}
    for city_id, tile in record["tiles"].items():
        # The border mask is that study's, so its counts and shares are too.
        assert tile["n_panos"] == published[city_id]["n_panos_measured"]
        assert tile["sub5"]["pct"] == published[city_id]["pooled_shares"]["sub_5_pct"]


def _section():
    """Everything the writeup says about the sub-5 m panos: from the claim to finding 1b."""
    with open(os.path.join(DOCS, "grid-density.md"), encoding="utf-8") as f:
        text = f.read()
    start = text.index("**Seattle's sub-5 m mode is one capture month's imagery")
    return text[start : text.index("GSV exposes no run/sequence identifier")]


def _cell(s):
    """A share as the tables print it."""
    return f"{s['n']:,} ({s['pct']}%)"


def test_writeup_quotes_only_what_the_record_holds(record):
    """Every figure is pinned in its row or sentence; what is left over must be a definition."""
    seattle, corvallis = record["areas"]["seattle"], record["areas"]["corvallis"]
    s, b = seattle["sub5"], seattle["band_9_11"]
    pinned = [
        f"| Seattle | under 5 m (n = {s['n']:,}) | 9–11 m (n = {b['n']:,}) |",
        "| Median distance to the nearest drive edge "
        f"| {s['edge_distance_p50_m']} m | {b['edge_distance_p50_m']} m |",
    ]
    for label, key in (
        ("More than 25 m from every drive edge", "off_network_25m"),
        ("More than 50 m from every drive edge", "off_network_50m"),
        ("Captured 2016-04", "in_modal_month"),
        ("Two nearest same-month panos on opposite sides", "opposite_sides"),
        ("… and both under 5 m away", "opposite_sides_both_under_5m"),
    ):
        pinned.append(f"| {label} | {_cell(s[key])} | {_cell(b[key])} |")

    populations = [
        (f"{name}, {label}", area[pop]["on_network"])
        for name, area in (("Seattle", seattle), ("Corvallis", corvallis))
        for pop, label in (("sub5", "under 5 m"), ("band_9_11", "9–11 m"))
    ]
    pinned.append("| | " + " | ".join(f"{h} (n = {p['n']:,})" for h, p in populations) + " |")
    for label, key in (
        ("Neighbour from another capture month", "neighbour_other_month"),
        ("Neighbour's month or its own unknown", "neighbour_month_unknown"),
        ("Nearest edge `oneway=False`", "oneway_false"),
        ("Nearest edge tagged `bridge`", "bridge"),
        ("Nearest edge tagged `tunnel`", "tunnel"),
        ("Within 15 m of a node with `street_count` ≥ 3", "within_15m_of_3way_node"),
        ("Neighbour over 30° off the edge", "neighbour_over_30deg_off_edge"),
        ("Neighbour over 45° off the edge", "neighbour_over_45deg_off_edge"),
    ):
        pinned.append(f"| {label} | " + " | ".join(_cell(p[key]) for _, p in populations) + " |")

    pinned.append(
        "| Tile | Panos under 5 m | Of those, from their most common month "
        "| Of all the tile's panos, from that month | Of the 9–11 m panos, from that month "
        "| Under 5 m, on opposite sides | 9–11 m, on opposite sides |"
    )
    for name, city_id in zip(("Amsterdam", "Sydney", "Zurich"), att.TILES, strict=True):
        t = record["tiles"][city_id]
        close, band = t["sub5"], t["band_9_11"]
        pinned.append(
            f"| {name} | {close['n']} | {_cell(close['in_modal_month'])}, {t['modal_month']} "
            f"| {_cell(t['all_in_modal_month'])} | {_cell(band['in_modal_month'])} "
            f"| {_cell(close['opposite_sides'])} | {_cell(band['opposite_sides'])} |"
        )

    m, w = seattle["modal_month"], seattle["without_modal_month"]
    gap = m["two_sided_gap_m"]
    with open(os.path.join(DOCS, "pano-spacing-cities_tiles_metrics.json"), encoding="utf-8") as f:
        ordinary = json.load(f)["across_tiles"]["all"]["gsv_sub_5_pct"]
    assert m["n_panos"] == m["off_network_25m"]["n"]
    pinned += [
        f"All {m['n_panos']} panos dated {m['month']} are off the network, between "
        f"{m['edge_distance_min_m']} m and {m['edge_distance_max_m']} m from",
        f"For {m['sub5_opposite_sides']['pct']}% of the {s['in_modal_month']['n']} of them",
        f"p50 {gap['p50']}, p75 {gap['p75']}, p90 {gap['p90']} m",
        f"from {s['pct']}% to {w['sub5']['pct']}% ({w['sub5']['n']} of {w['n_panos']:,})",
        f"(IQR {ordinary['p25']}–{ordinary['p75']}%)",
        f"from {b['pct']}% to {w['band_9_11']['pct']}%",
        f"so {b['off_network_25m']['pct']}% of Seattle's ordinary panos",
    ]
    text = _section()
    for quote in pinned:
        assert text.count(quote) == 1, quote
        text = text.replace(quote, "")
    text = re.sub(r"\]\([^)]*\)|#\d+", "", text)  # link targets and issue numbers
    # Spacings, bands, thresholds, the 2x2 km tile, 20 tiles, and an example pair.
    definitions = {"2", "3", "5", "9", "10", "11", "20", "25", "60", "150"}
    assert set(re.findall(r"\d[\d,.]*\d|\d", text)) <= definitions


def test_other_writeups_quote_the_tiles_as_recorded(record):
    amsterdam, sydney, zurich = (record["tiles"][c] for c in att.TILES)

    def span(key):
        pcts = [round(t["sub5"][key]["pct"]) for t in (amsterdam, sydney, zurich)]
        return f"{min(pcts)}–{max(pcts)}%"

    whole = sydney["all_in_modal_month"]["pct"]
    for name, quotes in {
        "pano-spacing-cities.md": (
            f"In each tile {span('in_modal_month')} of these panos come from one capture month, "
            f"and {span('opposite_sides')} have",
            f"as in Seattle: {amsterdam['all_in_modal_month']['pct']}% and "
            f"{zurich['all_in_modal_month']['pct']}% of the tile's panos",
            f"In Sydney it is {whole}% of all the tile's panos and "
            f"{sydney['band_9_11']['in_modal_month']['pct']}% of the 9–11 m ones",
        ),
        "README.md": (f"(in Sydney that month is also {whole}% of the whole tile)",),
    }.items():
        with open(os.path.join(DOCS, name), encoding="utf-8") as f:
            text = f.read()
        for quote in quotes:
            assert quote in text, quote


def test_the_spacing_figure_labels_the_mode_as_mostly_one_month(tmp_path, monkeypatch):
    from matplotlib.axes import Axes

    drawn = []
    annotate = Axes.annotate
    monkeypatch.setattr(
        Axes,
        "annotate",
        lambda ax, text, *a, **k: drawn.append(text) or annotate(ax, text, *a, **k),
    )
    with open(os.path.join(DOCS, "grid-density_metrics.json"), encoding="utf-8") as f:
        ga.make_distribution_figures(json.load(f)["areas"], str(tmp_path), "")
    labels = [t for t in drawn if "second mode" in t]
    assert len(labels) == 1
    assert labels[0].endswith("11.4% under 5 m\n(mostly one off-street capture month)")
