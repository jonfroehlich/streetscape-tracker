"""
Matched-tile analysis: GSV and Mapillary 360 spacing on the same 1 km tiles.

    python scripts/pano_spacing_cities_gsv_analyze.py --derive      # raw sweeps -> committed pano table
    python scripts/pano_spacing_cities_gsv_analyze.py --docs-dir docs/experiments   # THE COMMITTED RECORD

``--derive`` reduces the raw tile sweeps (pano_spacing_cities_collect.py, in the
gitignored experiments/ tree) to one small table of the official Google panos
they found: docs/experiments/pano-spacing-cities_gsv_panos.csv.gz. That table is
committed because the sweep itself cannot be repeated (imagery changes), so the
GSV half of the analysis re-runs offline from git. The Mapillary half reads the
pinned run CSVs, as pano_spacing_cities_analyze.py does. No network, no catalog.

Both providers get the SAME estimators (``two_nearest``):

- ``pooled``: every pano of the provider in the tile is one set.
- ``one_pass``: neighbours must share a capture pass. Mapillary publishes the
  pass (``sequence_id``). GSV publishes none, so its stand-in is the capture
  MONTH, the finest thing the metadata endpoint returns; that removes most
  adjacent-drive contamination but cannot separate two drives in one month.

A lattice finds panos up to tens of metres OUTSIDE the tile, and a pano near the
border has neighbours the sweep never saw. So only panos at least ``GUARD_M``
inside the tile are measured, while every discovered pano stays a candidate
neighbour. Mapillary's one-pass distances are computed on whole city sequences
first and then restricted to the tile, so a sequence is never cut at the border.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import zlib
from datetime import UTC, datetime

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from experiment_stats import describe  # noqa: E402
from pano_spacing_cities_analyze import (  # noqa: E402
    CELL_M,
    DEFAULT_IO_DIR,
    POOLED_SEED,
    REPO_ROOT,
    THIN_CELLS_M,
    TOPIC,
    cell_ids,
    cell_stats,
    load_panos,
    pct,
    pooled_sample,
    two_nearest,
    within_sequence,
)
from pano_spacing_cities_collect import DEFAULT_TILES, snapshot_path  # noqa: E402
from pano_spacing_cities_tiles import read_tiles  # noqa: E402

from streetscape_metadata_tracker.analysis import (  # noqa: E402
    PRESENT_STATUSES,
    is_google_copyright,
)

logger = logging.getLogger(__name__)

GUARD_M = 60.0
DOCS_DIR = os.path.join(REPO_ROOT, "docs", "experiments")
PANOS_TABLE = f"{TOPIC}_gsv_panos.csv.gz"
DOCS_GENERATED_BY = "python scripts/pano_spacing_cities_gsv_analyze.py --docs-dir docs/experiments"


def derive_panos(tiles: list[dict], raw_dir: str) -> pd.DataFrame:
    """
    Unique official Google panos found by each tile's sweep, with their sweep date.

    Deduplicated by ``pano_id`` here and then published WITHOUT it: Google's
    metadata documentation asks that panorama ids not be persisted (they change),
    and the analysis needs only position and capture month.
    """
    parts = []
    for t in tiles:
        df = pd.read_csv(
            snapshot_path(raw_dir, t["city_id"]),
            dtype={"pano_id": "string", "capture_date": "string"},
        )
        df = df[df["status"].isin(PRESENT_STATUSES) & is_google_copyright(df["copyright_info"])]
        df = df.drop_duplicates("pano_id").sort_values(["pano_lat", "pano_lon"])
        parts.append(
            pd.DataFrame(
                {
                    "city_id": t["city_id"],
                    "pano_lat": df["pano_lat"].round(7),
                    "pano_lon": df["pano_lon"].round(7),
                    "capture_month": df["capture_date"].str.slice(0, 7),
                    "swept_on": df["query_timestamp"].astype("string").str.slice(0, 10),
                }
            )
        )
    return pd.concat(parts, ignore_index=True)


def inner_mask(x: np.ndarray, y: np.ndarray, tile: dict, guard: float = GUARD_M) -> np.ndarray:
    """Panos at least ``guard`` metres inside the tile (0 = the tile itself)."""
    x0, y0, size = float(tile["x0_m"]), float(tile["y0_m"]), float(tile["tile_m"])
    return (
        (x >= x0 + guard) & (x <= x0 + size - guard) & (y >= y0 + guard) & (y <= y0 + size - guard)
    )


def shares(nn: np.ndarray) -> dict:
    """Shape of a spacing distribution: the 9-11 m band, and the sub-5 m share."""
    nn = nn[np.isfinite(nn)]
    if not len(nn):
        return {}
    return {
        "band_9_11_pct": round(100.0 * float(((nn >= 9) & (nn <= 11)).mean()), 1),
        "sub_5_pct": round(100.0 * float((nn < 5).mean()), 1),
        "sub_1_pct": round(100.0 * float((nn < 1).mean()), 1),
    }


def thin_kept(x: np.ndarray, y: np.ndarray) -> dict:
    return {
        f"{int(c)}m": round(100.0 * len(np.unique(cell_ids(x, y, c))) / len(x), 1)
        for c in THIN_CELLS_M
    }


def gsv_tile(tile: dict, panos: pd.DataFrame) -> dict:
    """GSV spacing in one tile, pooled and within a capture month."""
    from pyproj import Transformer

    p = panos[panos["city_id"] == tile["city_id"]]
    x, y = Transformer.from_crs(4326, int(tile["utm_epsg"]), always_xy=True).transform(
        p["pano_lon"].to_numpy(), p["pano_lat"].to_numpy()
    )
    x, y = np.asarray(x), np.asarray(y)
    inner = inner_mask(x, y, tile)
    if inner.sum() < 3:
        return {"n_panos_measured": int(inner.sum())}
    nn, gap = two_nearest(x, y)
    month = pd.factorize(p["capture_month"])[0].astype(np.int64)
    nn_m, gap_m = within_sequence(x, y, month)
    nn_m[month < 0], gap_m[month < 0] = np.nan, np.nan
    year = pd.to_numeric(p["capture_month"].str.slice(0, 4), errors="coerce").to_numpy(
        dtype=float, na_value=np.nan
    )
    cells = len(np.unique(cell_ids(x[inner], y[inner], CELL_M)))
    return {
        "n_panos_found": int(len(p)),
        "n_panos_measured": int(inner.sum()),
        "swept_on": str(p["swept_on"].iloc[0]),
        "pooled_nn_m": pct(nn[inner]),
        "pooled_gap_m": pct(gap[inner]),
        "pooled_shares": shares(nn[inner]),
        "one_pass_nn_m": pct(nn_m[inner]),
        "one_pass_gap_m": pct(gap_m[inner]),
        "one_pass_shares": shares(nn_m[inner]),
        "n_capture_months": int(len(np.unique(month[inner & (month >= 0)]))),
        "capture_year_p50": float(np.nanmedian(year[inner]))
        if np.isfinite(year[inner]).any()
        else None,
        "panos_per_occupied_10m_cell": round(float(inner.sum()) / cells, 3),
        "thin_kept_pct": thin_kept(x[inner], y[inner]),
        # Popped by main() into the all-panos rows; never written per tile.
        "_arrays": {"nn": nn[inner], "gap": gap[inner], "nn_month": nn_m[inner]},
    }


def mapillary_tile(tile: dict, in_dir: str) -> dict:
    """Mapillary 360 spacing in the same tile: one sequence, and all sources pooled."""
    from pyproj import Transformer

    df = load_panos(os.path.join(in_dir, tile["mapillary_csv"]))
    x, y = Transformer.from_crs(4326, int(tile["utm_epsg"]), always_xy=True).transform(
        df["pano_lon"].to_numpy(dtype=float), df["pano_lat"].to_numpy(dtype=float)
    )
    x, y = np.asarray(x), np.asarray(y)
    seq = pd.factorize(df["sequence_id"])[0].astype(np.int64)
    nn, gap = within_sequence(x, y, seq)
    inner = inner_mask(x, y, tile)
    near = inner_mask(
        x, y, tile, guard=-GUARD_M
    )  # the tile plus a margin: the candidate neighbours
    creator = pd.factorize(df["creator_id"])[0].astype(np.int64)
    date = pd.factorize(df["capture_date"])[0].astype(np.int64)
    passes = pd.factorize((creator + 1) * (int(date.max()) + 2) + (date + 1))[0].astype(np.int64)
    rng = np.random.default_rng([POOLED_SEED, zlib.crc32(tile["city_id"].encode())])
    if inner.sum() < 3:
        return {"n_panos_measured": int(inner.sum())}
    cells = cell_stats(x[inner], y[inner], seq[inner], passes[inner])
    cells.pop("passes_hist", None)
    return {
        "n_panos_measured": int(inner.sum()),
        "n_sequences": int(len(np.unique(seq[inner]))),
        "one_pass_nn_m": pct(nn[inner]),
        "one_pass_gap_m": pct(gap[inner]),
        "one_pass_shares": shares(nn[inner]),
        "pooled": pooled_sample(x[near], y[near], seq[near], rng, query_mask=inner[near]),
        "pooled_cells": cells,
        "panos_per_occupied_10m_cell": cells["panos_per_cell_mean"],
        "thin_kept_pct": thin_kept(x[inner], y[inner]),
    }


def gsv_all_panos(arrays: list) -> dict:
    """Every measured GSV pano counted once, over all tiles (a pano-weighted view)."""
    arrays = [a for a in arrays if a]
    if not arrays:
        return {}
    nn, gap, nn_month = (np.concatenate([a[k] for a in arrays]) for k in ("nn", "gap", "nn_month"))
    return {
        "n_tiles": len(arrays),
        "pooled_nn_m": pct(nn),
        "pooled_gap_m": pct(gap),
        "pooled_shares": shares(nn),
        "one_pass_nn_m": pct(nn_month),
        "one_pass_shares": shares(nn_month),
    }


TILE_FIGURES = {
    "gsv_pooled_nn_p50_m": "gsv.pooled_nn_m.p50",
    "gsv_pooled_gap_p50_m": "gsv.pooled_gap_m.p50",
    "gsv_one_pass_nn_p50_m": "gsv.one_pass_nn_m.p50",
    "gsv_one_pass_gap_p50_m": "gsv.one_pass_gap_m.p50",
    "gsv_band_9_11_pct": "gsv.pooled_shares.band_9_11_pct",
    "gsv_one_pass_band_9_11_pct": "gsv.one_pass_shares.band_9_11_pct",
    "gsv_sub_5_pct": "gsv.pooled_shares.sub_5_pct",
    "gsv_panos_per_10m_cell": "gsv.panos_per_occupied_10m_cell",
    "gsv_thin_kept_5m_pct": "gsv.thin_kept_pct.5m",
    "gsv_thin_kept_10m_pct": "gsv.thin_kept_pct.10m",
    "gsv_n_panos": "gsv.n_panos_measured",
    "mapillary_one_pass_nn_p50_m": "mapillary.one_pass_nn_m.p50",
    "mapillary_one_pass_gap_p50_m": "mapillary.one_pass_gap_m.p50",
    "mapillary_pooled_nn_p50_m": "mapillary.pooled.nn_m.p50",
    "mapillary_panos_per_10m_cell": "mapillary.panos_per_occupied_10m_cell",
    "mapillary_passes_per_cell_mean": "mapillary.pooled_cells.passes_per_cell_mean",
    "mapillary_cells_ge3_passes_pct": "mapillary.pooled_cells.cells_ge3_passes_pct",
    "mapillary_thin_kept_5m_pct": "mapillary.thin_kept_pct.5m",
    "mapillary_thin_kept_10m_pct": "mapillary.thin_kept_pct.10m",
    "mapillary_n_panos": "mapillary.n_panos_measured",
    "pano_count_ratio_mapillary_over_gsv": "ratio",
}


def _get(row: dict, path: str):
    v = row
    for k in path.split("."):
        v = v.get(k) if isinstance(v, dict) else None
    return v


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tiles", default=DEFAULT_TILES)
    parser.add_argument("--in-dir", default=DEFAULT_IO_DIR, help="pinned Mapillary run CSVs")
    parser.add_argument(
        "--raw-dir", default=os.path.join(DEFAULT_IO_DIR, "gsv"), help="raw tile sweeps"
    )
    parser.add_argument("--panos", default=os.path.join(DOCS_DIR, PANOS_TABLE))
    parser.add_argument(
        "--derive", action="store_true", help="rebuild --panos from the raw sweeps and exit"
    )
    parser.add_argument("--docs-dir", help="write the committed record here")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    tiles = read_tiles(args.tiles)
    if args.derive:
        table = derive_panos(tiles, args.raw_dir)
        # mtime=0 keeps the gzip bytes a function of the table alone.
        table.to_csv(
            args.panos, index=False, lineterminator="\n", compression={"method": "gzip", "mtime": 0}
        )
        print(
            f"{len(table):,} official panos over {table['city_id'].nunique()} tiles -> {args.panos}"
        )
        return 0

    panos = pd.read_csv(args.panos, dtype="string").astype({"pano_lat": float, "pano_lon": float})
    rows, arrays = [], []
    for t in tiles:
        row = {k: t[k] for k in ("city_id", "country_code", "stratum")}
        row["gsv"] = gsv_tile(t, panos)
        arrays.append(row["gsv"].pop("_arrays", None))
        row["mapillary"] = mapillary_tile(t, args.in_dir)
        g, m = row["gsv"].get("n_panos_measured"), row["mapillary"].get("n_panos_measured")
        row["ratio"] = round(m / g, 2) if g and m else None
        rows.append(row)
        logger.info(
            "%s: GSV p50 %s m (n=%s), Mapillary one-pass p50 %s m (n=%s)",
            t["city_id"], _get(row, "gsv.pooled_nn_m.p50"), g, _get(row, "mapillary.one_pass_nn_m.p50"), m,
        )  # fmt: skip

    def dist(sub: list[dict]) -> dict:
        return {
            "n_tiles": len(sub),
            **{
                k: describe([v for v in (_get(r, p) for r in sub) if v is not None], digits=2)
                for k, p in TILE_FIGURES.items()
            },
        }

    record = {
        "_about": {
            "generated_by": DOCS_GENERATED_BY
            if args.docs_dir
            else "working copy (no --docs-dir); not the record",
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%d"),
            "tiles": os.path.basename(args.tiles),
            "gsv_panos": os.path.basename(args.panos),
            "guard_m": GUARD_M,
            "units": "metres unless a key says otherwise",
        },
        "across_tiles": {
            "all": dist(rows),
            "us": dist([r for r in rows if r["stratum"] == "us"]),
            "non_us": dist([r for r in rows if r["stratum"] == "non_us"]),
        },
        "gsv_all_panos": gsv_all_panos(arrays),
        "tiles": rows,
    }
    out_dir = args.docs_dir or args.in_dir
    prefix = f"{TOPIC}_tiles_" if args.docs_dir else "working_tiles_"
    with open(os.path.join(out_dir, prefix + "metrics.json"), "w") as f:
        json.dump(record, f, indent=1)
        f.write("\n")
    flat = [
        {
            **{k: r[k] for k in ("city_id", "country_code", "stratum")},
            **{k: _get(r, p) for k, p in TILE_FIGURES.items()},
        }
        for r in rows
    ]
    pd.DataFrame(flat).to_csv(
        os.path.join(out_dir, prefix + "summary.csv"), index=False, lineterminator="\n"
    )
    print(json.dumps(record["across_tiles"]["all"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
