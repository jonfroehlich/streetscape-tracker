#!/usr/bin/env python3
"""
The largest >= 90%-covered square per street walk: the writeup's numbers
(issue #493, `docs/experiments/street-best-area.md`).

Whole-city street coverage hides the cities whose imagery covers a compact,
deployment-sized area almost completely while the rest of the city is thin.
This script runs the committed definition (`streetscape_street_analyzer.best_area`,
the one seam, called with its defaults) over the latest walk of every
(city, provider) for one network type, and adds what the writeup needs to
judge the frozen parameters before they are cataloged:

- per provider: n, frame-check refusals by reason, counts by status and by
  side, and the distributions (n and percentiles) of coverage, street-km,
  median age, fresh share and dated share over the found squares;
- the sensitivity grid, `find_best_square` only (no CSV): threshold
  80/85/90/95 x density 5/10/15 on the committed ladder, and the ladders
  (1-6) and (2, 4, 6) at the committed threshold and density;
- the best window against the densest window at the same side;
- why 1 km is excluded: how many walks a 1 km side would add, and how much
  street a 1 km square holds;
- the pilot table re-derived with committed code (Mapillary only, as the
  pilot was): whole city, and 1/2/3 km windows at >= 90%, with >= 50% of the
  square's covered street fresh, and the densest window;
- the measured cost of the frame check (`verify_frame="all"`) against
  checking found walks only.

    python scripts/street_best_area_analyze.py --immutable \\
        --db-path <dated catalog backup> --data-dir <data dir> --out-dir <out dir> \\
        --catalog-label <backup file name> --code-commit <sha>

Read-only, by construction. The catalog is opened with raw `sqlite3` on a
``file:...?mode=ro`` URI (plus ``immutable=1`` under ``--immutable``, for a
backup copy nobody is writing) and NEVER through `db.connect`, which runs
`init_schema` and migrates an older catalog: that is how the #442 spot check
migrated production and took down a nightly. A WAL-mode catalog is refused
without ``--immutable``, because a ``mode=ro`` reader of a WAL file creates
``-wal``/``-shm`` sidecars beside it. Artifacts and CSVs are only read. An
``--out-dir`` inside ``--data-dir`` is refused, since ``data/`` is published.

The script starts with ``sys.path.insert(0, repo_root)`` like its siblings, so
an exported copy (the production run is a ``git archive`` outside the
checkout) imports ITS OWN ``best_area``; the metrics record which module ran.

Outputs, in ``--out-dir``: ``street-best-area_metrics.json`` and
``street-best-area_walks.csv`` (one row per walk).
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import math
import os
import shlex
import sqlite3
import subprocess
import sys
import time
import zlib
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from scripts.experiment_stats import describe  # noqa: E402
from streetscape_metadata_tracker.fileutils import load_city_csv_file  # noqa: E402
from streetscape_metadata_tracker.naming import KNOWN_PROVIDERS  # noqa: E402
from streetscape_street_analyzer import best_area  # noqa: E402

TOPIC = "street-best-area"
METRICS_NAME = f"{TOPIC}_metrics.json"
WALKS_NAME = f"{TOPIC}_walks.csv"

SENSITIVITY_THRESHOLDS = (80, 85, 90, 95)
SENSITIVITY_DENSITIES = (5, 10, 15)
SENSITIVITY_LADDERS = ((1, 2, 3, 4, 5, 6), (2, 4, 6))
PILOT_PROVIDER = "mapillary"
PILOT_SIDES = (1, 2, 3)
PILOT_FRESH_PCT = 50

# Refusal reasons, in report order; the frame reasons come from the seam.
MISSING_ARTIFACT = "missing artifact"
UNREADABLE_ARTIFACT = "unreadable artifact"
NULL_COLUMN = "NULL column"
MISSING_CSV = "missing CSV"
ERROR = "error"
REASONS = (
    MISSING_ARTIFACT,
    UNREADABLE_ARTIFACT,
    NULL_COLUMN,
    MISSING_CSV,
    *best_area.FRAME_REASONS,
    ERROR,
)

WALK_COLUMNS = (
    "city_id",
    "provider",
    "network_type",
    "run_date",
    "walk_id",
    "refusal",
    "status",
    "side_km",
    "capped",
    "coverage_pct",
    "length_km",
    "center_lat",
    "center_lon",
    "median_age_years",
    "fresh_pct",
    "dated_pct",
    "city_length_km",
    "city_coverage_pct",
    "densest_coverage_pct",
    "best_is_densest",
    "one_km_length_km",
    "features",
    "t_find_s",
    "t_block_s",
)


# ── Read-only catalog access ────────────────────────────────────────────────


def is_wal(db_path: str) -> bool:
    """Whether the file's header says WAL (either of the read/write version
    bytes is 2; SQLite writes both together), read raw."""
    with open(db_path, "rb") as fh:
        header = fh.read(20)
    return len(header) == 20 and header[:16] == b"SQLite format 3\x00" and 2 in header[18:20]


def open_catalog(db_path: str, immutable: bool) -> sqlite3.Connection:
    """The catalog through a ``mode=ro`` URI, never `db.connect`. The path is
    percent-encoded (`Path.as_uri`): a raw ``#`` or ``?`` in it would end the
    path early and open, or create, a different file read-write."""
    uri = (
        Path(os.path.abspath(db_path)).as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    )
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def latest_walks(conn, network_type: str, providers: list[str], limit: int | None) -> list:
    """The latest walk of each (city, provider) for one network type."""
    where, params = "network_type = ?", [network_type]
    if providers:
        where += f" AND provider IN ({', '.join('?' * len(providers))})"
        params.extend(providers)
    rows = conn.execute(
        "SELECT walk_id, city_id, provider, network_type, run_date, csv_filename, "
        "coverage_filename, spacing_m, match_dist_m FROM street_walks "
        f"WHERE {where} ORDER BY city_id, provider, run_date DESC, walk_id DESC",
        params,
    ).fetchall()
    out, seen = [], set()
    for row in rows:
        key = (row["city_id"], row["provider"])
        if key not in seen:
            seen.add(key)
            out.append(row)
    return out[:limit] if limit is not None else out


# ── Per walk ────────────────────────────────────────────────────────────────


class Refused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _exact_pct(covered: int, length_dm: int) -> float | None:
    return round(100.0 * covered / (length_dm * 10_000), 1) if length_dm else None


def _meets(covered: int, length_dm: int, pct: float) -> bool:
    """Exact ``covered / (length * 1e4) >= pct / 100``, as the seam decides it."""
    return length_dm > 0 and 100 * covered >= pct * length_dm * 10_000


def densest_window(lattice, side_km: int):
    """The window with the most street at one side (ties: south, then west),
    as ``(row, col, length_dm, covered)``; a diagnostic, not the definition."""
    windows = best_area.window_sums(lattice, best_area.cells_per_side(side_km, lattice.cell_m))
    flat = int(np.argmax(windows.L))  # first maximum in row-major order: south, then west
    r, c = divmod(flat, windows.L.shape[1])
    return r, c, int(windows.L[r, c]), int(windows.C[r, c])


def _load(row, data_dir: str):
    for column in ("spacing_m", "match_dist_m"):
        if row[column] is None:
            raise Refused(NULL_COLUMN)
    if not row["coverage_filename"]:
        raise Refused(MISSING_ARTIFACT)
    artifact = os.path.join(data_dir, row["coverage_filename"])
    if not os.path.isfile(artifact):
        raise Refused(MISSING_ARTIFACT)
    try:
        features = best_area.load_features(artifact)
    except (OSError, EOFError, ValueError, zlib.error):
        raise Refused(UNREADABLE_ARTIFACT) from None
    if not row["csv_filename"]:
        raise Refused(MISSING_CSV)
    csv_path = os.path.join(data_dir, row["csv_filename"])
    if not os.path.isfile(csv_path):
        raise Refused(MISSING_CSV)
    return features, load_city_csv_file(csv_path)


SENSITIVITY_CONFIGS = [
    (t, d, best_area.SIDES_KM) for t in SENSITIVITY_THRESHOLDS for d in SENSITIVITY_DENSITIES
] + [
    (best_area.THRESHOLD_PCT, best_area.MIN_DENSITY_KM_PER_KM2, ladder)
    for ladder in SENSITIVITY_LADDERS
]


def _small(square):
    """A Square without its member list, to keep thousands of them in memory."""
    return dataclasses.replace(square, edge_ids=())


def pilot_walk(row, features, collected, lattice) -> dict:
    """One walk's row of the issue's pilot table, with committed code: whole
    city and 1/2/3 km windows at >= 90%, fresh share of each, the densest.
    A walk with nothing to bin (no lattice) is a row of misses, so the table's
    n stays the verified count.

    The fresh column is the share of the TIE-BROKEN best window at that side,
    not of any qualifying window."""
    if lattice is None:
        miss = {"found": False, "fresh_ge_50": False, "densest_ge_90": False}
        return {
            "whole_city_ge_90": False,
            "city_under_50": False,
            **{side: dict(miss) for side in PILOT_SIDES},
            "rescored": False,
        }
    out = {
        "whole_city_ge_90": _meets(lattice.total_covered, lattice.total_length_dm, 90),
        "city_under_50": not _meets(lattice.total_covered, lattice.total_length_dm, 50),
    }
    scored = None
    for side in PILOT_SIDES:
        sq = best_area.find_best_square(lattice, sides_km=(side,))
        _, _, length_dm, covered = densest_window(lattice, side)
        dense = length_dm >= best_area.MIN_DENSITY_KM_PER_KM2 * side * side * 10_000
        cell = {
            "found": sq.status == best_area.FOUND,
            "fresh_ge_50": False,
            "densest_ge_90": dense and _meets(covered, length_dm, best_area.THRESHOLD_PCT),
        }
        if cell["found"]:
            if scored is None:
                scored = best_area.score_walk(
                    features,
                    collected,
                    run_date=row["run_date"],
                    provider=row["provider"],
                    spacing_m=float(row["spacing_m"]),
                    match_dist_m=float(row["match_dist_m"]),
                )
            figures = best_area.age_figures(scored, features, sq.edge_ids, row["run_date"])
            cell["fresh_ge_50"] = (figures["fresh_pct"] or 0) >= PILOT_FRESH_PCT
        out[side] = cell
    out["rescored"] = scored is not None
    return out


def analyze_walk(row, data_dir: str) -> dict:
    """One walk: the committed block (verified, `verify_frame="all"`) plus the
    diagnostics the writeup needs, all computed here so only small results
    (``_square``, ``_sens``, ``_one_km``, ``_pilot``) outlive the walk."""
    out = dict.fromkeys(WALK_COLUMNS)
    for c in ("city_id", "provider", "network_type", "run_date", "walk_id"):
        out[c] = row[c]
    try:
        features, collected = _load(row, data_dir)
        t0 = time.perf_counter()
        lattice = best_area.build_lattice(features)
        square = best_area.find_best_square(lattice)
        t1 = time.perf_counter()
        block = best_area.compute_best_area(
            features,
            collected,
            run_date=row["run_date"],
            provider=row["provider"],
            spacing_m=float(row["spacing_m"]),
            match_dist_m=float(row["match_dist_m"]),
            verify_frame=best_area.VERIFY_ALL,
        )
        t2 = time.perf_counter()
    except Refused as exc:
        out["refusal"] = exc.reason
        return out
    except best_area.BestAreaFrameError as exc:
        out["refusal"] = exc.reason
        return out
    except Exception as exc:  # one bad walk must not end the pass
        print(
            f"  {row['city_id']} [{row['provider']}] error: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        out["refusal"] = ERROR
        return out
    if block["status"] != square.status:
        raise AssertionError(f"{row['city_id']}: the seam disagrees with itself")

    out.update({k: block.get(k) for k in best_area.block_for(square, None) if k in WALK_COLUMNS})
    out["features"] = len(features)
    out["t_find_s"] = round(t1 - t0, 4)
    out["t_block_s"] = round(t2 - t1, 4)
    out["_square"] = _small(square)
    # The sensitivity grid: the parameters passed through, never the defaults.
    out["_sens"] = {
        (t, d, ladder): _small(
            best_area.find_best_square(lattice, sides_km=ladder, threshold_pct=t, min_density=d)
        )
        for t, d, ladder in SENSITIVITY_CONFIGS
    }
    if lattice is not None:
        out["city_length_km"] = round(lattice.total_length_dm / 10_000, 3)
        out["city_coverage_pct"] = _exact_pct(lattice.total_covered, lattice.total_length_dm)
        out["_city_under_50"] = not _meets(lattice.total_covered, lattice.total_length_dm, 50)
        one = best_area.find_best_square(lattice, sides_km=(1,))
        out["one_km_length_km"] = one.length_km
        out["_one_km"] = _small(one)
    if row["provider"] == PILOT_PROVIDER:
        t3 = time.perf_counter()
        out["_pilot"] = pilot_walk(row, features, collected, lattice)
        out["_pilot"]["s"] = time.perf_counter() - t3
    if square.status == best_area.FOUND:
        r, c, length_dm, covered = densest_window(lattice, square.side_km)
        out["densest_coverage_pct"] = _exact_pct(covered, length_dm)
        out["_densest_qualifies"] = _meets(covered, length_dm, best_area.THRESHOLD_PCT)
        out["best_is_densest"] = (r, c) == (square.row, square.col)
        out["_offset_km"] = math.hypot(c - square.col, r - square.row) * lattice.cell_m / 1000
    return out


# ── Aggregates ──────────────────────────────────────────────────────────────


def _status_counts(statuses) -> dict:
    counts = Counter(statuses)
    return {s: counts.get(s, 0) for s in best_area.STATUSES}


def _side_counts(squares, ladder) -> dict:
    counts = Counter(sq.side_km for sq in squares if sq.status == best_area.FOUND)
    return {str(s): counts.get(s, 0) for s in sorted(ladder)}


def provider_summary(walks: list) -> dict:
    ok = [w for w in walks if not w["refusal"]]
    found = [w for w in ok if w["status"] == best_area.FOUND]
    refused = Counter(w["refusal"] for w in walks if w["refusal"])

    def dist(column, digits):
        return describe([float(w[column]) for w in found if w[column] is not None], digits)

    return {
        "n": len(walks),
        "verified": len(ok),
        "refused": {r: refused[r] for r in REASONS if refused[r]},
        "status": _status_counts(w["status"] for w in ok),
        "side_km": _side_counts([w["_square"] for w in ok], best_area.SIDES_KM),
        "capped": sum(1 for w in found if w["capped"]),
        "found": {
            "coverage_pct": dist("coverage_pct", 1),
            "length_km": dist("length_km", 3),
            "median_age_years": dist("median_age_years", 2),
            "median_age_years_null": sum(1 for w in found if w["median_age_years"] is None),
            "fresh_pct": dist("fresh_pct", 1),
            "dated_pct": dist("dated_pct", 1),
            "city_coverage_pct": dist("city_coverage_pct", 1),
            # Exact, as the pilot's city_under_50 is (never the 1-dp figure).
            "under_50pct_city_wide": sum(1 for w in found if w.get("_city_under_50")),
        },
    }


def sensitivity(by_provider: dict) -> list:
    """Counts by status and side at every grid point, per provider."""
    out = []
    for threshold, density, ladder in SENSITIVITY_CONFIGS:
        entry = {
            "threshold_pct": threshold,
            "min_density": density,
            "sides_km": list(ladder),
            "by_provider": {},
        }
        for provider, walks in by_provider.items():
            squares = [w["_sens"][(threshold, density, ladder)] for w in walks if not w["refusal"]]
            entry["by_provider"][provider] = {
                "status": _status_counts(sq.status for sq in squares),
                "side_km": _side_counts(squares, ladder),
            }
        out.append(entry)
    return out


def best_vs_densest(walks: list) -> dict:
    found = [w for w in walks if not w["refusal"] and w["status"] == best_area.FOUND]
    distances = [w["_offset_km"] for w in found]
    return {
        "n_found": len(found),
        "best_is_densest": sum(1 for w in found if w["best_is_densest"]),
        "densest_qualifies": sum(1 for w in found if w.get("_densest_qualifies")),
        "densest_coverage_pct": describe([w["densest_coverage_pct"] for w in found], 1),
        "centre_offset_km": describe(distances, 3),
    }


def one_km(walks: list) -> dict:
    ok = [w for w in walks if not w["refusal"] and w.get("_one_km") is not None]
    ones = [w for w in ok if w["_one_km"].status == best_area.FOUND]
    gained = [w for w in ones if w["status"] != best_area.FOUND]
    return {
        "n_with_1km_square": len(ones),
        "n_gained_by_1km_only": len(gained),
        "length_km_of_1km_squares": describe([w["_one_km"].length_km for w in ones], 3),
        "length_km_of_1km_only_squares": describe([w["_one_km"].length_km for w in gained], 3),
    }


def pilot_table(walks: list) -> dict:
    """The issue's pilot table with committed code. The windows are the seam's
    (exact sums, true midpoints, no overhang), so the counts move a little."""
    pilots = [w["_pilot"] for w in walks if not w["refusal"] and w.get("_pilot")]
    rows = {"whole_city": {"ge_90": sum(1 for p in pilots if p["whole_city_ge_90"])}}
    for side in PILOT_SIDES:
        rows[f"{side}km"] = {
            "street_km_floor": best_area.MIN_DENSITY_KM_PER_KM2 * side * side,
            "ge_90": sum(1 for p in pilots if p[side]["found"]),
            "ge_90_and_fresh_ge_50": sum(1 for p in pilots if p[side]["fresh_ge_50"]),
            "ge_90_but_city_under_50": sum(
                1 for p in pilots if p[side]["found"] and p["city_under_50"]
            ),
            "densest_ge_90": sum(1 for p in pilots if p[side]["densest_ge_90"]),
        }
    return {
        "provider": PILOT_PROVIDER,
        "n": len(pilots),
        "rows": rows,
        "rescored_walks": sum(1 for p in pilots if p["rescored"]),
        "pilot_s": round(sum(p["s"] for p in pilots), 1),
    }


def cost(walks: list) -> dict:
    ok = [w for w in walks if not w["refusal"]]
    find = [w["t_find_s"] for w in ok]
    block = [w["t_block_s"] for w in ok]
    found_only = sum(
        w["t_block_s"] if w["status"] == best_area.FOUND else w["t_find_s"] for w in ok
    )
    return {
        "n": len(ok),
        "find_best_square_s": describe(find, 4),
        "compute_best_area_verify_all_s": describe(block, 4),
        "total_verify_all_s": round(sum(block), 1),
        "total_verify_found_only_s": round(found_only, 1),
    }


# ── Main ────────────────────────────────────────────────────────────────────


def _module_path() -> str:
    """The seam that ran, relative to the repo root (no machine path); on
    another drive (Windows), its path from the package directory."""
    try:
        return Path(os.path.relpath(best_area.__file__, REPO_ROOT)).as_posix()
    except ValueError:
        return "streetscape_street_analyzer/" + os.path.basename(best_area.__file__)


def _code_commit(given: str | None) -> str | None:
    if given:
        return given
    try:
        return subprocess.run(
            ["git", "-C", REPO_ROOT, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _parse_list(values) -> list[str]:
    out = []
    for value in values or ():
        out.extend(v.strip() for v in value.split(",") if v.strip())
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument(
        "--db-path", required=True, help="a catalog file, read only (a dated backup)"
    )
    parser.add_argument("--data-dir", required=True, help="the data/ directory, read only")
    parser.add_argument(
        "--out-dir", required=True, help="where the two outputs go; not inside --data-dir"
    )
    parser.add_argument(
        "--provider",
        action="append",
        help=f"repeatable or comma-separated; one of {', '.join(KNOWN_PROVIDERS)}",
    )
    parser.add_argument("--network-type", default="drive")
    parser.add_argument("--limit", type=int, default=None, help="at most this many walks (staging)")
    parser.add_argument(
        "--immutable",
        action="store_true",
        help="open with immutable=1 (a backup copy nobody writes)",
    )
    parser.add_argument(
        "--catalog-label", default="unspecified", help="which catalog, recorded (not a path)"
    )
    parser.add_argument(
        "--code-commit", default=None, help="recorded; default `git rev-parse HEAD`"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    providers = _parse_list(args.provider)
    unknown = sorted(set(providers) - set(KNOWN_PROVIDERS))
    if unknown:
        parser.error(f"unknown --provider {', '.join(unknown)}")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    data_dir = os.path.realpath(args.data_dir)
    out_dir = os.path.realpath(args.out_dir)
    if out_dir == data_dir or out_dir.startswith(data_dir + os.sep):
        parser.error("--out-dir is inside --data-dir, which is published; write somewhere else")
    if not os.path.isfile(args.db_path):
        parser.error(f"no catalog at {args.db_path}")
    if is_wal(args.db_path) and not args.immutable:
        parser.error(
            "the catalog is in WAL mode, and a mode=ro reader would create -wal/-shm beside it; "
            "pass --immutable on a copy nobody is writing (a dated backup)"
        )

    conn = open_catalog(args.db_path, args.immutable)
    try:
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        rows = latest_walks(conn, args.network_type, providers, args.limit)
    finally:
        conn.close()

    started = time.perf_counter()
    by_provider: dict[str, list] = {}
    for i, row in enumerate(rows, 1):
        by_provider.setdefault(row["provider"], []).append(analyze_walk(row, data_dir))
        if i % 100 == 0 or i == len(rows):
            print(
                f"{i}/{len(rows)} walks, {time.perf_counter() - started:.0f} s",
                file=sys.stderr,
                flush=True,
            )
    by_provider = dict(sorted(by_provider.items()))
    every = [w for walks in by_provider.values() for w in walks]

    metrics = {
        "_about": {
            "topic": TOPIC,
            "generated_by": (
                "python scripts/street_best_area_analyze.py --db-path <catalog> --data-dir <data dir> "
                f"--out-dir <out dir> --network-type {args.network_type}"
                + (" --immutable" if args.immutable else "")
                + "".join(f" --provider {p}" for p in providers)
                + (f" --limit {args.limit}" if args.limit is not None else "")
                + f" --catalog-label {shlex.quote(args.catalog_label)}"
            ),
            "best_area_module": _module_path(),
            "code_commit": _code_commit(args.code_commit),
            "run_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "catalog": {
                "label": args.catalog_label,
                "file": os.path.basename(args.db_path),
                "user_version": user_version,
                "immutable": args.immutable,
            },
            "network_type": args.network_type,
            "definition": {
                "definition": best_area.DEFINITION,
                "cell_m": best_area.CELL_M,
                "sides_km": list(best_area.SIDES_KM),
                "threshold_pct": best_area.THRESHOLD_PCT,
                "min_density_km_per_km2": best_area.MIN_DENSITY_KM_PER_KM2,
                "excluded_buckets": sorted(best_area.EXCLUDED_BUCKETS),
                "fresh_years": best_area.FRESH_YEARS,
            },
            "elapsed_s": None,
        },
        "by_provider": {p: provider_summary(w) for p, w in by_provider.items()},
        "all_providers": provider_summary(every),
        "sensitivity": sensitivity(by_provider),
        "best_vs_densest": {p: best_vs_densest(w) for p, w in by_provider.items()},
        "one_km": {p: one_km(w) for p, w in by_provider.items()},
        "pilot": pilot_table(by_provider.get(PILOT_PROVIDER, [])),
        "cost": {**{p: cost(w) for p, w in by_provider.items()}, "all_providers": cost(every)},
    }
    metrics["_about"]["elapsed_s"] = round(time.perf_counter() - started, 1)

    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, METRICS_NAME), "w") as fh:
        json.dump(metrics, fh, indent=1)
        fh.write("\n")
    with open(os.path.join(out_dir, WALKS_NAME), "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=WALK_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for w in every:
            writer.writerow(w)
    print(
        f"wrote {METRICS_NAME} and {WALKS_NAME} ({len(every)} walks) to {out_dir}", file=sys.stderr
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
