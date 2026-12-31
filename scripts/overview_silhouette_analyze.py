#!/usr/bin/env python3
"""
What a per-run coverage silhouette costs, and what it shows (issue #139).

Builds the silhouette of the latest run of every (city, provider) in a data
directory and measures:

* its gzip size at 32, 64 and 128 pixels a side, as an 8-bit PNG, and with a
  capture-year byte per pixel added;
* what embedding it adds to the run's own summary JSON;
* that its integer counts equal ``analysis.calculate_coverage_stats``, and that
  the backfill's narrow read gives the same block as a full load;
* how much of the raster a city lights beside how much of its grid is covered;
* for GSV, how many covered points have their panorama farther away than a
  census could assign one (half a cell's diagonal);
* how many cities one screen of the overview would ask for, by zoom.

``--cost-runs N`` also times the narrow read, the full read, the raster and the
coverage statistics on the N largest census runs and the N largest GSV runs,
each in its own process so its peak memory is its own.

Reads files already on disk, opens the catalog read-only, contacts nothing, and
writes only the metrics JSON named by ``--docs-dir``.

Usage:
    python scripts/overview_silhouette_analyze.py                       # print the summary
    python scripts/overview_silhouette_analyze.py --docs-dir docs/experiments
"""

import argparse
import gzip
import io
import json
import math
import os
import resource
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.recompute_run_stats import read_silhouette_frame  # noqa: E402
from streetscape_metadata_tracker import silhouette  # noqa: E402
from streetscape_metadata_tracker.analysis import (  # noqa: E402
    PRESENT_STATUSES,
    calculate_coverage_stats,
    count_grid_points,
)
from streetscape_metadata_tracker.fileutils import load_city_csv_file  # noqa: E402
from streetscape_metadata_tracker.naming import parse_filename  # noqa: E402
from streetscape_metadata_tracker.paths import get_default_data_dir  # noqa: E402

DOCS_METRICS_NAME = "overview-silhouette-artifact_metrics.json"
SIZES_PX = (32, 64, 128)
# The view the request load is counted in, and index.js' own swap constants.
VIEW_PX = (1440, 900)
VIEW_PAD = 0.25
ENTER_PX = 40
MAX_CELL_PX = 16
ZOOMS = range(3, 16)


def gz(payload) -> int:
    """Bytes of ``payload`` as the site publishes JSON: gzip over json.dumps."""
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return len(gzip.compress(raw, 9, mtime=0))


def png_bytes(block: dict) -> int:
    """The same three channels as an 8-bit RGB PNG."""
    from PIL import Image

    def levels(text):
        return [silhouette.LEVELS.find(c) + 1 for c in text]

    blank = "0" * len(block["pano"])
    channels = [levels(block.get(k, blank)) for k in ("pano", "flat_only", "no_answer")]
    pixels = np.array(channels, dtype=np.uint8).T.reshape(block["height"], block["width"], 3)
    out = io.BytesIO()
    Image.fromarray(pixels).save(out, "PNG", optimize=True)
    return len(out.getvalue())


def year_channel(df: pd.DataFrame, geometry: dict) -> str:
    """One hex byte per pixel: the median capture year of its covered rows (0 = none)."""
    year = df["capture_date"].dt.year.to_numpy(dtype=float)
    shape = silhouette.raster_shape(**geometry)
    lat, lon = df["query_lat"].to_numpy(), df["query_lon"].to_numpy()
    row = silhouette._lattice_index(lat.max() - lat, float(np.ptp(lat)), shape.n_rows)
    col = silhouette._lattice_index(lon - lon.min(), float(np.ptp(lon)), shape.n_cols)
    pixel = row // shape.block * shape.width + col // shape.block
    keep = df["status"].isin(PRESENT_STATUSES).to_numpy() & np.isfinite(year)
    median = pd.Series(year[keep]).groupby(pixel[keep]).median()
    out = np.zeros(shape.width * shape.height, dtype=int)
    out[median.index] = np.clip(median.to_numpy() - 1999, 1, 255).astype(int)
    return "".join(f"{v:02x}" for v in out)


