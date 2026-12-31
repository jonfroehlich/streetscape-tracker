"""
What are Seattle's sub-5 m GSV panos? (issue #223)

    python scripts/grid_density_attribute.py                               # print the record
    python scripts/grid_density_attribute.py --docs-dir docs/experiments   # THE COMMITTED RECORD

Describes the panos whose nearest neighbour is under 5 m away ("sub5") beside the
ordinary ones at 9 to under 11 m ("band_9_11"), over the raw 5 m sweeps of
grid_density_collect.py and each area's frozen drive network. Every figure is
given for both, because a share of the sub-5 m panos alone says nothing.

Offline: no provider, no Overpass (a missing GraphML is refused, never fetched)
and no catalog, which is why this is not part of grid_density_analyze.py. All
three areas always run, so the record cannot be overwritten with a subset. The
three-tile block reads only committed tables and re-derives from git.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from grid_density_analyze import MATCH_DIST_M_DEFAULT, _official_present  # noqa: E402
from grid_density_common import DEFAULT_OUT_DIR, STUDY_AREAS, snapshot_csv_path  # noqa: E402
from pano_spacing_cities_collect import DEFAULT_TILES  # noqa: E402
from pano_spacing_cities_gsv_analyze import (  # noqa: E402
    DOCS_DIR,
    GUARD_M,
    PANOS_TABLE,
    inner_mask,
)
from pano_spacing_cities_tiles import read_tiles  # noqa: E402

from streetscape_metadata_tracker.fileutils import load_city_csv_file  # noqa: E402
from streetscape_metadata_tracker.naming import network_cache_filename  # noqa: E402
from streetscape_metadata_tracker.paths import get_default_data_dir  # noqa: E402

RECORD_NAME = "grid-density_attribution.json"
OFF_NETWORK_M = MATCH_DIST_M_DEFAULT  # the study's own pano-to-edge join distance
FAR_OFF_NETWORK_M = 50.0
NEAR_NODE_M = 15.0
OPPOSITE_DEG = 150.0
OFF_EDGE_DEG = (30, 45)
# The tiles pano-spacing-cities.md found with 10% or more of panos under 5 m.
TILES = (
    "amsterdam--north-holland--netherlands",
    "sydney--new-south-wales--australia",
    "zurich--zurich--switzerland",
)


def share(mask: np.ndarray) -> dict:
    return {
        "n": int(mask.sum()),
        "pct": round(100.0 * float(mask.mean()), 1) if len(mask) else None,
    }


def percentiles(values: np.ndarray) -> dict:
    qs = (10, 25, 50, 75, 90)
    return {f"p{q}": round(float(v), 1) for q, v in zip(qs, np.percentile(values, qs), strict=True)}


def populations(nn: np.ndarray) -> dict[str, np.ndarray]:
    """The two compared groups, on the half-open bins `spacing_shares` sums."""
    return {"sub5": nn < 5.0, "band_9_11": (nn >= 9.0) & (nn < 11.0)}


def capture_months(dates: pd.Series) -> np.ndarray:
    """'YYYY-MM' per pano, '' where the provider gave no date."""
    return dates.dt.strftime("%Y-%m").fillna("").to_numpy(dtype=object)


def nearest_two(x: np.ndarray, y: np.ndarray, chunk: int = 512) -> tuple[np.ndarray, ...]:
    """
    Per point: the nearest other point's index and distance, the second-nearest's
    distance, and the angle in degrees between the two directions (180 = one
    ahead and one behind). NaN where there is no second neighbour.

    Example:
        >>> i, d1, d2, angle = nearest_two(np.array([0.0, 3.0, 7.0]), np.zeros(3))
        >>> int(i[1]), float(d1[1]), float(d2[1]), float(angle[1])
        (0, 3.0, 4.0, 180.0)
    """
    n = len(x)
    index, d1 = np.zeros(n, dtype=int), np.full(n, np.nan)
    d2, angle = np.full(n, np.nan), np.full(n, np.nan)
    if n < 2:
        return index, d1, d2, angle
    for s in range(0, n, chunk):
        rows = np.arange(min(chunk, n - s))
        dx, dy = x[None, :] - x[s + rows, None], y[None, :] - y[s + rows, None]
        d = np.hypot(dx, dy)
        d[rows, s + rows] = np.inf
        order = np.argsort(d, axis=1)
        a = order[:, 0]
        index[s + rows], d1[s + rows] = a, d[rows, a]
        if n > 2:
            b = order[:, 1]
            turn = np.arctan2(dy[rows, b], dx[rows, b]) - np.arctan2(dy[rows, a], dx[rows, a])
            d2[s + rows] = d[rows, b]
            angle[s + rows] = np.degrees(np.abs(np.arctan2(np.sin(turn), np.cos(turn))))
    return index, d1, d2, angle


def same_month_track(x: np.ndarray, y: np.ndarray, month: np.ndarray) -> tuple[np.ndarray, ...]:
    """
    Whether each pano's two nearest panos OF ITS OWN MONTH lie on opposite sides
    (over 150 degrees apart, i.e. ahead and behind on one track), and the
    distances to them. An undated pano, or one with fewer than two others of its
    month, is not on opposite sides.
    """
    d1, d2, angle = (np.full(len(x), np.nan) for _ in range(3))
    for m in set(month) - {""}:
        g = np.flatnonzero(month == m)
        _, d1[g], d2[g], angle[g] = nearest_two(x[g], y[g])
    return angle > OPPOSITE_DEG, d1, d2


def edge_features(x: np.ndarray, y: np.ndarray, neighbour: np.ndarray, nodes, edges) -> dict:
    """Each pano against its nearest drive edge: distance, tags, and its neighbour's bearing."""
    import shapely
    from shapely import STRtree

    points = shapely.points(x, y)
    nearest = STRtree(edges.geometry.values).nearest(points)
    line = edges.geometry.values[nearest]
    at = shapely.line_locate_point(line, points)
    a = shapely.line_interpolate_point(line, np.maximum(at - 1.0, 0.0))
    b = shapely.line_interpolate_point(line, at + 1.0)
    tx, ty = shapely.get_x(b) - shapely.get_x(a), shapely.get_y(b) - shapely.get_y(a)
    vx, vy = x[neighbour] - x, y[neighbour] - y
    junctions = nodes[nodes["street_count"].astype(int) >= 3].geometry.values

    def tagged(col: str) -> np.ndarray:
        # OSM's bridge/tunnel columns are absent when no edge in the area has one.
        if col not in edges:
            return np.zeros(len(x), dtype=bool)
        return edges[col].notna().to_numpy()[nearest]

    return {
        "edge_m": shapely.distance(points, line),
        "oneway_false": ~edges["oneway"].astype(bool).to_numpy()[nearest],
        "bridge": tagged("bridge"),
        "tunnel": tagged("tunnel"),
        "within_15m_of_3way_node": shapely.distance(
            points, junctions[STRtree(junctions).nearest(points)]
        )
        <= NEAR_NODE_M,
        "off_edge_deg": np.degrees(
            np.arctan2(np.abs(tx * vy - ty * vx), np.abs(tx * vx + ty * vy))
        ),
    }


