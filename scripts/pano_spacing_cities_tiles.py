"""
Choose the GSV sweep tiles for the many-city pano spacing study: which cities,
and one 1 km x 1 km tile in each. A pure function of the pinned run files.

    # 1. Candidate cities, in seeded order (primaries then reserves):
    python scripts/pano_spacing_cities_tiles.py --pick-cities \
        > experiments/pano-spacing-cities/gsv_candidates.txt
    # 2. Download their pinned GSV grid runs (pano_spacing_cities_select.py
    #    --emit-files-from ... --gsv-cities gsv_candidates.txt), then place tiles:
    python scripts/pano_spacing_cities_tiles.py --place \
        --out docs/experiments/pano-spacing-cities_tiles.csv

No network, no catalog.

Why seeded-random rather than "the densest Mapillary area": the densest cell is
a downtown, multi-lane or pedestrianized block, which is exactly where GSV shows
a second sub-5 m spacing mode (grid-density.md) and where GSV may be thin. A
random draw among cells where BOTH providers have imagery measures typical
ground, and both providers on the same ground.

Cities: ``N_US`` drawn from the US cities and ``N_NON_US`` from distinct other
countries (one city per country), among manifest cities whose pinned GSV grid
run covers at least ``MIN_CITY_GSV_COVERAGE_PCT`` of grid points. Without the
country stratification the draw would be ~80% US, as the frame is.

Tiles: cells of a fixed-origin 1 km UTM grid that lie wholly inside the city's
grid, hold at least ``MIN_CELL_MAPILLARY_PANOS`` Mapillary 360 panos and have at
least ``MIN_CELL_GSV_COVERAGE_PCT`` of their 20 m grid points covered by GSV.
One is drawn per city; a city with no eligible cell is replaced by the next
reserve of its stratum, and that is recorded.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import zlib

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pano_spacing_cities_analyze import (  # noqa: E402
    DEFAULT_IO_DIR,
    DEFAULT_MANIFEST,
    load_panos,
    project_utm,
)
from pano_spacing_cities_select import read_manifest  # noqa: E402

from streetscape_metadata_tracker.analysis import PRESENT_STATUSES  # noqa: E402

SEED = 20261113
N_US = 8
N_NON_US = 12
RESERVES_PER_STRATUM = 6
MIN_CITY_GSV_COVERAGE_PCT = 30.0
TILE_M = 1000.0
MIN_CELL_MAPILLARY_PANOS = 500
MIN_CELL_GSV_COVERAGE_PCT = 25.0
# A 1 km cell of a 20 m grid holds 2,500 points; fewer means it crosses the grid edge.
MIN_CELL_GRID_POINTS = 2400

TILE_COLUMNS = [
    "city_id", "country_code", "stratum", "utm_epsg", "x0_m", "y0_m", "tile_m", "center_lat", "center_lon",
    "mapillary_360_panos_in_tile", "gsv_grid_coverage_in_tile_pct", "n_eligible_cells", "mapillary_csv", "gsv_csv",
]  # fmt: skip


def pick_cities(manifest: list[dict]) -> list[dict]:
    """
    Candidate cities in draw order: per stratum, primaries first, then reserves.

    Deterministic for a given manifest: rows are sorted by city_id before the
    seeded permutation, so the manifest's row order cannot change the draw.
    """
    rng = np.random.default_rng(SEED)
    eligible = sorted(
        (
            m
            for m in manifest
            if m["gsv_csv"] and float(m["gsv_coverage_pct"] or 0) >= MIN_CITY_GSV_COVERAGE_PCT
        ),
        key=lambda m: m["city_id"],
    )
    us = [m for m in eligible if m["country_code"] == "US"]
    us = [us[i] for i in rng.permutation(len(us))][: N_US + RESERVES_PER_STRATUM]
    countries = sorted({m["country_code"] for m in eligible if m["country_code"] != "US"})
    non_us = []
    for c in [countries[i] for i in rng.permutation(len(countries))][
        : N_NON_US + RESERVES_PER_STRATUM
    ]:
        cities = [m for m in eligible if m["country_code"] == c]
        non_us.append(cities[int(rng.integers(len(cities)))])
    return [{**m, "stratum": "us"} for m in us] + [{**m, "stratum": "non_us"} for m in non_us]


def eligible_cells(mx, my, gx, gy, g_present) -> pd.DataFrame:
    """Per 1 km cell: Mapillary pano count, grid points and GSV coverage; eligible rows only."""

    def cells(x, y):
        return pd.MultiIndex.from_arrays(
            [np.floor(x / TILE_M).astype(np.int64), np.floor(y / TILE_M).astype(np.int64)],
            names=["cx", "cy"],
        )

    m = pd.Series(1, index=cells(mx, my)).groupby(level=[0, 1]).sum().rename("mapillary")
    g = (
        pd.DataFrame({"pts": 1, "present": g_present.astype(int)}, index=cells(gx, gy))
        .groupby(level=[0, 1])
        .sum()
    )
    t = g.join(m, how="inner")
    t["cov"] = 100.0 * t["present"] / t["pts"]
    ok = (
        (t["mapillary"] >= MIN_CELL_MAPILLARY_PANOS)
        & (t["pts"] >= MIN_CELL_GRID_POINTS)
        & (t["cov"] >= MIN_CELL_GSV_COVERAGE_PCT)
    )
    return t[ok].sort_index().reset_index()


def place_tile(city: dict, in_dir: str) -> dict | None:
    """Draw one eligible 1 km cell for a city; None when it has none."""
    from pyproj import Transformer

    df = load_panos(os.path.join(in_dir, city["mapillary_csv"]))
    mx, my, epsg = project_utm(
        df["pano_lat"].to_numpy(dtype=float), df["pano_lon"].to_numpy(dtype=float)
    )
    g = pd.read_csv(
        os.path.join(in_dir, city["gsv_csv"]), usecols=["query_lat", "query_lon", "status"]
    )
    fwd = Transformer.from_crs(4326, epsg, always_xy=True)
    gx, gy = fwd.transform(g["query_lon"].to_numpy(), g["query_lat"].to_numpy())
    cells = eligible_cells(
        mx, my, np.asarray(gx), np.asarray(gy), g["status"].isin(PRESENT_STATUSES).to_numpy()
    )
    if cells.empty:
        return None
    # Seeded per city (crc32, not hash(): str hashing is salted per process).
    rng = np.random.default_rng([SEED, zlib.crc32(city["city_id"].encode())])
    c = cells.iloc[int(rng.integers(len(cells)))]
    x0, y0 = float(c["cx"]) * TILE_M, float(c["cy"]) * TILE_M
    lon, lat = Transformer.from_crs(epsg, 4326, always_xy=True).transform(
        x0 + TILE_M / 2, y0 + TILE_M / 2
    )
    return {
        "city_id": city["city_id"],
        "country_code": city["country_code"],
        "stratum": city["stratum"],
        "utm_epsg": epsg,
        "x0_m": int(x0),
        "y0_m": int(y0),
        "tile_m": int(TILE_M),
        "center_lat": round(lat, 6),
        "center_lon": round(lon, 6),
        "mapillary_360_panos_in_tile": int(c["mapillary"]),
        "gsv_grid_coverage_in_tile_pct": round(float(c["cov"]), 1),
        "n_eligible_cells": int(len(cells)),
        "mapillary_csv": city["mapillary_csv"],
        "gsv_csv": city["gsv_csv"],
    }


def place_all(candidates: list[dict], in_dir: str) -> tuple[list[dict], list[str]]:
    """Fill each stratum's quota in draw order; returns (tiles, cities passed over)."""
    tiles, passed = [], []
    for stratum, quota in (("us", N_US), ("non_us", N_NON_US)):
        got = 0
        for city in (c for c in candidates if c["stratum"] == stratum):
            if got == quota:
                break
            tile = place_tile(city, in_dir)
            if tile is None:
                passed.append(city["city_id"])
                continue
            tiles.append(tile)
            got += 1
        if got < quota:
            raise SystemExit(
                f"stratum {stratum}: only {got} of {quota} tiles placed; raise RESERVES_PER_STRATUM"
            )
    return tiles, passed


def read_tiles(path: str) -> list[dict]:
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST)
    parser.add_argument("--in-dir", default=DEFAULT_IO_DIR)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--pick-cities", action="store_true", help="print candidate city_ids, in draw order"
    )
    mode.add_argument(
        "--place", action="store_true", help="place one tile per city and write --out"
    )
    parser.add_argument("--out", help="tile manifest CSV to write (with --place)")
    args = parser.parse_args(argv)

    candidates = pick_cities(read_manifest(args.manifest))
    if args.pick_cities:
        print("\n".join(c["city_id"] for c in candidates))
        return 0
    if not args.out:
        parser.error("--place requires --out")
    tiles, passed = place_all(candidates, args.in_dir)
    with open(args.out, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=TILE_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(tiles)
    print(f"{len(tiles)} tiles -> {args.out}; passed over (no eligible cell): {passed or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