def measure_run(args: tuple[str, dict]) -> dict:
    """Every per-run figure, from a full load; the narrow read is checked against it."""
    data_dir, row = args
    csv_path = os.path.join(data_dir, row["csv_filename"])
    df = load_city_csv_file(csv_path)
    parsed = parse_filename(row["csv_filename"])
    geometry = {
        "width_m": parsed.width_meters,
        "height_m": parsed.height_meters,
        "step_m": parsed.step_meters,
    }
    blocks = {
        px: silhouette.build_silhouette(df, **geometry, provider=row["provider"], max_side_px=px)
        for px in SIZES_PX
    }
    block = blocks[silhouette.MAX_SIDE_PX]
    narrow = read_silhouette_frame(csv_path, row["provider"])
    narrow_block = silhouette.build_silhouette(narrow, **geometry, provider=row["provider"])
    counts = silhouette.count_cells(df, **geometry)
    stats = calculate_coverage_stats(df)
    sampled = int((counts.points > 0).sum())
    out = {
        "city_id": row["city_id"],
        "provider": row["provider"],
        "run_date": row["run_date"],
        "rows": len(df),
        "grid_points": int(counts.points.sum()),
        "width": block["width"],
        "height": block["height"],
        "bytes": {str(px): gz(b) for px, b in blocks.items()},
        "png_bytes": png_bytes(block),
        "with_year_bytes": gz({**block, "year": year_channel(df, geometry)}),
        "coverage_pct": round(100 * float(counts.pano.sum() / counts.points.sum()), 2),
        "lit_pct": round(100 * int((counts.pano > 0).sum()) / sampled, 2),
        "empty_pixels": len(counts.points) - sampled,
        "has_no_answer": "no_answer" in block,
        "hatched_pixels": int(((counts.no_answer > 0) & (counts.pano == 0)).sum()),
        "narrow_read_matches": narrow_block == block,
        "counts_match": bool(
            counts.points.sum() == count_grid_points(df)
            and counts.pano.sum() == stats.num_points_with_panos
            and counts.no_answer.sum() == stats.num_points_with_errors
        ),
    }
    if not out["counts_match"]:
        # Raster minus statistics, so the writeup can say which figure differs.
        out["count_gaps"] = {
            "grid_points": int(counts.points.sum()) - int(count_grid_points(df)),
            "pano": int(counts.pano.sum()) - int(stats.num_points_with_panos),
            "no_answer": int(counts.no_answer.sum()) - int(stats.num_points_with_errors),
            "stats_errors": int(stats.num_points_with_errors),
        }
    json_path = os.path.join(data_dir, row["json_filename"] or "")
    if row["json_filename"] and os.path.exists(json_path):
        with gzip.open(json_path, "rt", encoding="utf-8") as fh:
            payload = json.load(fh)
        payload.pop("silhouette", None)
        out["json_bytes"] = gz(payload)
        out["json_delta_bytes"] = gz({**payload, "silhouette": block}) - out["json_bytes"]
    if row["provider"] == "gsv":
        covered = df[df["status"].isin(PRESENT_STATUSES)].drop_duplicates(
            ["query_lat", "query_lon"]
        )
        known = covered["query_distance_m"].dropna()
        reach = parsed.step_meters / math.sqrt(2)
        if len(known):
            out["covered_beyond_census_reach_pct"] = round(100 * float((known > reach).mean()), 2)
    return out


def request_load(cities: list[dict]) -> dict:
    """Cities one overview screen asks for, with the view centred on each city in turn.

    ``cities`` holds {bounds, width, height}. Counted as index.js plans it: the
    city's long side reaches ENTER_PX and it touches the padded view. The cell
    ceiling is not applied to the request (a page learns a raster's size only by
    fetching it); ``drawn`` applies it.
    """
    lat = np.array([[c["bounds"][k] for k in ("min_lat", "max_lat")] for c in cities])
    lon = np.array([[c["bounds"][k] for k in ("min_lon", "max_lon")] for c in cities])
    # Web Mercator, in world widths; y grows south.
    x = (lon + 180) / 360
    y = (1 - np.arcsinh(np.tan(np.radians(lat))) / np.pi) / 2
    left, right, top, bottom = x[:, 0], x[:, 1], y[:, 1], y[:, 0]
    cx, cy = (left + right) / 2, (top + bottom) / 2
    cell = np.maximum(
        (right - left) / np.array([c["width"] for c in cities]),
        (bottom - top) / np.array([c["height"] for c in cities]),
    )
    out = {}
    for zoom in ZOOMS:
        world = 256 * 2**zoom
        big = np.maximum(right - left, bottom - top) * world >= ENTER_PX
        half = [(0.5 + VIEW_PAD) * side / world for side in VIEW_PX]
        near = (
            (left[None, :] <= cx[:, None] + half[0])
            & (right[None, :] >= cx[:, None] - half[0])
            & (top[None, :] <= cy[:, None] + half[1])
            & (bottom[None, :] >= cy[:, None] - half[1])
        )
        asked = (near & big).sum(axis=1)
        drawn = (near & big & (cell * world <= MAX_CELL_PX)).sum(axis=1)
        out[str(zoom)] = {
            "eligible_cities": int(big.sum()),
            "requests": distribution(asked),
            "drawn_max": int(drawn.max()),
        }
    return out