def modal(month: np.ndarray) -> str | None:
    counts = pd.Series(month[month != ""]).value_counts()
    return min(counts.index[counts == counts.max()]) if len(counts) else None


def without_month(x: np.ndarray, y: np.ndarray, month: np.ndarray, drop: str) -> dict:
    """Spacing shares with one capture month's panos removed and neighbours found again."""
    keep = month != drop
    _, nn, _, _ = nearest_two(x[keep], y[keep])
    return {"n_panos": int(keep.sum()), **{k: share(p) for k, p in populations(nn).items()}}


def describe_area(x: np.ndarray, y: np.ndarray, month: np.ndarray, nodes, edges) -> dict:
    """The sub-5 m panos beside the 9-11 m ones. Metric coordinates; month '' = undated."""
    neighbour, nn, _, _ = nearest_two(x, y)
    groups = populations(nn)
    f = edge_features(x, y, neighbour, nodes, edges)
    on = f["edge_m"] <= OFF_NETWORK_M
    opposite, d1, d2 = same_month_track(x, y, month)
    both_near = opposite & (d2 < 5.0)
    unknown = (month == "") | (month[neighbour] == "")
    other_month = ~unknown & (month != month[neighbour])
    top = modal(month[groups["sub5"]])

    out = {"n_panos": len(x), "n_undated": int((month == "").sum())}
    for name, g in groups.items():
        net = g & on
        out[name] = {
            **share(g),
            "edge_distance_p50_m": round(float(np.median(f["edge_m"][g])), 1) if g.any() else None,
            "off_network_25m": share(~on[g]),
            "off_network_50m": share(f["edge_m"][g] > FAR_OFF_NETWORK_M),
            "in_modal_month": share(month[g] == top),
            "neighbour_other_month": share(other_month[g]),
            "neighbour_month_unknown": share(unknown[g]),
            "opposite_sides": share(opposite[g]),
            "opposite_sides_both_under_5m": share(both_near[g]),
            "on_network": {
                "n": int(net.sum()),
                "neighbour_other_month": share(other_month[net]),
                "neighbour_month_unknown": share(unknown[net]),
                **{
                    k: share(f[k][net])
                    for k in ("oneway_false", "bridge", "tunnel", "within_15m_of_3way_node")
                },
                **{
                    f"neighbour_over_{deg}deg_off_edge": share(f["off_edge_deg"][net] > deg)
                    for deg in OFF_EDGE_DEG
                },
            },
        }
    if top is not None:
        m = month == top
        gaps = ((d1 + d2) / 2.0)[m & opposite]
        out["modal_month"] = {
            "month": top,
            "n_panos": int(m.sum()),
            "off_network_25m": share(~on[m]),
            "edge_distance_min_m": round(float(f["edge_m"][m].min()), 1),
            "edge_distance_max_m": round(float(f["edge_m"][m].max()), 1),
            "sub5_opposite_sides": share(opposite[m & groups["sub5"]]),
            "sub5_opposite_sides_both_under_5m": share(both_near[m & groups["sub5"]]),
            # Mean distance to the pano ahead and the one behind, where there is one of each.
            "two_sided_gap_m": {"n": len(gaps), **percentiles(gaps)} if len(gaps) else None,
        }
        out["without_modal_month"] = without_month(x, y, month, top)
    return out


