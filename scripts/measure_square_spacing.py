#!/usr/bin/env python3
"""
How often do neighbouring panoramas fall in squares that do not touch? (#77)

The city map's wide view draws one small square per slippy-map cell that holds a
panorama (``SQUARE_FLOOR_M`` in ``www/js/pano-overview.js``). A covered street
reads as a line only while neighbouring panoramas land in touching cells, so the
smallest useful square is set by how far apart panoramas are. For each run file
and cell level this reports, over the dated panoramas with a neighbour within
``NEAR_M``, the share whose nearest (and second-nearest) neighbour is in a cell
that shares neither an edge nor a corner with their own.

Reads run CSVs already on disk and makes no network request. A census run's flat
images are left out, as they are on the map.

Usage:
    python scripts/measure_square_spacing.py --data-dir data \\
        --run pittsburgh--pa_width_19498_height_15510_step_20.csv.gz \\
        --out docs/experiments/city-map-wide-view_spacing.json
"""

import argparse
import json
import math
import os
import shlex
import sys

import numpy as np
import pandas as pd
import shapely

EQUATOR_M = 40075016.686
EARTH_R_M = 6378137.0
NEAR_M = 25.0
LEVELS = range(19, 25)


def dated_panos(frame):
    """One row per dated pano, 360 degrees only where the run says which are."""
    rows = frame.dropna(subset=["pano_id", "pano_lat", "pano_lon", "capture_date"])
    if "is_pano" in rows:
        rows = rows[rows["is_pano"].str.lower() == "true"]
    return rows.drop_duplicates("pano_id")


def tile_cells(lat, lon, level):
    """Slippy-map cell of each point, as two int64 arrays (x, y)."""
    n = 2**level
    s = np.sin(np.radians(lat))
    x = (lon + 180) / 360
    y = 0.5 - np.log((1 + s) / (1 - s)) / (4 * math.pi)
    return np.floor(x * n).astype(np.int64), np.floor(y * n).astype(np.int64)


def nearest_two(lat, lon):
    """Index of, and metres to, each point's nearest and second-nearest neighbour.

    Column 0 is the nearest. A neighbour farther than ``NEAR_M`` has distance inf.
    """
    lat0 = math.radians(float(np.median(lat)))
    x = np.radians(lon) * EARTH_R_M * math.cos(lat0)
    y = np.radians(lat) * EARTH_R_M
    index = np.zeros((len(x), 2), dtype=np.int64)
    dist = np.full((len(x), 2), np.inf)
    points = shapely.points(x, y)
    tree = shapely.STRtree(points)
    # Grow the radius, so a census run's dense streets never return thousands of
    # neighbours a point: two inside a radius are the two nearest of all.
    left = np.arange(len(x))
    radius = 1.0
    while len(left):
        src, dst = tree.query(points[left], predicate="dwithin", distance=radius)
        src = left[src]
        other = src != dst
        src, dst = src[other], dst[other]
        d = np.hypot(x[src] - x[dst], y[src] - y[dst])
        order = np.lexsort((d, src))
        src, dst, d = src[order], dst[order], d[order]
        first = np.r_[True, src[1:] != src[:-1]]
        rank = np.arange(len(src)) - np.maximum.accumulate(np.where(first, np.arange(len(src)), 0))
        for k in (0, 1):
            at = rank == k
            index[src[at], k], dist[src[at], k] = dst[at], d[at]
        if radius >= NEAR_M:
            break
        left = left[~np.isfinite(dist[left, 1])]
        radius = min(radius * 2, NEAR_M)
    return index, dist


def level_row(lat, lon, index, dist, level):
    """The cell size at a level and the shares not touching, in percent."""
    cx, cy = tile_cells(lat, lon, level)
    row = {
        "level": level,
        "cell_m": round(EQUATOR_M * math.cos(math.radians(float(np.median(lat)))) / 2**level, 1),
    }
    for k, name in enumerate(("nearest", "second_nearest")):
        near = np.isfinite(dist[:, k])
        j = index[near, k]
        apart = np.maximum(np.abs(cx[near] - cx[j]), np.abs(cy[near] - cy[j])) > 1
        row[f"{name}_not_touching_pct"] = round(100 * float(apart.mean()), 1)
    return row


def measure(path):
    panos = dated_panos(pd.read_csv(path, low_memory=False, dtype=str))
    lat = panos["pano_lat"].astype(float).to_numpy()
    lon = panos["pano_lon"].astype(float).to_numpy()
    index, dist = nearest_two(lat, lon)
    nearest = dist[np.isfinite(dist[:, 0]), 0]
    return {
        "file": os.path.basename(path),
        "dated_panos": len(panos),
        "median_lat": round(float(np.median(lat)), 2),
        "with_neighbour_pct": round(100 * len(nearest) / len(panos), 1),
        "nearest_m": {
            f"p{q}": round(float(np.percentile(nearest, q)), 1) for q in (25, 50, 75, 90)
        },
        "levels": [level_row(lat, lon, index, dist, level) for level in LEVELS],
    }


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--data-dir", required=True)
    ap.add_argument(
        "--run", action="append", required=True, metavar="CSV", help="a run's file name"
    )
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    runs = []
    for name in args.run:
        runs.append(measure(os.path.join(args.data_dir, name)))
        print(json.dumps(runs[-1]), file=sys.stderr, flush=True)
    given = " ".join(f"--run {shlex.quote(name)}" for name in args.run)
    doc = {
        "generated_by": f"python scripts/measure_square_spacing.py --data-dir data {given}"
        f" --out {args.out}",
        "near_m": NEAR_M,
        "runs": runs,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(json.dumps(doc, indent=1) + "\n")


if __name__ == "__main__":
    main()