def distribution(values) -> dict:
    v = np.asarray(list(values), dtype=float)
    if not len(v):
        return {"n": 0}
    q = np.percentile(v, [10, 50, 90])
    return {
        "n": len(v),
        "min": round(float(v.min()), 2),
        "p10": round(float(q[0]), 2),
        "p50": round(float(q[1]), 2),
        "p90": round(float(q[2]), 2),
        "max": round(float(v.max()), 2),
        "mean": round(float(v.mean()), 2),
    }


def measure_cost(csv_path: str, provider: str, what: str) -> dict:
    """One timed step in this process (run in a child, so the peak is the step's)."""
    parsed = parse_filename(os.path.basename(csv_path))
    start = time.perf_counter()
    if what.startswith("full_read"):
        df = load_city_csv_file(csv_path)
    else:
        df = read_silhouette_frame(csv_path, provider)
    out = {"rows": len(df), "read_s": round(time.perf_counter() - start, 2)}
    start = time.perf_counter()
    if what == "narrow_read_raster":
        silhouette.build_silhouette(
            df,
            width_m=parsed.width_meters,
            height_m=parsed.height_meters,
            step_m=parsed.step_meters,
            provider=provider,
        )
    elif what == "full_read_stats":
        calculate_coverage_stats(df)
    out["step_s"] = round(time.perf_counter() - start, 2)
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Kilobytes on Linux, bytes on macOS.
    out["peak_rss_gb"] = round(peak * (1 if sys.platform == "darwin" else 1024) / 1e9, 2)
    return out


def collect_costs(data_dir: str, rows: list[dict], n: int) -> list[dict]:
    chosen = []
    for census in (True, False):
        group = [r for r in rows if (r["provider"] != "gsv") == census]
        chosen += sorted(group, key=lambda r: -(r["total_points"] or 0))[:n]
    out = []
    for r in chosen:
        record = {"city_id": r["city_id"], "provider": r["provider"]}
        for what in ("narrow_read", "narrow_read_raster", "full_read", "full_read_stats"):
            command = [sys.executable, os.path.abspath(__file__), "--cost-child", what]
            command += [os.path.join(data_dir, r["csv_filename"]), r["provider"]]
            done = subprocess.run(command, capture_output=True, text=True, check=True)
            record[what] = json.loads(done.stdout)
        out.append(record)
    return out


def latest_runs(data_dir: str) -> list[dict]:
    # mode=ro and no schema check: a development copy may be a version behind,
    # and these columns have not changed.
    path = os.path.abspath(os.path.join(data_dir, "streetscape_tracker.db"))
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    latest = {}
    for r in conn.execute(
        """SELECT city_id, provider, run_date, csv_filename, json_filename, total_points
             FROM runs ORDER BY city_id, provider, run_date"""
    ):
        latest[r["city_id"], r["provider"]] = dict(r)
    conn.close()
    return [r for r in latest.values() if os.path.exists(os.path.join(data_dir, r["csv_filename"]))]