def input_file(path: str) -> dict:
    """An input's name and content hash, which identify it wherever --raw-dir/--osm-dir pointed."""
    with open(path, "rb") as fh:
        return {"file": os.path.basename(path), "sha256": hashlib.sha256(fh.read()).hexdigest()}


def load_network(osm_dir: str, city_id: str):
    """(nodes, edges) in the area's UTM zone, and the GraphML's provenance. Never downloads."""
    import osmnx as ox

    path = os.path.join(osm_dir, network_cache_filename(city_id))
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"no frozen street network at {path}; this script never fetches one"
        )
    graph = ox.load_graphml(path)
    nodes, edges = ox.graph_to_gdfs(graph)
    crs = edges.estimate_utm_crs()
    provenance = {**input_file(path), "created_date": str(graph.graph.get("created_date"))}
    return nodes.to_crs(crs), edges.to_crs(crs), provenance


def area_block(raw_dir: str, osm_dir: str, key: str) -> dict:
    from pyproj import Transformer

    area = STUDY_AREAS[key]
    nodes, edges, provenance = load_network(osm_dir, area.city_id)
    sweep = snapshot_csv_path(raw_dir, area)
    df = _official_present(load_city_csv_file(sweep))
    panos = df.dropna(subset=["pano_lat", "pano_lon"]).drop_duplicates("pano_id")
    x, y = Transformer.from_crs(4326, edges.crs, always_xy=True).transform(
        panos["pano_lon"].to_numpy(dtype=float), panos["pano_lat"].to_numpy(dtype=float)
    )
    months = capture_months(panos["capture_date"])
    return {
        "sweep": input_file(sweep),
        "network": provenance,
        **describe_area(x, y, months, nodes, edges),
    }


def tiles_block() -> dict:
    """The same month and track figures for #500's three dense tiles, from its committed table."""
    from pyproj import Transformer

    panos = pd.read_csv(os.path.join(DOCS_DIR, PANOS_TABLE))
    by_city = {t["city_id"]: t for t in read_tiles(DEFAULT_TILES)}
    out = {}
    for city_id in TILES:
        tile, p = by_city[city_id], panos[panos["city_id"] == city_id]
        x, y = Transformer.from_crs(4326, int(tile["utm_epsg"]), always_xy=True).transform(
            p["pano_lon"].to_numpy(), p["pano_lat"].to_numpy()
        )
        month = p["capture_month"].fillna("").to_numpy(dtype=object)
        # That study's border rule: panos near the edge are neighbours but not measured.
        inner = inner_mask(x, y, tile)
        _, nn, _, _ = nearest_two(x, y)
        opposite, _, _ = same_month_track(x, y, month)
        groups = {k: g & inner for k, g in populations(nn).items()}
        top = modal(month[groups["sub5"]])
        out[city_id] = {
            "n_panos": int(inner.sum()),
            "modal_month": top,
            # The base rate: a month that is most of the tile is most of any part of it.
            "all_in_modal_month": share(month[inner] == top),
        }
        for name, g in groups.items():
            out[city_id][name] = {
                **share(g[inner]),
                "in_modal_month": share(month[g] == top),
                "opposite_sides": share(opposite[g]),
            }
    return out


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--raw-dir", default=DEFAULT_OUT_DIR, help="raw 5 m sweeps")
    parser.add_argument("--osm-dir", default=os.path.join(get_default_data_dir(), "osm_cache"))
    parser.add_argument("--docs-dir", help=f"write {RECORD_NAME} here instead of printing it")
    args = parser.parse_args(argv)
    try:
        areas = {key: area_block(args.raw_dir, args.osm_dir, key) for key in STUDY_AREAS}
    except FileNotFoundError as exc:
        parser.error(str(exc))
    record = {
        "_about": {
            "experiment": "grid-density",
            "writeup": "docs/experiments/grid-density.md",
            "issue": 223,
            "generated_by": "scripts/grid_density_attribute.py"
            + (f" --docs-dir {args.docs_dir}" if args.docs_dir else ""),
            "populations": "nearest official pano under 5 m (sub5), or 9 to under 11 m (band_9_11)",
            "thresholds": {
                "off_network_m": OFF_NETWORK_M,
                "far_off_network_m": FAR_OFF_NETWORK_M,
                "near_node_m": NEAR_NODE_M,
                "opposite_sides_over_deg": OPPOSITE_DEG,
                "tile_border_m": GUARD_M,
            },
        },
        "areas": areas,
        "tiles": tiles_block(),
    }
    text = json.dumps(record, indent=1) + "\n"
    if args.docs_dir:
        with open(os.path.join(args.docs_dir, RECORD_NAME), "w", encoding="utf-8") as fh:
            fh.write(text)
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