def city_boxes(data_dir: str, runs: list[dict]) -> list[dict]:
    """The GSV cities of the published aggregate that also have a measured raster."""
    shapes = {r["city_id"]: r for r in runs if r["provider"] == "gsv"}
    with gzip.open(os.path.join(data_dir, "cities.json.gz"), "rt", encoding="utf-8") as fh:
        cities = json.load(fh)["cities"]
    return [
        {
            "bounds": c["city"]["bounds"],
            "width": shapes[c["city_id"]]["width"],
            "height": shapes[c["city_id"]]["height"],
        }
        for c in cities
        if c["city_id"] in shapes and c["city"].get("bounds")
    ]


def summarize(runs: list[dict]) -> dict:
    """Distributions per provider group, over per-run records."""
    out = {}
    for name in ("gsv", "census"):
        group = [r for r in runs if (r["provider"] == "gsv") == (name == "gsv")]
        if not group:
            continue
        with_json = [r for r in group if "json_delta_bytes" in r]
        sparse = [r for r in group if 0 < r["coverage_pct"] < 10]
        out[name] = {
            "runs": len(group),
            "narrow_read_matches": sum(r["narrow_read_matches"] for r in group),
            "counts_match": sum(r["counts_match"] for r in group),
            "bytes": {str(px): distribution(r["bytes"][str(px)] for r in group) for px in SIZES_PX},
            "bytes_64_total": sum(r["bytes"]["64"] for r in group),
            "png_bytes": distribution(r["png_bytes"] for r in group),
            "with_year_bytes": distribution(r["with_year_bytes"] for r in group),
            "json_bytes": distribution(r["json_bytes"] for r in with_json),
            "json_delta_bytes": distribution(r["json_delta_bytes"] for r in with_json),
            "coverage_pct": distribution(r["coverage_pct"] for r in group),
            "lit_pct": distribution(r["lit_pct"] for r in group),
            "lit_pct_of_cities_under_10pct_coverage": distribution(r["lit_pct"] for r in sparse),
            "runs_over_95pct_lit": sum(r["lit_pct"] > 95 for r in group),
            "runs_with_empty_pixels": sum(r["empty_pixels"] > 0 for r in group),
            "runs_with_no_answer": sum(r["has_no_answer"] for r in group),
            "runs_with_a_hatched_pixel": sum(r["hatched_pixels"] > 0 for r in group),
            "covered_beyond_census_reach_pct": distribution(
                r["covered_beyond_census_reach_pct"]
                for r in group
                if "covered_beyond_census_reach_pct" in r
            ),
        }
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--data-dir", default=None, help="data directory (default: the repo's)")
    ap.add_argument("--docs-dir", help="write the committed metrics JSON here")
    ap.add_argument("--cost-runs", type=int, default=1, help="largest runs per group to time")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--cost-child", nargs=3, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.cost_child:
        what, csv_path, provider = args.cost_child
        print(json.dumps(measure_cost(csv_path, provider, what)))
        return 0

    data_dir = args.data_dir or get_default_data_dir()
    rows = latest_runs(data_dir)
    with ProcessPoolExecutor(args.jobs) as pool:
        runs = list(pool.map(measure_run, [(data_dir, r) for r in rows]))
    record = {
        "_about": {
            "experiment": "overview-silhouette-artifact",
            "writeup": "docs/experiments/overview-silhouette-artifact.md",
            "generated_by": "scripts/overview_silhouette_analyze.py --data-dir data --docs-dir docs/experiments",
            "note": (
                "Latest run per (city, provider) of a DEVELOPMENT copy of the catalog, not "
                "production. Bytes are gzip level 9. Timings and peak memory are the "
                "measuring laptop's."
            ),
        },
        "summary": summarize(runs),
        "request_load_gsv": request_load(city_boxes(data_dir, runs)),
        "costs": collect_costs(data_dir, rows, args.cost_runs),
        "runs": runs,
    }
    print(json.dumps({k: record[k] for k in ("summary", "request_load_gsv", "costs")}, indent=2))
    if args.docs_dir:
        path = os.path.join(args.docs_dir, DOCS_METRICS_NAME)
        with open(path, "w", encoding="utf-8") as fh:
            # One run per line: a readable diff at a fifth of the indented size.
            head = json.dumps({**record, "runs": []}, indent=2)
            lines = ",\n    ".join(json.dumps(r) for r in runs)
            fh.write(head.replace('"runs": []\n}', f'"runs": [\n    {lines}\n  ]\n}}') + "\n")
        print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
